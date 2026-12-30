"""UPDATE and INSERT queries."""

import json
import sys
import threading

import pytest

from lostrego import changes, core, query

AUTO = ('auto', 'auto')


@pytest.fixture(name='db')
def db_fixture(tmp_path):
    """Database with values of several kinds."""
    manager = core.LmdbManager()
    manager.create(tmp_path / 'db', map_size=2 ** 22)
    manager.create_table('docs')
    manager.create_table('texts')
    manager.create_table('dups', dupsort=True)
    manager.create_table('ints', integerkey=True, integerdup=True)
    with manager.write() as txn:
        docs, texts, dups = (core.open_table(manager.env, txn, name)
                             for name in ('docs', 'texts', 'dups'))
        for key, value in ((b'a', b'{"n": 1, "tags": ["x", "y"]}'),
                           (b'b', b'{"n":2,"sub":{"z":null}}'),
                           (b'c', b'{"n": "3", "u": "\\u00f1"}\n')):
            txn.put(key, value, db=docs)
        for index in range(5):
            txn.put(b'k%d' % index, b'%d' % index, db=texts)
            txn.put(b'k', b'%d' % index, db=dups)
        txn.put(b'main', b'1')
    yield manager
    manager.close()


def content(db, name):
    """Records of a table."""
    return db.page(name).records


def update(db, text, codecs=AUTO):
    """Run an UPDATE, checking that the preview was right."""
    parsed = query.parse(text)
    before = db.last_txnid()
    preview = changes.preview_update(db, parsed, codecs)
    assert db.last_txnid() == before
    count = changes.execute_update(db, parsed, codecs)
    assert count == preview.count
    return count


def insert(db, text, codecs=AUTO):
    """Run an INSERT."""
    return changes.execute_insert(db, query.parse(text), codecs)


def test_update_fields(db):
    """Only the given fields change, and the style of the JSON is kept."""
    assert update(db, "UPDATE docs SET value.n = value.n + 1, value.new = "
                      "value.n, value.sub.deep.x = 'ñ'") == 3
    assert content(db, 'docs') == [
        (b'a', '{"n": 2, "tags": ["x", "y"], "new": 1, '
               '"sub": {"deep": {"x": "ñ"}}}'.encode()),
        (b'b', '{"n":3,"sub":{"z":null,"deep":{"x":"ñ"}},"new":2}'.encode()),
        (b'c', b'{"n": 4, "u": "\\u00f1", "new": "3", '
               b'"sub": {"deep": {"x": "\\u00f1"}}}\n')]


@pytest.mark.parametrize('assignment, expected', [
    ("value.tags.0 = 'z'", {'n': 1, 'tags': ['z', 'y']}),
    ("value.tags.2 = 'z'", {'n': 1, 'tags': ['x', 'y', 'z']}),
    ('value.n = null', {'n': None, 'tags': ['x', 'y']}),
    ('value.n = value.tags', {'n': ['x', 'y'], 'tags': ['x', 'y']}),
    ('value.n = value', {'n': {'n': 1, 'tags': ['x', 'y']},
                         'tags': ['x', 'y']}),
    ('value.n = value.tags.0, value.tags = value.n', {'n': 'x', 'tags': 1}),
    ('"value.full name" = key', {'n': 1, 'tags': ['x', 'y'],
                                 'full name': 'a'}),
    ('value = value.tags', ['x', 'y']),
    ('value.n = CASE WHEN size > 5 THEN true ELSE false END',
     {'n': True, 'tags': ['x', 'y']}),
])
def test_update_document(db, assignment, expected):
    """Lists, nulls, exchanges and references to the document itself."""
    assert update(db, f"UPDATE docs SET {assignment} WHERE key = 'a'") == 1
    assert json.loads(content(db, 'docs')[0][1]) == expected


@pytest.mark.parametrize('text, message', [
    ('UPDATE docs SET value.n = value.none', 'Record a: value.n cannot be'),
    ('UPDATE docs SET value.n = value.sub.z', 'cannot be calculated'),
    ('UPDATE docs SET value.n = value.n / 0', 'cannot be calculated'),
    ('UPDATE docs SET value.n = 1e308 * 10', 'too large'),
    ("UPDATE docs SET value.tags.7 = 'x'", 'does not exist'),
    ("UPDATE docs SET value.tags.x = 'x'", 'does not exist'),
    ('UPDATE docs SET value.n.x = 1', 'does not exist'),
    ("UPDATE docs SET value.n = X'00'", 'cannot contain bytes'),
    ('UPDATE texts SET value.n = 1', 'not a JSON document'),
    ('UPDATE texts SET value = null', 'cannot be null'),
])
def test_update_errors_change_nothing(db, text, message):
    """An error in any record cancels the whole query."""
    parsed = query.parse(text)
    names = ('docs', 'texts')
    before = [content(db, name) for name in names]
    for run in (changes.preview_update, changes.execute_update):
        with pytest.raises(query.QueryError, match=message):
            run(db, parsed)
    assert [content(db, name) for name in names] == before


def test_update_error_in_the_last_record(db):
    """What was calculated before the error is not written."""
    db.save_record('docs', b'z', b'text')
    before = content(db, 'docs')
    with pytest.raises(query.QueryError, match='Record z'):
        changes.execute_update(db, query.parse('UPDATE docs SET value.n = 1'))
    assert content(db, 'docs') == before


def test_update_values(db):
    """Whole values; those that do not change are not counted."""
    assert update(db, "UPDATE texts SET value = 'v' || value "
                      "WHERE key > 'k2'") == 2
    assert update(db, "UPDATE texts SET value = 'v3'") == 4
    assert update(db, "UPDATE texts SET value = X'ff00' "
                      "WHERE key IN ('k0', 'k1')") == 2
    assert [value for _, value in content(db, 'texts')] == [
        b'\xff\x00', b'\xff\x00', b'v3', b'v3', b'v3']
    assert update(db, 'UPDATE @main SET value = value + 1') == 1
    assert content(db, None) == [(b'main', b'2')]
    assert len(db.tables()) == 5


def test_update_repeated_keys(db):
    """In a dupsort table each value changes on its own."""
    assert update(db, 'UPDATE dups SET value = value + 1') == 5
    assert content(db, 'dups') == [(b'k', b'%d' % n) for n in range(1, 6)]
    before = content(db, 'dups')
    with pytest.raises(core.ConflictError, match='same value twice'):
        changes.execute_update(db, query.parse("UPDATE dups SET value = '9'"))
    assert content(db, 'dups') == before


@pytest.mark.parametrize('codec, value, raw', [
    ('u32-be', '258', b'\x00\x00\x01\x02'), ('u32-be', "'7'", b'\0\0\0\7'),
    ('hex', "'00FF'", b'\x00\xff'), ('json', "'x'", b'"x"'),
    ('json', 'null', b'null'), ('utf-8', '1.5', b'1.5'),
    ('auto', 'true', b'true'), ('utf-8', "X'c3'", b'\xc3')])
def test_formats(db, codec, value, raw):
    """Values are written in the format of the table."""
    update(db, f"UPDATE texts SET value = {value} WHERE key = 'k0'",
           ('auto', codec))
    insert(db, f"INSERT INTO texts (key, value) VALUES ('a', {value})",
           ('auto', codec))
    records = content(db, 'texts')
    assert records[0] == (b'a', raw) and records[1] == (b'k0', raw)


@pytest.mark.parametrize('codec, value', [
    ('u32-be', '-1'), ('u32-be', '1.5'), ('u32-be', "'x'"),
    ('u32-be', '4294967296'), ('hex', "'xyz'"), ('u32-be', 'true')])
def test_values_that_do_not_fit(db, codec, value):
    """What cannot be written in the format is rejected."""
    with pytest.raises(query.QueryError, match='not valid as'):
        insert(db, f"INSERT INTO texts (key, value) VALUES ('a', {value})",
               ('auto', codec))
    assert len(content(db, 'texts')) == 5


def test_native_integers(db):
    """Tables of native integers use their size, 8 bytes if empty."""
    assert insert(db, 'INSERT INTO ints (key, value) '
                      'VALUES (300, 5), (2, 1), (2, 9)') == 3
    expected = [(2, 1), (2, 9), (300, 5)]
    assert content(db, 'ints') == [
        (key.to_bytes(8, sys.byteorder), value.to_bytes(8, sys.byteorder))
        for key, value in expected]
    assert update(db, 'UPDATE ints SET value = value * 2 WHERE key = 2') == 2
    rows = query.execute(db, query.parse('SELECT * FROM ints')).rows
    assert rows == [[2, 2], [2, 18], [300, 5]]


def test_insert(db):
    """Records from texts, or from the fields of a document."""
    assert insert(db, """INSERT INTO docs (key, value) VALUES
        ('x', '{"a": 1}'), ('p:' || 7, UPPER('text'))""") == 2
    assert insert(db, "INSERT INTO docs (value.a.b, key, value.c) "
                      "VALUES (1, 'y', null)") == 1
    records = dict(content(db, 'docs'))
    assert records[b'x'] == b'{"a": 1}' and records[b'p:7'] == b'TEXT'
    assert records[b'y'] == b'{"a": {"b": 1}, "c": null}'
    assert insert(db, "INSERT INTO dups (key, value) VALUES ('k', 'z')") == 1
    assert len(content(db, 'dups')) == 6


@pytest.mark.parametrize('text', [
    "INSERT INTO docs (key, value) VALUES ('new', '1'), ('a', '1')",
    "INSERT INTO docs (key, value) VALUES ('new', '1'), ('new', '1')",
    "INSERT INTO dups (key, value) VALUES ('new', '1'), ('k', '3')",
    "INSERT INTO @main (key, value) VALUES ('new', '1'), ('docs', '1')"])
def test_insert_never_overwrites(db, text):
    """With a repeated key nothing is added, nor any table damaged."""
    before = [content(db, name) for name in (None, 'docs', 'dups')]
    with pytest.raises(core.ConflictError, match='already exists'):
        insert(db, text)
    assert [content(db, name) for name in (None, 'docs', 'dups')] == before


@pytest.mark.parametrize('text, message', [
    ('UPDATE docs value = 1', 'expected SET'),
    ("UPDATE docs SET key = 'x'", 'cannot change the key'),
    ('UPDATE docs SET size = 1', 'expected key, value or value.path'),
    ('UPDATE docs SET value. = 1', 'expected key, value or value.path'),
    ('UPDATE docs SET value = 1, value.a = 2', 'at the same time'),
    ('UPDATE docs SET value.a.b = 1, value.a = 2', 'at the same time'),
    ('UPDATE docs SET value.a = COUNT(*)', 'only be used in SELECT'),
    ('UPDATE docs SET value.a = 1 LIMIT 3', 'unexpected text'),
    ('INSERT docs (key, value) VALUES (1, 2)', 'expected INTO'),
    ('INSERT INTO docs (key) VALUES (1)', 'needs the key and the value'),
    ('INSERT INTO docs (value) VALUES (1)', 'needs the key and the value'),
    ('INSERT INTO docs (key, value) VALUES (1)', '2 fields but 1 values'),
    ('INSERT INTO docs (key, value) VALUES (1, key)', 'cannot use fields'),
    ('INSERT INTO docs (key, value)', 'expected VALUES')])
def test_syntax_errors(text, message):
    """Mistakes are explained."""
    with pytest.raises(query.QueryError, match=message):
        query.parse(text)


def test_similar_names_are_not_confused(db):
    """Names that only share the beginning can go together."""
    assert update(db, 'UPDATE docs SET value.a = 1, value.ab = 2') == 3


def test_new_words_are_still_names(db):
    """Words of UPDATE and INSERT can be names of tables and columns."""
    for name in ('update', 'set', 'values', 'into', 'insert'):
        db.create_table(name)
        result = query.execute(db, query.parse(
            f'SELECT key AS {name} FROM {name} ORDER BY {name}'))
        assert result.columns == [name]
        assert insert(db, f"INSERT INTO {name} (key, value) "
                          "VALUES ('a', 'b')") == 1
        assert update(db, f"UPDATE {name} SET value = 'c'") == 1


def test_cancel(db):
    """A cancelled query changes nothing."""
    cancel = threading.Event()
    cancel.set()
    for run, text in (
            (changes.preview_update, "UPDATE texts SET value = 'x'"),
            (changes.execute_update, "UPDATE texts SET value = 'x'"),
            (changes.execute_insert,
             "INSERT INTO texts (key, value) VALUES ('a', 'x')")):
        with pytest.raises(core.CancelledError):
            run(db, query.parse(text), AUTO, cancel)
    assert len(content(db, 'texts')) == 5
    with pytest.raises(query.QueryError):
        query.execute(db, query.parse("UPDATE texts SET value = 'x'"))
