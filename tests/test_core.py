"""Core and query tests, using real concurrent processes."""

import json
import shutil
import subprocess
import sys
import threading
import time

import lmdb
import pytest

from lostrego import core, query

MIB = 1024 ** 2
PEER_HEADER = '''
import sys, threading, time, lmdb
path = sys.argv[1]
def say(text):
    print(text, flush=True)
def wait():
    sys.stdin.readline()
'''


class Peer:
    """Another application, in another process, using the same database."""

    def __init__(self, path, code):
        self.process = subprocess.Popen(
            [sys.executable, '-c', PEER_HEADER + code, str(path)],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE,
            stderr=subprocess.PIPE, text=True)

    def expect(self, text):
        """Wait until the process prints ``text``."""
        line = self.process.stdout.readline().strip()
        assert line == text, line + self.process.stderr.read()

    def go(self):
        """Let the process continue."""
        self.process.stdin.write('\n')
        self.process.stdin.flush()

    def finish(self):
        """Wait for a clean exit."""
        _, errors = self.process.communicate(timeout=20)
        assert self.process.returncode == 0, errors


@pytest.fixture(name='db')
def db_fixture(tmp_path):
    """Database with sample data."""
    manager = core.LmdbManager()
    manager.create(tmp_path / 'db', map_size=16 * MIB)
    manager.create_table('people')
    manager.create_table('numbers', integerkey=True)
    manager.create_table('tags', dupsort=True)
    with manager.write() as txn:
        people = core.open_table(manager.env, txn, 'people')
        numbers = core.open_table(manager.env, txn, 'numbers')
        tags = core.open_table(manager.env, txn, 'tags')
        for index in range(1200):
            record = {'name': f'Person {index}', 'age': index % 90,
                      'lines': [{'price': index}]}
            txn.put(f'p:{index:05d}'.encode(), json.dumps(record).encode(),
                    db=people)
            txn.put(index.to_bytes(8, sys.byteorder), b'n%d' % index,
                    db=numbers)
        for key in (b'a', b'b'):
            for index in range(700):
                txn.put(key, b'%04d' % index, db=tags)
        txn.put(b'version', b'1')
        # Same size as the internal reference to a table.
        txn.put(b'decoy', b'x' * core.SUBDB_RECORD_SIZE)
    yield manager
    manager.close()


def snapshot(manager):
    """Full contents of the database."""
    with manager.read() as txn:
        names = [None, *core.table_names(manager.env, txn)]
        return {name: (core.table_flags(
            core.open_table(manager.env, txn, name), txn),
            list(core.iter_records(manager.env, txn, name)))
            for name in names}


def all_pages(manager, name, **options):
    """Read the whole table page by page."""
    records, start = [], None
    while True:
        page = manager.page(name, start, **options)
        records += page.records
        start = page.next_pos
        if start is None:
            return records


# -- Tables and records ----------------------------------------------------

def test_tables_and_pages(db):
    """Tables are detected and pages neither repeat nor skip anything."""
    tables = {table.name: table for table in db.tables()}
    assert set(tables) == {None, 'people', 'numbers', 'tags'}
    assert tables[None].entries == 2
    assert tables['numbers'].flags['integerkey']
    content = snapshot(db)
    for name in tables:
        assert all_pages(db, name, limit=97) == content[name][1]
    assert len(all_pages(db, 'people', prefix=b'p:0001')) == 10


def test_page_value_filter(db):
    """Values are filtered by their display text, across pages."""
    expected = [record for record in snapshot(db)['people'][1]
                if b'Person 11' in record[1]]
    found = all_pages(db, 'people', contains=('Person 11', 'auto'), limit=7)
    assert found == expected and len(found) == 111
    # Exactly one full page: there must not be an empty one after it.
    page = db.page('people', contains=('Person 11', 'auto'), limit=111)
    assert len(page.records) == 111 and page.next_pos is None
    assert not db.page('people', contains=('person 11', 'auto')).records
    assert len(all_pages(db, 'people', prefix=b'p:0011',
                         contains=('Person 11', 'auto'))) == 10
    assert all_pages(db, 'tags', contains=('0699', 'utf-8'), limit=1) == [
        (b'a', b'0699'), (b'b', b'0699')]
    hexadecimal = b'n1199'.hex()
    assert len(db.page('numbers', contains=(hexadecimal, 'hex')).records) == 1
    db.save_record('people', b'accent', b'{"name": "\\u00f1u"}')
    assert len(db.page('people', contains=('ñu', 'auto')).records) == 1
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(core.CancelledError):
        db.page('people', contains=('nothing', 'auto'), cancel=cancel)


def test_reverse_key_prefix(db):
    """In a reverse_key table the keys with a prefix are not together."""
    db.create_table('reverse', reverse_key=True)
    for key in (b'ab1', b'zz0', b'ab9', b'ab2', b'b'):
        db.save_record('reverse', key, b'x')
    for limit in (1, 2, 10):
        found = all_pages(db, 'reverse', prefix=b'ab', limit=limit)
        assert [key for key, _ in found] == [b'ab1', b'ab2', b'ab9']


def test_page_survives_deleted_position(db):
    """The next page works even if its first record disappears."""
    first = db.page('tags', limit=700)
    assert first.next_pos == (b'b', b'0000')
    db.delete_records('tags', [(b'b', b'0000')])
    assert db.page('tags', first.next_pos).records[0] == (b'b', b'0001')
    db.delete_records('tags', [(b'a', b'0699')])
    page = db.page('tags', (b'a', b'0699'))
    assert page.records[0] == (b'b', b'0001')


@pytest.mark.parametrize('limit', [1, 7, 97, 1200, 5000])
def test_pages_backward(db, limit):
    """Going back from the end gives every record, whatever the table."""
    db.create_table('reverse', reverse_key=True)
    with db.write() as txn:
        table = core.open_table(db.env, txn, 'reverse')
        for index in range(100):
            txn.put(b'%d-%d' % (index % 3, index), b'x', db=table)
    content = snapshot(db)
    cases = [(name, {}) for name in content] + [
        ('people', {'prefix': b'p:0001'}), ('people', {'prefix': b'zz'}),
        ('people', {'contains': ('Person 11', 'auto')}),
        ('reverse', {'prefix': b'1-'}), ('tags', {'prefix': b'a'}),
        (None, {'prefix': b'd'})]
    for name, options in cases:
        if limit == 1 and not options and name != 'reverse':
            continue  # Slow, and not different.
        expected = all_pages(db, name, limit=5000, **options)
        if name not in ('reverse', None) and not options:
            assert expected == content[name][1]
        found, page = [], db.page(name, core.Before(), limit=limit, **options)
        assert page.next_pos is None
        assert page.records == expected[-limit:]
        while page.start is not None:
            assert len(page.records) == limit
            found = page.records + found
            last = page.start
            page = db.page(name, core.Before(last), limit=limit, **options)
        # The first page is complete, so it may repeat records.
        assert page.records == expected[:limit]
        rest = len(expected) - len(found)
        assert 0 <= rest <= limit and expected[:rest] + found == expected


def test_page_from_a_key(db):
    """Pages start at a key or at the next one."""
    def first(name, key, **options):
        page = db.page(name, (key, None), limit=3, **options)
        return page.records and page.records[0], page.start is None

    assert first('people', b'p:00500')[0][0] == b'p:00500'
    assert first('people', b'p:005')[0][0] == b'p:00500'
    assert first('tags', b'b') == ((b'b', b'0000'), False)
    assert first('numbers', (7).to_bytes(8, sys.byteorder))[0][1] == b'n7'
    # The beginning is the first page, although it has a position.
    assert first('people', b'a')[1] and first('people', b'p:00000')[1]
    assert not first('people', b'p:00001')[1]
    assert first('people', b'z') == ([], False)
    assert first('people', b'p' * 5000) == ([], False)
    # With a prefix, only its keys count.
    options = {'prefix': b'p:001'}
    assert first('people', b'a', **options)[0][0] == b'p:00100'
    assert first('people', b'p:00100', **options)[1]
    assert not first('people', b'p:00101', **options)[1]
    assert first('people', b'p:002', **options)[0] == []


def test_last_page_with_large_values(db):
    """The last page ends in the last record, even if it is cut by size."""
    db.create_table('large')
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(core, 'MAX_PAGE_BYTES', 1000)
        for index in range(9):
            db.save_record('large', b'%d' % index, b'x' * 400)
        page = db.page('large', core.Before())
        assert [key for key, _ in page.records] == [b'7', b'8']
        assert page.next_pos is None
        db.save_record('large', b'9', b'x' * 2000)
        page = db.page('large', core.Before())
        assert [key for key, _ in page.records] == [b'9']
        # One may be repeated, but none is skipped.
        page = db.page('large', core.Before(page.start))
        assert [key for key, _ in page.records] == [b'7', b'8', b'9']


def test_table_operations(db):
    """Create, copy, rename, empty and drop."""
    before = snapshot(db)
    db.copy_table('tags', 'duplicate')
    db.rename_table('people', 'folks')
    after = snapshot(db)
    assert after['duplicate'] == before['tags']
    assert after['folks'] == before['people']
    assert 'people' not in after
    with pytest.raises(core.ManagerError):
        db.create_table('folks')
    with pytest.raises(core.ManagerError):
        db.create_table('version')
    db.clear_table(None)
    db.drop_table('duplicate')
    names = {table.label: table.entries for table in db.tables()}
    assert names == {'@main': 0, 'folks': 1200, 'numbers': 1200,
                     'tags': 1400}


def test_save_record(db):
    """Insertion, key change and duplicates."""
    db.save_record('people', b'x', b'1')
    with pytest.raises(core.ConflictError):
        db.save_record('people', b'x', b'2')
    db.save_record('people', b'y', b'2', original=(b'x', b'1'))
    assert db.page('people', prefix=b'x').records == []
    db.save_record('tags', b'a', b'zz', original=(b'a', b'0001'))
    values = [value for _, value in all_pages(db, 'tags', prefix=b'a')]
    assert b'zz' in values and b'0001' not in values
    assert len(values) == 700


# -- Coexistence with other processes --------------------------------------

def test_conflict_with_other_process(db):
    """Changes made by another application are not overwritten."""
    original = db.page('people', limit=1).records[0]
    before = db.last_txnid()
    Peer(db.path, '''
env = lmdb.open(path, max_dbs=8, map_size=0)
with env.begin(write=True) as txn:
    txn.put(b'p:00000', b'theirs', db=env.open_db(b'people', txn=txn))
''').finish()
    assert db.last_txnid() == before + 1
    with pytest.raises(core.ConflictError):
        db.save_record('people', original[0], b'mine', original=original)
    assert db.delete_records('people', [original]) == (0, 1)
    db.save_record('people', original[0], b'mine', original=original,
                   force=True)
    assert db.page('people', limit=1).records[0][1] == b'mine'


def test_read_while_other_writes(db):
    """Reading does not wait for the writer; writing does."""
    peer = Peer(db.path, '''
env = lmdb.open(path, max_dbs=8, map_size=0)
txn = env.begin(write=True)
txn.put(b'version', b'2')
say('writing')
wait()
txn.commit()
''')
    peer.expect('writing')
    assert (b'version', b'1') in db.page(None).records
    threading.Timer(0.5, peer.go).start()
    start = time.monotonic()
    db.save_record(None, b'mine', b'3')
    assert time.monotonic() - start > 0.3
    assert (b'version', b'2') in db.page(None).records
    peer.finish()


def test_other_process_recreates_table(db):
    """Another application drops and recreates a table with new options."""
    db.page('people')
    peer = Peer(db.path, '''
env = lmdb.open(path, max_dbs=8, map_size=0)
with env.begin(write=True) as txn:
    txn.drop(env.open_db(b'people', txn=txn))
say('dropped')
wait()
env.close()
env = lmdb.open(path, max_dbs=8, map_size=0)
with env.begin(write=True) as txn:
    table = env.open_db(b'people', txn=txn, dupsort=True)
    txn.put(b'k', b'1', db=table)
    txn.put(b'k', b'2', db=table)
''')
    peer.expect('dropped')
    with pytest.raises(core.ManagerError, match='no longer exists'):
        db.page('people')
    peer.go()
    peer.finish()
    page = db.page('people')
    assert page.flags['dupsort']
    assert page.records == [(b'k', b'1'), (b'k', b'2')]


def test_other_process_grows_map(db):
    """The map size grown by another application is adopted."""
    Peer(db.path, '''
env = lmdb.open(path, max_dbs=8, map_size=64 * 1024 ** 2)
with env.begin(write=True) as txn:
    for index in range(30):
        txn.put(b'g%d' % index, b'x' * 1024 ** 2)
''').finish()
    assert len(db.page(None, prefix=b'g').records) == 30
    db.save_record(None, b'new', b'1')
    assert db.stats().map_size == 64 * MIB


def test_map_full_and_resize(db):
    """A full database loses nothing and growing it fixes the problem."""
    before = snapshot(db)
    with pytest.raises(lmdb.MapFullError):
        db.save_record(None, b'large', b'x' * 20 * MIB)
    assert snapshot(db) == before
    db.resize(64 * MIB)
    db.save_record(None, b'large', b'x' * 20 * MIB)
    with pytest.raises(core.ManagerError):
        db.resize(MIB)
    path = db.path
    db.close()
    db.open(path)
    assert db.stats().map_size == 64 * MIB


def test_dead_readers(db):
    """The readers of a dead process are released."""
    peer = Peer(db.path, '''
env = lmdb.open(path, max_dbs=8, map_size=0)
txn = env.begin()
say('reading')
wait()
''')
    peer.expect('reading')
    assert db.clean_readers() == 0
    assert str(peer.process.pid) in db.readers()
    peer.process.kill()
    peer.process.wait()
    assert db.clean_readers() == 1


def test_data_file_uses_shared_lock(db, tmp_path):
    """Opening data.mdb is the same as opening its folder."""
    path = db.path
    db.close()
    db.open(path / 'data.mdb')
    assert db.path == path and db.subdir
    assert not (path / 'data.mdb-lock').exists()
    with pytest.raises(core.ManagerError):
        db.open(tmp_path / 'nothing')
    assert not (tmp_path / 'nothing').exists()


# -- Backups ---------------------------------------------------------------

@pytest.mark.parametrize('compact', [True, False])
def test_backup_under_load(db, tmp_path, compact):
    """The backup is consistent while another process keeps writing."""
    peer = Peer(db.path, '''
env = lmdb.open(path, max_dbs=8, map_size=0)
table = env.open_db(b'people')
stop = threading.Event()
threading.Thread(target=lambda: (wait(), stop.set()), daemon=True).start()
say('ready')
for index in range(3000):
    if stop.is_set():
        break
    with env.begin(write=True, db=table) as txn:
        txn.put(b'x', b'%d' % index)
        txn.put(b'y', b'%d' % index)
    # Each copy keeps its pages: a very fast disk would fill the map.
    time.sleep(0.001)
''')
    peer.expect('ready')
    targets = [db.backup(tmp_path / 'backups', compact) for _ in range(5)]
    peer.go()
    peer.finish()
    for target in targets:
        other = core.LmdbManager()
        other.open(target)
        pair = dict(other.page('people', prefix=b'x').records
                    + other.page('people', prefix=b'y').records)
        assert pair.get(b'x') == pair.get(b'y')
        assert other.check()[1] == []
        other.close()


@pytest.mark.parametrize('kind', ['copy', 'dump'])
def test_restore_live(db, tmp_path, kind):
    """Restoring neither evicts others nor exposes partial states."""
    original = snapshot(db)
    if kind == 'copy':
        source = db.backup(tmp_path / 'backups')
    else:
        source = tmp_path / 'dump.txt'
        assert db.dump(source) == 1200 * 2 + 1400 + 2
    peer = Peer(db.path, '''
env = lmdb.open(path, max_dbs=8, map_size=0)
with env.begin(write=True) as txn:
    txn.drop(env.open_db(b'people', txn=txn), delete=False)
    txn.drop(env.open_db(b'numbers', txn=txn))
    txn.put(b'k', b'v', db=env.open_db(b'extra', txn=txn))
say('damaged')
old = env.begin()
table = env.open_db(b'people', txn=old, create=False)
wait()
assert old.stat(table)['entries'] == 0
old.abort()
with env.begin() as txn:
    assert txn.stat(table)['entries'] == 1200
''')
    peer.expect('damaged')
    db.restore(source, core.RESTORE_REPLACE)
    peer.go()
    peer.finish()
    restored = snapshot(db)
    assert restored.pop('extra')[1] == [(b'k', b'v')]
    assert restored == original
    db.restore(source, core.RESTORE_MIRROR)
    assert snapshot(db) == original


def test_restore_flags_merge_and_failure(db, tmp_path):
    """Different options, merge and damaged backup."""
    source = tmp_path / 'dump.txt'
    db.dump(source)
    original = snapshot(db)
    db.drop_table('people')
    db.create_table('people', dupsort=True)
    with pytest.raises(core.ManagerError, match='do not match'):
        db.restore(source, core.RESTORE_MERGE)
    db.restore(source, core.RESTORE_REPLACE)
    assert snapshot(db) == original
    db.save_record('people', b'other', b'1')
    db.restore(source, core.RESTORE_MERGE)
    assert db.page('people', prefix=b'other').records
    before = snapshot(db)
    broken = tmp_path / 'broken.txt'
    broken.write_bytes(source.read_bytes()[:-400])
    with pytest.raises(core.ManagerError, match='Invalid'):
        db.restore(broken, core.RESTORE_MIRROR)
    assert snapshot(db) == before
    with pytest.raises(core.ManagerError, match='the same'):
        db.restore(db.path)


@pytest.mark.parametrize('kind', ['copy', 'dump'])
def test_restore_to_new_path(db, tmp_path, kind):
    """Restore to a new path."""
    if kind == 'copy':
        source = db.backup(tmp_path / 'backups')
    else:
        source = tmp_path / 'dump.txt'
        db.dump(source)
    core.restore_to(source, tmp_path / 'new')
    other = core.LmdbManager()
    other.open(tmp_path / 'new', readonly=True)
    assert snapshot(other) == snapshot(db)
    other.close()


@pytest.mark.parametrize('size', [1, 1024 ** 2])
def test_restore_dump_with_small_map(db, tmp_path, size):
    """The new database grows if the size in the dump is not enough."""
    with db.write() as txn:
        table = core.open_table(db.env, txn, 'people')
        for index in range(3000):
            txn.put(b'q:%05d' % index, b'x' * 1000, db=table)
    source = tmp_path / 'dump.txt'
    db.dump(source)
    old = b'mapsize=%d\n' % (16 * MIB)
    content = source.read_bytes()
    assert old in content
    source.write_bytes(content.replace(old, b'mapsize=%d\n' % size))
    core.restore_to(source, tmp_path / 'new')
    other = core.LmdbManager()
    other.open(tmp_path / 'new', readonly=True)
    assert snapshot(other) == snapshot(db)
    other.close()


@pytest.mark.skipif(not shutil.which('mdb_load'), reason='lmdb-utils missing')
def test_official_tools(db, tmp_path):
    """mdb_dump and mdb_load understand the dumps, and vice versa."""
    ours = tmp_path / 'ours.txt'
    db.dump(ours, ['people', 'numbers', 'tags'])
    target = tmp_path / 'tools'
    target.mkdir()
    subprocess.run(['mdb_load', '-f', ours, target], check=True)
    original = snapshot(db)
    for extra in ([], ['-p']):
        theirs = tmp_path / 'theirs.txt'
        subprocess.run(['mdb_dump', *extra, '-a', '-f', theirs, target],
                       check=True)
        core.restore_to(theirs, tmp_path / f'back{len(extra)}')
        other = core.LmdbManager()
        other.open(tmp_path / f'back{len(extra)}')
        content = snapshot(other)
        other.close()
        for name in ('people', 'numbers', 'tags'):
            assert content[name] == original[name]


# -- Maintenance -----------------------------------------------------------

def test_stats_and_check(db):
    """Free pages grow after dropping and the database is sound."""
    before = db.stats()
    db.drop_table('people')
    assert db.stats().free_pages > before.free_pages
    assert db.check() == (1200 + 1400 + 2 + 2, [])


def test_compact_in_place(db):
    """Compacting requires exclusive use and loses no data."""
    db.save_record(None, b'large', b'x' * 5 * MIB)
    db.delete_records(None, [(b'large', b'x' * 5 * MIB)])
    original = snapshot(db)
    peer = Peer(db.path, '''
env = lmdb.open(path, max_dbs=8, map_size=0)
say('opened')
wait()
''')
    peer.expect('opened')
    with pytest.raises(core.BusyError):
        db.compact_in_place()
    assert snapshot(db) == original
    peer.go()
    peer.finish()
    before, after, keep = db.compact_in_place()
    assert after < before and keep.is_file()
    assert snapshot(db) == original
    Peer(db.path, '''
env = lmdb.open(path, max_dbs=8, map_size=0)
with env.begin(write=True) as txn:
    txn.put(b'afterwards', b'1')
''').finish()
    assert db.page(None, prefix=b'afterwards').records


def test_compact_with_processes_opening(db):
    """Processes opening the database during compaction lose nothing."""
    path = db.path
    peers = [Peer(path, f'''
written = 0
say('ready')
while written < 150:
    try:
        env = lmdb.open(path, max_dbs=8, map_size=0)
    except lmdb.Error:
        continue
    with env.begin(write=True) as txn:
        txn.put(b'w{number}:%05d' % written, b'1')
    env.close()
    written += 1
''') for number in range(2)]
    for peer in peers:
        peer.expect('ready')
    done = 0
    while any(peer.process.poll() is None for peer in peers):
        try:
            db.compact_in_place()
            done += 1
        except core.BusyError:
            pass
    for peer in peers:
        peer.finish()
    assert done
    assert len(all_pages(db, None, prefix=b'w')) == 300
    assert db.check()[1] == []


def test_single_file_database(tmp_path):
    """Single-file databases."""
    db = core.LmdbManager()
    db.create(tmp_path / 'single.lmdb', subdir=False, map_size=16 * MIB)
    db.create_table('t')
    db.save_record('t', b'k', b'v')
    source = db.backup(tmp_path / 'backups')
    assert source.is_file()
    db.compact_in_place()
    db.drop_table('t')
    db.restore(source)
    assert db.page('t').records == [(b'k', b'v')]
    db.close()


# -- Queries ---------------------------------------------------------------

def run(db, text, codecs=('auto', 'auto')):
    """Run a query."""
    return query.execute(db, query.parse(text), codecs)


def test_select(db):
    """JSON fields, order, limit and narrowed scan."""
    result = run(db, "SELECT key, value.name, value.lines.0.price "
                     "FROM people WHERE value.age = 5 AND key < 'p:00300' "
                     'ORDER BY value.lines.0.price DESC LIMIT 2')
    assert result.rows == [['p:00275', 'Person 275', 275],
                           ['p:00185', 'Person 185', 185]]
    assert result.ranged and result.scanned == 301
    result = run(db, "SELECT * FROM people WHERE key PREFIX 'p:0001'")
    assert len(result.rows) == 10 and result.scanned == 10
    result = run(db, 'SELECT * FROM people')
    assert len(result.rows) == 1000 and result.truncated
    assert run(db, "SELECT key FROM @main").rows == [['decoy'], ['version']]


@pytest.mark.parametrize('where, count', [
    ('key BETWEEN 10 AND 19', 10),
    ('key = 300', 1),
    ('key > 255 AND key <= 257', 2),
    ("value LIKE 'n1_'", 10),
    ("value ILIKE 'N12%'", 11),
    ("value MATCHES '^n(5|6)$'", 2),
    ('key IN (1, 2, 99999)', 2),
    ("NOT (key >= 5 OR value = 'n0')", 4),
    ('value.x IS NULL', 1200),
    ('value IS NOT NULL', 1200),
    ("value = X'6e37'", 1),
    ('size = 2', 10),
])
def test_where(db, where, count):
    """Operators on a table with integer keys."""
    result = run(db, f'SELECT COUNT(*) FROM numbers WHERE {where}')
    assert result.rows == [[count]]


def test_range_matches_full_scan(db):
    """Narrowing by key gives the same result as a full scan."""
    for operator in ('=', '<', '<=', '>', '>='):
        for table, value in (('people', "'p:00500'"), ('numbers', '500'),
                             ('tags', "'a'")):
            text = f'SELECT COUNT(*) FROM {table} WHERE key {operator} '
            fast = run(db, text + value)
            slow = run(db, text + f'{value} OR size < 0')
            assert fast.rows == slow.rows
            assert not slow.ranged


@pytest.mark.parametrize('text', [
    '', 'SELECT', 'SELECT * FROM', 'SELECT name FROM t',
    'SELECT * FROM t WHERE', 'DELETE FROM t WHERE', 'SELECT * FROM t LIMIT x',
    "SELECT * FROM t WHERE key = 'a", 'SELECT * FROM t surplus',
    "SELECT * FROM t WHERE value MATCHES '('",
    "SELECT * FROM t WHERE key = X'0'",
    '-- only a comment', 'SELECT * FROM t /* open', 'SELECT * FROM t */',
    'SELECT * FROM t; SELECT * FROM t', 'DELETE FROM', 'DELETE t',
    'DELETE FROM t LIMIT 5', "DELETE FROM t key = 'a'",
])
def test_syntax_errors(text):
    """Syntax errors are reported as such."""
    with pytest.raises(query.QueryError):
        query.parse(text)


def test_delete_everything(db):
    """Without WHERE the table is emptied; the others are left alone."""
    before = {table.name: table for table in db.tables()}
    for name in ('tags', 'numbers'):
        parsed = query.parse(f'DELETE FROM {name}; -- all')
        count = before[name].entries
        assert count > 0
        assert query.execute_delete(db, parsed, dry_run=True) == count
        assert query.execute_delete(db, parsed) == count
        assert query.execute_delete(db, parsed) == 0
    parsed = query.parse('DELETE FROM @main')
    own = len(db.page(None).records)  # Without the list of tables.
    assert own > 0
    assert query.execute_delete(db, parsed) == own
    after = {table.name: table for table in db.tables()}
    assert after.keys() == before.keys()
    assert after['people'].entries == before['people'].entries
    assert after['tags'].flags == before['tags'].flags
    assert db.page(None).records == []
    with pytest.raises(core.ManagerError):
        query.execute_delete(db, query.parse('DELETE FROM missing'))


@pytest.mark.parametrize('text', [
    "-- first\nSELECT * FROM t WHERE key = 'a'",
    "SELECT * FROM t WHERE key = 'a' -- last",
    "SELECT * FROM t WHERE key = 'a'; -- it's /* last",
    "SELECT * /* one\n * two ** ' -- */ FROM t WHERE key = 'a';",
    "SELECT/**/*/**/FROM/**/t--\r\nWHERE key = 'a'/* x */;",
    "SELECT * FROM t -- WHERE key = 'b'\nWHERE key = /* 'c' */ 'a'",
])
def test_comments(text):
    """Comments count as white space."""
    assert query.parse(text) == query.parse(
        "SELECT * FROM t WHERE key = 'a'")


def test_not_comments():
    """Comment marks inside quotes, and single hyphens, are kept."""
    parsed = query.parse(
        """SELECT * FROM "a--b/*c*/" WHERE key = '--x /* y */;'""")
    assert parsed.table == 'a--b/*c*/'
    assert '--x /* y */;' in str(parsed.where)
    assert query.parse('SELECT * FROM my-table').table == 'my-table'


def test_delete_query(db):
    """DELETE removes only what was asked, also with duplicates."""
    for text, count in (
            ("DELETE FROM tags WHERE key = 'a' AND value < '0100'",
             100),
            ('DELETE FROM people WHERE value.age >= 45', 585)):
        parsed = query.parse(text)
        assert query.execute_delete(db, parsed, dry_run=True) == count
        assert query.execute_delete(db, parsed) == count
        assert query.execute_delete(db, parsed) == 0
    entries = {table.name: table.entries for table in db.tables()}
    assert entries['tags'] == 1300
    assert entries['people'] == 615


def test_cancel(db):
    """A long query can be cancelled."""
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(core.CancelledError):
        query.execute(db, query.parse('SELECT * FROM people'),
                      cancel=cancel)


def test_codecs():
    """Codec round trip."""
    for raw in (b'hello', b'\x00\x01', b'{"a": 1}', 'ñ'.encode(), b''):
        codec = core.resolve_codec(raw, 'auto')
        assert core.encode(core.to_text(raw, codec), codec) == raw
    for codec in core.INT_CODECS:
        raw = core.encode('258', codec)
        assert core.decode(raw, codec) == 258
    with pytest.raises(ValueError):
        core.encode('-1', 'u32-be')
    with pytest.raises(ValueError):
        core.encode('{', 'json')


@pytest.mark.parametrize('raw, integer, codec, value', [
    (b'text\t\r\n', False, 'utf-8', 'text\t\r\n'),
    ('ñ\x7f\x85'.encode(), False, 'utf-8', 'ñ\x7f\x85'),
    (b'a\x00', False, 'hex', b'a\x00'),
    (b'a\x1f', False, 'hex', b'a\x1f'),
    (b'\xff', False, 'hex', b'\xff'),
    (b'{"a": 1}', False, 'json', {'a': 1}),
    (b'[bad', False, 'utf-8', '[bad'),
    (b'12', False, 'utf-8', '12'),
    ((7).to_bytes(4, sys.byteorder), True, f'u32-{core.NATIVE_SUFFIX}', 7),
    (b'abc', True, 'utf-8', 'abc'),
    # Too deep to be read as JSON.
    (b'[' * 200000, False, 'utf-8', '[' * 200000),
    (b'[' * 200000 + b']' * 200000, False, 'utf-8',
     '[' * 200000 + ']' * 200000),
], ids=range(12))
def test_auto_codec(raw, integer, codec, value):
    """The detected codec and the decoded value agree."""
    assert core.resolve_codec(raw, 'auto', integer) == codec
    assert core.decode(raw, 'auto', integer) == value


# -- Data file replaced by another program ---------------------------------

def make_replacement(tmp_path, records):
    """Data file of another database, ready to be moved."""
    other = core.LmdbManager()
    other.create(tmp_path / 'other', map_size=16 * MIB)
    other.create_table('people')
    for key, value in records:
        other.save_record('people', key, value)
    other.close()
    return tmp_path / 'other' / core.DATA_FILE


def test_replaced_file(db, tmp_path):
    """Reads and writes go to the file that is now in its place."""
    before = db.version()
    assert db.page('people').version == before
    make_replacement(tmp_path, [(b'new', b'1')]).replace(
        db.path / core.DATA_FILE)
    assert db.version() != before
    assert db.page('people').records == [(b'new', b'1')]
    assert db.version() == db.page('people').version != before
    (tmp_path / 'again').mkdir()
    make_replacement(tmp_path / 'again', []).replace(
        db.path / core.DATA_FILE)
    db.save_record('people', b'mine', b'2')
    db.close()
    other = core.LmdbManager()
    other.open(tmp_path / 'db', readonly=True)
    assert other.page('people').records == [(b'mine', b'2')]
    other.close()


def test_replaced_while_waiting_to_write(db, tmp_path, monkeypatch):
    """What is written after waiting for the lock is not lost."""
    source = make_replacement(tmp_path, [])
    db.tables()
    identify, calls = core.identify, []

    def replace_later(path):
        calls.append(path)
        if len(calls) == 2:  # Just after getting the lock.
            source.replace(path)
        return identify(path)

    monkeypatch.setattr(core, 'identify', replace_later)
    db.save_record('people', b'mine', b'2')
    assert not source.exists()
    db.close()
    db.open(tmp_path / 'db')
    assert db.page('people').records == [(b'mine', b'2')]


def test_missing_and_invalid_file(db, tmp_path):
    """Nothing is written without a file, and a valid one is picked up."""
    data, away = db.path / core.DATA_FILE, tmp_path / 'away'
    before = db.version()
    data.rename(away)
    assert db.version() == (None, 0)
    for operation in (db.stats, lambda: db.save_record('people', b'k', b'v')):
        with pytest.raises(core.ManagerError, match='no longer exists'):
            operation()
    data.write_bytes(b'incomplete' * 1000)
    for _ in range(2):
        with pytest.raises(core.ManagerError, match='Could not open'):
            db.stats()
        assert db.version() == (core.identify(data), 0)
    data.unlink()
    away.rename(data)
    assert len(all_pages(db, 'people')) == 1200
    assert db.version() == before
    db.close()
    with pytest.raises(core.ManagerError, match='No database is open'):
        db.stats()


def test_resize_after_writing(db):
    """The new size is kept even if the environment had to be reopened."""
    db.save_record('people', b'k', b'v')
    db.resize(32 * MIB)
    assert db.stats().map_size == 32 * MIB


class CancelLater(threading.Event):
    """Event that sets itself after being checked a number of times."""

    def __init__(self, checks):
        super().__init__()
        self.checks = checks

    def is_set(self):
        """Count the check."""
        self.checks -= 1
        if self.checks < 0:
            self.set()
        return super().is_set()


@pytest.mark.parametrize('compact', [True, False])
@pytest.mark.parametrize('checks', [0, 1, 3])
def test_cancel_backup(db, tmp_path, monkeypatch, compact, checks):
    """A cancelled backup leaves nothing behind and the database works."""
    monkeypatch.setattr(core, 'COPY_CHUNK', 4096)
    folder, threads = tmp_path / 'backups', threading.active_count()
    with pytest.raises(core.CancelledError):
        db.backup(folder, compact, CancelLater(checks))
    assert not list(folder.iterdir())
    assert threading.active_count() == threads
    db.save_record('people', b'after', b'1')
    saved = core.LmdbManager()
    saved.open(db.backup(folder, compact, threading.Event()), readonly=True)
    assert snapshot(saved) == snapshot(db)
    saved.close()


def test_cancel_large_backup(tmp_path):
    """The copy stops halfway, with LMDB blocked writing to the pipe."""
    manager = core.LmdbManager()
    manager.create(tmp_path / 'db', map_size=64 * MIB)
    manager.create_table('t')
    with manager.write() as txn:
        table = core.open_table(manager.env, txn, 't')
        for index in range(200):
            txn.put(b'%d' % index, b'x' * 100000, db=table)
    for compact in (True, False):
        with pytest.raises(core.CancelledError):
            manager.backup(tmp_path / 'backups', compact, CancelLater(3))
        assert not list((tmp_path / 'backups').iterdir())
    assert manager.page('t').records
    manager.close()


def test_failed_backup(db, tmp_path, monkeypatch):
    """An error on writing is reported, and removes what was written."""
    def fail(_):
        raise OSError('disk full')

    monkeypatch.setattr(core, 'COPY_SYNC_BYTES', 1)
    monkeypatch.setattr(core.os, 'fsync', fail)
    with pytest.raises(OSError, match='disk full'):
        db.backup(tmp_path / 'backups')
    assert not list((tmp_path / 'backups').iterdir())


@pytest.mark.parametrize('checks', [0, 1000])
def test_cancel_dump_and_check(db, tmp_path, checks):
    """A cancelled dump keeps the previous file."""
    target = tmp_path / 'dump.txt'
    target.write_text('previous')
    with pytest.raises(core.CancelledError):
        db.dump(target, cancel=CancelLater(checks))
    assert target.read_text() == 'previous'
    assert not list(tmp_path.glob('*.partial'))
    with pytest.raises(core.CancelledError):
        db.check(CancelLater(checks))
    assert db.check(threading.Event())[1] == []


@pytest.mark.parametrize('operation', ['backup', 'compact'])
def test_copies_reach_the_disk_first(db, tmp_path, monkeypatch, operation):
    """A copy is flushed before it takes its final name."""
    events, fsync, replace = [], core.os.fsync, core.os.replace

    def spy_fsync(descriptor):
        events.append(core.os.fstat(descriptor).st_ino)
        fsync(descriptor)

    def spy_replace(source, target):
        events.append('replace')
        replace(source, target)

    monkeypatch.setattr(core.os, 'fsync', spy_fsync)
    monkeypatch.setattr(core.os, 'replace', spy_replace)
    if operation == 'backup':
        folder = db.backup(tmp_path / 'backups')
    else:
        db.compact_in_place()
        folder = db.path
    data = (folder / core.DATA_FILE).stat().st_ino
    assert events.index(data) < events.index('replace')
    last = len(events) - 1 - events[::-1].index('replace')
    assert folder.parent.stat().st_ino in events[last:] or (
        folder.stat().st_ino in events[last:])


@pytest.mark.parametrize('codec, integer, keys, text, expected', [
    ('auto', True, [7, 10, 100, 256, 1000], '10', [10, 100, 1000]),
    ('u32-be', False, [7, 10, 100, 1000], '100', [100, 1000]),
    ('i32-le', False, [b'\xff' * 4, b'\1\0\0\0'], '-1', [b'\xff' * 4]),
    ('unix32-be', False, [b'\0\0\0\0', b'\x60\0\0\0'], '1970-01-01 00',
     [b'\0\0\0\0']),
    ('auto', False, [b'\0\xff', b'0x00', b'a'], '0x00', [b'\0\xff', b'0x00']),
    ('utf-8', False, [b'\xff\1', b'a'], '0xff01', [b'\xff\1']),
    ('auto', False, [b'{"a":1}', b'{"b":1}'], '{"a": 1}', [b'{"a":1}']),
    ('json', False, [b'"abc"', b'"b"'], 'ab', [b'"abc"']),
    ('auto', False, [b'ab', b'abc', b'b'], 'ab', [b'ab', b'abc']),
    ('hex', False, [b'\xab\1', b'\xa0', b'\x0a'], 'A', [b'\xa0', b'\xab\1']),
    ('hex', False, [b'\xab\1', b'\xa0'], '0xAB', [b'\xab\1'])])
def test_key_prefix(tmp_path, codec, integer, keys, text, expected):
    """The filter finds the keys by what is shown of them."""
    def raw(key):
        if isinstance(key, bytes):
            return key
        return (key.to_bytes(8, sys.byteorder) if integer
                else key.to_bytes(4, 'big'))

    manager = core.LmdbManager()
    manager.create(tmp_path / 'db', map_size=2 ** 20)
    manager.create_table('t', integerkey=integer)
    for key in keys:
        manager.save_record('t', raw(key), b'v')
    found = manager.page('t', prefix=core.key_prefix(text, codec, integer))
    assert [key for key, _ in found.records] == list(map(raw, expected))
    # Every key can be found by its whole text.
    for key in map(raw, keys):
        shown = core.display(core.decode(key, codec, integer))
        prefix = core.key_prefix(shown, codec, integer)
        assert key in [record[0] for record in manager.page(
            't', prefix=prefix).records]
        page = manager.page('t', core.Before(), prefix=prefix)
        assert key in [record[0] for record in page.records]
    manager.close()


def test_quick_stats(tmp_path, monkeypatch):
    """The main table is not read again until some time later."""
    db = core.LmdbManager()
    db.create(tmp_path / 'db', map_size=2 ** 20)
    db.create_table('b')
    names, reads = core.table_names, []
    monkeypatch.setattr(core, 'table_names', lambda *args: (
        reads.append(1), names(*args))[1])

    def stats(quick=True):
        found = db.stats(quick)
        return [table.name for table in found.tables], found.provisional

    monkeypatch.setattr(core, 'RESCAN_FACTOR', 10 ** 9)
    assert stats() == ([None, 'b'], False)  # Nothing was known yet.
    db.save_record('b', b'k', b'v')
    assert stats() == ([None, 'b'], True) and len(reads) == 1
    assert db.stats(True).tables[1].entries == 1
    db.create_table('a')
    assert stats() == ([None, 'b'], True)
    assert stats(quick=False) == ([None, 'a', 'b'], False)
    # A dropped table is noticed, even if there is now a record in its place.
    db.drop_table('a')
    assert stats() == ([None, 'b'], False)
    db.drop_table('b')
    db.save_record(None, b'b', b'v')
    assert stats() == ([None], False)
    # Another file has other tables.
    other = core.LmdbManager()
    other.create(tmp_path / 'other', map_size=2 ** 20)
    other.create_table('new')
    other.close()
    assert stats() == ([None], True)
    (tmp_path / 'other' / 'data.mdb').replace(tmp_path / 'db' / 'data.mdb')
    assert stats() == ([None, 'new'], False)
    monkeypatch.setattr(core, 'RESCAN_FACTOR', 0)
    assert stats(quick=False) == stats() == ([None, 'new'], False)
    db.close()
