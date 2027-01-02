"""Query language: names, order, groups, functions and suggestions."""

import json
import sys

import pytest

from lostrego import completion, core, query

PEOPLE = [
    {'name': 'Ana', 'age': 30, 'city': 'Lugo', 'pay': 10.5, 'ts': 0},
    {'name': 'Brais', 'age': 25, 'city': 'Vigo', 'pay': '20', 'min': 26},
    {'name': 'Carme', 'age': 30, 'city': 'Vigo', 'pay': None},
    {'name': 'Duarte', 'age': 41, 'city': 'Lugo', 'pay': 2,
     'address': {'street': 'Rúa', 'zip code': 1}, 'tags': ['x', 'y']},
    {'name': 'Eva', 'age': 25},
]


def create(folder):
    """Database with a few JSON documents."""
    manager = core.LmdbManager()
    manager.create(folder / 'db', map_size=2 ** 22)
    for name in ('people', 'group', 'my table'):
        manager.create_table(name)
    for index, person in enumerate(PEOPLE):
        manager.save_record('people', b'p:%d' % index,
                            json.dumps(person).encode())
    return manager


@pytest.fixture(name='db', scope='module')
def db_fixture(tmp_path_factory):
    """Database shared by the tests that only read it."""
    manager = create(tmp_path_factory.mktemp('shared'))
    yield manager
    manager.close()


@pytest.fixture(name='own_db')
def own_db_fixture(tmp_path):
    """Database that a test can change."""
    manager = create(tmp_path)
    yield manager
    manager.close()


def run(db, text):
    """Run a query."""
    return query.execute(db, query.parse(text))


def names(db, rest):
    """First letters of the names a query returns."""
    return ''.join(row[0][0] for row in run(
        db, f'SELECT value.name FROM people {rest}').rows)


@pytest.mark.parametrize('order, expected', [
    ('value.age, value.name', 'BEACD'),
    ('value.age ASC, value.name DESC', 'EBCAD'),
    ('value.age DESC, value.name', 'DACBE'),
    ('value.age desc, value.name desc', 'DCAEB'),
    ('value.city, value.age DESC, key', 'EDACB'),
    ('value.city DESC, value.age, key', 'BCADE'),
    ('value.city NULLS LAST, value.age DESC', 'DACBE'),
    ('value.city DESC NULLS FIRST, value.age', 'EBCAD'),
    ('value.age DESC', 'DACBE'),  # Ties keep the order of the keys.
    ('1 DESC', 'EDCBA'),
    ('LENGTH(value.name), 1 DESC', 'EACBD'),
    ('value.age, value.name LIMIT 2 OFFSET 1', 'EA'),
])
def test_order(db, order, expected):
    """Several criteria, each one with its direction."""
    assert names(db, f'ORDER BY {order}') == expected


def test_alias(db):
    """Names given with AS, spaces included, in the whole query."""
    result = run(db, 'SELECT value.name AS "eS  ESPACIO", value.age AS Age, '
                     "key AS 'a b' FROM people WHERE age > 25 AND "
                     '"a b" > \'p:0\' ORDER BY AGE DESC, "eS  ESPACIO"')
    assert result.columns == ['eS  ESPACIO', 'Age', 'a b']
    assert result.rows == [['Duarte', 41, 'p:3'], ['Carme', 30, 'p:2']]
    assert result.ranged  # The name of key also narrows the scan.
    # In ORDER BY the name hides the field; in WHERE it does not.
    result = run(db, 'SELECT value.name AS key FROM people '
                     "WHERE key < 'p:2' ORDER BY key DESC")
    assert result.rows == [['Brais'], ['Ana']]


@pytest.mark.parametrize('text, expected', [
    # The same field, whatever the clause.
    ("SELECT value AS v FROM people WHERE v.name = 'Ana'",
     "SELECT value AS v FROM people WHERE value.name = 'Ana'"),
    ('SELECT value.a AS "my a" FROM people ORDER BY "My A.b.0" DESC',
     'SELECT value.a AS "my a" FROM people ORDER BY value.a.b.0 DESC'),
    ('SELECT value AS v, v.city FROM people GROUP BY value, v.city',
     'SELECT value AS v, value.city FROM people GROUP BY value, value.city'),
    ('SELECT value AS v FROM people WHERE v."first name" = 1',
     'SELECT value AS v FROM people WHERE "value.first name" = 1'),
    ('SELECT value AS v FROM people WHERE v.key = 1 AND v.size = 2',
     'SELECT value AS v FROM people WHERE value.key = 1 AND value.size = 2'),
    # The longest name, if there are several.
    ('SELECT value.a AS "x.y", value.b AS x FROM people WHERE x.y.z = x.z',
     'SELECT value.a AS "x.y", value.b AS x FROM people '
     'WHERE value.a.z = value.b.z')])
def test_path_after_alias(text, expected):
    """The name of a value can be followed by the path to a field."""
    assert query.parse(text) == query.parse(expected)


@pytest.mark.parametrize('name', ['k.a', 's.a', 'u.a', 'v.', 'none.a'])
def test_wrong_path_after_alias(name):
    """Only the values have something inside."""
    with pytest.raises(query.QueryError, match='fields are key'):
        query.parse('SELECT key AS k, size AS s, UPPER(value.a) AS u, '
                    f'value AS v FROM people WHERE {name} = 1')


def test_columns(db):
    """Titles of the columns without a name."""
    result = run(db, 'SELECT *, value.name, UPPER( value.name ) /* x */\n '
                     '|| \'!\', COUNT AS n FROM people'.replace(
                         'COUNT AS n', '1 AS n'))
    assert result.columns == ['key', 'value', 'value.name',
                              "UPPER( value.name ) || '!'", 'n']
    assert result.rows[0][2:] == ['Ana', 'ANA!', 1]
    assert run(db, 'SELECT COUNT(*) FROM people').columns == ['count']


def test_groups(db):
    """Aggregates, with and without GROUP BY."""
    assert run(db, 'SELECT COUNT(*), COUNT(value.city), '
                   'COUNT(DISTINCT value.city), SUM(value.pay), '
                   'AVG(value.age), MIN(value.name), MAX(value.age) '
                   'FROM people').rows == [
        [5, 4, 2, 32.5, 30.2, 'Ana', 41]]
    result = run(db, 'SELECT value.city AS city, COUNT(*) AS n, '
                     'SUM(value.age) / COUNT(*) AS mean, '
                     "GROUP_CONCAT(value.name, '; ') "
                     'FROM people GROUP BY city HAVING city IS NOT NULL '
                     'ORDER BY n DESC, city DESC')
    assert result.rows == [['Vigo', 2, 27.5, 'Brais; Carme'],
                           ['Lugo', 2, 35.5, 'Ana; Duarte']]
    assert run(db, 'SELECT value.age, COUNT(*) FROM people GROUP BY 1 '
                   'HAVING COUNT(*) > 1 ORDER BY COUNT(*), 1 DESC'
               ).rows == [[30, 2], [25, 2]]
    empty = "FROM people WHERE key = 'none'"
    assert run(db, f'SELECT COUNT(*), SUM(size), MAX(key) {empty}'
               ).rows == [[0, None, None]]
    assert run(db, f'SELECT key, COUNT(*) {empty} GROUP BY key').rows == []


def test_distinct(db):
    """DISTINCT, also with order and limit."""
    assert run(db, 'SELECT DISTINCT value.city FROM people').rows == [
        ['Lugo'], ['Vigo'], [None]]
    assert run(db, 'SELECT DISTINCT value.age AS a FROM people '
                   'ORDER BY a DESC LIMIT 2').rows == [[41], [30]]


@pytest.mark.parametrize('expression, expected', [
    ('1 + 2 * 3', 7), ('(1 + 2) * 3', 9), ('7 / 2', 3.5), ('6 / 2', 3),
    ('7 % 4', 3), ('5 -3', 2), ('5-3', 2), ('- (2 + 1)', -3), ('-2', -2),
    ('1 / 0', None), ("'a' || 1 + 1", 'a2'), ("'a' + 1", None),
    ('value.age -1', 29), ('value.pay * 2', 21.0), ('value.no + 1', None),
    ("UPPER('ñ') || lower('Ñ')", 'Ññ'), ("LENGTH('año')", 3),
    ("SUBSTR('abcdef', 2, 3)", 'bcd'), ("SUBSTR('abcdef', -2)", 'ef'),
    ("TRIM('  a ')", 'a'), ("REPLACE('aXa', 'X', '-')", 'a-a'),
    ("SPLIT('a-b-c', '-', 2)", 'b'), ("SPLIT('a-b-c', '-', 3, 1)", 'c-a'),
    ("SPLIT_PART('a::b', '::', -1)", 'b'), ("SPLIT('a-b', '-', 5)", ''),
    ("SPLIT('a-b', '-', 1, 5)", 'a-'), ("SPLIT('a-b', '-', -3)", ''),
    ("SPLIT('ab', '', 1)", 'ab'), ("SPLIT('a', '-', 0)", None),
    ("SPLIT(value.no, '-', 1)", None),
    ('ROUND(2.5)', 3), ('ROUND(-1.255, 2)', -1.26), ('ABS(-3)', 3),
    ("COALESCE(value.no, null, 'z')", 'z'), ('COALESCE(value.no)', None),
    ('TYPEOF(value)', 'object'), ('TYPEOF(value.no)', 'null'),
    ("CAST('12' AS INTEGER) + 1", 13), ('CAST(12 AS TEXT)', '12'),
    ("CAST('x' AS REAL)", None), ('DATE(value.ts)', '1970-01-01'),
    ('DATETIME(1e300)', None), ('DATETIME(86400)', '1970-01-02 00:00:00'),
    ("CASE WHEN value.age > 29 THEN 'old' ELSE 'new' END", 'old'),
    ("CASE WHEN (value.age + 1) * 2 = 0 THEN 'x' END", None),
    ('NOW() > 0', None),
])
def test_expressions(db, expression, expected):
    """Calculations and functions."""
    text = f"SELECT {expression} FROM people WHERE key = 'p:0'"
    if '> 0' in expression:
        with pytest.raises(query.QueryError):  # Conditions have no value.
            run(db, text)
        return
    value = run(db, text).rows[0][0]
    assert value == expected and type(value) is type(expected)


@pytest.mark.parametrize('where, expected', [
    ('value.age < value.min', 'B'),
    ('value.pay > value.age', ''),
    ('value.min > value.pay', 'B'),  # A number stored as text.
    ('value.pay < value.min', 'B'),
    ('30 <= value.age', 'ACD'),
    ("'p:3' <= key", 'DE'),
    ('(value.age + 5) * 2 > 70', 'D'),
    ('((value.age) > 30 OR (key = \'p:0\'))', 'AD'),
    ("LOWER(value.name) IN ('ana', LOWER('EVA'))", 'AE'),
    ("LOWER(value.city) != 'lugo'", 'BC'),
    ("value.name || value.city LIKE '%aL%'", 'A'),
    ('value.age BETWEEN 10 + 15 AND 31 - 1', 'ABCE'),
    ('NOT (value.age = 25)', 'ACD'),
    ('LENGTH(value.tags) = 2', 'D'),
    ('LOWER(value.city) IS NULL', 'E'),
])
def test_conditions(db, where, expected):
    """Expressions on both sides of a condition."""
    assert names(db, f'WHERE {where}') == expected


@pytest.mark.parametrize('text, message', [
    ('SELECT key AS FROM t', 'after AS|double quotes'),
    ('SELECT key AS limit FROM t', 'double quotes'),
    ("SELECT key AS X'00' FROM t", 'after AS'),
    ('SELECT key AS a, size AS a FROM t', 'twice'),
    ('SELECT key FROM t ORDER BY key,', 'expected'),
    ('SELECT key FROM t ORDER BY 2', 'number of a column'),
    ("SELECT key AS \"a b\" FROM t ORDER BY 'a b'", 'double quotes'),
    ('SELECT key FROM t ORDER BY key NULLS', 'FIRST or LAST'),
    ('SELECT key, COUNT(*) FROM t', 'must be in GROUP BY'),
    ('SELECT COUNT(*) FROM t WHERE COUNT(*) > 1', 'HAVING'),
    ('DELETE FROM t WHERE MAX(size) > 1', 'HAVING'),
    ('SELECT MAX(COUNT(*)) FROM t', 'another'),
    ('SELECT key FROM t GROUP BY COUNT(*)', 'GROUP BY cannot'),
    ('SELECT NOPE(key) FROM t', 'unknown function'),
    ('SELECT LOWER(key, 1) FROM t', 'arguments'),
    ("SELECT SPLIT(key, ':') FROM t", 'arguments'),
    ('SELECT CAST(key AS BLOB) FROM t', 'INTEGER'),
    ('SELECT CASE ELSE 1 END FROM t', 'WHEN'),
    ('SELECT key FROM t WHERE (key', 'operator'),
    ('SELECT key FROM t WHERE key = abc', 'single quotes'),
])
def test_errors(text, message):
    """The errors say what to do."""
    with pytest.raises(query.QueryError, match=message):
        query.parse(text)


def test_new_keywords_as_tables(db):
    """Tables called like a word added later still need no quotes."""
    assert run(db, 'SELECT * FROM Group'.lower()).rows == []
    assert query.parse('SELECT key FROM End').table == 'End'
    assert query.parse('SELECT key FROM count').table == 'count'


def test_delete_with_expression(own_db):
    """DELETE accepts the same conditions."""
    parsed = query.parse("DELETE FROM people WHERE UPPER(value.city) = 'VIGO'")
    assert query.execute_delete(own_db, parsed) == 2
    assert names(own_db, '') == 'ADE'


# -- Suggestions -----------------------------------------------------------

def suggestions(db, text, table='people'):
    """Suggestions where the text has a vertical bar."""
    position = text.index('|')
    context = completion.find_context(text.replace('|', '', 1), position)
    if context is None:
        return None
    found = completion.query_table(context, table)
    return completion.suggest(
        context, [None, 'people', 'group', 'my table', 'from'],
        completion.sample_fields(db, found))


@pytest.mark.parametrize('text, expected', [
    ('SELECT value.| FROM people',
     ['address', 'age', 'city', 'min', 'name', 'pay', 'tags', 'ts']),
    ('SELECT value.|', ['address', 'age', 'city', 'min', 'name', 'pay',
                        'tags', 'ts']),
    ('SELECT value.A|', ['address', 'age']),
    ('SELECT value.address.| FROM people', ['street', 'zip code']),
    ('SELECT "value.address.z| FROM "people"', ['zip code']),
    ('SELECT value.tags.|', ['0', '1']),
    ('SELECT value.name.|', []),
    ('SELECT value.| FROM "my table"', []),
    ('SELECT value.| FROM missing', []),
    ('SELECT * FROM |', ['@main', 'people', 'group', 'my table', 'from']),
    ('SELECT * FROM @|', ['@main']),
    ('SELECT * FROM PEO|', ['people']),
    ('SELECT * FROM "my|', ['my table']),
    ('SELECT * FROM people|', []),
    ('SEL|', ['SELECT']),
    ('|', ['SELECT', 'DELETE FROM', 'INSERT INTO', 'UPDATE', 'EXPLAIN']),
    ('UPDATE |', ['@main', 'people', 'group', 'my table', 'from']),
    ('INSERT INTO peo|', ['people']),
    ('UPDATE people SET value.a|', ['address', 'age']),
    ('UPDATE people SE|', ['SET', 'SELECT']),
    ("INSERT INTO people (key, value) VAL|", ['value', 'VALUES']),
    ('SELECT key FROM people SE|', ['SELECT']),
    ('INSERT INTO people (key, value.na|', ['name']),
    ('sel|', ['select']),
    ('SELECT key FROM people ORD|', ['ORDER BY']),
    ('SELECT value.age AS "The age" FROM people ORDER BY the|',
     ['The age', 'then']),
    ('SELECT key AS si|', []),
    ("SELECT key FROM people WHERE key = 'val|", None),
    ('SELECT key -- val|', None),
    ('SELECT key /* val|', None),
    ('SELECT key -- x\n , valu|', ['value']),
])
def test_suggestions(db, text, expected):
    """Names according to the position."""
    found = suggestions(db, text)
    assert expected == (found if found is None
                        else [item.label for item in found])


def test_suggested_text(db):
    """What is written is a valid query."""
    assert [item.text for item in suggestions(db, 'SELECT * FROM |')] == [
        '@main', 'people', 'group', '"my table"', '"from"']
    street, code = suggestions(db, 'SELECT value.address.|')
    assert (street.text, code.text) == (
        'value.address.street', '"value.address.zip code"')
    assert not street.has_members
    assert suggestions(db, 'SELECT value.ad|')[0].has_members


def test_sample_limits(own_db):
    """Both ends are read, and unusable names are left out."""
    with own_db.write() as txn:
        table = core.open_table(own_db.env, txn, 'group')
        for index in range(1000):
            txn.put(b'%04d' % index, b'{"n%d": 1, "a.b": 1, "": 1}' % index,
                    db=table)
    members = completion.sample_fields(own_db, 'group')
    assert {'n0', 'n999'} <= members.keys()
    assert not {'a.b', '', 'n500'} & members.keys()
    assert completion.sample_fields(own_db, 'missing') == {}
    assert completion.sample_fields(own_db, 'people', 'hex') == {}


@pytest.mark.parametrize('where, expected', [
    ('key = 9007199254740992', []),
    ('key = 9007199254740993', ['9007199254740993']),
    ('key > 9007199254740992', ['1e20', '9007199254740993']),
    ('key = value.id', ['9007199254740993']),
    ('key = value.near', []),
    ('key = 5', ['5.0']),
    ('key = 1e20', ['1e20']),
])
def test_large_integers_as_text(own_db, where, expected):
    """Integers that do not fit in a float are compared exactly."""
    own_db.create_table('large')
    for key, value in (
            (b'9007199254740993',
             b'{"id": 9007199254740993, "near": 9007199254740992}'),
            (b'5.0', b''), (b'1e20', b''), (b'text', b'')):
        own_db.save_record('large', key, value)
    result = query.execute(own_db, query.parse(
        f'SELECT key FROM large WHERE {where}'))
    assert [row[0] for row in result.rows] == expected


@pytest.fixture(name='keys_db')
def keys_db_fixture(own_db):
    """Tables with keys of every kind."""
    own_db.create_table('texts')
    own_db.create_table('several', dupsort=True)
    own_db.create_table('integers', integerkey=True)
    own_db.create_table('reverse', reverse_key=True)
    with own_db.write() as txn:
        texts, several, integers, reverse = (
            core.open_table(own_db.env, txn, name)
            for name in ('texts', 'several', 'integers', 'reverse'))
        for index in range(300):
            text, value = b'k%d' % index, b'%d' % index
            txn.put(text, value, db=texts)
            txn.put(text, value, db=reverse)
            txn.put(b'k%d' % (index % 9), b'%03d' % index, db=several)
            txn.put(index.to_bytes(8, sys.byteorder), value, db=integers)
        txn.put(b'\xff\x00', b'binary', db=texts)
        txn.put(b'k5', b'main')
    return own_db


@pytest.mark.parametrize('where, scanned', [
    ("key IN ('k7', 'k5', 'k7', 'none')", 2),
    ("key = 'k5' OR key = 'k7'", 2),
    ("key IN ('k5', 'k7') AND value = '7'", 2),
    ("value = '7' AND (key = 'k5' OR key IN ('k7', 'k8'))", 3),
    ("(key = 'k5' AND value = '5') OR key = 'k6'", 2),
    ("key IN ('k5', 'k7') AND key IN ('k7', 'k8', 'k9')", 2),
    ("key IN ('k5', 'k7') AND key > 'k6'", 2),
    ("key IN (X'ff00', 'k5')", 2),
    ("key IN ('', 'k5')", 1),
    ("key IN ('none')", 0),
    # These have to read the whole table.
    ("key = 'k5' OR value = '7'", None),
    ("key IN ('k5', 7)", None),
    ("key NOT IN ('k5', 'k7')", None),
    ("NOT (key = 'k5')", None),
    ("key IN ('k5', value)", None),
])
def test_chosen_keys(keys_db, monkeypatch, where, scanned):
    """Going straight to some keys gives the same as reading everything."""
    for table in ('texts', 'several', 'reverse', '@main'):
        text = f'SELECT key, value FROM {table} WHERE {where}'
        fast = run(keys_db, text)
        with monkeypatch.context() as patch:
            patch.setattr(query, 'key_points', lambda *_: None)
            assert run(keys_db, text).rows == fast.rows
        if table == 'texts':
            assert fast.ranged == (scanned is not None)
            assert fast.scanned == (301 if scanned is None else scanned)


def test_chosen_integer_keys(keys_db):
    """Numbers also choose keys, and are returned in order."""
    result = run(keys_db, 'SELECT key FROM integers '
                          'WHERE key IN (256, 3, 255, 999, -1.5)')
    assert result.rows == [[3], [255], [256]] and not result.ranged
    result = run(keys_db, 'SELECT key FROM integers '
                          'WHERE key IN (256, 3, 255, 999)')
    assert result.rows == [[3], [255], [256]] and result.scanned == 3


def test_delete_chosen_keys(keys_db):
    """DELETE removes every value of the chosen keys, and nothing else."""
    parsed = query.parse("DELETE FROM several WHERE key IN ('k1', 'k3')")
    count = query.execute_delete(keys_db, parsed, dry_run=True)
    assert query.execute_delete(keys_db, parsed) == count == 67
    left = run(keys_db, 'SELECT DISTINCT key FROM several').rows
    assert [row[0] for row in left] == ['k0', 'k2', 'k4', 'k5', 'k6', 'k7',
                                        'k8']


@pytest.mark.parametrize('columns, rest, rows, counted', [
    ('COUNT(*)', '', [[300]], True),
    ('COUNT(*) * 2 AS double, COUNT(*)', '', [[600, 300]], True),
    ('COUNT(*)', 'HAVING COUNT(*) > 300', [], True),
    ('COUNT(*)', 'LIMIT 0', [], True),
    ('COUNT(*), MAX(size)', '', [[300, 3]], False),
    ('COUNT(value)', '', [[300]], False),
    ('COUNT(*)', "WHERE key = 'k1'", [[34]], False),
])
def test_count_without_reading(keys_db, columns, rest, rows, counted):
    """The number of records is known without reading them."""
    result = run(keys_db, f'SELECT {columns} FROM several {rest}')
    assert result.rows == rows and result.counted == counted
    assert (result.scanned == 0) == counted


def test_count_special_tables(keys_db):
    """The main table does not count the others; an empty one has zero."""
    assert run(keys_db, 'SELECT COUNT(*) FROM @main').rows == [[1]]
    assert run(keys_db, 'SELECT COUNT(*) FROM "my table"').rows == [[0]]
    with pytest.raises(core.ManagerError, match='no longer exists'):
        run(keys_db, 'SELECT COUNT(*) FROM missing')


@pytest.fixture(name='order_db', scope='module')
def order_db_fixture(tmp_path_factory):
    """Tables whose keys are sorted in several ways."""
    manager = core.LmdbManager()
    manager.create(tmp_path_factory.mktemp('order') / 'db',
                   map_size=2 ** 24)
    texts = [b'%s%d' % (prefix, index) for index in range(40)
             for prefix in (b'a', b'b', 'ñ'.encode(), b'z')]
    mixed = [*texts, b'[1]', b'[10]', b'[9]', b'{"a": 1}', b'[no', b'a\x00',
             b'\xff\x01', b'b\xff', b'\xff\xff', b'\x01']
    numbers = [index * 37 for index in range(60)]
    tables = {
        'texts': (texts, {}), 'mixed': (mixed, {}), 'none': ([], {}),
        'several': (texts, {'dupsort': True}),
        'reverse': (texts, {'reverse_key': True}),
        'native': ([number.to_bytes(8, sys.byteorder) for number in numbers],
                   {'integerkey': True}),
        'big': ([number.to_bytes(4, 'big') for number in numbers], {})}
    for name, (_, flags) in tables.items():
        manager.create_table(name, **flags)
    with manager.write() as txn:
        for name, (keys, _) in tables.items():
            table = core.open_table(manager.env, txn, name)
            for index, key in enumerate(keys):
                txn.put(key, b'{"n": %d}' % (index % 7), db=table)
                if name == 'several':
                    txn.put(key, b'%d' % index, db=table)
        for key in texts[:20]:
            txn.put(key, b'main')
    yield manager
    manager.close()


WHERES = {
    'text': ['', "WHERE key PREFIX 'b'", "WHERE key > 'a5' AND key <= 'z2'",
             "WHERE key <= 'b'", "WHERE key < 'a'", "WHERE key PREFIX 'ñ'",
             "WHERE key PREFIX 'b' AND key <= 'b3'",
             "WHERE key PREFIX 'b' AND key > 'b30'",
             "WHERE key PREFIX 'b' AND key < 'z'", "WHERE key >= X'ff'",
             "WHERE key IN ('b3', 'a1', 'z9', 'none')",
             "WHERE key IN ('b3', X'ff01')", "WHERE key PREFIX '['",
             'WHERE value.n = 3', "WHERE key > 'a' AND value.n = 99"],
    'number': ['', 'WHERE key > 100', 'WHERE key <= 370 AND key > 36',
               'WHERE key < 371', 'WHERE key IN (0, 37, 74, 5)',
               'WHERE key > 999999', 'WHERE value.n = 3'],
}


def test_large_values(own_db):
    """Tables, queries and deletions work with values in their own pages."""
    with own_db.write() as txn:
        people = core.open_table(own_db.env, txn, 'people')
        for index in range(20):
            document = b'{"n": %d, "text": "%s"}' % (index, b'x' * 9000)
            txn.put(b'q:%02d' % index, document, db=people)
        txn.put(b'large', b'y' * 9000)
    assert own_db.has_large_values(None) and own_db.has_large_values('people')
    tables = {table.name: table.entries for table in own_db.stats().tables}
    assert tables == {None: 1, 'group': 0, 'my table': 0, 'people': 25}
    assert run(own_db, 'SELECT key, size FROM @main').rows == [
        ['large', 9000]]
    assert run(own_db, 'SELECT key, value.n FROM people WHERE value.n > 17 '
                       'ORDER BY key DESC').rows == [['q:19', 19],
                                                    ['q:18', 18]]
    assert run(own_db, "SELECT COUNT(*) FROM people WHERE value.text "
                       "PREFIX 'xx'").rows == [[20]]
    parsed = query.parse('DELETE FROM people WHERE value.n >= 10')
    assert query.execute_delete(own_db, parsed, dry_run=True) == 10
    assert query.execute_delete(own_db, parsed) == 10


@pytest.mark.parametrize('codec', [
    'auto', 'utf-8', 'hex', 'json', 'u32-be', 'u32-le',
    f'u64-{core.NATIVE_SUFFIX}', f'i64-{core.NATIVE_SUFFIX}', 'f64-be'])
@pytest.mark.parametrize('table', [
    'texts', 'mixed', 'none', 'several', 'reverse', 'native', 'big',
    '@main'])
def test_order_by_key_matches_sorting(order_db, monkeypatch, table, codec):
    """Following the order of the table gives the same as sorting."""
    kind = 'number' if table in ('native', 'big') else 'text'
    for where in WHERES[kind]:
        for order in ('key', 'key DESC', 'key DESC, value', 'key, size DESC',
                      'key DESC NULLS LAST'):
            for limit in ('', 'LIMIT 0', 'LIMIT 3', 'LIMIT 5 OFFSET 4',
                          'LIMIT 170'):
                parsed = query.parse(f'SELECT key, value FROM {table} '
                                     f'{where} ORDER BY {order} {limit}')
                codecs = codec, 'auto'
                fast = query.execute(order_db, parsed, codecs)
                with monkeypatch.context() as patch:
                    patch.setattr(query, 'first_by_key', lambda *_: None)
                    slow = query.execute(order_db, parsed, codecs)
                assert fast.rows == slow.rows, (where, order, limit)
                assert fast.truncated == slow.truncated
                assert fast.scanned <= slow.scanned


@pytest.mark.parametrize('text, scanned', [
    ('texts ORDER BY key LIMIT 3', 3),
    ('texts ORDER BY key DESC LIMIT 3', 3),
    ("texts WHERE key PREFIX 'b' ORDER BY key DESC, size LIMIT 3", 3),
    ('native ORDER BY key DESC LIMIT 2 OFFSET 1', 3),
    ('several ORDER BY key LIMIT 3', 3),
    ('mixed ORDER BY key LIMIT 3', 8),  # Five are not texts.
    # These have to read everything.
    ('mixed ORDER BY key DESC LIMIT 3', 170),
    ('reverse ORDER BY key LIMIT 3', 160),
    ('texts ORDER BY size, key LIMIT 3', 160),
])
def test_order_by_key_stops_early(order_db, text, scanned):
    """Only the necessary records are read."""
    assert run(order_db, f'SELECT key FROM {text}').scanned == scanned


def test_values_are_copied(own_db):
    """Results outlive the transaction, whatever their type."""
    own_db.create_table('raw')
    # The second one is large enough to have its own pages.
    for value in (b'\x00\x01', b'\x00' * 20000):
        own_db.save_record('raw', b'\xff', value, force=True)
        assert own_db.has_large_values('raw') == (len(value) > 2)
        result = run(own_db, 'SELECT *, size, LENGTH(value) FROM raw '
                             f"WHERE value = X'{value.hex()}'")
        own_db.save_record('raw', b'\xff', b'other', force=True)
        assert result.rows == [[b'\xff', value, len(value), len(value)]]
    assert type(result.rows[0][0]) is type(result.rows[0][1]) is bytes


CONDITION_VALUES = [
    b'Ana', b"it's 100% \\d", b'Fedrive\0', b'a\r\nb\tc', b'', b'12', b'-1.50',
    'a\u00a0\u2029\U000e0001b'.encode(), b'\xff\0', b'null',
    b'{"s": "x", "h": "(a|b)\\u0000\\n", "i": -3, "f": 1e-07, "t": true, '
    b'"n": null, "l": [1, "\'"], "d": {"a": "\\u00a0"}, "big": 1e999}',
    b'{ "s" : "spaces" }', b'12345678', core.encode('{"s": "z"}', 'zlib')]


@pytest.mark.parametrize('codec', ['auto', 'utf-8', 'json', 'hex', 'u64-le',
                                   'f64-be', 'unix64-be', 'zlib'])
def test_find_condition(tmp_path, codec):
    """The condition of a value finds it, with any format."""
    manager = core.LmdbManager()
    manager.create(tmp_path / 'db')
    manager.create_table('t')
    with manager.write() as txn:
        database = manager.env.open_db(b't', txn)
        for index, raw in enumerate(CONDITION_VALUES):
            txn.put(b'k%d\0' % index, raw, db=database)
    select = ('SELECT key, value AS "the value", size, UPPER(value), '
              + ', '.join(f'value.{name}' for name in (
                  's', 'h', 'i', 'f', 't', 'n', 'l', 'd', 'big'))
              + ', value.i + 1, COALESCE(value.h, value) AS value FROM t')

    def run(where=''):
        return query.execute(manager, query.parse(select + where),
                             ('utf-8', codec))

    result, checked = run(), 0
    assert len(result.rows) == len(CONDITION_VALUES)
    for row, stored in zip(result.rows, result.stored):
        for name, value, source in zip(result.names, row, stored):
            condition = query.find_condition(name, value, source)
            if condition is None:
                assert value == float('inf')
                continue
            assert condition.isprintable()
            assert row in run(f' WHERE {condition}').rows, condition
            checked += 1
    assert checked > 150
    manager.close()


def test_column_names_in_where():
    """Each column has the name that WHERE understands."""
    def names(text):
        return [column.name for column in query.parse(text).columns]

    assert names('SELECT *, key AS "a b", value.x, size + 1, size AS key '
                 'FROM t') == [
        '"key"', '"value"', '"a b"', '"value.x"', 'size + 1', '"size"']
    assert names('SELECT value.x AS x, COUNT(*), MAX(size) + 1 AS m FROM t '
                 'GROUP BY x') == ['"x"', None, None]
    assert names('SELECT * FROM t JOIN u ON u.key = t.key') == [
        '"t.key"', '"t.value"', '"u.key"', '"u.value"']
