"""Import of CSV and JSON files."""

import csv
import json
import threading

import pytest

from lostrego import core, importing, query

ALL = [importing.ON_REPEATED_STOP, importing.ON_REPEATED_SKIP,
       importing.ON_REPEATED_REPLACE]


@pytest.fixture(name='db')
def db_fixture(tmp_path):
    """Database with a table of each kind."""
    manager = core.LmdbManager()
    manager.create(tmp_path / 'db', map_size=2 ** 24)
    manager.create_table('t')
    manager.create_table('dups', dupsort=True)
    manager.create_table('ints', integerkey=True)
    manager.save_record('t', b'old', b'0')
    manager.save_record('dups', b'old', b'0')
    yield manager
    manager.close()


@pytest.fixture(name='load')
def load_fixture(db, tmp_path):
    """Function that writes a file and imports it."""
    def load(name, content, key='key', value=None, table='t',
             codecs=('auto', 'auto'), cancel=None, **options):
        path = tmp_path / name
        path.write_bytes(content if isinstance(content, bytes)
                         else content.encode('utf-8'))
        source = importing.examine(path)
        options.setdefault('delimiter', importing.find_delimiter(source))
        return importing.import_records(
            db, table, source, importing.Options(key, value, **options),
            codecs, cancel)

    return load


def content(db, name='t'):
    """Records of a table, as a dictionary."""
    return dict(db.page(name).records)


@pytest.mark.parametrize('repeated, table, codec, count, types', [
    ('replace', 't', 'auto', 2, {'value.n: integer → text': 1}),
    ('skip', 't', 'auto', 0, {}),
    ('stop', 't', 'auto', 0, {}),
    ('replace', 'dups', 'auto', 0, {}),
    ('replace', 't', 'msgpack', 3, {
        'value: JSON object → JSON object (msgpack)': 3}),
])
def test_preview_types(db, tmp_path, repeated, table, codec, count, types):
    """Only the records that are replaced are compared; none changes."""
    for key, value in ((b'a', b'{"n": 1}'), (b'b', b'{"n": 1}'),
                       (b'c', b'{"n": 1}')):
        db.save_record(table, key, value)
    path = tmp_path / 'x.csv'
    path.write_text('key,n\na,x\nb,2\nc,1\nnew,y\n')
    before = content(db, table)
    preview = importing.preview_import(
        db, table, importing.examine(path),
        importing.Options('key', repeated=repeated), ('auto', codec))
    assert preview.count == count and content(db, table) == before
    assert {str(change): times
            for change, times in preview.types.items()} == types
    assert preview.retyped == sum(types.values())


def test_preview_errors(db, tmp_path):
    """They tell the line, like those of the import."""
    path = tmp_path / 'x.csv'
    path.write_text('key,n\na,x\n,2\n')
    with pytest.raises(core.ManagerError, match='Line 3: The key cannot be'):
        importing.preview_import(
            db, 't', importing.examine(path),
            importing.Options('key', repeated='replace'))


@pytest.mark.parametrize('text, expected', [
    ('12', 12), ('-3.50', -3.5), ('1e3', 1000.0), ('0', 0), ('', None),
    ('null', None), ('true', True), ('True', 'True'), ('007', '007'),
    ('+34', '+34'), ('1,5', '1,5'), (' 1', ' 1'), ('1e999', '1e999'),
    ('9007199254740993', 9007199254740993), ('nan', 'nan'),
    ('0.12345678901234567890', '0.12345678901234567890'),
    ('9' * 5000, '9' * 5000), ('١', '١')])
def test_convert(text, expected):
    """Only what can be kept exactly stops being a text."""
    result = importing.convert(text)
    assert result == expected and type(result) is type(expected)


@pytest.mark.parametrize('delimiter', importing.DELIMITERS)
def test_csv(db, load, delimiter):
    """Documents from the columns, with quotes, breaks and blank lines."""
    text = ('key|name|note|zip\r\n1|Uxía|"a|b\r\n""c"""|0150\r\n\r\n'
            '2|Xoán|\u2028|2.5\r\n').replace('|', delimiter)
    assert load('a.csv', text) == (2, 0)
    records = content(db)
    assert json.loads(records[b'1']) == {
        'name': 'Uxía', 'note': f'a{delimiter}b\r\n"c"', 'zip': '0150'}
    assert json.loads(records[b'2']) == {
        'name': 'Xoán', 'note': '\u2028', 'zip': 2.5}


@pytest.mark.parametrize('encoding', ['utf-8', 'utf-8-sig', 'utf-16',
                                      'cp1252'])
def test_encodings(db, load, encoding):
    """The encoding is detected."""
    load('a.csv', 'key,value\nñ,€uro\n'.encode(encoding), value='value')
    assert content(db)['ñ'.encode()] == '€uro'.encode()


def test_csv_options(db, load):
    """Without names, without conversion and with a single column."""
    assert load('a.csv', 'a,1\nb,2\n', key='column 1', header=False,
                convert=False) == (2, 0)
    assert content(db)[b'a'] == b'{"column 2": "1"}'
    load('a.csv', 'x,x,\nk,1,2\n', key='x')
    assert content(db)[b'k'] == b'{"x_2": 1, "column 3": 2}'
    # A single column is never converted: 1.50 would become 1.5.
    load('a.csv', 'key,value\nm,1.50\nn,\n', value='value')
    assert content(db)[b'm'] == b'1.50' and content(db)[b'n'] == b''


def test_large_csv(db, load, monkeypatch):
    """Long cells, and a file larger than what is examined."""
    monkeypatch.setattr(importing, 'SAMPLE_CHARS', 100)
    text = 'key,value\n' + ''.join(f'k{n},"v\n{n}"\n' for n in range(2000))
    assert load('a.csv', text + 'long,' + 'x' * 300000, value='value',
                delimiter=',') == (2001, 0)
    records = db.page('t', limit=3000).records
    assert len(records) == 2002 and len(dict(records)[b'long']) == 300000
    source = importing.Source(None, 'utf-8', True, text[:100], False)
    options = importing.Options('key')
    assert source.names(options) == ['key', 'value']
    assert all(row['value'].startswith('v\n')
               for row in source.sample(options))


@pytest.mark.parametrize('name, text', [
    ('a.json', '[{"key": "a", "n": 1, "x": [null]}, {"key": "b", "n": "1"}]'),
    ('a.jsonl', '{"key": "a", "n": 1, "x": [null]}\n\n'
                '{"key": "b", "n": "1"}\n'),
    ('a.JSON', '{"a": {"n": 1, "x": [null]}, "b": {"n": "1"}}')])
def test_json(db, load, name, text):
    """The types of JSON are kept, in its three forms."""
    value = 'value' if text.startswith('{"a"') else None
    assert load(name, text, value=value) == (2, 0)
    assert content(db) == {b'old': b'0', b'a': b'{"n": 1, "x": [null]}',
                           b'b': b'{"n": "1"}'}


def test_single_json_record(db, load):
    """A record copied as JSON is one record, not two."""
    assert load('a.json', '{"key": "k", "value": {"a": 1}}',
                value='value') == (1, 0)
    assert content(db)[b'k'] == b'{"a": 1}'


@pytest.mark.parametrize('mode, result, value', [
    ('skip', (1, 2), b'0'), ('replace', (3, 0), b'2')])
def test_repeated_keys(db, load, mode, result, value):
    """Existing keys, in the table or before in the file."""
    text = 'key,value\nold,1\nnew,1\nold,2\n'
    before = content(db)
    with pytest.raises(core.ManagerError, match='Line 2: "old" already'):
        load('a.csv', text, value='value')
    assert content(db) == before
    assert load('a.csv', text, value='value', repeated=mode) == result
    assert content(db) == {b'old': value, b'new': b'1'}


def test_repeated_keys_with_dupsort(db, load):
    """A key can have several values, but not twice the same."""
    text = 'key,value\nold,1\nold,0\nold,2\n'
    with pytest.raises(core.ManagerError, match='Line 3: "old" already'):
        load('a.csv', text, value='value', table='dups')
    for mode, result in (('skip', (2, 1)), ('replace', (0, 3))):
        assert load('a.csv', text, value='value', table='dups',
                    repeated=mode) == result
    assert db.page('dups').records == [(b'old', b'%d' % n) for n in range(3)]


def test_formats(db, load):
    """Keys and values are written in the format of the table."""
    load('a.csv', 'key,value\n7,1\n300,2\n', value='value', table='ints')
    rows = query.execute(db, query.parse('SELECT * FROM ints')).rows
    assert rows == [[7, '1'], [300, '2']]
    load('a.csv', 'key,value\n0x00ff,258\n', value='value',
         codecs=('hex', 'u32-be'))
    assert content(db)[b'\x00\xff'] == b'\x00\x00\x01\x02'


@pytest.mark.parametrize('name, text, message', [
    ('a.csv', 'key,value\na,1\nb\n', 'Line 3: there are 1 cells, but 2'),
    ('a.csv', 'key,value\na,1\n,2\n', 'Line 3: The key cannot be empty'),
    ('a.csv', 'key,value\n' + 'k' * 600 + ',2\n', 'Line 2: the key or the'),
    ('a.csv', 'key,value\na,1\nb,"2\nc,3\n', 'Line 3: unexpected end'),
    ('a.csv', b'\xff\xfea', 'not valid UTF-16'),
    ('a.csv', ' \n', 'has no records'),
    ('a.json', '[{"key": "a", "value": 1}, {"value": 2}]',
     'Record 2: "key" is missing'),
    ('a.json', '[{"key": null, "value": 1}]', 'Record 1: The key cannot be'),
    ('a.json', '[{"key": "a", "value": null}]', 'value cannot be null'),
    ('a.json', '[{"key": "a", "value": "\\ud800"}]', 'not valid as auto'),
    ('a.json', '[1, 2]', 'list of documents'), ('a.json', '[]', 'no records'),
    ('a.json', '{bad', 'not valid JSON'),
    ('a.json', '[' * 100000 + ']' * 100000, 'nested too deeply')],
    ids=range(14))
def test_errors_import_nothing(db, load, name, text, message):
    """Errors tell where they are, and nothing is imported."""
    before = content(db)
    with pytest.raises(core.ManagerError, match=message):
        load(name, text, value='value')
    assert content(db) == before


def test_tables_are_safe(db, load):
    """Importing into @main does not damage a table with the same name."""
    for mode in ALL:
        with_error = mode != importing.ON_REPEATED_SKIP
        text = 'key,value\nm,1\nt,1\n'
        if with_error:
            with pytest.raises(core.ManagerError, match='Line 3'):
                load('a.csv', text, value='value', table=None, repeated=mode)
            assert db.page(None).records == []
        else:
            assert load('a.csv', text, value='value', table=None,
                        repeated=mode) == (1, 1)
            db.delete_records(None, [(b'm', b'1')])
    assert content(db) == {b'old': b'0'}


def test_cancel(db, load):
    """A cancelled import leaves the table as it was."""
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(core.CancelledError):
        load('a.csv', 'key,value\na,1\n', cancel=cancel)
    assert content(db) == {b'old': b'0'}


def test_exported_results_can_be_imported(db, load, tmp_path):
    """What the program exports comes back equal."""
    records = {b'a': b'{"x": "a;b\\n", "n": 1.5}', b'b': 'ñ\n"q"'.encode(),
               b'c': b'007'}
    path = tmp_path / 'out.csv'
    with open(path, 'w', encoding='utf-8', newline='') as handle:
        writer = csv.writer(handle)
        writer.writerow(['key', 'value'])
        writer.writerows([key.decode(), core.display(core.decode(value))]
                         for key, value in records.items())
    load('in.csv', path.read_bytes(), value='value')
    assert content(db) == records | {b'old': b'0'}
