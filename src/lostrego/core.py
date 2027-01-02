"""LMDB management core, independent of Qt.

Rules this module follows to coexist with other applications:

* The environment is always opened with locking (``lock=True``) and without
  any mode that weakens durability.
* Reads use short transactions. A reader left open prevents LMDB from
  reusing pages and makes the file grow for everyone.
* Tables are opened inside each transaction and their handles are never
  kept: another application may drop or recreate them.
* If another process grows the map (``MapResizedError``), the new size is
  adopted and the operation retried.
* If another program puts a different data file in its place, the environment
  is reopened: the old file no longer has a name and nobody else sees it.
* A record is only overwritten if it is still as it was when read;
  otherwise ``ConflictError`` is raised.
* The lock file of an open environment is never opened with ``open()``:
  on POSIX, closing it would release the locks held by the process.

The class is not thread-safe: use it from a single thread.
"""

import json
import os
import re
import shutil
import sys
import threading
import time
from contextlib import contextmanager, suppress
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

import lmdb

from .formats import COMPRESSIONS, FORMATS

try:
    import fcntl
except ImportError:  # Windows
    fcntl = None

DATA_FILE = 'data.mdb'
LOCK_FILE = 'lock.mdb'
MAIN_LABEL = '@main'

DEFAULT_MAP_SIZE = 1024 ** 3
DEFAULT_MAX_DBS = 512
DEFAULT_MAX_READERS = 126
DEFAULT_PAGE_SIZE = 500
MAX_PAGE_BYTES = 64 * 1024 ** 2
# How much longer than reading the main table to wait before doing it again.
RESCAN_FACTOR = 30
MIN_RESTORE_MAP_SIZE = 1024 ** 2
COPY_CHUNK = 1024 ** 2
# How much of a copy is written between flushes. All at once at the end, they
# would take most of the time and could not be cancelled.
COPY_SYNC_BYTES = 32 * 1024 ** 2

# sizeof(MDB_db): size of the value describing each table in the main one.
SUBDB_RECORD_SIZE = 48

TABLE_FLAGS = ('reverse_key', 'dupsort', 'integerkey', 'integerdup',
               'dupfixed')
# Name of each option in the mdb_dump / mdb_load text format.
DUMP_FLAGS = {
    'reverse_key': 'reversekey',
    'dupsort': 'dupsort',
    'integerkey': 'integerkey',
    'integerdup': 'integerdup',
    'dupfixed': 'dupfixed',
}

RESTORE_REPLACE = 'replace'
RESTORE_MIRROR = 'mirror'
RESTORE_MERGE = 'merge'


class ManagerError(Exception):
    """Management error with a message meant for the user."""


class ConflictError(ManagerError):
    """Another application changed the record (or the key already exists).

    ``current`` is the value that would be overwritten, if any.
    """

    def __init__(self, message, current=None):
        super().__init__(message)
        self.current = current


class BusyError(ManagerError):
    """The operation needs exclusive use and another process has it open."""


class CancelledError(ManagerError):
    """The user cancelled the operation."""


def check_cancel(cancel):
    """Raise ``CancelledError`` if the event ``cancel`` is set."""
    if cancel is not None and cancel.is_set():
        raise CancelledError('Operation cancelled')


# --------------------------------------------------------------------------
# Codecs: how the bytes of keys and values are interpreted
# --------------------------------------------------------------------------

INT_CODECS = {
    'u32-be': (4, 'big'),
    'u64-be': (8, 'big'),
    'u32-le': (4, 'little'),
    'u64-le': (8, 'little'),
}
# Those of the program; the plugins have not added any to ``FORMATS`` yet.
CODECS = ('auto', 'utf-8', 'json', 'hex', *INT_CODECS, *FORMATS)
NATIVE_SUFFIX = 'le' if sys.byteorder == 'little' else 'be'
CONTROL_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f]')


def available_codecs():
    """Codecs that can be used now, with those of the plugins at the end."""
    return tuple(dict.fromkeys((*CODECS, *FORMATS)))


def is_printable(text):
    """Tell whether the text is free of control characters."""
    return CONTROL_RE.search(text) is None


def detect(raw, integer=False):
    """Return the codec ``auto`` chooses for ``raw`` and the decoded value.

    Both come together because recognizing a JSON document requires parsing
    it, which is too slow to do twice.
    """
    if integer and len(raw) in (4, 8):
        return (f'u{len(raw) * 8}-{NATIVE_SUFFIX}',
                int.from_bytes(raw, sys.byteorder))
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError:
        return 'hex', raw
    if not is_printable(text):
        return 'hex', raw
    if text[:1] in ('{', '['):
        try:
            return 'json', json.loads(text)
        except (ValueError, RecursionError):
            pass  # Not JSON, or nested too deeply to be read.
    return 'utf-8', text


def resolve_codec(raw, codec, integer=False):
    """Return the concrete codec ``auto`` would choose for ``raw``."""
    return detect(raw, integer)[0] if codec == 'auto' else codec


def decode(raw, codec='auto', integer=False):
    """Convert bytes to a Python value; left as bytes if they do not fit."""
    if codec == 'auto':
        return detect(raw, integer)[1]
    if codec == 'hex':
        return raw.hex()
    if codec in INT_CODECS:
        size, order = INT_CODECS[codec]
        return int.from_bytes(raw, order) if len(raw) == size else raw
    if codec in FORMATS:
        try:
            value = FORMATS[codec].read(raw)
        except ValueError:
            return raw
        if codec in COMPRESSIONS:
            # Binary contents stay as they are stored: otherwise a query
            # could write them back without compressing.
            value = detect(value.encode('utf-8'))[1]
            return raw if isinstance(value, bytes) else value
        return value
    try:
        text = raw.decode('utf-8')
        return json.loads(text) if codec == 'json' else text
    except (ValueError, RecursionError):
        return raw


def encode(text, codec):
    """Convert form text to bytes (raises ``ValueError``)."""
    if codec in ('auto', 'utf-8'):
        return text.encode('utf-8')
    if codec == 'json':
        json.loads(text)
        return text.encode('utf-8')
    if codec == 'hex':
        return bytes.fromhex(text.strip().removeprefix('0x'))
    if codec in FORMATS:
        return FORMATS[codec].from_text(text)
    if codec not in INT_CODECS:
        raise ValueError(f'The format {codec} is not available')
    size, order = INT_CODECS[codec]
    try:
        return int(text).to_bytes(size, order)
    except OverflowError as exc:
        raise ValueError(f'The number does not fit in {codec}') from exc


def to_text(raw, codec):
    """Editable representation of ``raw``; inverse of :func:`encode`."""
    if codec == 'hex':
        return raw.hex()
    if codec in INT_CODECS:
        size, order = INT_CODECS[codec]
        if len(raw) != size:
            raise ValueError(f'{len(raw)} bytes are not a {codec}')
        return str(int.from_bytes(raw, order))
    if codec in FORMATS:
        return FORMATS[codec].to_text(raw)
    if codec not in CODECS:
        raise ValueError(f'The format {codec} is not available')
    return raw.decode('utf-8')


def unique_names(names):
    """Tell repeated names apart with a number: ``key``, ``key_2``."""
    result, used = [], set(names)
    for name in names:
        unique, number = name, 1
        while unique in result or (number > 1 and unique in used):
            number += 1
            unique = f'{name}_{number}'
        result.append(unique)
    return result


def format_json(raw):
    """Indented JSON, only for display (raises ``ValueError``)."""
    try:
        return json.dumps(json.loads(raw.decode('utf-8')), indent=2,
                          ensure_ascii=False)
    except RecursionError as exc:
        raise ValueError('The JSON is nested too deeply') from exc


def display(value):
    """Display text for an already decoded value."""
    if isinstance(value, str):
        return value
    if isinstance(value, bytes):
        return '0x' + value.hex()
    if type(value) is int:
        return str(value)  # Like JSON, but much faster.
    if value is None:
        return 'null'
    return json.dumps(value, ensure_ascii=False)


def key_prefix(text, codec, integer=False):
    """Filter for the keys that are shown starting with a text.

    Return their first bytes, which lead straight to them, if they are those
    of the text. Otherwise, as with the numbers, return ``(text, codec)``, to
    compare it with each key as it is shown.
    """
    if not integer:
        # Bytes are shown as 0x00ff, also among the texts, and JSON may be
        # written in another way.
        if codec == 'utf-8' or codec == 'auto' and text[:1] not in ('{', '['):
            if not text.startswith('0x'):
                return text.encode('utf-8')
        elif codec in ('hex', 'uuid'):
            digits = text.strip()
            if codec == 'uuid':
                digits = digits.replace('-', '')
            try:
                return encode(digits, 'hex')
            except ValueError:
                text = text.lower()  # Half a byte, for example.
    return text.strip(), codec


# --------------------------------------------------------------------------
# Data types
# --------------------------------------------------------------------------

@dataclass
class TableInfo:
    """Information about a table; ``name`` is ``None`` for the main one."""

    name: str | None
    flags: dict
    entries: int
    depth: int
    pages: int

    @property
    def label(self):
        """Visible name."""
        return MAIN_LABEL if self.name is None else self.name


@dataclass(frozen=True)
class Before:
    """Position of the page that ends right before another position.

    ``None`` is the end of the table, that is, the last page.
    """

    position: tuple | None = None


@dataclass
class Page:
    """Page of records; ``next_pos`` is ``None`` on the last one.

    ``start`` is the position to read it again, ``None`` on the first one.
    """

    records: list
    next_pos: tuple | None
    flags: dict
    txnid: int
    file_id: tuple | None = None
    start: tuple | None = None

    @property
    def version(self):
        """What :meth:`LmdbManager.version` returned when it was read."""
        return self.file_id, self.txnid


@dataclass
class EnvStats:
    """Environment statistics."""

    path: str
    map_size: int
    page_size: int
    file_size: int
    used_pages: int
    free_pages: int
    last_txnid: int
    max_readers: int
    num_readers: int
    max_key_size: int
    tables: list = field(default_factory=list)
    provisional: bool = False  # A new table could be missing.


@dataclass
class KnownTables:
    """Names of the tables found the last time the main one was read."""

    file_id: tuple | None
    names: list
    valid_until: float


# --------------------------------------------------------------------------
# Paths
# --------------------------------------------------------------------------

def normalize_path(path):
    """Return ``(path, subdir)`` to open an existing environment.

    ``dir/data.mdb`` is always opened as ``dir``. Opening it as a single
    file would use a different lock file (``data.mdb-lock``), so other
    applications would not see our locks and data could be corrupted.
    """
    path = Path(path).expanduser()
    if path.is_dir():
        return path.resolve(), True
    if path.name == DATA_FILE:
        return path.parent.resolve(), True
    return path.resolve(), False


def data_file(path, subdir):
    """Data file of an environment."""
    return Path(path) / DATA_FILE if subdir else Path(path)


def lock_file(path, subdir):
    """Lock file of an environment."""
    return Path(path) / LOCK_FILE if subdir else Path(f'{path}-lock')


def identify(path):
    """Tell a file from any other that takes its name; ``None`` if missing."""
    try:
        status = os.stat(path)
    except FileNotFoundError:
        return None
    return status.st_dev, status.st_ino


def sync_file(path):
    """Make sure that the contents of a file are on disk."""
    with open(path, 'r+b') as handle:
        os.fsync(handle.fileno())


def sync_folder(path):
    """Make sure that the new names in a folder are on disk, if possible."""
    if os.name != 'posix':
        return
    with suppress(OSError):  # Some file systems do not support it.
        descriptor = os.open(path, os.O_RDONLY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)


def is_dump(path):
    """Tell whether ``path`` is an mdb_dump text dump."""
    path = Path(path)
    if not path.is_file():
        return False
    with open(path, 'rb') as handle:
        return handle.read(8) == b'VERSION='


def name_to_bytes(name):
    """Table name as bytes, preserving names that are not UTF-8."""
    return name.encode('utf-8', 'surrogateescape')


# --------------------------------------------------------------------------
# Functions that work inside a transaction
# --------------------------------------------------------------------------

def open_table(env, txn, name):
    """Open an existing table inside ``txn``.

    The transaction is always passed: without it, py-lmdb would start a
    write transaction and wait for any other writer.
    """
    key = None if name is None else name_to_bytes(name)
    try:
        return env.open_db(key, txn=txn, create=False)
    except lmdb.NotFoundError as exc:
        raise ManagerError(f'Table "{name}" no longer exists') from exc
    except lmdb.IncompatibleError as exc:
        raise ManagerError(f'"{name}" is not a table') from exc


def is_subdb(env, txn, key, value):
    """Tell whether a record of the main table is actually a table."""
    if len(value) != SUBDB_RECORD_SIZE or not key or b'\0' in key:
        return False
    try:
        env.open_db(key, txn=txn, create=False)
        return True
    except (lmdb.IncompatibleError, lmdb.NotFoundError):
        return False


def table_names(env, txn):
    """Names of the tables in the environment."""
    main = open_table(env, txn, None)
    if main.flags(txn).get('dupsort'):
        return []
    with txn.cursor(main) as cursor:
        # The size is checked here too because calling a function for each
        # record would be slow if there are many.
        candidates = (bytes(key) for key, value in cursor
                      if len(value) == SUBDB_RECORD_SIZE
                      and is_subdb(env, txn, bytes(key), value))
        return [key.decode('utf-8', 'surrogateescape') for key in candidates]


def table_flags(database, txn):
    """Creation options of a table."""
    flags = database.flags(txn)
    return {flag: bool(flags.get(flag)) for flag in TABLE_FLAGS}


def iter_records(env, txn, name):
    """Iterate over the records; tables are skipped in the main one."""
    database = open_table(env, txn, name)
    with txn.cursor(database) as cursor:
        for key, value in cursor:
            if name is None and is_subdb(env, txn, key, value):
                continue
            yield key, value


def seek(cursor, position, dupsort):
    """Move the cursor to ``position`` or to the record after it."""
    if position is None:
        return cursor.first()
    key, value = position
    if not dupsort or value is None:
        return cursor.set_range(key)
    if cursor.set_range_dup(key, value):
        return True
    if not cursor.set_range(key):
        return False
    # The key is still there, but all its values sort earlier.
    return cursor.next_nodup() if cursor.key() == key else True


def after_prefix(prefix):
    """First key after those with a prefix; ``None`` if there cannot be."""
    prefix = prefix.rstrip(b'\xff')
    return prefix[:-1] + bytes([prefix[-1] + 1]) if prefix else None


def start_before(cursor, end, prefix, dupsort, accepted, limit):
    """Position of the page of records that ends before ``end``.

    Args:
        cursor: Cursor of the table.
        end: Position; ``None`` is the end of the table or of the prefix.
        prefix: Beginning of the keys, all together in the table.
        dupsort: Whether the table has several values per key.
        accepted: Function that tells whether a record counts.
        limit: Records per page.

    Returns:
        The position, or ``None`` if the beginning is reached.
    """
    if end is None and prefix:
        key = after_prefix(prefix)
        end = key and (key, None)
    found = (cursor.prev() if end is not None and seek(cursor, end, dupsort)
             else cursor.last())
    start, count, size = None, 0, 0
    while found:
        key, value = cursor.item()
        if not key.startswith(prefix):
            break
        if accepted(key, value):
            size += len(key) + len(value)
            if count and (count >= limit or size > MAX_PAGE_BYTES):
                return start
            start, count = (key, value), count + 1
        found = cursor.prev()
    return None


def clear_table(env, txn, name):
    """Empty a table; for the main one, other tables are left alone."""
    database = open_table(env, txn, name)
    if name is not None:
        txn.drop(database, delete=False)
        return
    # drop() on the main table would delete every table.
    if not table_names(env, txn):
        txn.drop(database, delete=False)
        return
    for key in [key for key, _ in iter_records(env, txn, None)]:
        txn.delete(key, db=database)


# --------------------------------------------------------------------------
# Text dumps (compatible with mdb_dump / mdb_load)
# --------------------------------------------------------------------------

def unescape_print(line):
    """Decode a line of mdb_dump ``format=print``."""
    output = bytearray()
    index = 0
    while index < len(line):
        if line[index:index + 1] != b'\\':
            output.append(line[index])
            index += 1
        elif line[index + 1:index + 2] == b'\\':
            output += b'\\'
            index += 2
        else:
            output.append(int(line[index + 1:index + 3], 16))
            index += 3
    return bytes(output)


def read_dump(handle):
    """Yield ``(name, options, records)`` for each table in a dump.

    The records of each table must be consumed before requesting the next
    one, because they are read from the file on the fly.
    """
    def fail(detail):
        raise ManagerError(f'Invalid dump: {detail}')

    def records(convert):
        while True:
            key = handle.readline()
            if key.rstrip(b'\r\n') == b'DATA=END':
                return
            value = handle.readline()
            if not (key.startswith(b' ') and value.startswith(b' ')
                    and value.endswith(b'\n')):
                fail('incomplete data')
            try:
                yield (convert(key.rstrip(b'\r\n')[1:]),
                       convert(value.rstrip(b'\r\n')[1:]))
            except ValueError:
                fail('badly encoded data')

    while True:
        header = {}
        while True:
            line = handle.readline()
            if not line:
                if header:
                    fail('incomplete header')
                return
            line = line.strip()
            if line == b'HEADER=END':
                break
            option, _, content = line.partition(b'=')
            header[option.decode('ascii', 'replace')] = content
        if header.get('VERSION') != b'3':
            fail('unsupported version')
        if header.get('reversedup') == b'1':
            fail('REVERSEDUP tables are not supported')
        flags = {flag: header.get(option) == b'1'
                 for flag, option in DUMP_FLAGS.items()}
        flags['dupsort'] |= header.get('duplicates') == b'1'
        name = header.get('database')
        if name is not None:
            name = name.decode('utf-8', 'surrogateescape')
        convert = (unescape_print if header.get('format') == b'print'
                   else lambda data: bytes.fromhex(data.decode('ascii')))
        yield name, flags, records(convert)


def write_dump(env, txn, handle, names, cancel=None):
    """Write tables in mdb_dump format. Return the number of records."""
    info = env.info()
    total = 0
    for name in names:
        database = open_table(env, txn, name)
        lines = [b'VERSION=3', b'format=bytevalue']
        if name is not None:
            lines.append(b'database=' + name_to_bytes(name))
        lines += [b'type=btree',
                  b'mapsize=%d' % info['map_size'],
                  b'maxreaders=%d' % env.max_readers()]
        lines += [f'{DUMP_FLAGS[flag]}=1'.encode()
                  for flag, active in table_flags(database, txn).items()
                  if active]
        lines += [b'db_pagesize=%d' % env.stat()['psize'], b'HEADER=END']
        handle.write(b'\n'.join(lines) + b'\n')
        for key, value in iter_records(env, txn, name):
            check_cancel(cancel)
            handle.write(b' %s\n %s\n' % (key.hex().encode(),
                                          value.hex().encode()))
            total += 1
        handle.write(b'DATA=END\n')
    return total


# --------------------------------------------------------------------------
# Manager
# --------------------------------------------------------------------------

class LmdbManager:
    """Manage an LMDB environment shared with other applications."""

    def __init__(self):
        self.env = None
        self.path = None
        self.subdir = True
        self.readonly = False
        self.file_id = None
        self._options = {}
        self._stale = False
        self._known = None  # As ``KnownTables``.

    # -- Opening and closing -----------------------------------------------

    @property
    def is_open(self):
        """Tell whether an environment is open."""
        return self.env is not None

    def open(self, path, readonly=False, max_dbs=DEFAULT_MAX_DBS):
        """Open an existing environment without modifying it."""
        path, subdir = normalize_path(path)
        if not data_file(path, subdir).is_file():
            raise ManagerError(f'There is no LMDB database at {path}')
        self.close()
        # map_size=0 adopts the size stored in the database itself.
        self._open_env(path, subdir, readonly=readonly, max_dbs=max_dbs,
                       map_size=0, create=False)

    def create(self, path, subdir=True, map_size=DEFAULT_MAP_SIZE,
               max_dbs=DEFAULT_MAX_DBS, max_readers=DEFAULT_MAX_READERS):
        """Create a new environment; fail if it already exists."""
        path = Path(path).expanduser().resolve()
        if data_file(path, subdir).exists():
            raise ManagerError(f'A database already exists at {path}')
        if subdir and path.is_file():
            raise ManagerError(f'{path} is a file')
        if not subdir and (path.is_dir() or path.name == DATA_FILE):
            raise ManagerError('Choose a different file name')
        path.parent.mkdir(parents=True, exist_ok=True)
        self.close()
        self._open_env(path, subdir, max_dbs=max_dbs, map_size=map_size,
                       max_readers=max_readers, create=True)
        # The map size is only stored when a write is committed.
        self._persist_map_size()

    def _open_env(self, path, subdir, readonly=False, **options):
        data = data_file(path, subdir)
        while True:
            before = identify(data)
            try:
                env = lmdb.open(str(path), subdir=subdir,
                                readonly=readonly, lock=True, **options)
            except lmdb.Error as exc:
                raise ManagerError(f'Could not open {path}: {exc}') from exc
            self.file_id = identify(data)
            if options['create'] or before == self.file_id:
                break
            env.close()  # Replaced meanwhile: which one was opened?
        self.env = env
        self._stale = False
        self.path, self.subdir, self.readonly = path, subdir, readonly
        self._options = {'path': path, 'readonly': readonly,
                         'max_dbs': options['max_dbs']}

    def close(self):
        """Close the environment."""
        self._stale = False
        if self.env is not None:
            self.env.close()
            self.env = None

    # -- Transactions ------------------------------------------------------

    def _update_env(self):
        """Reopen the environment if it is stale or its file was replaced."""
        if self.env is None and not self._stale:
            raise ManagerError('No database is open')
        data = data_file(self.path, self.subdir)
        file_id = identify(data)
        if file_id is None:
            raise ManagerError(f'{data} no longer exists')
        if self._stale or file_id != self.file_id:
            try:
                self.open(**self._options)
            except ManagerError:
                # The new file may be incomplete: try again the next time.
                self._stale = True
                raise

    def _begin(self, write, buffers=False):
        if write and self.readonly:
            raise ManagerError('The database is open read-only')
        while True:
            self._update_env()
            try:
                txn = self.env.begin(write=write, buffers=buffers)
            except lmdb.MapResizedError:
                # Another application grew the map: adopt its size.
                self.env.set_mapsize(0)
                txn = self.env.begin(write=write, buffers=buffers)
            # The file may have been replaced while waiting for the lock, and
            # what is written to the old one would be lost.
            if not write or self.file_id == identify(
                    data_file(self.path, self.subdir)):
                return txn
            txn.abort()

    @contextmanager
    def read(self, buffers=False):
        """Read transaction: a snapshot that blocks nobody.

        With ``buffers``, keys and values are ``memoryview`` objects over the
        database, only valid until the end: what is not used is not read.
        """
        txn = self._begin(False, buffers)
        try:
            yield txn
        finally:
            txn.abort()

    def has_large_values(self, name):
        """Tell whether a table has values stored in pages of their own.

        Avoiding their copy with ``buffers`` pays off; for small values it is
        slower than copying them.
        """
        with self.read() as txn:
            database = open_table(self.env, txn, name)
            return txn.stat(database)['overflow_pages'] > 0

    @contextmanager
    def write(self):
        """Write transaction; waits if another application is writing.

        After a commit, LMDB keeps the handles of the tables used and
        py-lmdb offers no way to close them. If another application
        recreated one of those tables, they would become stale
        (``MDB_BAD_DBI``), so the environment is reopened before the next
        transaction. Read transactions do not keep handles.
        """
        with self._begin(True) as txn:
            yield txn
        self._stale = True

    # -- Tables ------------------------------------------------------------

    def tables(self):
        """List of tables, with the main one first."""
        with self.read() as txn:
            return self._tables(txn)

    def _find_names(self, txn, quick):
        """Names of the tables, and whether one of them could be missing.

        They are among the records of the main table, which has to be read
        whole. If ``quick``, that takes a small part of the time at most: in
        between, the known tables that still exist are enough.
        """
        known, start = self._known, time.monotonic()
        if (quick and known and known.file_id == self.file_id
                and start < known.valid_until):
            try:
                for name in known.names:
                    open_table(self.env, txn, name)
                return known.names, True
            except ManagerError:
                pass  # One of them has been dropped.
        names, end = table_names(self.env, txn), time.monotonic()
        self._known = KnownTables(self.file_id, names,
                                  end + (end - start) * RESCAN_FACTOR)
        return names, False

    def _tables(self, txn, names=None):
        if names is None:
            names = table_names(self.env, txn)
        result = []
        for name in [None, *names]:
            database = open_table(self.env, txn, name)
            stat = txn.stat(database)
            pages = (stat['branch_pages'] + stat['leaf_pages']
                     + stat['overflow_pages'])
            entries = stat['entries'] - (len(names) if name is None else 0)
            result.append(TableInfo(name, table_flags(database, txn),
                                    entries, stat['depth'], pages))
        return result

    def _create_table(self, txn, name, flags):
        return self.env.open_db(name_to_bytes(name), txn=txn, create=True,
                                **{flag: bool(flags.get(flag))
                                   for flag in TABLE_FLAGS})

    def _check_new_name(self, txn, name):
        if not name or '\0' in name or name == MAIN_LABEL:
            raise ManagerError('Invalid table name')
        if txn.get(name_to_bytes(name)) is not None:
            raise ManagerError(f'"{name}" already exists in the database')

    def create_table(self, name, **flags):
        """Create a table with the options in ``TABLE_FLAGS``."""
        if flags.get('integerdup'):
            flags['dupfixed'] = True
        if flags.get('dupfixed'):
            flags['dupsort'] = True
        with self.write() as txn:
            self._check_new_name(txn, name)
            self._create_table(txn, name, flags)

    def clear_table(self, name):
        """Delete every record of a table."""
        with self.write() as txn:
            clear_table(self.env, txn, name)

    def drop_table(self, name):
        """Drop a table and its records."""
        with self.write() as txn:
            txn.drop(open_table(self.env, txn, name), delete=True)

    def copy_table(self, name, new_name, delete_source=False):
        """Copy a table (or rename it) in a single transaction."""
        with self.write() as txn:
            source = open_table(self.env, txn, name)
            self._check_new_name(txn, new_name)
            target = self._create_table(txn, new_name,
                                        table_flags(source, txn))
            for key, value in iter_records(self.env, txn, name):
                txn.put(key, value, db=target)
            if delete_source:
                txn.drop(source, delete=True)

    def rename_table(self, name, new_name):
        """Rename a table. LMDB does not support this directly."""
        self.copy_table(name, new_name, delete_source=True)

    # -- Records -----------------------------------------------------------

    def page(self, name, start=None, prefix=b'', contains=None,
             limit=DEFAULT_PAGE_SIZE, cancel=None):
        """Read a page of records starting at ``start`` (inclusive).

        ``start`` may also be a :class:`Before`. Without enough records before
        that position, the page is the first one, complete.

        ``prefix`` may also be a ``(text, codec)`` pair, for the keys whose
        display text with that codec starts with the text.

        ``contains`` is a ``(text, codec)`` pair: only values whose display
        text with that codec contains the text are returned. It may read the
        whole table, so setting the ``cancel`` event interrupts it.

        No transaction stays open between pages, so the ``start`` record is
        allowed to have disappeared in the meantime.
        """
        records, size, next_pos = [], 0, None
        shown = None
        if isinstance(prefix, tuple):
            shown, prefix = prefix, b''
        with self.read() as txn:
            database = open_table(self.env, txn, name)
            flags = table_flags(database, txn)
            # Sorted from the last byte, the keys with a prefix are scattered.
            lead = b'' if flags['reverse_key'] else prefix

            def accepted(key, value):
                """Tell whether a record passes the filters."""
                if cancel is not None and cancel.is_set():
                    raise CancelledError('Read cancelled')
                return (key.startswith(prefix)
                        and (not shown or display(decode(
                            key, shown[1], flags['integerkey'])).startswith(
                                shown[0]))
                        and not (name is None
                                 and is_subdb(self.env, txn, key, value))
                        and (not contains or contains[0] in display(decode(
                            value, contains[1], flags['integerdup']))))

            with txn.cursor(database) as cursor:
                if isinstance(start, Before):
                    start = start_before(cursor, start.position, lead,
                                         flags['dupsort'], accepted, limit)
                elif start is not None:
                    # LMDB rejects longer keys, even to search.
                    start = start[0][:self.env.max_key_size()], start[1]
                if start is not None and (
                        start[0] < lead
                        or seek(cursor, start, flags['dupsort'])
                        and not (cursor.prev()
                                 and cursor.key().startswith(lead))):
                    start = None  # There is nothing before.
                found = seek(cursor, start or (lead and (lead, None) or None),
                             flags['dupsort'])
                while found:
                    key, value = cursor.item()
                    if not key.startswith(lead):
                        break
                    if accepted(key, value):
                        if len(records) >= limit or size > MAX_PAGE_BYTES:
                            next_pos = (key, value)
                            break
                        records.append((key, value))
                        size += len(key) + len(value)
                    found = cursor.next()
            return Page(records, next_pos, flags, txn.id(), self.file_id,
                        start)

    def save_record(self, name, key, value, original=None, force=False):
        """Insert or modify a record.

        ``original`` is the ``(key, value)`` pair as it was read. If it has
        changed since, another application modified it and
        ``ConflictError`` is raised unless ``force`` is given.
        """
        if not key:
            raise ManagerError('The key cannot be empty')
        with self.write() as txn:
            database = open_table(self.env, txn, name)
            dupsort = table_flags(database, txn)['dupsort']
            old_key = original[0] if original else None
            current = None if dupsort else txn.get(key, db=database)
            if original and not force:
                if not self._unchanged(txn, database, original, dupsort):
                    raise ConflictError(
                        'Another application has modified or deleted this '
                        'record since it was read.', current)
            if not force and key != old_key and current is not None:
                raise ConflictError('A record with that key already exists.',
                                    current)
            if original and (dupsort or key != old_key):
                txn.delete(old_key, original[1], db=database)
            txn.put(key, value, db=database)

    @staticmethod
    def _unchanged(txn, database, original, dupsort):
        key, value = original
        if not dupsort:
            return txn.get(key, db=database) == value
        with txn.cursor(database) as cursor:
            return cursor.set_key_dup(key, value)

    def delete_records(self, name, records):
        """Delete ``(key, value)`` pairs; return ``(deleted, skipped)``.

        Those changed by another application in the meantime are skipped.
        """
        deleted = 0
        with self.write() as txn:
            database = open_table(self.env, txn, name)
            dupsort = table_flags(database, txn)['dupsort']
            for record in records:
                if self._unchanged(txn, database, record, dupsort):
                    deleted += txn.delete(*record, db=database)
        return deleted, len(records) - deleted

    # -- Backups -----------------------------------------------------------

    def backup(self, folder, compact=True, cancel=None):
        """Consistent hot copy into ``folder``. Return its path.

        Other applications can keep reading and writing. Setting the event
        ``cancel`` interrupts it and leaves nothing behind.
        """
        target = Path(folder) / self._stamped_name()
        self.copy_to(target, compact, cancel)
        return target

    def _stamped_name(self):
        stamp = datetime.now().strftime('%Y%m%d-%H%M%S-%f')
        suffix = '' if self.subdir else self.path.suffix
        stem = self.path.name if self.subdir else self.path.stem
        return f'{stem}-{stamp}{suffix}'

    def copy_to(self, target, compact=True, cancel=None):
        """Copy the environment to a new path and check the result."""
        with self.read():
            pass  # Adopt the map size if another process changed it.
        copy_env(self.env, target, self.subdir, compact, cancel)

    def dump(self, target, names=None, cancel=None):
        """Dump tables to text in mdb_dump format.

        If the event ``cancel`` is set, an existing file is left as it was.
        """
        target = Path(target)
        partial = target.with_name(target.name + '.partial')
        try:
            with self.read() as txn, open(partial, 'wb') as handle:
                if names is None:
                    names = [None, *table_names(self.env, txn)]
                total = write_dump(self.env, txn, handle, names, cancel)
            os.replace(partial, target)
        finally:
            partial.unlink(missing_ok=True)
        return total

    def restore(self, source, mode=RESTORE_REPLACE):
        """Restore into the open database without disrupting anyone.

        The file is not replaced: its contents are rewritten in a single
        transaction. Until it commits, everyone else keeps seeing the
        previous data, and if anything fails nothing changes.

        ``replace`` replaces the tables included in the backup, ``mirror``
        also drops the ones missing from it and ``merge`` only adds or
        updates records.
        """
        with self.backup_tables(source) as tables:
            return self._restore(tables, mode)

    @contextmanager
    def backup_tables(self, source):
        """Open a backup or a dump to read its tables.

        It gives ``(name, options, records)`` for each one. The records have
        to be read before going on to the next one.
        """
        if is_dump(source):
            with open(source, 'rb') as handle:
                yield read_dump(handle)
            return
        path, subdir = normalize_path(source)
        if not data_file(path, subdir).is_file():
            raise ManagerError(f'There is no valid backup at {source}')
        if data_file(path, subdir).samefile(
                data_file(self.path, self.subdir)):
            raise ManagerError('The backup and the open database are the same')
        with open_source(path, subdir) as env, env.begin() as txn:
            yield ((name, table_flags(open_table(env, txn, name), txn),
                    iter_records(env, txn, name))
                   for name in [None, *table_names(env, txn)])

    def _restore(self, tables, mode):
        seen, total = set(), 0
        with self.write() as txn:
            current = set(table_names(self.env, txn))
            for name, flags, records in tables:
                seen.add(name)
                target = self._restore_target(txn, name, flags, mode,
                                              current)
                for key, value in records:
                    # An mdb_dump of the main table includes the references
                    # to the tables, which are not data.
                    if (name is None and len(value) == SUBDB_RECORD_SIZE
                            and key.decode('utf-8', 'surrogateescape')
                            in current):
                        continue
                    txn.put(key, value, db=target)
                    total += 1
            if not seen:
                raise ManagerError('The backup contains no tables')
            if mode == RESTORE_MIRROR:
                for name in current - seen:
                    txn.drop(open_table(self.env, txn, name), delete=True)
        return len(seen), total

    def _restore_target(self, txn, name, flags, mode, current):
        if name is not None and name not in current:
            self._check_new_name(txn, name)
            return self._create_table(txn, name, flags)
        target = open_table(self.env, txn, name)
        same = table_flags(target, txn) == flags
        if not same and (name is None or mode == RESTORE_MERGE):
            label = MAIN_LABEL if name is None else name
            raise ManagerError(
                f'The options of "{label}" do not match the backup')
        if mode == RESTORE_MERGE:
            return target
        if same:
            clear_table(self.env, txn, name)
            return open_table(self.env, txn, name)
        txn.drop(target, delete=True)
        return self._create_table(txn, name, flags)

    # -- Maintenance -------------------------------------------------------

    def last_txnid(self):
        """Last transaction committed by any process."""
        return self.env.info()['last_txnid']

    def version(self):
        """Tell whether anything has changed: data file and transaction.

        The file is ``None`` if it is missing. One that has not been opened
        yet has transaction 0; the next operation opens it.
        """
        file_id = identify(data_file(self.path, self.subdir))
        if self.env is None or file_id != self.file_id:
            return file_id, 0
        return file_id, self.last_txnid()

    def stats(self, quick=False):
        """Statistics of the environment and its tables.

        If ``quick``, for the automatic refresh, they may be ``provisional``:
        without a table that another application has just created.
        """
        with self.read(self.has_large_values(None)) as txn:
            names, provisional = self._find_names(txn, quick)
            tables = self._tables(txn, names)
            info, stat = self.env.info(), self.env.stat()
        used = info['last_pgno'] + 1
        # Whatever is neither a table page nor a meta page is free (or is
        # the free page list itself).
        free = max(0, used - 2 - sum(table.pages for table in tables))
        return EnvStats(
            path=str(self.path), map_size=info['map_size'],
            page_size=stat['psize'],
            file_size=data_file(self.path, self.subdir).stat().st_size,
            used_pages=used, free_pages=free,
            last_txnid=info['last_txnid'],
            max_readers=info['max_readers'],
            num_readers=info['num_readers'],
            max_key_size=self.env.max_key_size(), tables=tables,
            provisional=provisional)

    def readers(self):
        """Reader table, as described by LMDB."""
        self._update_env()
        return self.env.readers()

    def clean_readers(self):
        """Release the readers of dead processes."""
        self._update_env()
        return self.env.reader_check()

    def sync(self):
        """Force a flush to disk."""
        if self.readonly:
            raise ManagerError('The database is open read-only')
        self._update_env()
        self.env.sync(True)

    def resize(self, map_size):
        """Change the maximum size of the database.

        Other applications will get ``MDB_MAP_RESIZED`` and must adopt the
        new size or reopen the database.
        """
        if self.readonly:
            raise ManagerError('The database is open read-only')
        # Now, because reopening it later would undo the new size.
        self._update_env()
        info = self.env.info()
        used = (info['last_pgno'] + 1) * self.env.stat()['psize']
        if map_size < used:
            raise ManagerError(
                f'The size cannot be smaller than the space in use ({used} B)')
        self.env.set_mapsize(map_size)
        self._persist_map_size()

    def _persist_map_size(self):
        """Commit a write with no effect so that the size is stored."""
        with self.write() as txn:
            key = b'__lostrego_map_size__'
            if txn.put(key, b'', overwrite=False):
                txn.delete(key)

    def check(self, cancel=None):
        """Read every record and return the problems found."""
        problems, total = [], 0
        with self.read() as txn:
            for name in [None, *table_names(self.env, txn)]:
                label = MAIN_LABEL if name is None else name
                try:
                    database = open_table(self.env, txn, name)
                    expected = txn.stat(database)['entries']
                    count = 0
                    with txn.cursor(database) as cursor:
                        for _ in cursor:
                            count += 1
                            check_cancel(cancel)
                except lmdb.Error as exc:
                    problems.append(f'{label}: {exc}')
                    continue
                total += count
                if count != expected:
                    problems.append(f'{label}: {count} records read, '
                                    f'{expected} expected')
        return total, problems

    def compact_in_place(self):
        """Compact the database. No other process may have it open.

        Return ``(previous size, new size, copy of the original)``.
        """
        if fcntl is None:
            raise ManagerError('Not available on this system; use a '
                               'compacted copy')
        if self.readonly:
            raise ManagerError('The database is open read-only')
        self._update_env()
        options = self._options
        data = data_file(self.path, self.subdir)
        lock = lock_file(self.path, self.subdir)
        stamp = datetime.now().strftime('%Y%m%d-%H%M%S')
        keep = data.with_name(f'{data.name}.{stamp}.old')
        partial = data.with_name(f'{data.name}.{stamp}.new')
        self.close()
        try:
            with open(lock, 'r+b') as handle:
                # LMDB holds a shared lock on this byte while any process
                # has the database open.
                try:
                    fcntl.lockf(handle, fcntl.LOCK_EX | fcntl.LOCK_NB, 1, 0)
                except OSError as exc:
                    raise BusyError(
                        'Another application has the database open. Close it '
                        'or create a compacted copy.') from exc
                before = data.stat().st_size
                # lock=False: we already hold the exclusive lock, and opening
                # and closing the lock file would release it.
                with lmdb.open(str(self.path), subdir=self.subdir,
                               readonly=True, lock=False, create=False,
                               map_size=0,
                               max_dbs=options['max_dbs']) as env:
                    copy_env(env, partial, False, compact=True)
                shutil.copystat(data, partial)
                try:
                    os.link(data, keep)
                except OSError:
                    shutil.copy2(data, keep)
                    sync_file(keep)
                os.replace(partial, data)
                sync_folder(data.parent)
                # The lock file describes the previous database. Once empty,
                # the next process to open the database rebuilds it. A
                # process opening it right now gets an error and must retry,
                # rather than work with inconsistent data.
                handle.truncate(0)
            return before, data.stat().st_size, keep
        finally:
            partial.unlink(missing_ok=True)
            self._reopen(options)

    def _reopen(self, options):
        """Reopen after compacting, even if another process gets in the way."""
        for _ in range(50):
            try:
                self.open(**options)
                return
            except ManagerError:
                time.sleep(0.05)
        self.open(**options)


def open_source(path, subdir, max_dbs=DEFAULT_MAX_DBS):
    """Open a backup for reading.

    Locking is tried first in case it is a live database; read-only media
    cannot have writers, so it is opened without locking there.
    """
    options = {'subdir': subdir, 'readonly': True, 'create': False,
               'map_size': 0, 'max_dbs': max_dbs}
    try:
        try:
            return lmdb.open(str(path), lock=True, **options)
        except (lmdb.ReadonlyError, lmdb.LockError):
            return lmdb.open(str(path), lock=False, **options)
        except lmdb.Error:
            if os.access(path if subdir else Path(path).parent, os.W_OK):
                raise
            return lmdb.open(str(path), lock=False, **options)
    except lmdb.Error as exc:
        raise ManagerError(f'Could not open {path}: {exc}') from exc


def write_copy(env, path, compact, cancel):
    """Copy ``env`` to a new file, stopping if ``cancel`` is set.

    LMDB copies everything in a single call that cannot be interrupted, so it
    writes to a pipe: when it is closed at this end, LMDB gives up.
    """
    reader, writer = os.pipe()
    errors = []

    def copy():
        try:
            env.copyfd(writer, compact=compact)
        except Exception as exc:  # Raised below, in the calling thread.
            errors.append(exc)
        finally:
            os.close(writer)

    thread = threading.Thread(target=copy, name='copy')
    thread.start()
    try:
        with open(path, 'xb') as handle:
            pending = 0
            while chunk := os.read(reader, COPY_CHUNK):
                check_cancel(cancel)
                handle.write(chunk)
                pending += len(chunk)
                if pending >= COPY_SYNC_BYTES:
                    handle.flush()
                    os.fsync(handle.fileno())
                    pending = 0
    finally:
        os.close(reader)
        thread.join()
    if errors:
        raise errors[0]


def copy_env(env, target, subdir, compact, cancel=None):
    """Copy ``env`` to ``target`` and check that the copy is readable.

    A temporary name is used while writing: if ``target`` exists, the copy
    is complete.
    """
    target = Path(target)
    if target.exists():
        raise ManagerError(f'{target} already exists')
    target.parent.mkdir(parents=True, exist_ok=True)
    partial = target.with_name(target.name + '.partial')
    try:
        if env.flags()['subdir']:
            partial.mkdir()
            copied = partial / DATA_FILE
        else:
            copied = partial
        write_copy(env, copied, compact, cancel)
        with lmdb.open(str(copied), subdir=False, readonly=True, lock=False,
                       create=False, map_size=0,
                       max_dbs=DEFAULT_MAX_DBS) as copy:
            with copy.begin() as txn:
                table_names(copy, txn)
        # Before giving it its name: after a power cut, a file could have the
        # final name without all its contents.
        sync_file(copied)
        if copied is not partial:
            sync_folder(partial)
        check_cancel(cancel)
        if subdir:
            if copied is partial:
                raise ManagerError('Unsupported copy type')
            os.replace(partial, target)
        else:
            os.replace(copied, target)
        sync_folder(target.parent)
    except lmdb.Error as exc:
        raise ManagerError(f'The copy failed: {exc}') from exc
    finally:
        if partial.is_dir():
            shutil.rmtree(partial)
        else:
            partial.unlink(missing_ok=True)


def restore_to(source, target, map_size=DEFAULT_MAP_SIZE):
    """Restore a backup or a dump to a new path."""
    target = Path(target).expanduser().resolve()
    if target.exists():
        raise ManagerError(f'{target} already exists')
    if is_dump(source):
        manager = LmdbManager()
        with open(source, 'rb') as handle:
            for _ in range(20):
                line = handle.readline()
                if line.startswith(b'mapsize='):
                    map_size = int(line.partition(b'=')[2])
        map_size = max(map_size, MIN_RESTORE_MAP_SIZE)
        try:
            manager.create(target, map_size=map_size)
            while True:
                try:
                    manager.restore(source)
                    break
                except lmdb.MapFullError:
                    # The size in the dump is only a hint. Nobody else uses
                    # the new database, so it can grow without asking.
                    map_size *= 2
                    manager.resize(map_size)
        except Exception:
            manager.close()
            shutil.rmtree(target, ignore_errors=True)
            raise
        manager.close()
        return
    path, subdir = normalize_path(source)
    if not data_file(path, subdir).is_file():
        raise ManagerError(f'There is no valid backup at {source}')
    with open_source(path, subdir) as env:
        copy_env(env, target, subdir, compact=False)
