"""Who uses the database."""

import os
import subprocess
import sys
import time

import pytest

from lostrego import core, processes

CODE = '''
import lmdb, sys
env = lmdb.open(sys.argv[1], readonly='readonly' in sys.argv[2:], lock=True)
if 'reading' in sys.argv[2:]:
    txn = env.begin()
print('ready', flush=True)
sys.stdin.readline()
'''


@pytest.fixture(name='db')
def db_fixture(tmp_path):
    """Database with a table."""
    manager = core.LmdbManager()
    manager.create(tmp_path / 'db', map_size=2 ** 22)
    manager.create_table('t')
    yield manager
    manager.close()


@pytest.fixture(name='launch')
def launch_fixture(db):
    """Function that starts other programs with the database open."""
    started = []

    def launch(*options):
        process = subprocess.Popen(
            [sys.executable, '-c', CODE, str(db.path), *options],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
        started.append(process)
        assert process.stdout.readline() == 'ready\n'
        return process

    yield launch
    for process in started:
        process.kill()
        process.communicate()


def find(db):
    """Processes by their number, and the whole usage."""
    usage = processes.find_usage(db)
    return {process.pid: process for process in usage.processes}, usage


def test_parse_readers():
    """The text of LMDB, also without readers."""
    assert list(processes.parse_readers(
        '    pid     thread     txnid\n     123 7f33e3b64780 45\n'
        '  123 7f33 -\n1234567890 0 18446744073709551615\n')) == [
            (123, '7f33e3b64780', 45), (123, '7f33', None),
            (1234567890, '0', 2 ** 64 - 1)]
    assert list(processes.parse_readers('(no active readers)\n')) == []


@pytest.mark.skipif(sys.platform != 'linux', reason='It needs /proc')
def test_usage(db, launch):
    """Programs that read, that only have it open and this one."""
    reader, idle = launch('readonly', 'reading'), launch()
    for index in range(3):
        db.save_record('t', b'%d' % index, b'x')
    found, usage = find(db)
    assert found.keys() == {reader.pid, idle.pid, os.getpid()}
    process = found[reader.pid]
    assert process.access == processes.READ_ONLY and not process.old_file
    assert len(process.reading) == process.slots == 1
    assert usage.behind(process) == 3 and usage.holder() is process
    assert process.command.startswith(sys.executable)
    assert process.name and process.user
    assert abs(process.started - time.time()) < 30
    process = found[idle.pid]
    assert process.access == processes.READ_WRITE
    assert not process.slots and not process.reading
    assert usage.behind(process) == 0 and process.oldest is None
    assert found[os.getpid()].own
    reader.kill()
    reader.wait()
    found, usage = find(db)
    assert usage.released == 1 and usage.holder() is None
    assert reader.pid not in found


@pytest.mark.skipif(sys.platform != 'linux', reason='It needs /proc')
def test_replaced_file(db, launch, tmp_path):
    """A program that goes on with the file that was there before."""
    other = launch()
    path = core.data_file(db.path, db.subdir)
    copy = tmp_path / 'copy.mdb'
    copy.write_bytes(path.read_bytes())
    os.replace(copy, path)
    found, _ = find(db)
    assert found[other.pid].old_file and not found[os.getpid()].old_file


def test_locks_are_kept(db, launch):
    """Looking at the files does not release the locks of this program."""
    launch('reading')
    with db.read():
        find(db)
        # Another program would release the slot if the lock were lost.
        code = ('import lmdb, sys; env = lmdb.open(sys.argv[1]);'
                'print(env.reader_check())')
        assert subprocess.run(
            [sys.executable, '-c', code, str(db.path)], check=True,
            capture_output=True, text=True).stdout == '0\n'


def test_without_proc(db, launch, monkeypatch, tmp_path):
    """In other systems, what LMDB knows."""
    reader = launch('reading')
    monkeypatch.setattr(processes, 'PROC', tmp_path / 'missing')
    found, _ = find(db)
    process = found[reader.pid]
    assert process.reading and process.name == process.access == ''
    assert process.started is None
