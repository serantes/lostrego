"""Joins by key between tables."""

import json
import sys
import threading

import pytest

from lostrego import completion, core, explaining, joining, query
from lostrego.highlighting import read_line

PEOPLE = {'u:1': {'name': 'Ana', 'city': 'c1', 'boss': 'u:3'},
          'u:2': {'name': 'Brais', 'city': 'c2', 'boss': 'u:3'},
          'u:3': {'name': 'Carme', 'city': 'c9'},
          '7': {'name': 'Duarte', 'first name': 'D'}}
ORDERS = {'o:1': {'user': 'u:1', 'total': 50},
          'o:2': {'user': 'u:2', 'total': 150},
          'o:3': {'user': 'u:1', 'total': 200},
          'o:4': {'user': 'u:9', 'total': 300},
          'o:5': {'total': 10}, 'o:6': {'user': 7, 'total': 20},
          'o:7': {'user': ['u:1'], 'total': 1},
          'o:8': {'user': '', 'total': 2}, 'o:9': {'user': 'x' * 600}}


@pytest.fixture(name='db', scope='module')
def db_fixture(tmp_path_factory):
    """Tables that refer to one another."""
    manager = core.LmdbManager()
    manager.create(tmp_path_factory.mktemp('joins') / 'db',
                   map_size=2 ** 24)
    for name, flags in (('people', {}), ('orders', {}), ('cities', {}),
                        ('ints', {'integerkey': True}), ('empty', {}),
                        ('tags', {'dupsort': True}), ('big', {}),
                        ('none', {'integerkey': True}),
                        ('back', {'reverse_key': True}), ('my.table', {})):
        manager.create_table(name, **flags)
    for table, records in (('people', PEOPLE), ('orders', ORDERS)):
        for key, value in records.items():
            manager.save_record(table, key.encode(),
                                json.dumps(value).encode())
    manager.save_record('cities', b'c1', b'{"name": "Lugo"}')
    manager.save_record('cities', b'c2', b'{"name": "Vigo"}')
    for tag in (b'new', b'vip'):
        manager.save_record('tags', b'u:1', tag)
    manager.save_record('tags', b'u:2', b'old')
    manager.save_record('ints', (7).to_bytes(8, sys.byteorder), b'seven')
    manager.save_record('back', b'u:1', b'back')
    manager.save_record('big', b'u:1', b'x' * 100_000)
    manager.save_record('my.table', b'u:1', b'dotted')
    manager.save_record(None, b'u:1', b'main')
    yield manager
    manager.close()


def run(db, text, codecs=('auto', 'auto'), **joined):
    """Run a query; the formats of the joined tables go by name."""
    parsed = query.parse(text)
    for join in parsed.joins:
        join.codecs = joined.get(join.name, ('auto', 'auto'))
    return query.execute(db, parsed, codecs)


def rows(db, text, **joined):
    """Rows of a query."""
    return run(db, text, **joined).rows


BASE = 'FROM orders AS o JOIN people AS p ON p.key = o.value.user'


@pytest.mark.parametrize('text, expected', [
    (f'SELECT o.key, p.value.name {BASE}',
     [['o:1', 'Ana'], ['o:2', 'Brais'], ['o:3', 'Ana'], ['o:6', 'Duarte']]),
    # Without AS, with the names of the tables and in other order.
    ('select orders.key, people.key from orders inner join people '
     'on orders.value.user = people.key limit 2',
     [['o:1', 'u:1'], ['o:2', 'u:2']]),
    ('SELECT o.key, p.value.name FROM orders o LEFT OUTER JOIN people p '
     'ON p.key = o.value.user WHERE p.key IS NULL ORDER BY o.key DESC',
     [['o:9', None], ['o:8', None], ['o:7', None], ['o:5', None],
      ['o:4', None]]),
    (f'SELECT o.key {BASE} WHERE o.value.total > 100 AND '
     "p.value.name = 'Ana'", [['o:3']]),
    (f"SELECT o.key {BASE} WHERE p.value.name = 'Brais' OR o.key = 'o:1'",
     [['o:1'], ['o:2']]),
    # More conditions in ON: with LEFT they do not leave rows out.
    ('SELECT o.key, p.key FROM orders o LEFT JOIN people p ON '
     "p.key = o.value.user AND o.value.total > 100 WHERE o.key < 'o:4'",
     [['o:1', None], ['o:2', 'u:2'], ['o:3', 'u:1']]),
    # Several tables, and the same one twice.
    ('SELECT o.key, p.value.name, c.value.name, b.value.name FROM orders o '
     'JOIN people p ON p.key = o.value.user '
     'LEFT JOIN cities c ON c.key = p.value.city '
     'LEFT JOIN people b ON b.key = p.value.boss',
     [['o:1', 'Ana', 'Lugo', 'Carme'], ['o:2', 'Brais', 'Vigo', 'Carme'],
      ['o:3', 'Ana', 'Lugo', 'Carme'], ['o:6', 'Duarte', None, None]]),
    # A calculated key, and a constant one.
    ("SELECT p.key FROM orders o JOIN people p ON p.key = 'u:' || "
     "SUBSTR(o.key, 3) WHERE o.key <= 'o:3'", [['u:1'], ['u:2'], ['u:3']]),
    ("SELECT o.key, p.key FROM orders o JOIN people p ON p.key = 'u:3' "
     'LIMIT 1', [['o:1', 'u:3']]),
    # All the values of a repeated key.
    ('SELECT p.key, t.value FROM people p JOIN tags t ON t.key = p.key '
     'ORDER BY p.key, t.value DESC',
     [['u:1', 'vip'], ['u:1', 'new'], ['u:2', 'old']]),
    ('SELECT p.key, t.value FROM people p JOIN tags t ON t.key = p.key '
     "AND t.value != 'new'", [['u:1', 'vip'], ['u:2', 'old']]),
    # Other kinds of tables.
    ('SELECT o.key, i.value FROM orders o JOIN ints i '
     'ON i.key = o.value.user', [['o:6', 'seven']]),
    ('SELECT o.key FROM orders o JOIN none i ON i.key = o.value.user', []),
    ('SELECT b.value FROM people p JOIN back b ON b.key = p.key',
     [['back']]),
    ('SELECT b.size FROM people p JOIN big b ON b.key = p.key', [[100_000]]),
    ('SELECT m.key, m.value FROM people p JOIN @main m ON m.key = p.key',
     [['u:1', 'main']]),
    ('SELECT @main.value FROM people p JOIN @main ON @main.key = p.key',
     [['main']]),
    ("SELECT m.key FROM orders o JOIN @main m ON m.key = 'people'", []),
    ('SELECT d.value FROM people p JOIN "my.table" d ON d.key = p.key',
     [['dotted']]),
    ('SELECT p.key FROM empty e LEFT JOIN people p ON p.key = e.key', []),
    ('SELECT COUNT(*) FROM orders o JOIN empty e ON e.key = o.key', [[0]]),
    ('SELECT COUNT(*) FROM orders o LEFT JOIN empty e ON e.key = o.key',
     [[9]]),
    # Names in quotes.
    ('SELECT "p.value.first name", p."value.first name" FROM orders o '
     'JOIN people p ON p.key = o.value.user WHERE o.value.total = 20',
     [['D', 'D']]),
    ('SELECT "my p.key" FROM orders o JOIN people AS "my p" '
     'ON "my p.key" = o.value.user LIMIT 1', [['u:1']]),
    # Bytes, that a missing record does not have.
    ("SELECT o.key FROM orders o LEFT JOIN people p ON p.key = o.value.user "
     "WHERE p.key = X'753a32'", [['o:2']]),
    ("SELECT o.key FROM orders o LEFT JOIN people p ON p.key = o.value.user "
     "WHERE p.key != X'753a32' AND p.value.name != 'Ana'", [['o:6']]),
    (f'SELECT p.value.name AS who, COUNT(*) AS n, SUM(o.value.total) {BASE} '
     'GROUP BY who HAVING n > 1 ORDER BY who', [['Ana', 2, 250]]),
    (f'SELECT DISTINCT p.value.name {BASE} ORDER BY 1 LIMIT 2',
     [['Ana'], ['Brais']]),
    # A single table can also have a name.
    ("SELECT p.key, key FROM people AS p WHERE p.key = 'u:1'",
     [['u:1', 'u:1']]),
    ("SELECT people.value.name FROM people WHERE people.key = 'u:1'",
     [['Ana']]),
])
def test_joins(db, text, expected):
    """Rows of each kind of join."""
    assert rows(db, text) == expected


@pytest.mark.parametrize('left', [False, True])
def test_same_as_by_hand(db, left):
    """A join gives what comparing every pair of records does."""
    expected = []
    for order, data in ORDERS.items():
        found = [[order, name] for name in sorted(PEOPLE)
                 if name == str(data.get('user'))]
        expected += found or [[order, None]] * left
    kind = 'LEFT JOIN' if left else 'JOIN'
    text = (f'SELECT o.key, p.key FROM orders o {kind} people p '
            'ON p.key = o.value.user')
    assert rows(db, text) == expected
    for order in ('o.key', 'o.key DESC', 'p.key, o.key'):
        found = rows(db, f'{text} ORDER BY {order}')
        assert sorted(found, key=str) == sorted(expected, key=str)
        assert rows(db, f'{text} ORDER BY {order} LIMIT 2') == found[:2]


def test_path_after_alias(db):
    """The names given to the values of any table can be followed by a path."""
    tables = 'FROM orders JOIN people ON people.key = orders.value.user'
    result = run(db, 'SELECT orders.key, "people.value" AS "People", '
                     f'"orders.value" AS "Order" {tables} '
                     'WHERE ("People.name" = \'Ana\') AND Order.total > 60')
    assert [row[0] for row in result.rows] == ['o:3']
    parsed = query.parse(f'SELECT people.value AS people {tables} '
                         "WHERE people.name = 'Ana' AND people.key = 'u:1'")
    first, second = parsed.where.arguments
    assert first.arguments[0].name == 'people.value.name'
    assert second.arguments[0].name == 'people.key'  # That of the table.
    # A table with its name in other case is a mistake, not a field.
    for name in ('People.key', 'People.value.name'):
        with pytest.raises(query.QueryError, match='the tables are orders'):
            query.parse(f'SELECT people.value AS "People" {tables} '
                        f'WHERE {name} = 1')


@pytest.mark.parametrize('text, codecs, joined, expected', [
    # Every value read is something else, in any part of the query.
    ("SELECT key FROM orders WHERE value.total = 50", 'hex', {},
     [('orders', 'hex')]),
    ('SELECT value.total FROM orders', 'hex', {}, [('orders', 'hex')]),
    ('SELECT key FROM orders ORDER BY value.total', 'hex', {},
     [('orders', 'hex')]),
    ('SELECT MAX(value.total) FROM orders', 'hex', {}, [('orders', 'hex')]),
    ("SELECT key FROM tags WHERE value.x IS NULL", 'auto', {},
     [('tags', 'auto')]),
    ('SELECT o.key, p.value.name FROM orders o JOIN people p '
     "ON p.key = o.value.user", 'auto', {'p': ('auto', 'utf-8')},
     [('people', 'utf-8')]),
    ('SELECT o.key FROM orders o JOIN people p ON p.key = o.value.user',
     'utf-8', {}, [('orders', 'utf-8')]),
    # There is some document, although it has no such field.
    ('SELECT value.none FROM orders', 'auto', {}, []),
    # The value is not used, or only as a whole, or there are none.
    ('SELECT key, value, size FROM orders', 'hex', {}, []),
    ('SELECT COUNT(*) FROM orders', 'hex', {}, []),
    ('SELECT value.x FROM empty', 'auto', {}, []),
    ("SELECT value.total FROM orders WHERE key = 'none'", 'hex', {}, []),
    ('SELECT o.key, p.value.name FROM orders o LEFT JOIN people p '
     "ON p.key = 'none'", 'auto', {'p': ('auto', 'hex')}, [])])
def test_without_fields(db, text, codecs, joined, expected):
    """It is known if no value of a table has the fields that are used."""
    result = run(db, text, ('auto', codecs), **joined)
    assert result.without_fields() == expected


def test_columns(db):
    """The columns tell which table they come from."""
    text = 'SELECT {} FROM people p JOIN tags t ON t.key = p.key'
    for columns, expected in (
            ('*', ['p.key', 'p.value', 't.key', 't.value']),
            ('t.*, p.size', ['t.key', 't.value', 'p.size']),
            ('p.*', ['p.key', 'p.value']),
            ('p.value.name, t.key AS tag', ['p.value.name', 'tag']),
            ('LENGTH(t.value)', ['LENGTH(t.value)'])):
        assert run(db, text.format(columns)).columns == expected
    assert run(db, 'SELECT * FROM people AS p').columns == ['key', 'value']
    assert run(db, 'SELECT p.* FROM people AS p').columns == ['key', 'value']


def test_formats(db):
    """Each table is read with its own formats."""
    text = ("SELECT p.value FROM people p JOIN tags t ON t.key = {} "
            "WHERE p.key = 'u:2'")
    assert rows(db, text.format("'753a32'"), t=('hex', 'auto'))
    assert not rows(db, text.format('p.key'), t=('hex', 'auto'))
    text = 'SELECT t.value FROM people p JOIN tags t ON t.key = p.key'
    assert rows(db, text, t=('auto', 'hex'))[0] == [b'new'.hex()]


@pytest.mark.parametrize('value, codec, size, expected', [
    ('ñ', 'auto', None, 'ñ'.encode()), (12, 'utf-8', None, b'12'),
    (12.0, 'auto', None, b'12'), (1.5, 'auto', None, b'1.5'),
    ('12', 'u32-be', None, b'\0\0\0\x0c'), (-1, 'u32-be', None, None),
    (2 ** 40, 'u32-be', None, None), ('x', 'u32-be', None, None),
    (12, 'u32-le', 8, None), (b'\xff', 'auto', None, b'\xff'),
    (b'\xff', 'u64-le', 8, None), (True, 'auto', None, None),
    (None, 'auto', None, None), ([1], 'auto', None, None),
    ('', 'auto', None, None), ('x' * 512, 'auto', None, None),
    ('a', 'msgpack', None, b'\xa1a'), (5, 'msgpack', None, b'\x05'),
    (float('inf'), 'u32-be', None, None), ('\ud800', 'auto', None, None)])
def test_key_bytes(value, codec, size, expected):
    """Key that corresponds to a value, if there can be one."""
    assert joining.key_bytes(value, codec, size, 511) == expected


@pytest.mark.parametrize('text, message', [
    ('SELECT * FROM a JOIN b ON b.value.x = a.key', 'ON needs b.key ='),
    ('SELECT * FROM a JOIN b ON b.key > a.key', 'ON needs b.key ='),
    ('SELECT * FROM a JOIN b ON b.key = b.value.x', 'ON needs b.key ='),
    ('SELECT * FROM a JOIN b ON b.key = a.key OR b.key = a.value',
     'ON needs b.key ='),
    ('SELECT key FROM a JOIN b ON b.key = a.key', 'a.key or b.key'),
    ('SELECT a.key FROM a JOIN b ON key = a.key', 'a.key or b.key'),
    ('SELECT a.key FROM a JOIN b ON b.key = a.key WHERE value.x = 1',
     'a.value.x or b.value.x'),
    ('SELECT c.key FROM a JOIN b ON b.key = a.key', 'the tables are a, b'),
    ('SELECT a.name FROM a JOIN b ON b.key = a.key', 'the tables are a, b'),
    ('SELECT a.key FROM a JOIN b ON b.key = c.key JOIN c ON c.key = a.key',
     'the tables are a, b'),
    ('SELECT * FROM a JOIN a ON a.key = a.value.x', 'two tables called "a"'),
    ('SELECT * FROM a JOIN "b.c" ON x.key = a.key', '"b.c" another name'),
    ('SELECT * FROM a JOIN value ON x.key = a.key', '"value" another name'),
    ('SELECT * FROM a AS "x.y"', 'cannot be the name'),
    ('SELECT * FROM a key', 'cannot be the name'),
    ('SELECT * FROM a LIMT', 'a name for the table needs AS'),
    ('SELECT * FROM a "b" WHERE key = 1', 'needs AS'),
    ('SELECT * FROM a AS', 'expected a name after AS'),
    ('SELECT * FROM a JOIN b', 'expected ON'),
    ('SELECT * FROM a LEFT b ON b.key = a.key', 'expected JOIN'),
    ('SELECT * FROM a RIGHT JOIN b ON b.key = a.key', 'JOIN and LEFT JOIN'),
    ('SELECT * FROM a CROSS JOIN b', 'JOIN and LEFT JOIN'),
    ('SELECT * FROM a JOIN b ON b.key = MAX(a.key)', 'ON cannot use'),
    ('SELECT * FROM a, b', 'unexpected text'),
    ('SELECT a.key, COUNT(*) FROM a JOIN b ON b.key = a.key GROUP BY b.key',
     'must be in GROUP BY'),
    ('DELETE FROM a JOIN b ON b.key = a.key', 'unexpected text'),
    ("UPDATE a SET value = 'x' JOIN b ON b.key = a.key", 'unexpected text'),
    ('SELECT key', 'expected FROM'), ('SELECT key FROM', 'a table name')])
def test_errors(text, message):
    """The errors say what is wrong and how to write it."""
    with pytest.raises(query.QueryError) as error:
        query.parse(text)
    assert message in str(error.value)


def test_missing_table(db):
    """A joined table that does not exist is an error like any other."""
    with pytest.raises(core.ManagerError, match='missing'):
        rows(db, 'SELECT p.key FROM people p JOIN missing m ON m.key = p.key')


def test_same_words_as_names(tmp_path):
    """The words of the joins are still valid names."""
    manager = core.LmdbManager()
    manager.create(tmp_path / 'db', map_size=2 ** 20)
    for name in ('left', 'join', 'value'):
        manager.create_table(name)
        manager.save_record(name, b'k', b'{"on": 1, "key": 2}')
    try:
        assert rows(manager, 'SELECT value.on AS left FROM left '
                             'ORDER BY left') == [[1]]
        assert rows(manager, 'SELECT join.key FROM left JOIN join '
                             'ON join.key = left.key') == [['k']]
        # A path is still a path in a table called like it.
        assert rows(manager, 'SELECT value.key FROM value') == [[2]]
    finally:
        manager.close()


def test_what_is_read(db):
    """Only the needed records are read, and the usual ones only once."""
    result = run(db, f"SELECT o.key {BASE} WHERE o.key = 'o:1'")
    assert result.ranged and result.scanned == 2
    # Nine orders and three people, one of them wanted twice.
    assert run(db, f'SELECT o.key {BASE}').scanned == 12
    # The rows left out before the join are not looked up.
    assert run(db, f'SELECT o.key {BASE} WHERE o.value.total = 200'
               ).scanned == 10
    result = run(db, f'SELECT o.key {BASE} ORDER BY o.key LIMIT 1')
    assert result.scanned == 2


@pytest.mark.parametrize('limit', [0, 1, 1000])
def test_cache_limits(db, monkeypatch, limit):
    """The records remembered do not change the result."""
    text = ('SELECT o.key, t.value FROM orders o JOIN tags t '
            'ON t.key = o.value.user')
    expected = [['o:1', 'new'], ['o:1', 'vip'], ['o:2', 'old'],
                ['o:3', 'new'], ['o:3', 'vip']]
    monkeypatch.setattr(joining, 'MAX_CACHED', limit)
    assert rows(db, text) == expected
    monkeypatch.setattr(joining, 'MAX_CACHED_BYTES', 5)
    assert rows(db, text) == expected


def test_cancel(db):
    """A join can be cancelled."""
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(core.CancelledError):
        query.execute(db, query.parse(f'SELECT o.key {BASE}'), cancel=cancel)


def test_explain(db):
    """The plan tells how each table is reached."""
    parsed = query.parse(
        'EXPLAIN SELECT o.key FROM orders o LEFT JOIN tags t '
        "ON t.key = o.value.user WHERE o.key < 'o:4' ORDER BY o.key, t.value")
    steps = dict(explaining.explain(db, parsed.explained).rows)
    assert steps['Table'] == 'orders: 9 records'
    assert steps['Access'] == 'A range of keys'
    assert steps['Join t'].startswith(
        'tags, 3 records: straight to the key for each row, '
        't.key = o.value.user. Without a match, nulls')
    assert steps['Order'] == 'The rows are sorted in memory'
    parsed = query.parse(f'EXPLAIN SELECT COUNT(*) {BASE}')
    steps = dict(explaining.explain(db, parsed.explained).rows)
    assert 'Join p' in steps and 'whole table' in steps['Access']


@pytest.mark.parametrize('text, expected', [
    ('SELECT * FROM orders o JOIN peo|', ['people']),
    ('SELECT * FROM orders o LEFT JOIN |', ['people', 'orders']),
    ('SELECT p.| FROM orders o JOIN people p ON p.key = o.key',
     ['key', 'value', 'size']),
    ('SELECT p.value.n| FROM orders o JOIN people p ON p.key = o.key',
     ['name']),
    ('SELECT o.value.| FROM orders o JOIN people p ON p.key = o.key',
     ['total', 'user']),
    ('SELECT o.key FROM orders AS o JOIN people AS p ON p.key = o.value.u|',
     ['user']),
    ('SELECT "p.value.f| FROM orders o JOIN people p ON p.key = o.key',
     ['first name']),
    ('SELECT o.key FROM orders o JOIN people p ON p|', ['p.', 'prefix']),
    ('SELECT va| FROM orders o JOIN people p ON p.key = o.key', []),
    ('SELECT people.k| FROM people', ['key']),
    ('SELECT va| FROM people p', ['value']),
    ('SELECT key FROM people JO|', ['JOIN']),
    ('SELECT key FROM people LEFT J|', ['JOIN']),
    ('SELECT key FROM people O|', ['ON', 'ORDER BY', 'OFFSET', 'OR']),
    ('SELECT key FROM people p JOIN orders AS |', []),
    ('UPDATE people SET JO|', []),
    # After the name of a value, those inside it.
    ('SELECT value AS v FROM people WHERE v.|',
     ['boss', 'city', 'first name', 'name']),
    ('SELECT key, value AS "My V" FROM people ORDER BY "my v.n|', ['name']),
    ('SELECT value AS v, v.n| FROM people', ['name']),
    ('SELECT DISTINCT value AS v FROM people WHERE "V.c|"', ['city']),
    ('SELECT p.value AS "Who" FROM orders o JOIN people p ON p.key = o.key '
     'WHERE "Who.n|', ['name']),
    ('SELECT p.value AS a, o.value AS b FROM orders o JOIN people p '
     'ON p.key = o.key WHERE b.|', ['total', 'user']),
    ('SELECT "people.value" AS "People" FROM orders JOIN people '
     'ON people.key = orders.key WHERE "People.|',
     ['boss', 'city', 'first name', 'name']),
    # With the name of a table, its fields go first.
    ('SELECT people.value AS people FROM people WHERE people.|',
     ['key', 'value', 'size']),
    ('SELECT people.value AS people FROM people WHERE people.n|', ['name']),
    # These are not values, or are not defined.
    ('SELECT key AS k FROM people WHERE k.|', []),
    ('SELECT LOWER(value) AS v FROM people WHERE v.|', []),
    ('SELECT 1 + value AS v FROM people WHERE v.|', []),
    ('SELECT key FROM people AS v WHERE v.n|', []),
    ('SELECT value.name AS v FROM people WHERE v.|', []),
    ('SELECT v.| FROM people', []),
])
def test_suggestions(db, text, expected):
    """Names of the tables and of the fields of each one."""
    context = completion.find_context(text.replace('|', '', 1),
                                      text.index('|'))
    table = completion.query_table(context, 'people')
    found = completion.suggest(context, ['people', 'orders'],
                               completion.sample_fields(db, table))
    assert [item.label.upper() for item in found] == [
        name.upper() for name in expected]


def test_suggested_text(db):
    """What is written has the name of the table."""
    text = 'SELECT p.value.f FROM orders o JOIN people p ON p.key = o.key'
    context = completion.find_context(text, 16)
    members = completion.sample_fields(
        db, completion.query_table(context, None))
    found, = completion.suggest(context, [], members)
    assert found.text == '"p.value.first name"'


@pytest.mark.parametrize('word, text', [
    ('v.n', 'v.name'), ('V.f', '"V.first name"'), ('w.home.ci', 'w.home.city'),
    ('h.ci', 'h.city'), ('"x y.ci', '"x y.city"')])
def test_suggested_text_after_alias(word, text):
    """What was typed is kept, and the path may start inside the value."""
    query_text = ('SELECT value AS v, value.a AS w, w.home AS h, '
                  f'h AS "x y" FROM t WHERE {word}')
    context = completion.find_context(query_text, len(query_text))
    assert completion.query_table(context) == 't'
    found, = completion.suggest(context, [], {
        'name': {}, 'first name': {}, 'a': {'home': {'city': {}}}})
    assert found.text == text


def test_colors():
    """The words of the joins and the fields with their table."""
    line = 'SELECT o.key, p.value.on FROM a o LEFT JOIN b p ON p.key = o.size'
    kinds = {}
    for start, end, kind in read_line(line)[0]:
        kinds.setdefault(kind, []).append(line[start:end])
    assert kinds == {
        'keyword': ['SELECT', 'FROM', 'LEFT', 'JOIN', 'ON'],
        'field': ['o.key', 'p.value.on', 'p.key', 'o.size']}
    assert not read_line('DELETE FROM join')[0][2:]
