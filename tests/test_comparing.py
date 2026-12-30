"""Comparison with a backup."""

import random
import sys
import threading

import pytest

from lostrego import comparing, core

OPTIONS = {
    'plain': {}, 'dups': {'dupsort': True}, 'reverse': {'reverse_key': True},
    'ints': {'integerkey': True},
    'intdups': {'dupsort': True, 'integerdup': True, 'dupfixed': True},
}


@pytest.fixture(name='db')
def db_fixture(tmp_path):
    """Database with a table of each kind and random records."""
    manager = core.LmdbManager()
    manager.create(tmp_path / 'db', map_size=2 ** 24)
    for name, flags in OPTIONS.items():
        manager.create_table(name, **flags)
    fill(manager, 1)
    yield manager
    manager.close()


def fill(manager, seed):
    """Add, change and remove records at random."""
    source = random.Random(seed)

    def number():
        return source.randrange(400).to_bytes(8, sys.byteorder)

    with manager.write() as txn:
        for name in (None, *OPTIONS):
            table = core.open_table(manager.env, txn, name)
            for _ in range(300):
                key = (number() if name == 'ints'
                       else source.randbytes(source.randint(1, 2)))
                value = (number() if name == 'intdups'
                         else source.randbytes(
                             source.randint(name == 'dups', 2)))
                if source.random() < 0.3:
                    txn.delete(key, db=table)
                else:
                    txn.put(key, value, db=table)


def contents(manager):
    """Records of every table."""
    with manager.read() as txn:
        return {name: list(core.iter_records(manager.env, txn, name))
                for name in [None, *core.table_names(manager.env, txn)]}


def make_backup(db, tmp_path, kind):
    """Backup of a kind."""
    if kind == 'copy':
        return db.backup(tmp_path / 'backups')
    db.dump(tmp_path / 'dump.txt')
    return tmp_path / 'dump.txt'


@pytest.mark.parametrize('kind', ['copy', 'dump'])
def test_compare(db, tmp_path, monkeypatch, kind):
    """The differences are those of comparing everything in memory."""
    monkeypatch.setattr(comparing, 'MAX_CHANGES', 10 ** 6)
    source, before = make_backup(db, tmp_path, kind), contents(db)
    result = comparing.compare(db, source)
    assert [diff.name for diff in result] == sorted(
        before, key=lambda name: name or '')
    assert all(diff.equal and diff.same == len(before[diff.name])
               for diff in result)
    fill(db, 2)
    after = contents(db)
    for diff in comparing.compare(db, source):
        old, new = before[diff.name], after[diff.name]
        assert not diff.status and diff.total == len(diff.changes)
        assert diff.same == len(set(old) & set(new))
        if diff.flags['dupsort']:
            expected = ({('Removed', key, value, None)
                         for key, value in set(old) - set(new)}
                        | {('Added', key, None, value)
                           for key, value in set(new) - set(old)})
        else:
            old, new = dict(old), dict(new)
            expected = {
                ('Added' if key not in old else 'Removed' if key not in new
                 else 'Changed', key, old.get(key), new.get(key))
                for key in old.keys() | new.keys()
                if old.get(key) != new.get(key)}
        assert len(expected) > 20
        assert set(diff.changes) == expected


@pytest.mark.parametrize('kind', ['copy', 'dump'])
def test_tables_on_one_side(db, tmp_path, kind):
    """Tables that are missing or have other options."""
    source = make_backup(db, tmp_path, kind)
    count = len(contents(db)['plain'])
    db.drop_table('plain')
    db.create_table('new')
    db.save_record('new', b'k', b'v')
    db.drop_table('dups')
    db.create_table('dups')
    result = {diff.name: diff for diff in comparing.compare(db, source)}
    assert result['plain'].status == comparing.ONLY_BACKUP
    assert result['plain'].counts['Removed'] == count
    assert result['new'].status == comparing.ONLY_DATABASE
    assert result['new'].changes == [('Added', b'k', None, b'v')]
    assert result['dups'].status == comparing.OTHER_OPTIONS
    assert not result['dups'].equal and not result['dups'].total
    # The tables after it are still read.
    assert result['ints'].equal and result['reverse'].equal


def test_dumps(db, tmp_path):
    """Dumps of a table, with references, out of order or damaged."""
    path = tmp_path / 'dump.txt'
    db.dump(path, ['ints'])
    result = {diff.name: diff for diff in comparing.compare(db, path)}
    assert result['ints'].equal
    assert result['plain'].status == comparing.ONLY_DATABASE
    # mdb_dump writes the main table with the references to the others.
    records = sorted(contents(db)[None] + [
        (b'plain', b'x' * core.SUBDB_RECORD_SIZE)])
    lines = [b'VERSION=3', b'format=bytevalue', b'type=btree',
             b'HEADER=END']
    data = [b' ' + raw.hex().encode() for record in records for raw in record]
    path.write_bytes(b'\n'.join([*lines, *data, b'DATA=END', b'']))
    assert comparing.compare(db, path)[0].equal
    data = data[2:] + data[:2]
    path.write_bytes(b'\n'.join([*lines, *data, b'DATA=END', b'']))
    with pytest.raises(core.ManagerError, match='not in the order'):
        comparing.compare(db, path)
    path.write_bytes(b'\n'.join([*lines, *data[:3], b'']))
    with pytest.raises(core.ManagerError, match='Invalid|not in the order'):
        comparing.compare(db, path)
    with pytest.raises(core.ManagerError, match='the same'):
        comparing.compare(db, db.path)
    with pytest.raises(core.ManagerError, match='no valid backup'):
        comparing.compare(db, tmp_path / 'missing')


def test_limits_and_cancel(db, tmp_path, monkeypatch):
    """Not everything is kept, but everything is counted."""
    source = make_backup(db, tmp_path, 'copy')
    total = len(contents(db)['plain'])
    db.clear_table('plain')
    monkeypatch.setattr(comparing, 'MAX_CHANGES', 5)
    diff = {diff.name: diff for diff in comparing.compare(db, source)}['plain']
    assert len(diff.changes) == 5 and diff.total == total
    rows = comparing.format_changes(diff, ('hex', 'hex'))
    assert rows[0][0] == 'Removed' and rows[0][3] == ''
    monkeypatch.setattr(comparing, 'MAX_PAGE_BYTES', 3)
    diff = {diff.name: diff for diff in comparing.compare(db, source)}['plain']
    assert 0 < len(diff.changes) < 5 and diff.total == total
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(core.CancelledError):
        comparing.compare(db, source, cancel)
