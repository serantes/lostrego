"""Differences between the open database and a backup or a dump.

The records of both are read at the same time in the order of the table, so
nothing has to fit in memory except the differences that are shown.
"""

import sys
from dataclasses import dataclass, field

from .core import (
    MAIN_LABEL,
    MAX_PAGE_BYTES,
    SUBDB_RECORD_SIZE,
    ManagerError,
    check_cancel,
    decode,
    display,
    iter_records,
    open_table,
    table_flags,
    table_names,
)

MAX_CHANGES = 1000  # Shown for each table; all of them are counted.

ADDED = 'Added'
REMOVED = 'Removed'
CHANGED = 'Changed'

BOTH = ''
ONLY_DATABASE = 'Not in the backup'
ONLY_BACKUP = 'Not in the database'
OTHER_OPTIONS = 'Different options, not compared'


@dataclass
class TableDiff:
    """Differences in a table, from the backup to the database."""

    name: str | None
    flags: dict
    status: str = BOTH
    same: int = 0
    counts: dict = field(default_factory=lambda: dict.fromkeys(
        (ADDED, REMOVED, CHANGED), 0))
    # Kind, key, value in the backup and value in the database.
    changes: list = field(default_factory=list)

    @property
    def label(self):
        """Visible name."""
        return MAIN_LABEL if self.name is None else self.name

    @property
    def total(self):
        """Number of differences."""
        return sum(self.counts.values())

    @property
    def equal(self):
        """Tell whether the table is the same in both places."""
        return not self.status and not self.total


def sort_position(flags):
    """Function that gives the position of a record in a table."""
    def number(raw):
        return int.from_bytes(raw, sys.byteorder)

    def same(raw):
        return raw

    key_order = (number if flags['integerkey']
                 else (lambda raw: raw[::-1]) if flags['reverse_key']
                 else same)
    if not flags['dupsort']:
        return lambda record: key_order(record[0])
    value_order = number if flags['integerdup'] else same
    return lambda record: (key_order(record[0]), value_order(record[1]))


def in_order(records, position, label):
    """Yield the records of a dump, checking that they are sorted."""
    previous = None
    for record in records:
        current = position(record)
        if previous is not None and current <= previous:
            raise ManagerError(
                f'The records of "{label}" are not in the order of the table. '
                'Restore the backup to a new path and compare with it')
        previous = current
        yield record


def compare_records(ours, theirs, position, dupsort, cancel=None):
    """Yield the kind of each pair of records, ``None`` if they are equal.

    Args:
        ours: Records of the database, in order.
        theirs: Records of the backup, in order.
        position: Function that gives the position of a record.
        dupsort: Whether a key can have several values. A different value is
            then another record, not a change.
        cancel: Event that interrupts it.
    """
    new, old = next(ours, None), next(theirs, None)
    while new or old:
        check_cancel(cancel)
        if new == old:
            yield None, old, new
            new, old = next(ours, None), next(theirs, None)
            continue
        first, second = new and position(new), old and position(old)
        if old is None or new is not None and first < second:
            yield ADDED, None, new
            new = next(ours, None)
        elif new is None or second < first:
            yield REMOVED, old, None
            old = next(theirs, None)
        else:
            # In a dupsort table, two values in the same position are equal.
            yield None if dupsort else CHANGED, old, new
            new, old = next(ours, None), next(theirs, None)


def compare(manager, source, cancel=None):
    """Compare the open database with a backup; return its ``TableDiff``.

    It is done in a single transaction, so it sees one moment of the database.
    """
    result, size = {}, 0

    def add(diff, records):
        nonlocal size
        for kind, old, new in records:
            if kind is None:
                diff.same += 1
                continue
            diff.counts[kind] += 1
            if len(diff.changes) < MAX_CHANGES and size <= MAX_PAGE_BYTES:
                change = (kind, (new or old)[0], old and old[1],
                          new and new[1])
                diff.changes.append(change)
                size += sum(len(raw) for raw in change[1:] if raw)

    with manager.backup_tables(source) as tables, manager.read() as txn:
        env = manager.env
        current = table_names(env, txn)
        existing = {None, *current}
        for name, flags, theirs in tables:
            diff = TableDiff(name, flags)
            if diff.name in result:
                raise ManagerError(f'"{diff.label}" is twice in the backup')
            result[name] = diff
            if name is None:
                # An mdb_dump of the main table includes the references to
                # the tables, which are not data.
                theirs = (record for record in theirs if not (
                    len(record[1]) == SUBDB_RECORD_SIZE and record[0].decode(
                        'utf-8', 'surrogateescape') in existing))
            position = sort_position(flags)
            theirs = in_order(theirs, position, diff.label)
            if name not in existing:
                diff.status, ours = ONLY_BACKUP, iter(())
            elif table_flags(open_table(env, txn, name), txn) != flags:
                diff.status = OTHER_OPTIONS
                for _ in theirs:  # The next table comes after them.
                    check_cancel(cancel)
                continue
            else:
                ours = iter_records(env, txn, name)
            add(diff, compare_records(ours, theirs, position,
                                      flags['dupsort'], cancel))
        if not result:
            raise ManagerError('The backup contains no tables')
        for name in [None, *current]:
            if name not in result:
                flags = table_flags(open_table(env, txn, name), txn)
                diff = result[name] = TableDiff(name, flags, ONLY_DATABASE)
                add(diff, compare_records(
                    iter_records(env, txn, name), iter(()),
                    sort_position(flags), flags['dupsort'], cancel))
    if None in result and result[None].status == ONLY_DATABASE and not (
            result[None].total):
        del result[None]  # Dumps leave it out: without records, it is fine.
    return sorted(result.values(), key=lambda diff: (diff.name is not None,
                                                     diff.name or ''))


def format_changes(diff, codecs, cancel=None):
    """Texts of the differences of a table, one row per record."""
    rows = []
    for kind, key, old, new in diff.changes:
        check_cancel(cancel)
        rows.append([kind, display(decode(key, codecs[0],
                                          diff.flags['integerkey']))]
                    + ['' if raw is None else display(decode(
                        raw, codecs[1], diff.flags['integerdup']))
                       for raw in (old, new)])
    return rows
