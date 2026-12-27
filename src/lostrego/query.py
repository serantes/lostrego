"""SQL-like queries over LMDB tables.

Grammar::

    SELECT * | COUNT(*) | field [, field...]
        FROM table [WHERE condition]
        [ORDER BY field [ASC | DESC]] [LIMIT n [OFFSET n]]
    DELETE FROM table [WHERE condition]

Fields: ``key``, ``value``, ``size`` (bytes in the value) and, if the value
is JSON, paths such as ``value.customer.name`` or ``value.lines.0.price``.

Conditions: ``= != < <= > >=``, ``PREFIX``, ``CONTAINS``, ``LIKE``,
``ILIKE``, ``MATCHES`` (regular expression), ``BETWEEN x AND y``,
``IN (...)`` and ``IS [NOT] NULL``, combined with ``AND``, ``OR``, ``NOT``
and parentheses.

Literals: ``'text'``, ``12``, ``1.5``, ``true``, ``false``, ``null`` and
``X'00ff'`` for bytes. The main table is called ``@main``. Names with
special characters go in double quotes.

Comments: ``-- to the end of the line`` and ``/* ... */``, which may span
several lines but not be nested.

Conditions on ``key`` joined with ``AND`` narrow the scan; anything else
requires reading the whole table, because LMDB has no other indexes.
"""

import heapq
import json
import re
from dataclasses import dataclass, field

from .core import (
    INT_CODECS,
    MAIN_LABEL,
    NATIVE_SUFFIX,
    CancelledError,
    ManagerError,
    clear_table,
    decode,
    encode,
    is_subdb,
    open_table,
    table_flags,
)

DEFAULT_QUERY_LIMIT = 1000

TOKEN_RE = re.compile(r'''
    (?P<space>\s+|--[^\r\n]*|/\*(?s:.*?)\*/)
  | (?P<blob>[xX]'[0-9a-fA-F]*')
  | (?P<string>'(?:[^']|'')*')
  | (?P<quoted>"[^"]+")
  | (?P<number>-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?(?![\w.]))
  | (?P<name>@?[^\W\d](?:[\w.]|-(?!-))*)
  | (?P<op><=|>=|!=|<>|[=<>(),*;])
''', re.VERBOSE)

KEYWORDS = {
    'select', 'from', 'where', 'order', 'by', 'limit', 'offset', 'and', 'or',
    'not', 'in', 'is', 'null', 'true', 'false', 'between', 'prefix',
    'contains', 'like', 'ilike', 'matches', 'asc', 'desc', 'delete', 'count',
}
COMPARISONS = {
    '=': lambda a, b: a == b,
    '!=': lambda a, b: a != b,
    '<': lambda a, b: a < b,
    '<=': lambda a, b: a <= b,
    '>': lambda a, b: a > b,
    '>=': lambda a, b: a >= b,
}
MISSING = object()


class QueryError(ManagerError):
    """Malformed query."""


@dataclass
class Token:
    """Lexical token."""

    kind: str
    value: object
    position: int


@dataclass
class Condition:
    """Node of the condition tree."""

    kind: str
    operands: list = field(default_factory=list)
    name: str = ''
    argument: object = None


@dataclass
class Query:
    """Parsed query."""

    action: str
    table: str | None
    fields: list
    where: Condition | None = None
    order: str | None = None
    descending: bool = False
    limit: int | None = None
    offset: int = 0


@dataclass
class Result:
    """Result of a query."""

    columns: list
    rows: list
    scanned: int = 0
    ranged: bool = False
    truncated: bool = False


@dataclass
class KeyRange:
    """Bounds, in bytes, of the keys to scan."""

    lower: bytes | None = None
    upper: bytes | None = None
    prefix: bytes = b''


def tokenize(text):
    """Split the query into tokens."""
    tokens, position = [], 0
    while position < len(text):
        match = TOKEN_RE.match(text, position)
        if not match:
            if text.startswith('/*', position):
                raise QueryError('Comment without closing */')
            raise QueryError(f'Cannot understand "{text[position:][:15]}"')
        kind, value = match.lastgroup, match.group()
        if kind == 'string':
            value = value[1:-1].replace("''", "'")
        elif kind == 'blob':
            if len(value) % 2 == 1:
                kind, value = 'string', bytes.fromhex(value[2:-1])
            else:
                raise QueryError('Odd number of digits in X\'...\'')
        elif kind == 'quoted':
            value = value[1:-1]
        elif kind == 'number':
            value = (float(value) if re.search('[.eE]', value)
                     else int(value))
        elif kind == 'name' and value.lower() in KEYWORDS:
            kind, value = 'keyword', value.lower()
        elif kind == 'op' and value == '<>':
            value = '!='
        if kind != 'space':
            tokens.append(Token(kind, value, position))
        position = match.end()
    while tokens and tokens[-1].kind == 'op' and tokens[-1].value == ';':
        tokens.pop()
    tokens.append(Token('end', None, position))
    return tokens


class Parser:
    """Recursive descent parser."""

    def __init__(self, text):
        self.tokens = tokenize(text)
        self.index = 0

    @property
    def token(self):
        """Current token."""
        return self.tokens[self.index]

    def accept(self, *values):
        """Consume the current keyword or symbol if it is in ``values``."""
        token = self.token
        if token.kind in ('keyword', 'op') and token.value in values:
            self.index += 1
            return token.value
        return None

    def expect(self, value):
        """Require a keyword or symbol."""
        if self.accept(value) is None:
            self.fail(f'expected {str(value).upper()}')

    def fail(self, detail):
        """Raise an error showing where the problem is."""
        found = 'the end' if self.token.kind == 'end' else (
            f'"{self.token.value}"')
        raise QueryError(f'Syntax error at {found}: {detail}')

    def parse(self):
        """Parse the whole query."""
        if self.accept('delete'):
            self.expect('from')
            query = Query('delete', self.table(), [])
            if self.accept('where'):
                query.where = self.condition()
        else:
            self.expect('select')
            query = self.select()
        if self.token.kind != 'end':
            self.fail('unexpected text')
        return query

    def select(self):
        """Parse what follows SELECT."""
        action, fields = 'select', []
        if self.accept('*'):
            fields = ['key', 'value']
        elif self.accept('count'):
            for symbol in '(*)':
                self.expect(symbol)
            action = 'count'
        else:
            fields.append(self.field())
            while self.accept(','):
                fields.append(self.field())
        self.expect('from')
        query = Query(action, self.table(), fields)
        if self.accept('where'):
            query.where = self.condition()
        if action == 'count':
            return query
        if self.accept('order'):
            self.expect('by')
            query.order = self.field()
            query.descending = self.accept('asc', 'desc') == 'desc'
        if self.accept('limit'):
            query.limit = self.integer()
            if self.accept('offset'):
                query.offset = self.integer()
        return query

    def table(self):
        """Table name; ``None`` is the main one."""
        token = self.token
        if token.kind not in ('name', 'quoted', 'keyword'):
            self.fail('expected a table name')
        self.index += 1
        if token.kind == 'name' and token.value == MAIN_LABEL:
            return None
        if token.kind == 'keyword':
            raise QueryError(f'Put the table "{token.value}" in double '
                             'quotes')
        return token.value

    def field(self):
        """Field name."""
        token = self.token
        if token.kind not in ('name', 'quoted'):
            self.fail('expected a field')
        if (token.value not in ('key', 'value', 'size')
                and not token.value.startswith('value.')):
            self.fail('fields are key, value, size or value.path')
        self.index += 1
        return token.value

    def integer(self):
        """Non-negative integer."""
        token = self.token
        if not isinstance(token.value, int) or token.value < 0:
            self.fail('expected an integer')
        self.index += 1
        return token.value

    def literal(self):
        """Constant value."""
        token = self.token
        if token.kind in ('string', 'number'):
            self.index += 1
            return token.value
        word = self.accept('true', 'false', 'null')
        if word is None:
            self.fail('expected a value; text goes in single '
                      'quotes')
        return {'true': True, 'false': False, 'null': None}[word]

    def text(self):
        """Text literal."""
        value = self.literal()
        if not isinstance(value, str):
            raise QueryError('That operator needs a text')
        return value

    def condition(self):
        """Conditions joined with OR."""
        operands = [self.conjunction()]
        while self.accept('or'):
            operands.append(self.conjunction())
        return operands[0] if len(operands) == 1 else Condition(
            'or', operands)

    def conjunction(self):
        """Conditions joined with AND."""
        operands = [self.factor()]
        while self.accept('and'):
            operands.append(self.factor())
        return operands[0] if len(operands) == 1 else Condition(
            'and', operands)

    def factor(self):
        """Negation, parentheses or simple condition."""
        if self.accept('not'):
            return Condition('not', [self.factor()])
        if self.accept('('):
            inner = self.condition()
            self.expect(')')
            return inner
        return self.predicate()

    def predicate(self):
        """Simple condition on a field."""
        name = self.field()
        if self.accept('is'):
            negated = self.accept('not')
            self.expect('null')
            node = Condition('null', name=name)
            return Condition('not', [node]) if negated else node
        if self.accept('not'):
            return Condition('not', [self.operation(name)])
        return self.operation(name)

    def operation(self, name):
        """Operator and arguments of a simple condition."""
        operator = self.accept(*COMPARISONS)
        if operator:
            return Condition(operator, name=name, argument=self.literal())
        if self.accept('between'):
            lower = self.literal()
            self.expect('and')
            return Condition('and', [
                Condition('>=', name=name, argument=lower),
                Condition('<=', name=name, argument=self.literal())])
        if self.accept('in'):
            self.expect('(')
            values = [self.literal()]
            while self.accept(','):
                values.append(self.literal())
            self.expect(')')
            return Condition('or', [Condition('=', name=name, argument=value)
                                    for value in values])
        operator = self.accept('like', 'ilike', 'matches')
        if operator:
            pattern = self.text()
            return Condition('regex', name=name, argument=compile_pattern(
                operator, pattern), operands=[operator, pattern])
        operator = self.accept('prefix', 'contains')
        if operator:
            return Condition(operator, name=name, argument=self.text())
        return self.fail('expected an operator')


def compile_pattern(operator, pattern):
    """Convert LIKE, ILIKE or MATCHES to a regular expression."""
    try:
        if operator == 'matches':
            return re.compile(pattern)
        body = ''.join({'%': '.*', '_': '.'}.get(char, re.escape(char))
                       for char in pattern)
        flags = re.DOTALL | (re.IGNORECASE if operator == 'ilike' else 0)
        return re.compile(rf'\A{body}\Z', flags)
    except re.error as exc:
        raise QueryError(f'Invalid regular expression: {exc}') from exc


def parse(text):
    """Parse a query."""
    return Parser(text).parse()


class Row:
    """Record that is decoded only when needed."""

    __slots__ = ('raw_key', 'raw_value', 'context', 'cache')

    def __init__(self, key, value, context):
        self.raw_key, self.raw_value = key, value
        self.context = context
        self.cache = {}

    def get(self, name):
        """Value of a field or ``MISSING``."""
        if name not in self.cache:
            self.cache[name] = self._load(name)
        return self.cache[name]

    def _load(self, name):
        key_codec, value_codec, flags = self.context
        if name == 'key':
            return decode(self.raw_key, key_codec, flags['integerkey'])
        if name == 'value':
            return decode(self.raw_value, value_codec, flags['integerdup'])
        if name == 'size':
            return len(self.raw_value)
        value = self.get('value')
        for part in name.split('.')[1:]:
            if isinstance(value, dict) and part in value:
                value = value[part]
            elif (isinstance(value, list) and part.isdecimal()
                    and int(part) < len(value)):
                value = value[int(part)]
            else:
                return MISSING
        return value

    def raw(self, name):
        """Original bytes, to compare with X'...' literals."""
        return {'key': self.raw_key, 'value': self.raw_value}.get(name)


def is_number(value):
    """Number, excluding booleans."""
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def compare(operator, value, literal):
    """Compare without mixing types; numbers stored as text are allowed."""
    if value is MISSING:
        return False
    if is_number(literal) and isinstance(value, str):
        try:
            value = float(value)
        except ValueError:
            return operator == '!='
    comparable = ((is_number(value) and is_number(literal))
                  or type(value) is type(literal))
    if not comparable:
        return operator == '!='
    try:
        return COMPARISONS[operator](value, literal)
    except TypeError:
        return False


def as_text(value):
    """Text searched by PREFIX, CONTAINS, LIKE and MATCHES."""
    if isinstance(value, str):
        return value
    if value is MISSING or value is None or isinstance(value, bytes):
        return None
    return json.dumps(value, ensure_ascii=False)


def evaluate(node, row):
    """Evaluate a condition on a record."""
    kind = node.kind
    if kind == 'and':
        return all(evaluate(operand, row) for operand in node.operands)
    if kind == 'or':
        return any(evaluate(operand, row) for operand in node.operands)
    if kind == 'not':
        return not evaluate(node.operands[0], row)
    if kind in COMPARISONS:
        if isinstance(node.argument, bytes):
            return compare(kind, row.raw(node.name), node.argument)
        return compare(kind, row.get(node.name), node.argument)
    value = row.get(node.name)
    if kind == 'null':
        return value is MISSING or value is None
    text = as_text(value)
    if text is None:
        return False
    if kind == 'prefix':
        return text.startswith(node.argument)
    if kind == 'contains':
        return node.argument in text
    return node.argument.search(text) is not None


def encode_bound(literal, codec, flags):
    """Key bytes of a literal, or ``None`` if it cannot bound the scan."""
    if flags['reverse_key']:
        return None
    if isinstance(literal, bytes):
        return None if flags['integerkey'] else literal
    try:
        if isinstance(literal, str):
            if codec in ('auto', 'utf-8') and not flags['integerkey']:
                return literal.encode('utf-8')
            return None
        if (isinstance(literal, int) and not isinstance(literal, bool)
                and codec in INT_CODECS):
            # Only valid if byte order matches numeric order.
            ordered = (codec.endswith(NATIVE_SUFFIX) if flags['integerkey']
                       else codec.endswith('be'))
            return encode(str(literal), codec) if ordered else None
    except ValueError:
        pass
    return None


def key_range(node, codec, flags):
    """Derive the key bounds from the conditions joined with AND."""
    limits = KeyRange()
    if node is None:
        return limits
    for item in node.operands if node.kind == 'and' else [node]:
        if item.kind == 'and':
            inner = key_range(item, codec, flags)
            merge_range(limits, inner, flags)
            continue
        if item.name != 'key':
            continue
        inner = KeyRange()
        if item.kind in ('=', '<', '<=', '>', '>='):
            bound = encode_bound(item.argument, codec, flags)
            if item.kind in ('=', '>', '>='):
                inner.lower = bound
            if item.kind in ('=', '<', '<='):
                inner.upper = bound
        elif item.kind == 'prefix':
            inner.prefix = encode_bound(item.argument, codec, flags) or b''
        elif item.kind == 'regex' and item.operands[0] == 'like':
            start = re.split('[%_]', item.operands[1])[0]
            inner.prefix = encode_bound(start, codec, flags) or b''
        merge_range(limits, inner, flags)
    return limits


def order_key(raw, flags):
    """Sort key equivalent to the LMDB order."""
    if flags['integerkey']:
        order = 'little' if NATIVE_SUFFIX == 'le' else 'big'
        return int.from_bytes(raw, order)
    return raw


def merge_range(limits, other, flags):
    """Narrow ``limits`` with the bounds of ``other``."""
    if other.lower is not None and (
            limits.lower is None
            or order_key(other.lower, flags) > order_key(limits.lower,
                                                         flags)):
        limits.lower = other.lower
    if other.upper is not None and (
            limits.upper is None
            or order_key(other.upper, flags) < order_key(limits.upper,
                                                         flags)):
        limits.upper = other.upper
    if len(other.prefix) > len(limits.prefix):
        limits.prefix = other.prefix


def scan(env, txn, query, codecs, stats, cancel=None):
    """Yield the rows that satisfy the condition of ``query``."""
    database = open_table(env, txn, query.table)
    flags = table_flags(database, txn)
    key_codec, value_codec = codecs
    if key_codec == 'auto' and flags['integerkey']:
        # All keys in an integerkey table have the same size.
        with txn.cursor(database) as cursor:
            size = len(cursor.key()) if cursor.first() else 8
        key_codec = f'u{size * 8}-{NATIVE_SUFFIX}'
    limits = key_range(query.where, key_codec, flags)
    start = max(limits.lower or b'', limits.prefix,
                key=lambda raw: order_key(raw, flags))
    stats.ranged = bool(start) or limits.upper is not None
    upper = (None if limits.upper is None
             else order_key(limits.upper, flags))
    context = (key_codec, value_codec, flags)
    with txn.cursor(database) as cursor:
        found = cursor.set_range(start) if start else cursor.first()
        while found:
            key, value = cursor.item()
            if upper is not None and order_key(key, flags) > upper:
                break
            if not key.startswith(limits.prefix):
                break
            if cancel is not None and cancel.is_set():
                raise CancelledError('Query cancelled')
            if not (query.table is None and is_subdb(env, txn, key, value)):
                stats.scanned += 1
                row = Row(key, value, context)
                if query.where is None or evaluate(query.where, row):
                    yield row
            found = cursor.next()


def sort_key(value):
    """Sort values of different types without errors."""
    if value is MISSING or value is None:
        return (0, 0)
    if is_number(value):
        return (1, value)
    if isinstance(value, str):
        return (2, value)
    if isinstance(value, bytes):
        return (3, value)
    return (4, json.dumps(value, ensure_ascii=False))


def execute(manager, query, codecs=('auto', 'auto'), cancel=None,
            default_limit=DEFAULT_QUERY_LIMIT):
    """Run a SELECT or a COUNT over a snapshot of the database."""
    if query.action == 'delete':
        raise QueryError('Use execute_delete to delete')
    result = Result(query.fields, [])
    with manager.read() as txn:
        rows = scan(manager.env, txn, query, codecs, result, cancel)
        if query.action == 'count':
            result.columns = ['count']
            result.rows = [[sum(1 for _ in rows)]]
            return result
        limit = default_limit if query.limit is None else query.limit
        # One extra row tells whether the default limit truncates.
        wanted = query.offset + limit + (query.limit is None)
        if query.order:
            pick = heapq.nlargest if query.descending else heapq.nsmallest
            selected = pick(wanted, rows,
                            key=lambda row: sort_key(row.get(query.order)))
        else:
            selected = []
            while len(selected) < wanted:
                row = next(rows, None)
                if row is None:
                    break
                selected.append(row)
        rows.close()
        result.truncated = (query.limit is None
                            and len(selected) == wanted)
        for row in selected[query.offset:query.offset + limit]:
            values = [row.get(name) for name in query.fields]
            result.rows.append([None if value is MISSING else value
                                for value in values])
    return result


def execute_delete(manager, query, codecs=('auto', 'auto'), cancel=None,
                   dry_run=False):
    """Delete whatever matches; ``dry_run`` only counts it."""
    stats = Result([], [])
    if query.where is None and query.table is not None:
        # The whole table: no need to read the records. The main table does
        # not come this way because it also holds the list of tables.
        with manager.read() if dry_run else manager.write() as txn:
            database = open_table(manager.env, txn, query.table)
            count = txn.stat(database)['entries']
            if not dry_run:
                clear_table(manager.env, txn, query.table)
        return count
    if dry_run:
        with manager.read() as txn:
            return sum(1 for _ in scan(manager.env, txn, query, codecs,
                                       stats, cancel))
    with manager.write() as txn:
        records = [(row.raw_key, row.raw_value) for row in scan(
            manager.env, txn, query, codecs, stats, cancel)]
        database = open_table(manager.env, txn, query.table)
        for record in records:
            txn.delete(*record, db=database)
    return len(records)
