"""EXPLAIN tells what the queries do."""

import sys
import threading

import pytest

from lostrego import changes, completion, core, explaining, query
from lostrego.highlighting import read_line


@pytest.fixture(name='db')
def db_fixture(tmp_path):
    """Tables of several kinds, with a hundred records each."""
    manager = core.LmdbManager()
    manager.create(tmp_path / 'db', map_size=2 ** 24)
    tables = {'t': {}, 'ints': {'integerkey': True}, 'dups': {
        'dupsort': True}, 'reverse': {'reverse_key': True}}
    for name, flags in tables.items():
        manager.create_table(name, **flags)
    with manager.write() as txn:
        for name in (None, *tables):
            table = core.open_table(manager.env, txn, name)
            for index in range(100):
                key = (index.to_bytes(8, sys.byteorder) if name == 'ints'
                       else b'k%02d' % index)
                txn.put(key, b'{"n": %d}' % (index % 7), db=table)
    yield manager
    manager.close()


def explain(db, text, codecs=('auto', 'auto')):
    """Steps of a query."""
    parsed = query.parse(f'EXPLAIN {text}')
    assert parsed.action == 'explain'
    result = explaining.explain(db, parsed.explained, codecs)
    assert all(isinstance(part, str) for row in result.rows for part in row)
    steps = dict(result.rows)
    assert len(steps) == len(result.rows)
    return steps


@pytest.mark.parametrize('text, access, records', [
    ('t', 'The whole table: there is no WHERE', '100 of 100'),
    ('t WHERE value.n = 1', 'The whole table: WHERE does not limit the key',
     '100 of 100'),
    ("t WHERE key != 'x'",
     'The whole table: the conditions on the key cannot limit it',
     '100 of 100'),
    ("reverse WHERE key = 'k01'",
     'The whole table: keys with reverse_key cannot be limited',
     '100 of 100'),
    ("t WHERE key = 'k01' AND value.n = 1", 'Straight to one key',
     '1 of 100'),
    ("t WHERE key IN ('k01', 'k02', 'x')", 'Straight to 3 keys', '2 of 100'),
    ("t WHERE key PREFIX 'k1'", 'A range of keys', '10 of 100'),
    ("t WHERE key PREFIX 'z'", 'A range of keys', '0 of 100'),
    ('ints WHERE key >= 90', 'A range of keys', '10 of 100'),
    ('@main', 'The whole table: there is no WHERE', '100 of 100'),
    ("@main WHERE key >= 'k90'", 'A range of keys', '10 of 100')])
def test_access(db, text, access, records):
    """What it announces is what the query reads."""
    steps = explain(db, f'SELECT value FROM {text}')
    assert (steps['Access'], steps['Records']) == (access, records)
    result = query.execute(db, query.parse(f'SELECT value FROM {text}'))
    assert f'{result.scanned} of 100' == records
    assert result.ranged == (not access.startswith('The whole'))


def test_range(db):
    """The ends are shown in the format of the key."""
    steps = explain(db, "SELECT * FROM t WHERE key PREFIX 'k' AND key > 'k5' "
                        "AND key <= 'k7'")
    assert (steps['Prefix'], steps['From'], steps['To']) == ('k', 'k5', 'k7')
    steps = explain(db, 'SELECT * FROM ints WHERE key BETWEEN 5 AND 8')
    assert (steps['From'], steps['To'], steps['Records']) == (
        '5', '8', '4 of 100')
    assert steps['Table'] == 'ints: 100 records (integerkey)'
    assert steps['Formats'].startswith('key u64-')
    steps = explain(db, "SELECT * FROM t WHERE key >= '1970-01-02'",
                    ('unix64-be', 'json'))
    assert steps['From'] == '1970-01-02 00:00:00'


@pytest.mark.parametrize('text, order, early', [
    ('key FROM t LIMIT 3', None, True),
    ('key FROM t ORDER BY key LIMIT 3', 'That of the table', True),
    ('key FROM t ORDER BY key DESC LIMIT 2 OFFSET 1',
     'That of the table, from the end', True),
    ('key FROM ints ORDER BY key DESC LIMIT 3',
     'That of the table, from the end', True),
    ('key FROM t ORDER BY size LIMIT 3', 'The rows are sorted in memory',
     False),
    ('key FROM reverse ORDER BY key LIMIT 3',
     'The rows are sorted in memory', False),
    ('DISTINCT value.n FROM t LIMIT 3', None, True),
    ('value.n, COUNT(*) FROM t GROUP BY value.n LIMIT 3', None, False),
    ('MAX(size) FROM t LIMIT 3', None, False)])
def test_order(db, text, order, early):
    """It tells whether everything has to be read."""
    steps = explain(db, f'SELECT {text}')
    assert steps.get('Order') == order
    assert (steps['Stops'] == 'On having 3 rows') == early
    result = query.execute(db, query.parse(f'SELECT {text}'))
    assert (result.scanned == 3) == early
    assert early or result.scanned == 100


def test_without_reading(db):
    """The count kept by LMDB, and the default limit."""
    steps = explain(db, 'SELECT COUNT(*) FROM t')
    assert steps['Access'].startswith('None') and 'Records' not in steps
    assert '1000 rows' in explain(db, 'SELECT * FROM t')['Stops']


@pytest.mark.parametrize('text, writes', [
    ('DELETE FROM t', 'Empties'), ("DELETE FROM t WHERE key = 'k01'", 'Those'),
    ('DELETE FROM @main', 'All of them'),
    ("UPDATE t SET value = 'x'", 'All of them'),
    ("INSERT INTO t (key, value) VALUES ('a', 1), ('b', 2)", '2 new')])
def test_nothing_changes(db, text, writes):
    """The queries that write are not run, nor can be by mistake."""
    before = db.last_txnid()
    steps = explain(db, text)
    assert steps['Writes'].startswith(writes) and 'not run' in steps['Query']
    assert db.last_txnid() == before
    for function in (query.execute, query.execute_delete,
                     changes.execute_update, changes.execute_insert):
        with pytest.raises(query.QueryError):
            function(db, query.parse(f'EXPLAIN {text}'))
    assert db.last_txnid() == before


def test_counting_has_a_limit(db, monkeypatch):
    """A long range is not counted whole."""
    monkeypatch.setattr(explaining, 'MAX_COUNTED', 5)
    text = "SELECT * FROM t WHERE key PREFIX 'k'"
    assert explain(db, text)['Records'] == 'More than 5 of 100'
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(core.CancelledError):
        explaining.explain(db, query.parse(text), cancel=cancel)


def test_syntax(db):
    """It is a word like any other in the rest of the query."""
    for text in ('EXPLAIN', 'EXPLAIN EXPLAIN SELECT * FROM t',
                 'EXPLAIN SELECT', 'EXPLAIN t'):
        with pytest.raises(query.QueryError):
            query.parse(text)
    db.create_table('explain')
    assert query.parse('SELECT * FROM explain').table == 'explain'
    with pytest.raises(core.ManagerError, match='no longer exists'):
        explain(db, 'SELECT * FROM missing')


def test_editor():
    """Suggestions and colors after EXPLAIN."""
    def labels(text):
        return [item.label for item in completion.suggest(
            completion.find_context(text, len(text)), [None, 'people'], {})]

    assert labels('EXP') == ['EXPLAIN'] and labels('EXPLAIN EX') == []
    assert labels('EXPLAIN SEL') == ['SELECT']
    assert labels('EXPLAIN UPDATE pe') == ['people']
    assert 'SET' in labels('EXPLAIN UPDATE people SE')
    text = 'EXPLAIN UPDATE t SET'
    assert [text[start:end] for start, end, kind in read_line(text)[0]
            if kind == 'keyword'] == ['EXPLAIN', 'UPDATE', 'SET']
    assert read_line('SELECT explain')[0] == [(0, 6, 'keyword')]
