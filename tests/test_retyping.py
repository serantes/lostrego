"""Detection of changes of type."""

import json
import struct
import zlib

import pytest

from lostrego import changes, core, query
from lostrego.formats import pack
from lostrego.retyping import describe, type_changes

U64 = (300).to_bytes(8, 'little')
AUTO = ('auto', 'utf-8')  # Format of the table and of the form.
TABLE = ('auto', 'auto')  # Formats of the key and of the value.


def found(old, new, codecs=AUTO, integer=False):
    """Changes of a value as texts."""
    return [str(change) for change in
            type_changes('value', old, new, codecs, integer)]


@pytest.mark.parametrize('old, new, expected', [
    (b'hello', b'bye', []),
    (b'42', b'43', []),
    (b'007', b'008', []),
    (b'42', b'x', ['value: integer written as text → text']),
    (b'x', b'42', ['value: text → integer written as text']),
    (b'1', b'1.5', ['value: integer written as text → '
                    'real written as text']),
    (b'true', b'1', ['value: boolean written as text → '
                     'integer written as text']),
    (b'NaN', b'x', []),
    (b'x', b'"x"', ['value: text → JSON text']),
    (b'{"a": 1}', b'{"a": 1', ['value: JSON object → text']),
    (b'{"a": 1}', b'[1]', ['value: JSON object → JSON array']),
    (b'x', b'a\x01', ['value: text → bytes']),
    (b'{"a": 1}', b'{"a": 2, "b": "x"}', []),
    (b'{"a": 1, "b": 2}', b'{"b": 3}', []),
    (b'{"a": 1}', b'{"a": "1"}', ['value.a: integer → text']),
    (b'{"a": 1}', b'{"a": true}', ['value.a: integer → boolean']),
    (b'{"a": null}', b'{"a": 1}', ['value.a: null → integer']),
    (b'{"a": {"b": [1, 2]}, "c": 1}', b'{"a": {"b": [1, "2"]}, "c": []}',
     ['value.a.b.1: integer → text', 'value.c: integer → array']),
    # Items added or removed do not shift the others.
    (b'[1, "a", {}]', b'["new", 1, "a", {}]', []),
    (b'[1, "a", {}]', b'["a", {}]', []),
    (b'[1]', b'["1", 2]', ['value.0: integer → text']),
    (b'[1, 1]', b'[true]', ['value.0: integer → boolean']),
])
def test_texts(old, new, expected):
    """Texts and JSON, whole and in their fields."""
    assert found(old, new) == expected
    assert found(old, new, ('utf-8', 'utf-8')) == expected
    assert found(old, old) == []


@pytest.mark.parametrize('old, new, codecs, expected', [
    (U64, b'301', ('u64-le', 'utf-8'),
     ['value: integer (u64-le) → integer written as text']),
    (b'301', U64, ('auto', 'u64-le'),
     ['value: integer written as text → integer (u64-le)']),
    (U64, U64[:4], ('u64-le', 'u32-le'),
     ['value: integer (u64-le) → integer (u32-le)']),
    (U64, U64[::-1], ('u64-le', 'u64-be'),
     ['value: integer (u64-le) → integer (u64-be)']),
    (U64, struct.pack('<d', 3), ('u64-le', 'f64-le'),
     ['value: integer (u64-le) → real (f64-le)']),
    # The same bytes with either format, unless it is negative.
    (U64, b'\1' * 8, ('u64-le', 'i64-le'), []),
    (U64, b'\xff' * 8, ('u64-le', 'i64-le'),
     ['value: integer (u64-le) → integer (i64-le)']),
    (U64, b'\1' + bytes(7), ('u64-le', 'unix64-le'), []),
    (U64, b'\1' + bytes(7), ('unix64-le', 'unix64-ms-le'),
     ['value: date (unix64-le) → date (unix64-ms-le)']),
    # In hexadecimal the new bytes are read like the old ones.
    (U64, b'\1' * 8, ('u64-le', 'hex'), []),
    (U64, b'\1\2\3', ('u64-le', 'hex'),
     ['value: integer (u64-le) → bytes']),
    (b'x', b'\xff', ('hex', 'hex'), ['value: text → bytes']),
    (b'x', b'y', ('hex', 'hex'), []),
    # Unknown bytes that are at last read with their format.
    (U64, b'\1' * 8, ('auto', 'u64-le'), []),
    (U64, b'301', ('auto', 'utf-8'),
     ['value: bytes → integer written as text']),
    (b'\xff', b'\xfe\1', ('auto', 'hex'), []),
    (bytes(16), b'\1' * 16, ('uuid', 'uuid'), []),
    (bytes(16), b'x', ('uuid', 'utf-8'), ['value: UUID → text']),
    (pack({'a': 1}), pack({'a': '1'}), ('msgpack', 'msgpack'),
     ['value.a: integer → text']),
    (pack({'a': 1}), b'{"a": 1}', ('msgpack', 'json'),
     ['value: JSON object (msgpack) → JSON object']),
    (zlib.compress(b'{"a": 1}'), zlib.compress(b'{"a": "1"}'),
     ('zlib', 'zlib'), ['value.a: integer → text']),
    (zlib.compress(b'{"a": 1}'), zlib.compress(b'{'), ('zlib', 'zlib'),
     ['value: JSON object (zlib) → text (zlib)']),
    (zlib.compress(b'x'), b'x', ('zlib', 'utf-8'),
     ['value: text (zlib) → text']),
    # The format of the table does not fit the record.
    (b'hello', U64, ('u64-le', 'u64-le'),
     ['value: text → integer (u64-le)']),
])
def test_formats(old, new, codecs, expected):
    """Formats that are not a text."""
    assert found(old, new, codecs) == expected


def test_native_integers():
    """Those of the table, with no format chosen."""
    native = f'u64-{core.NATIVE_SUFFIX}'
    assert found(U64, b'\1' * 8, ('auto', native), True) == []
    assert found(U64, b'12345678', ('auto', 'utf-8'), True) == [
        f'value: integer ({native}) → integer written as text']


def test_deep_documents():
    """A document nested as deep as can be read does not fail."""
    def nested(inner):
        return b'[' * 900 + inner + b']' * 900

    assert found(nested(b'1'), nested(b'2')) == []
    assert found(nested(b'1'), nested(b'"2"'))[0].endswith('integer → text')
    assert found(nested(b'1'), nested(b'2, "x"')) == []


def test_describe():
    """Long lists are cut."""
    text = describe([str(number) for number in range(20)])
    assert text.startswith('• 0\n') and text.endswith('… and 12 more')
    assert describe(['a']) == '• a'


@pytest.fixture(name='db')
def db_fixture(tmp_path):
    """Database with documents."""
    manager = core.LmdbManager()
    manager.create(tmp_path / 'db', map_size=2 ** 22)
    manager.create_table('docs')
    for index in range(3):
        manager.save_record('docs', b'%d' % index, json.dumps(
            {'n': index, 's': str(index)}).encode())
    yield manager
    manager.close()


@pytest.mark.parametrize('text, codecs, retyped, types', [
    ('value.n = value.n + 1', TABLE, 0, {}),
    ('value.new = 1', TABLE, 0, {}),
    ("value.n = 'x'", TABLE, 3, {'value.n: integer → text': 3}),
    ('value.s = CASE WHEN value.n = 1 THEN 5 ELSE key END, value.z = 1',
     TABLE, 1, {'value.s: text → integer': 1}),
    ("value = 'x'", TABLE, 3, {'value: JSON object → text': 3}),
    # A classic: with this format the document is saved as a quoted text.
    ("value = '{}'", ('auto', 'json'), 3,
     {'value: JSON object → JSON text': 3}),
    ("value = X'ff'", TABLE, 3, {'value: JSON object → bytes': 3}),
    ('value = 5', ('auto', 'u32-be'), 3,
     {'value: JSON object → integer (u32-be)': 3}),
])
def test_update_preview(db, text, codecs, retyped, types):
    """The preview of an UPDATE counts the changes of type."""
    preview = changes.preview_update(
        db, query.parse(f'UPDATE docs SET {text}'), codecs)
    assert preview.count == 3 and preview.retyped == retyped
    assert {str(change): count
            for change, count in preview.types.items()} == types


def test_conflict_has_the_current_value(db):
    """To compare it with the one that would replace it."""
    with pytest.raises(core.ConflictError) as error:
        db.save_record('docs', b'1', b'x')
    assert error.value.current == b'{"n": 1, "s": "1"}'
    with pytest.raises(core.ConflictError) as error:
        db.save_record('docs', b'1', b'x', (b'1', b'old'))
    assert error.value.current == b'{"n": 1, "s": "1"}'
