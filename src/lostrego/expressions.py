"""Expressions, conditions and aggregates of the query language.

Everything here works on trees of :class:`Node` already built by the parser
in :mod:`lostrego.query`. A missing or null operand makes the result of a
function null, which is represented by ``MISSING``.
"""

import json
import re
from contextlib import suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from decimal import ROUND_HALF_UP, Decimal

from .core import ManagerError, display

NUMBER_RE = re.compile(r'\s*[+-]?\d+(\.\d+)?([eE][+-]?\d+)?\s*')
COMPARISONS = {
    '=': lambda a, b: a == b,
    '!=': lambda a, b: a != b,
    '<': lambda a, b: a < b,
    '<=': lambda a, b: a <= b,
    '>': lambda a, b: a > b,
    '>=': lambda a, b: a >= b,
}
# Comparison equivalent to each one when its operands are swapped.
SWAPPED = {'=': '=', '!=': '!=', '<': '>', '<=': '>=', '>': '<', '>=': '<='}
AGGREGATES = ('count', 'sum', 'avg', 'min', 'max', 'group_concat')
MISSING = object()
# From here on, not every integer can be a float.
MAX_EXACT_FLOAT = 2 ** 53


class QueryError(ManagerError):
    """Malformed query."""


@dataclass(frozen=True)
class Node:
    """Node of an expression or a condition.

    Being immutable, equal expressions compare and hash equal, which is how
    those of ``GROUP BY`` are recognized elsewhere in the query.
    """

    kind: str
    name: str = ''
    arguments: tuple = ()
    value: object = None


def literal(value):
    """Node of a constant; the type in ``name`` tells 1 from true."""
    return Node('literal', type(value).__name__, value=value)


def find(node, kind):
    """Yield the nodes of a kind, without looking inside them."""
    if node.kind == kind:
        yield node
    else:
        for argument in node.arguments:
            yield from find(argument, kind)


def bind(node, slots):
    """Replace what a group already knows with its position in the group."""
    if node in slots:
        return Node('slot', value=slots.index(node))
    if node.kind == 'field':
        raise QueryError(f'"{node.name}" must be in GROUP BY or inside a '
                         'function such as COUNT or MAX')
    return replace(node, arguments=tuple(bind(argument, slots)
                                         for argument in node.arguments))


# -- Values ----------------------------------------------------------------

def is_null(value):
    """Tell whether a value is null or missing."""
    return value is MISSING or value is None


def is_number(value):
    """Number, excluding booleans."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def number(value):
    """Number, also if stored as text (raises ``ValueError``)."""
    if is_number(value):
        return value
    if isinstance(value, str) and (match := NUMBER_RE.fullmatch(value)):
        return float(value) if match[1] or match[2] else int(value)
    raise ValueError('Not a number')


def as_text(value):
    """Text searched by PREFIX, CONTAINS, LIKE and MATCHES."""
    if isinstance(value, str):
        return value
    if is_null(value) or isinstance(value, bytes):
        return None
    return json.dumps(value, ensure_ascii=False)


def text(value):
    """Text of a value (raises ``ValueError`` if it is bytes)."""
    result = as_text(value)
    if result is None:
        raise ValueError('Not a text')
    return result


def sort_key(value):
    """Sort values of different types without errors."""
    if is_null(value):
        return (0, 0)
    if is_number(value):
        return (1, value)
    if isinstance(value, str):
        return (2, value)
    if isinstance(value, bytes):
        return (3, value)
    return (4, json.dumps(value, ensure_ascii=False))


# -- Functions -------------------------------------------------------------

def divide(a, b):
    """Division; an exact one between integers stays an integer."""
    a, b = number(a), number(b)
    if isinstance(a, int) and isinstance(b, int) and a % b == 0:
        return a // b
    return a / b


def length(value):
    """Characters of a text, or elements of a list, document or bytes."""
    if isinstance(value, (list, dict, bytes)):
        return len(value)
    return len(text(value))


def substring(value, start, size=None):
    """Part of a text; positions start at 1, or at the end if negative."""
    value, start = text(value), int(number(start))
    start = max(len(value) + start, 0) if start < 0 else max(start - 1, 0)
    end = None if size is None else start + max(int(number(size)), 0)
    return value[start:end]


def split_part(value, separator, *positions):
    """Chosen elements of a text, joined by the same separator.

    Positions start at 1, or at the end if negative. The elements that do
    not exist are empty.
    """
    value, separator = text(value), text(separator)
    parts = value.split(separator) if separator else [value]
    chosen = []
    for position in positions:
        index = int(number(position))
        if not index:
            raise ValueError('Positions start at 1')
        index += len(parts) if index < 0 else -1
        chosen.append(parts[index] if 0 <= index < len(parts) else '')
    return separator.join(chosen)


def round_number(value, digits=0):
    """Round halves away from zero, as SQL does."""
    value, digits = number(value), int(number(digits))
    if isinstance(value, int) and digits >= 0:
        return value
    result = Decimal(repr(value)).quantize(Decimal(1).scaleb(-digits),
                                           ROUND_HALF_UP)
    return float(result) if digits > 0 else int(result)


def moment(value):
    """UTC date and time of a Unix time in seconds."""
    return datetime.fromtimestamp(number(value), UTC)


def type_name(value):
    """Name of the type of a value."""
    if is_null(value):
        return 'null'
    return {bool: 'boolean', int: 'integer', float: 'real', str: 'text',
            bytes: 'bytes', list: 'array', dict: 'object'}[type(value)]


# Minimum and maximum number of arguments, and implementation.
FUNCTIONS = {
    'abs': (1, 1, lambda a: abs(number(a))),
    'coalesce': (1, None, lambda *values: next(
        (value for value in values if not is_null(value)), MISSING)),
    'date': (1, 1, lambda a: moment(a).strftime('%Y-%m-%d')),
    'datetime': (1, 1, lambda a: moment(a).strftime('%Y-%m-%d %H:%M:%S')),
    'length': (1, 1, length),
    'lower': (1, 1, lambda a: text(a).lower()),
    'replace': (3, 3, lambda a, b, c: text(a).replace(text(b), text(c))
                if text(b) else text(a)),
    'round': (1, 2, round_number),
    'split': (3, None, split_part),
    'split_part': (3, None, split_part),  # Its name in PostgreSQL.
    'substr': (2, 3, substring),
    'trim': (1, 1, lambda a: text(a).strip()),
    'typeof': (1, 1, type_name),
    'upper': (1, 1, lambda a: text(a).upper()),
}
CASTS = {
    'integer': lambda a: int(number(a)),
    'real': lambda a: float(number(a)),
    'text': text,
}
OPERATORS = {
    '+': lambda a, b: number(a) + number(b),
    '-': lambda a, b: number(a) - number(b),
    '*': lambda a, b: number(a) * number(b),
    '/': divide,
    '%': lambda a, b: number(a) % number(b),
    '||': lambda a, b: text(a) + text(b),
}
CALLS = ({name: function for name, (_, _, function) in FUNCTIONS.items()}
         | {f'cast {name}': function for name, function in CASTS.items()}
         | OPERATORS)
ACCEPT_NULL = {'coalesce', 'typeof'}


def compute(node, row):
    """Value of an expression on a row."""
    kind = node.kind
    if kind == 'field':
        return row.get(node.name)
    if kind == 'literal':
        return node.value
    if kind == 'slot':
        return row.slots[node.value]
    if kind == 'case':
        branches = node.arguments
        for index in range(0, len(branches) - 1, 2):
            if evaluate(branches[index], row):
                return compute(branches[index + 1], row)
        return compute(branches[-1], row) if len(branches) % 2 else MISSING
    values = [compute(argument, row) for argument in node.arguments]
    if node.name not in ACCEPT_NULL and any(map(is_null, values)):
        return MISSING
    try:
        return CALLS[node.name](*values)
    except (ArithmeticError, ValueError, OSError):
        return MISSING  # The operand does not suit the function.


# -- Conditions ------------------------------------------------------------

def to_number(value):
    """Number in a text (raises ``ValueError``); large integers are exact."""
    result = float(value)
    if abs(result) >= MAX_EXACT_FLOAT:
        with suppress(ValueError):
            return int(value)
    return result


def compare(operator, value, other, symmetric=False):
    """Compare without mixing types; numbers stored as text are allowed.

    A text is only read as a number if it is ``value``, unless
    ``symmetric``: a text written in the query is always a text.
    """
    if value is MISSING or other is MISSING:
        return False
    try:
        if is_number(other) and isinstance(value, str):
            value = to_number(value)
        elif symmetric and is_number(value) and isinstance(other, str):
            other = to_number(other)
    except ValueError:
        return operator == '!='
    comparable = ((is_number(value) and is_number(other))
                  or type(value) is type(other))
    if not comparable:
        return operator == '!='
    try:
        return COMPARISONS[operator](value, other)
    except TypeError:
        return False


def evaluate(node, row):
    """Evaluate a condition on a row."""
    kind = node.kind
    if kind == 'and':
        return all(evaluate(operand, row) for operand in node.arguments)
    if kind == 'or':
        return any(evaluate(operand, row) for operand in node.arguments)
    if kind == 'not':
        return not evaluate(node.arguments[0], row)
    subject = node.arguments[0]
    if kind in COMPARISONS:
        other = node.arguments[1]
        if other.kind != 'literal':
            return compare(kind, compute(subject, row), compute(other, row),
                           symmetric=True)
        if isinstance(other.value, bytes) and subject.kind == 'field':
            return compare(kind, row.raw(subject.name), other.value)
        return compare(kind, compute(subject, row), other.value)
    value = compute(subject, row)
    if kind == 'null':
        return is_null(value)
    value = as_text(value)
    if value is None:
        return False
    if kind == 'prefix':
        return value.startswith(node.arguments[1].value)
    if kind == 'contains':
        return node.arguments[1].value in value
    return node.value.search(value) is not None


# -- Groups ----------------------------------------------------------------

class Accumulator:
    """Running result of an aggregate function. Nulls are ignored."""

    def __init__(self, node):
        self.node = node
        self.seen = set() if node.value else None  # DISTINCT.
        self.count, self.total = 0, 0
        self.best = None
        self.texts = []

    def add(self, row):
        """Take a row into account."""
        name = self.node.name
        if not self.node.arguments:  # COUNT(*)
            self.count += 1
            return
        value = compute(self.node.arguments[0], row)
        if is_null(value):
            return
        if self.seen is not None:
            key = sort_key(value)
            if key in self.seen:
                return
            self.seen.add(key)
        if name in ('sum', 'avg'):
            try:
                self.total += number(value)
            except ValueError:
                return
            except OverflowError as exc:
                raise QueryError('The sum is too large') from exc
        elif name in ('min', 'max'):
            key = sort_key(value)
            if self.best is None or (key < self.best[0] if name == 'min'
                                     else key > self.best[0]):
                self.best = key, value
        elif name == 'group_concat':
            self.texts.append(display(value))
        self.count += 1

    def result(self):
        """Final value."""
        name = self.node.name
        if name == 'count':
            return self.count
        if not self.count:
            return MISSING
        if name == 'sum':
            return self.total
        if name == 'avg':
            try:
                return self.total / self.count
            except OverflowError as exc:
                raise QueryError('The average is too large') from exc
        if name == 'group_concat':
            separator = self.node.arguments[1:]
            return (separator[0].value if separator else ',').join(
                self.texts)
        return self.best[1]


class GroupRow:
    """Row that results from a group: its expressions and aggregates."""

    __slots__ = ('slots',)

    def __init__(self, slots):
        self.slots = slots


def group_rows(rows, group, aggregates, having):
    """Group the rows and yield the groups that satisfy ``having``."""
    groups = {}
    for row in rows:
        values = [compute(node, row) for node in group]
        key = tuple(map(sort_key, values))
        if key not in groups:
            groups[key] = values, [Accumulator(node) for node in aggregates]
        for accumulator in groups[key][1]:
            accumulator.add(row)
    if not groups and not group:
        # Without GROUP BY there is always a result, even with no rows.
        groups[()] = [], [Accumulator(node) for node in aggregates]
    for values, accumulators in groups.values():
        row = GroupRow(values + [accumulator.result()
                                 for accumulator in accumulators])
        if having is None or evaluate(having, row):
            yield row
