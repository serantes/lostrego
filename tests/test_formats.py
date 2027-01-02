"""Formats of keys and values."""

import gzip
import itertools
import json
import math
import random
import struct
import uuid
import zlib

import pytest

from lostrego import changes, core, formats, query

UUID = 'f81d4fae-7dec-11d0-a765-00a0c91e6bf6'
NATIVE = core.NATIVE_SUFFIX


@pytest.fixture(name='db')
def db_fixture(tmp_path):
    """Empty database with a table."""
    manager = core.LmdbManager()
    manager.create(tmp_path / 'db', map_size=2 ** 24)
    manager.create_table('t')
    yield manager
    manager.close()


def run(db, text, *codecs):
    """Run a query of any kind."""
    parsed = query.parse(text)
    function = {'select': query.execute, 'update': changes.execute_update,
                'insert': changes.execute_insert}[parsed.action]
    return function(db, parsed, codecs)


@pytest.mark.parametrize('codec, raw, value, text', [
    ('i32-be', b'\xff\xff\xff\xfe', -2, '-2'),
    ('i64-le', b'\x01' + b'\0' * 7, 1, '1'),
    ('f32-be', struct.pack('>f', 0.1), 0.1, '0.1'),
    ('f32-le', struct.pack('<f', 3.4028234663852886e38), 3.4028235e38,
     '3.4028235e+38'),
    ('f64-be', struct.pack('>d', 0.1), 0.1, '0.1'),
    ('f64-le', struct.pack('<d', -math.inf), -math.inf, '-inf'),
    ('unix32-be', struct.pack('>i', -1), '1969-12-31 23:59:59', None),
    ('unix64-le', struct.pack('<q', 0), '1970-01-01 00:00:00', None),
    ('unix64-ms-be', struct.pack('>q', 1500), '1970-01-01 00:00:01.500',
     None),
    ('unix64-us-be', struct.pack('>q', 253402300799999999),
     '9999-12-31 23:59:59.999999', None),
    ('uuid', uuid.UUID(UUID).bytes, UUID, None),
    ('msgpack', b'\x82\xa1a\x93\x01\xff\xc0\xa1b\xcb' + struct.pack('>d', .5),
     {'a': [1, -1, None], 'b': 0.5}, '{"a": [1, -1, null], "b": 0.5}')])
def test_known_bytes(codec, raw, value, text):
    """What other programs write is read, and written the same."""
    assert core.decode(raw, codec) == value
    text = text or value
    assert core.to_text(raw, codec) == text
    assert core.encode(text, codec) == raw


@pytest.mark.parametrize('codec', formats.COMPRESSIONS)
def test_compressed(codec):
    """Text and JSON inside; anything else stays as it is stored."""
    for text, value in (('ñ' * 1000, 'ñ' * 1000), ('{"a": 1}', {'a': 1}),
                        ('', '')):
        raw = core.encode(text, codec)
        assert core.decode(raw, codec) == value
        assert core.to_text(raw, codec) == text
        for bad in (raw[:-1], raw + b'x', b'', b'other'):
            assert core.decode(bad, codec) == bad
    for content in (b'\xff\xfe', b'a\0b'):
        raw = formats.COMPRESSIONS[codec].compress(content)
        assert core.decode(raw, codec) == raw


def test_compression_of_others(monkeypatch):
    """The formats are the usual ones, and bombs do not expand."""
    assert core.decode(zlib.compress(b'x'), 'zlib') == 'x'
    assert core.decode(gzip.compress(b'x'), 'gzip') == 'x'
    monkeypatch.setattr(formats, 'MAX_CONTENT_BYTES', 1000)
    for codec, item in formats.COMPRESSIONS.items():
        raw = item.compress(b'x' * 5000)
        assert core.decode(raw, codec) == raw
        assert core.decode(item.compress(b'x' * 900), codec) == 'x' * 900


@pytest.mark.parametrize('codec', formats.FORMATS)
def test_unfit_data(codec):
    """Any bytes can be shown, and what is written is read the same."""
    source = random.Random(codec)
    for size in [*range(20)] * 40:
        raw = source.randbytes(size)
        core.display(core.decode(raw, codec))
        try:
            text = core.to_text(raw, codec)
        except ValueError:
            continue
        if codec in formats.READ_ONLY:
            continue
        again = core.encode(text, codec)
        assert core.to_text(again, codec) == text


@pytest.mark.parametrize('codec, text', [
    ('i32-be', '2147483648'), ('i32-be', '1.5'), ('f32-be', '1e39'),
    ('f64-be', 'nan'), ('unix32-be', '2038-01-19 03:14:08'),
    ('unix64-be', '2026-02-30'), ('unix64-be', '1700000000'),
    ('unix64-be', '2026-01-01 00:00:00.5'), ('uuid', 'f81d4fae'),
    ('unix64-be', '0000-01-01'), ('msgpack', '{bad'),
    ('msgpack', '18446744073709551616'), ('msgpack', '[' * 100000)])
def test_invalid_texts(codec, text):
    """What cannot be written is a ``ValueError``, as the form expects."""
    with pytest.raises(ValueError):
        core.encode(text, codec)


@pytest.mark.parametrize('text, expected', [
    ('2026-01-31', '2026-01-31 00:00:00.000'),
    ('2026-01-31T10:20', '2026-01-31 10:20:00.000'),
    ('2026-01-31 10:20:30.25Z', '2026-01-31 10:20:30.250'),
    ('2026-01-31 00:30:00+01:00', '2026-01-30 23:30:00.000')])
def test_typed_dates(text, expected):
    """Dates can be typed in several ways."""
    raw = core.encode(text, 'unix64-ms-be')
    assert core.decode(raw, 'unix64-ms-be') == expected


def test_msgpack_sizes():
    """Every size of integer, text, list and document."""
    edges = [0, 1, 31, 32, 127, 128, 255, 256, 65535, 65536, 2 ** 32 - 1,
             2 ** 32, 2 ** 63, 2 ** 64 - 1]
    numbers = edges + [-n for n in edges if n <= 2 ** 63]
    values = [numbers, [-33, -129, -32769, -2 ** 31 - 1, True, False, 1e300]]
    for size in (0, 15, 16, 31, 32, 255, 256, 65535, 65536):
        values += ['x' * size, [None] * size,
                   {str(n): n for n in range(size)}]
    for value in values:
        assert formats.read_msgpack(formats.pack(value), True) == value


@pytest.mark.parametrize('raw, value', [
    (b'\xc4\x02\x00\xff', '0x00ff'),
    (b'\xd6\xff\0\0\0\0', '1970-01-01 00:00:00'),
    (b'\xd7\xff' + (500000000 << 34 | 1).to_bytes(8),
     '1970-01-01 00:00:01.500000'),
    (b'\xc7\x0c\xff\0\0\0\0' + struct.pack('>q', -1), '1969-12-31 23:59:59'),
    (b'\xd4\x05\x01', '0x01'), (b'\x81\x01\xa1a', {'1': 'a'}),
    (b'\x82\xa1a\x01\xa1a\x02', {'a': 2})])
def test_msgpack_without_json_equivalent(raw, value):
    """It is shown, but the form does not turn it into something else."""
    assert core.decode(raw, 'msgpack') == value
    with pytest.raises(ValueError):
        core.to_text(raw, 'msgpack')


def test_msgpack_damaged():
    """Damaged documents are bytes."""
    for raw in (b'', b'\xc1', b'\x01\x01', b'\xdd\xff\xff\xff\xff', b'\xa2a',
                b'\xa1\xff', b'\x91' * 100000 + b'\x01'):
        assert core.decode(raw, 'msgpack') == raw


CONDITIONS = {
    'i32-be': ['-5', '0', '7', '-2147483648', '99999999999', "X'80000000'"],
    'unix32-be': ["'1969-12-31'", "'1970-01-01 00:00'", "'1970-01-01'",
                  "'1970-01-01 00:00:07.5'", "'1970-01-01T00:00:07'", '7',
                  "'x'"],
    'uuid': [f"'{uuid.UUID(int=5)}'", f"'{UUID}'", f"'{UUID.upper()}'",
             "'f8'", "X'f8'"],
}
CONDITIONS['f32-be'] = CONDITIONS['i32-be'] + ['0.0']


@pytest.mark.parametrize('codec', [*CONDITIONS, f'i32-{NATIVE}',
                                   f'unix32-{NATIVE}'])
def test_narrowing_changes_nothing(db, monkeypatch, codec):
    """Conditions on the key give the same as reading the whole table."""
    native = codec not in CONDITIONS
    literals = CONDITIONS[codec[:-2] + 'be' if native else codec]
    if native:
        db.create_table('native', integerkey=True)
    table = 'native' if native else 't'
    keys = ([uuid.UUID(int=n).bytes for n in range(9)]
            + [uuid.UUID(UUID).bytes, b'f8']
            if codec == 'uuid' else
            [core.encode(str(n), codec) for n in (-90000, -6, -5, -4, -1, 0, 6,
                                                  7, 8, 90000)]
            if codec[0] != 'u' else
            [core.encode(str(n), 'i32-' + codec[-2:])
             for n in (-90000, -5, -1, 0, 6, 7, 8, 90000)])
    if not native:
        keys += [b'odd', b'\xff' * 7]
    with db.write() as txn:
        database = core.open_table(db.env, txn, table)
        for key in keys:
            txn.put(key, b'', db=database)
    simple = [f'key {sign} {value}' for sign in ('=', '<', '<=', '>', '>=')
              for value in literals]
    wheres = simple + [f'{a} AND {b}' for a, b in itertools.product(
        simple, simple)] + [f'{a} OR {b}' for a, b in itertools.product(
            simple[:12], simple[:12])]
    wheres += [f'key {word} {value}' for word in ('PREFIX', 'LIKE')
               for value in ("'1970'", "'1970-01-01'", "'f8%'", "'1%'",
                             f"'{UUID}'", f"'{uuid.UUID(int=5)}'")]
    narrowed = 0
    for where in wheres:
        parsed = query.parse(f'SELECT key FROM {table} WHERE {where}')
        fast = query.execute(db, parsed, (codec, 'auto'))
        with monkeypatch.context() as patch:
            patch.setattr(query, 'key_range', lambda *_: query.KeyRange())
            patch.setattr(query, 'signed_range',
                          lambda *_: query.KeyRange())
            patch.setattr(query, 'key_points', lambda *_: None)
            slow = query.execute(db, parsed, (codec, 'auto'))
        assert fast.rows == slow.rows, where
        narrowed += fast.scanned < slow.scanned
    assert narrowed > (0 if codec[0] == 'f' else 50)


def test_date_range_is_fast(db):
    """A day of a table by date only reads that day."""
    with db.write() as txn:
        database = core.open_table(db.env, txn, 't')
        for hour in range(-24, 240):
            txn.put(struct.pack('>q', hour * 3600), b'', db=database)
    result = run(db, "SELECT key FROM t WHERE key >= '1970-01-03' "
                     "AND key < '1970-01-04'", 'unix64-be', 'auto')
    assert len(result.rows) == 24 and result.scanned <= 25
    result = run(db, "SELECT COUNT(*) FROM t WHERE key < '1970-01-01'",
                 'unix64-be', 'auto')
    assert result.rows == [[24]] and result.scanned == 24


@pytest.mark.parametrize('codec, expression, value', [
    ('i32-be', '-7', -7), ('f64-le', '5', 5.0), ('f64-le', "'0.1'", 0.1),
    ('unix64-be', '90.9', '1970-01-01 00:01:30'),
    ('unix64-ms-be', '1700000000.123', '2023-11-14 22:13:20.123'),
    ('unix64-be', "'2026-01-31'", '2026-01-31 00:00:00'),
    ('uuid', f"'{UUID}'", UUID), ('msgpack', '1.5', 1.5),
    ('msgpack', 'null', None), ('zlib', "'text'", 'text')])
def test_written_by_queries(db, codec, expression, value):
    """INSERT and UPDATE write in the format of the table."""
    run(db, f"INSERT INTO t (key, value) VALUES ('k', {expression})",
        'auto', codec)
    assert run(db, 'SELECT value FROM t', 'auto', codec).rows == [[value]]
    run(db, "UPDATE t SET value = X'00'", 'auto', codec)
    run(db, f'UPDATE t SET value = {expression}', 'auto', codec)
    assert core.decode(db.page('t').records[0][1], codec) == value


@pytest.mark.parametrize('codec, expression', [
    ('i32-be', '1.5'), ('i32-be', '2147483648'), ('f32-be', '1e39'),
    ('unix64-be', "'today'"), ('unix64-be', '1e300'), ('uuid', '1'),
    ('uuid', 'null')])
def test_not_written_by_queries(db, codec, expression):
    """What does not fit is an error of the query."""
    with pytest.raises(query.QueryError, match='value'):
        run(db, f"INSERT INTO t (key, value) VALUES ('k', {expression})",
            'auto', codec)


@pytest.mark.parametrize('codec', formats.DOCUMENT_CODECS)
def test_fields_of_documents(db, codec):
    """Queries change fields inside MessagePack and compressed JSON."""
    run(db, "INSERT INTO t (key, value.a, value.b) VALUES ('k', 1, 'ñ')",
        'auto', codec)
    raw = db.page('t').records[0][1]
    assert core.decode(raw, codec) == {'a': 1, 'b': 'ñ'}
    assert run(db, 'UPDATE t SET value.a = value.a', 'auto', codec) == 0
    assert run(db, 'UPDATE t SET value.a = value.a + 1', 'auto', codec) == 1
    assert run(db, 'SELECT value.a, value.b FROM t', 'auto',
               codec).rows == [[2, 'ñ']]
    with pytest.raises(query.QueryError, match='contain bytes'):
        run(db, "UPDATE t SET value.a = X'00'", 'auto', codec)


def test_queries_do_not_lose_data(db):
    """Values that cannot be written the same are not changed by accident."""
    raw = b'\x82\xa1a\x01\xa1b\xc4\x01\xff'  # {'a': 1, 'b': b'\xff'}
    db.save_record('t', b'k', raw)
    assert run(db, 'SELECT value FROM t', 'auto', 'msgpack').rows == [
        [{'a': 1, 'b': '0xff'}]]
    assert run(db, 'UPDATE t SET value = value', 'auto', 'msgpack') == 0
    with pytest.raises(query.QueryError, match='JSON cannot represent'):
        run(db, 'UPDATE t SET value.a = 2', 'auto', 'msgpack')
    assert db.page('t').records == [(b'k', raw)]
    packed = zlib.compress(b'\0\xff', 1)
    db.save_record('t', b'k', packed, force=True)
    run(db, 'UPDATE t SET value = COALESCE(value, 1)', 'auto', 'zlib')
    assert db.page('t').records == [(b'k', packed)]


def test_json_is_the_same_everywhere():
    """A document is equal whatever the format that holds it."""
    document = {'a': [1, 2.5, None, True, {'ñ': '\n'}]}
    for codec in formats.DOCUMENT_CODECS:
        raw = core.encode(json.dumps(document), codec)
        assert core.decode(raw, codec) == document
