"""Joins: each row of a table with the records of another, found by key.

LMDB has no index but the key, so a join looks up in the second table the key
that results from an expression on the previous ones. Nothing else would avoid
reading the whole table for each row.

The fields of the first table keep their names, ``key`` or ``value.x``, so that
the conditions on its key still narrow the scan. Those of the others start with
the name of their table: ``p.key``, ``p.value.x``.
"""

import json
from dataclasses import dataclass

from .core import check_cancel, encode, is_subdb
from .expressions import MISSING, Node, compute, evaluate, find, is_null
from .formats import DOCUMENT_CODECS

FIELDS = ('key', 'value', 'size')
# Records kept because many rows usually lead to the same few.
MAX_CACHED = 1000
MAX_CACHED_BYTES = 4 * 2 ** 20


@dataclass
class Join:
    """Table joined to the previous ones."""

    name: str
    table: str | None
    on: Node
    key: Node  # Expression whose value is the key to look up.
    left: bool = False  # LEFT JOIN: keep the rows without a match.
    text: str = ''  # The condition, as it was written.
    codecs: tuple = ('auto', 'auto')


@dataclass
class Source:
    """Table of a query, already open."""

    database: object
    flags: dict
    codecs: tuple
    key_size: int | None  # If all the keys have the same one.


def conjuncts(node):
    """Conditions that have to be met at the same time."""
    if node is None:
        return []
    if node.kind == 'and':
        return [item for argument in node.arguments
                for item in conjuncts(argument)]
    return [node]


def depth(node, names):
    """Position of the last table that an expression needs.

    Args:
        node: Expression or condition.
        names: Names of the tables, in order.
    """
    owners = (field.name.partition('.')[0] for field in find(node, 'field'))
    return max((0 if owner in FIELDS else names.index(owner)
                for owner in owners), default=0)


def lookup(on, names):
    """Expression that ``ON`` compares with the key of the last table.

    Return ``None`` if there is none that only needs the previous tables.
    """
    key, last = Node('field', f'{names[-1]}.key'), len(names) - 1
    for item in conjuncts(on):
        if item.kind == '=' and key in item.arguments:
            first, second = item.arguments
            other = second if first == key else first
            if depth(other, names) < last:
                return other
    return None


def key_bytes(value, codec, size, longest):
    """Key that is shown as a value, or ``None`` if there cannot be."""
    if is_null(value) or isinstance(value, (bool, dict, list)):
        return None
    raw = value
    if not isinstance(value, bytes):
        if isinstance(value, float) and value.is_integer():
            value = int(value)
        try:
            raw = encode(json.dumps(value, ensure_ascii=False)
                         if codec in DOCUMENT_CODECS else str(value), codec)
        except (ValueError, OverflowError):
            return None
    # LMDB rejects the keys of other sizes, even to search.
    if size is not None and len(raw) != size:
        return None
    return raw if 0 < len(raw) <= longest else None


@dataclass(slots=True)
class ValueUse:
    """Whether the values of a table have fields inside, if they are used."""

    table: str | None
    codec: str
    searched: bool = False  # A query has looked for a field in some value.
    found: bool = False  # Some of those values was a document or a list.


def make_context(codecs, flags, table, stats):
    """Return what the rows of a table need to know about it.

    How its values are used is noted in ``stats``, the result of the query.
    """
    use = ValueUse(table, codecs[1])
    stats.uses.append(use)
    return *codecs, flags, use


class MissingRow:
    """Record of a LEFT JOIN without a match: everything is null."""

    @staticmethod
    def get(_):
        """Value of a field."""
        return MISSING

    raw = get

    @staticmethod
    def stored(_):
        """There are no bytes."""
        return None


class JoinedRow:
    """Records of several tables seen as a single one."""

    __slots__ = ('rows', 'positions')

    def __init__(self, rows, positions):
        self.rows, self.positions = rows, positions

    def locate(self, name):
        """Record that has a field, and the name of the field in it."""
        owner, _, rest = name.partition('.')
        if owner in FIELDS:
            return self.rows[0], name
        return self.rows[self.positions[owner]], rest

    def get(self, name):
        """Value of a field or ``MISSING``."""
        row, field = self.locate(name)
        return row.get(field)

    def raw(self, name):
        """Original bytes, to compare with X'...' literals."""
        row, field = self.locate(name)
        return row.raw(field)

    def stored(self, name):
        """Return a whole key or value as ``Stored``; ``None`` if other."""
        row, field = self.locate(name)
        return row.stored(field)


class Finder:
    """Records of a joined table, by key."""

    def __init__(self, env, txn, join, source, make_row, stats):
        self.env, self.txn = env, txn
        self.join, self.source = join, source
        self.make_row, self.stats = make_row, stats
        self.context = make_context(source.codecs, source.flags, join.table,
                                    stats)
        self.cursor = txn.cursor(source.database)
        self.cache, self.cached = {}, 0

    def find(self, row):
        """Yield the records whose key is the one a row leads to."""
        key = key_bytes(compute(self.join.key, row), self.source.codecs[0],
                        self.source.key_size, self.env.max_key_size())
        if key is None:
            return iter(())
        return iter(self.cache[key]) if key in self.cache else self.read(key)

    def read(self, key):
        """Yield the records with a key and remember them if they are few."""
        kept, size = [], len(key)
        found = self.cursor.set_key(key)
        while found:
            value = self.cursor.value()
            if self.join.table is not None or not is_subdb(
                    self.env, self.txn, key, value):
                self.stats.scanned += 1
                row = self.make_row(key, value, self.context)
                if kept is not None:
                    kept.append(row)
                    size += len(value)
                    if (len(kept) > MAX_CACHED
                            or size > MAX_CACHED_BYTES):
                        kept = None
                yield row
            # Without repeated keys, LMDB would go on to the next one.
            found = self.source.flags['dupsort'] and self.cursor.next_dup()
        if kept is None:
            return
        self.cached += size
        if (len(self.cache) >= MAX_CACHED
                or self.cached > MAX_CACHED_BYTES):
            self.cache, self.cached = {}, size
        self.cache[key] = kept


class Joiner:
    """Completes the rows of the first table with those of the others."""

    def __init__(self, env, txn, query, sources, make_row, stats,
                 cancel=None):
        """Prepare the tables.

        Args:
            env: LMDB environment.
            txn: Transaction of the query.
            query: Query with ``joins``.
            sources: Joined tables, as :class:`Source`.
            make_row: Function that builds a row from a key, a value and
                their context.
            stats: Result where the records read are counted.
            cancel: Event that interrupts the query.
        """
        names = [query.name, *(join.name for join in query.joins)]
        self.positions = {name: index for index, name in enumerate(names)}
        self.finders = [
            Finder(env, txn, join, source, make_row, stats)
            for join, source in zip(query.joins, sources)]
        # Each condition of WHERE is checked as soon as it can be, to spare
        # the searches of the rows that will be left out.
        self.conditions = [[] for _ in names]
        for item in conjuncts(query.where):
            self.conditions[depth(item, names)].append(item)
        self.cancel = cancel

    def close(self):
        """Close the cursors."""
        for finder in self.finders:
            finder.cursor.close()

    def complete(self, *rows):
        """Yield the joined rows that start with some records."""
        joined, last = JoinedRow(rows, self.positions), len(rows) - 1
        if not all(evaluate(condition, joined)
                   for condition in self.conditions[last]):
            return
        if last == len(self.finders):
            yield joined
            return
        finder, matched = self.finders[last], False
        for found in finder.find(joined):
            check_cancel(self.cancel)
            # The whole condition: there may be more than the key, and the
            # key has to be equal as it is anywhere else in a query.
            if evaluate(finder.join.on, JoinedRow((*rows, found),
                                                  self.positions)):
                matched = True
                yield from self.complete(*rows, found)
        if finder.join.left and not matched:
            yield from self.complete(*rows, MissingRow)
