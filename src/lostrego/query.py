"""SQL-like queries over LMDB tables.

Grammar::

    SELECT [DISTINCT] * | expression [AS name] [, ...]
        FROM table [[AS] name]
        [[LEFT] JOIN table [[AS] name] ON condition [...]]
        [WHERE condition]
        [GROUP BY expression [, ...]] [HAVING condition]
        [ORDER BY expression [ASC | DESC] [NULLS FIRST | LAST] [, ...]]
        [LIMIT n [OFFSET n]]
    DELETE FROM table [WHERE condition]
    UPDATE table SET value[.path] = expression [, ...] [WHERE condition]
    INSERT INTO table (key, value[.path] [, ...])
        VALUES (expression [, ...]) [, ...]
    EXPLAIN query

UPDATE and INSERT are run by :mod:`lostrego.changes`, EXPLAIN by
:mod:`lostrego.explaining` and the joins by :mod:`lostrego.joining`.

Fields: ``key``, ``value``, ``size`` (bytes in the value) and, if the value
is JSON, paths such as ``value.customer.name`` or ``value.lines.0.price``.
With joins, the name of the table goes before: ``people.key``.

Expressions: fields, literals, ``+ - * / %``, ``||`` to join texts,
functions, ``CAST(x AS type)`` and ``CASE WHEN ... THEN ... ELSE ... END``.
The names given with ``AS`` can be used in the rest of the query.

Aggregates: ``COUNT(*)``, ``COUNT``, ``SUM``, ``AVG``, ``MIN``, ``MAX`` and
``GROUP_CONCAT``, optionally with ``DISTINCT``.

Conditions: ``= != < <= > >=``, ``PREFIX``, ``CONTAINS``, ``LIKE``,
``ILIKE``, ``MATCHES`` (regular expression), ``BETWEEN x AND y``,
``IN (...)`` and ``IS [NOT] NULL``, combined with ``AND``, ``OR``, ``NOT``
and parentheses.

Literals: ``'text'``, ``12``, ``1.5``, ``true``, ``false``, ``null`` and
``X'00ff'`` for bytes. The main table is called ``@main``. Names with
special characters go in double quotes.

Comments: ``-- to the end of the line`` and ``/* ... */``, which may span
several lines but not be nested.

Conditions on ``key`` joined with ``AND`` narrow the scan, and so does a choice
of keys with ``IN`` or ``OR``; anything else requires reading the whole table,
because LMDB has no other indexes. ``COUNT(*)`` alone reads no records, and
``ORDER BY key`` stops as soon as it has enough of them.
"""

import heapq
import json
import math
import re
import time
from contextlib import closing
from dataclasses import dataclass, field
from typing import NamedTuple

from .core import (
    INT_CODECS,
    MAIN_LABEL,
    NATIVE_SUFFIX,
    CancelledError,
    after_prefix,
    available_codecs,
    clear_table,
    decode,
    encode,
    is_subdb,
    open_table,
    table_flags,
)
from .expressions import (
    AGGREGATES,
    CASTS,
    COMPARISONS,
    FUNCTIONS,
    MISSING,
    SWAPPED,
    GroupRow,
    Node,
    QueryError,
    bind,
    compute,
    evaluate,
    find,
    group_rows,
    literal,
    sort_key,
)
from .formats import (
    FORMATS,
    ORDERS,
    SIGNED_CODECS,
    TIME_CODECS,
    is_read_only,
)
from .joining import FIELDS, Join, Joiner, Source, lookup, make_context

DEFAULT_QUERY_LIMIT = 1000

TOKEN_RE = re.compile(r'''
    (?P<space>\s+|--[^\r\n]*|/\*(?s:.*?)\*/)
  | (?P<blob>[xX]'[0-9a-fA-F]*')
  | (?P<string>'(?:[^']|'')*')
  | (?P<quoted>"[^"]+")
  | (?P<number>-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?(?![\w.]))
  | (?P<name>@?[^\W\d](?:[\w.]|-(?!-))*)
  | (?P<op><=|>=|!=|<>|\|\||/(?!\*)|[=<>(),*;+%-])
''', re.VERBOSE)

# Words that cannot be a table name unless quoted.
RESERVED = {
    'select', 'from', 'where', 'order', 'by', 'limit', 'offset', 'and', 'or',
    'not', 'in', 'is', 'null', 'true', 'false', 'between', 'prefix',
    'contains', 'like', 'ilike', 'matches', 'asc', 'desc', 'delete',
}
KEYWORDS = RESERVED | {
    'as', 'distinct', 'group', 'having', 'case', 'when', 'then', 'else',
    'end',
}
# Only special after a table, so they are valid names anywhere else.
JOIN_WORDS = {'join', 'inner', 'left', 'outer', 'on'}
OTHER_JOINS = {'right', 'full', 'cross', 'natural'}


@dataclass
class Token:
    """Lexical token."""

    kind: str
    value: object
    position: int
    text: str = ''

    def is_value(self):
        """Tell whether an operand ends here, so a hyphen is a minus."""
        return (self.kind in ('name', 'quoted', 'number', 'string')
                or (self.kind, self.value) in (('op', ')'),
                                               ('keyword', 'end')))


@dataclass
class Column:
    """Column of the result."""

    label: str
    node: Node
    name: str | None = None  # As WHERE has to call it, if it can.


@dataclass
class Order:
    """Sort criterion."""

    node: Node
    descending: bool = False
    nulls_first: bool | None = None  # ``None``: null is the lowest value.


@dataclass
class Query:
    """Parsed query.

    If it is ``grouped``, the columns, ``having`` and the order refer to the
    positions of ``group + aggregates`` in each group.
    """

    action: str
    table: str | None = None
    name: str = ''  # Of the table in the query.
    joins: list = field(default_factory=list)
    columns: list = field(default_factory=list)
    where: Node | None = None
    distinct: bool = False
    grouped: bool = False
    group: list = field(default_factory=list)
    aggregates: list = field(default_factory=list)
    having: Node | None = None
    order: list = field(default_factory=list)
    limit: int | None = None
    offset: int = 0
    targets: list = field(default_factory=list)  # Fields that are written.
    rows: list = field(default_factory=list)  # Expressions for the targets.
    explained: object = None  # Query that EXPLAIN is about.


class Stored(NamedTuple):
    """Bytes of a key or a value, and how the query reads them."""

    raw: bytes
    codec: str
    integer: bool  # If the table declares it as a native integer.


@dataclass
class Result:
    """Result of a query."""

    columns: list
    rows: list
    scanned: int = 0
    ranged: bool = False
    counted: bool = False  # Without reading the records.
    truncated: bool = False
    names: list = field(default_factory=list)  # Of the columns, in a WHERE.
    # For each row, the ``Stored`` of the columns that are a whole key or
    # value, and ``None`` for the others.
    stored: list = field(default_factory=list)
    uses: list = field(default_factory=list)  # ``ValueUse`` of each table.

    def without_fields(self):
        """Tables where the query looks for fields in values that have none.

        Their format is probably not the right one.

        Returns:
            A list of tuples with the name of each table and its format.
        """
        found = {(use.table, use.codec) for use in self.uses if use.found}
        return [pair for pair in dict.fromkeys(
            (use.table, use.codec) for use in self.uses if use.searched)
                if pair not in found]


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
        if (kind == 'number' and value[0] == '-' and tokens
                and tokens[-1].is_value()):
            # In "a -1" the hyphen is a subtraction, not a sign.
            tokens.append(Token('op', '-', position, '-'))
            position += 1
            continue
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
            tokens.append(Token(kind, value, position, match.group()))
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
        self.aliases = {}
        self.names = []  # Of the tables, in order.
        # In ORDER BY a name given with AS hides a field called the same.
        self.alias_first = False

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
        if self.accept_word('explain'):
            query = self.parse()
            if query.action == 'explain':
                raise QueryError('EXPLAIN cannot explain itself')
            return Query('explain', query.table, explained=query)
        if self.accept('delete'):
            query = Query('delete')
            self.expect('from')
            query.table = self.table()
            query.where = self.where()
        elif self.accept_word('update'):
            query = self.update()
        elif self.accept_word('insert'):
            query = self.insert()
        else:
            self.expect('select')
            query = self.select()
        if self.token.kind != 'end':
            self.fail('unexpected text')
        if query.action == 'select':
            self.resolve_groups(query)
        return query

    def select(self):
        """Parse what follows SELECT."""
        query = Query('select')
        # The tables go first, to know what the names before them are.
        start, end = self.index, None
        while self.token.kind != 'end' and not self.accept('from'):
            self.index += 1
        if self.token.kind != 'end':
            self.tables(query)
            end = self.index
        self.index = start
        query.distinct = self.accept('distinct') is not None
        query.columns = self.column()
        while self.accept(','):
            query.columns += self.column()
        self.expect('from')
        if end is None:
            self.fail('expected a table name')
        self.index = end
        query.where = self.where()
        if self.accept('group'):
            self.expect('by')
            query.group = self.items(
                lambda: self.positional(query.columns))
        if self.accept('having'):
            query.grouped = True
            query.having = self.condition()
        if self.accept('order'):
            self.expect('by')
            self.alias_first = True
            query.order = self.items(lambda: self.order(query.columns))
        if self.accept('limit'):
            query.limit = self.integer()
            if self.accept('offset'):
                query.offset = self.integer()
        return query

    def tables(self, query):
        """Parse what follows FROM: a table and those joined to it."""
        query.table = self.table()
        start, explicit = self.index, self.token.value == 'as'
        query.name = self.table_name(query.table)
        self.names, end = [query.name], self.index
        while kind := self.join_kind():
            table = self.table()
            self.names.append(self.table_name(table))
            self.check_names()
            self.expect_word('on')
            first = self.index
            on = self.condition()
            if any(find(on, 'aggregate')):
                raise QueryError('ON cannot use functions such as COUNT or '
                                 'MAX')
            key, name = lookup(on, self.names), self.names[-1]
            if key is None:
                raise QueryError(
                    f'ON needs {name}.key = something of the tables before '
                    'it: only the key can be searched without reading the '
                    'whole table')
            query.joins.append(Join(name, table, on, key, kind == 'left',
                                    self.source(first, self.index)))
        if not query.joins and end > start and not explicit:
            self.index = start  # It may be a keyword with a typo.
            self.fail('unexpected text; a name for the table needs AS')

    def join_kind(self):
        """Consume the words that announce a join."""
        token = self.token
        if token.kind == 'name' and token.value.lower() in OTHER_JOINS:
            raise QueryError('The joins available are JOIN and LEFT JOIN')
        kind = None
        if self.accept_word('left'):
            kind = 'left'
            self.accept_word('outer')
        elif self.accept_word('inner'):
            kind = 'inner'
        elif self.accept_word('join'):
            return 'inner'
        if kind:
            self.expect_word('join')
        return kind

    def table_name(self, table):
        """Name of a table in the query: the one given, or its own."""
        given, token = self.accept('as'), self.token
        special = (token.kind == 'name'
                   and token.value.lower() in JOIN_WORDS | OTHER_JOINS)
        if token.kind not in ('name', 'quoted') or special:
            if given:
                self.fail('expected a name after AS')
            return MAIN_LABEL if table is None else table
        if '.' in token.value or token.value in FIELDS:
            raise QueryError(f'"{token.value}" cannot be the name of a table '
                             'in the query')
        self.index += 1
        return token.value

    def check_names(self):
        """Require that the names of the joined tables tell them apart."""
        for name in self.names:
            if self.names.count(name) > 1:
                raise QueryError(f'There are two tables called "{name}"; '
                                 'name them with AS')
            if '.' in name or name in FIELDS:
                raise QueryError(f'Give the table "{name}" another name with '
                                 'AS')

    def update(self):
        """Parse what follows UPDATE."""
        query = Query('update', self.table())
        self.expect_word('set')

        def assignment():
            target = self.target()
            self.expect('=')
            return target, self.plain_expression()

        targets, nodes = zip(*self.items(assignment))
        query.targets, query.rows = list(targets), [list(nodes)]
        if 'key' in targets:
            raise QueryError('UPDATE cannot change the key')
        self.check_targets(query.targets)
        query.where = self.where()
        return query

    def insert(self):
        """Parse what follows INSERT."""
        self.expect_word('into')
        query = Query('insert', self.table())

        def parenthesized(parse_item):
            self.expect('(')
            items = self.items(parse_item)
            self.expect(')')
            return items

        query.targets = parenthesized(self.target)
        self.check_targets(query.targets)
        if 'key' not in query.targets or len(query.targets) < 2:
            raise QueryError('INSERT needs the key and the value')
        self.expect_word('values')
        query.rows = self.items(
            lambda: parenthesized(self.plain_expression))
        for nodes in query.rows:
            if len(nodes) != len(query.targets):
                raise QueryError(f'There are {len(query.targets)} fields but '
                                 f'{len(nodes)} values')
            if any(any(find(node, 'field')) for node in nodes):
                raise QueryError('VALUES cannot use fields; text goes in '
                                 'single quotes')
        return query

    def target(self):
        """Field that is written."""
        token = self.token
        if token.kind not in ('name', 'quoted') or not (
                token.value in ('key', 'value')
                or token.value.startswith('value.')
                and all(token.value.split('.'))):
            self.fail('expected key, value or value.path')
        self.index += 1
        return token.value

    @staticmethod
    def check_targets(targets):
        """Reject a field written twice, alone or as part of another."""
        for index, target in enumerate(targets):
            for other in targets[index + 1:]:
                if f'{target}.'.startswith(f'{other}.') or (
                        f'{other}.'.startswith(f'{target}.')):
                    raise QueryError(f'{target} and {other} cannot be '
                                     'written at the same time')

    def plain_expression(self):
        """Expression on a single record."""
        node = self.expression()
        if any(find(node, 'aggregate')):
            raise QueryError('Functions such as COUNT or MAX can only be '
                             'used in SELECT')
        return node

    def items(self, parse_item):
        """One or more items separated by commas."""
        items = [parse_item()]
        while self.accept(','):
            items.append(parse_item())
        return items

    def where(self):
        """Optional WHERE condition."""
        if not self.accept('where'):
            return None
        node = self.condition()
        if any(find(node, 'aggregate')):
            raise QueryError('WHERE cannot use functions such as COUNT or '
                             'MAX; use HAVING')
        return node

    def column(self):
        """Column of the result; an asterisk is two for each table."""
        token, following = self.token, self.tokens[self.index + 1:][:1]
        chosen = None
        if self.accept('*'):
            chosen = range(len(self.names))
        elif (token.kind in ('name', 'quoted') and token.value[-1] == '.'
                and token.value[:-1] in self.names
                and following[0].text == '*'):
            self.index += 2
            chosen = [self.names.index(token.value[:-1])]
        if chosen is not None:
            nodes = [self.field(index, name) for index in chosen
                     for name in ('key', 'value')]
            return [Column(self.label(node), node, f'"{self.label(node)}"')
                    for node in nodes]
        start = self.index
        node = self.expression()
        label = (self.label(node) if node.kind == 'field'
                 else self.source(start, self.index))
        if node == Node('aggregate', 'count', value=False):
            label = 'count'
        name = f'"{label}"' if node.kind == 'field' else label
        if self.accept('as'):
            label = self.alias()
            self.aliases[label] = node
            # WHERE prefers the fields to the names given with AS.
            if label not in FIELDS and not label.startswith('value.'):
                name = f'"{label}"'
        if any(find(node, 'aggregate')):
            name = None
        return [Column(label, node, name)]

    def field(self, index, name):
        """Node of a field of one of the tables.

        Those of the first one are called as if it were alone.
        """
        return Node('field', f'{self.names[index]}.{name}' if index
                    else name)

    def label(self, node):
        """Name of the column of a field."""
        if len(self.names) > 1 and node.name.partition('.')[0] in FIELDS:
            return f'{self.names[0]}.{node.name}'
        return node.name

    def qualified(self, text):
        """Field with the name of its table before, or ``None``."""
        for index, name in enumerate(self.names):
            rest = text.removeprefix(f'{name}.')
            if rest != text and name not in FIELDS and (
                    rest in FIELDS or rest.startswith('value.')):
                return self.field(index, rest)
        return None

    def source(self, start, end):
        """Text of some tokens, without comments or line breaks."""
        text, position = '', self.tokens[start].position
        for token in self.tokens[start:end]:
            text += ' ' * (token.position > position) + token.text
            position = token.position + len(token.text)
        return text

    def alias(self):
        """Name given with AS."""
        token = self.token
        if token.kind == 'keyword':
            raise QueryError(f'Put the name "{token.text}" in double quotes')
        if not isinstance(token.value, str) or token.kind == 'op':
            self.fail('expected a name after AS')
        if token.value in self.aliases:
            raise QueryError(f'The name "{token.value}" is used twice')
        self.index += 1
        return token.value

    def positional(self, columns):
        """Expression, or number of a column of the result."""
        node = self.expression()
        if node.kind != 'literal':
            return node
        if not (type(node.value) is int
                and 1 <= node.value <= len(columns)):
            raise QueryError('GROUP BY and ORDER BY need a field, a name '
                             'given with AS or the number of a column; '
                             'names with spaces go in double quotes')
        return columns[node.value - 1].node

    def order(self, columns):
        """Sort criterion."""
        order = Order(self.positional(columns))
        order.descending = self.accept('asc', 'desc') == 'desc'
        if self.accept_word('nulls'):
            order.nulls_first = self.accept_word('first')
            if not order.nulls_first and not self.accept_word('last'):
                self.fail('expected FIRST or LAST')
        return order

    def accept_word(self, word):
        """Consume a word that is only special here."""
        token = self.token
        found = token.kind == 'name' and token.value.lower() == word
        self.index += found
        return found

    def expect_word(self, word):
        """Require a word that is only special here."""
        if not self.accept_word(word):
            self.fail(f'expected {word.upper()}')

    @staticmethod
    def resolve_groups(query):
        """Find the aggregates and refer the rest of the query to them."""
        if any(any(find(node, 'aggregate')) for node in query.group):
            raise QueryError('GROUP BY cannot use functions such as COUNT '
                             'or MAX')
        nodes = [item.node for item in query.columns + query.order]
        nodes += [query.having] if query.having else []
        query.aggregates = list(dict.fromkeys(
            found for node in nodes for found in find(node, 'aggregate')))
        if not (query.grouped or query.group or query.aggregates):
            return
        query.grouped = True
        slots = query.group + query.aggregates
        for item in query.columns + query.order:
            item.node = bind(item.node, slots)
        if query.having:
            query.having = bind(query.having, slots)

    def table(self):
        """Table name; ``None`` is the main one."""
        token = self.token
        if token.kind not in ('name', 'quoted', 'keyword'):
            self.fail('expected a table name')
        self.index += 1
        if token.kind == 'name' and token.value == MAIN_LABEL:
            return None
        if token.kind == 'keyword':
            if token.value in RESERVED:
                raise QueryError(f'Put the table "{token.value}" in double '
                                 'quotes')
            return token.text
        return token.value

    def integer(self):
        """Non-negative integer."""
        token = self.token
        if not isinstance(token.value, int) or token.value < 0:
            self.fail('expected an integer')
        self.index += 1
        return token.value

    # -- Expressions -------------------------------------------------------

    def operation(self, operators, operand):
        """Operands joined by operators of the same precedence."""
        node = operand()
        while operator := self.accept(*operators):
            node = Node('call', operator, (node, operand()))
        return node

    def expression(self):
        """Any expression: joined texts, sums, products, in that order."""
        return self.operation(('||',), self.sum)

    def sum(self):
        """Additions and subtractions."""
        return self.operation(('+', '-'), self.product)

    def product(self):
        """Multiplications, divisions and remainders."""
        return self.operation(('*', '/', '%'), self.operand)

    def operand(self):
        """Literal, field, function, CASE or parentheses."""
        token = self.token
        if self.accept('-'):
            node = self.operand()
            if node.kind == 'literal' and type(node.value) in (int, float):
                return literal(-node.value)
            return Node('call', '-', (literal(0), node))
        if self.accept('('):
            node = self.expression()
            self.expect(')')
            return node
        if self.accept('case'):
            return self.case()
        if token.kind in ('string', 'number'):
            self.index += 1
            return literal(token.value)
        word = self.accept('true', 'false', 'null')
        if word:
            return literal({'true': True, 'false': False,
                            'null': None}[word])
        if token.kind not in ('name', 'quoted'):
            self.fail('expected a field or a value')
        if token.kind == 'name' and self.tokens[self.index + 1].text == '(':
            return self.function()
        return self.name()

    def name(self):
        """Field, or name given with AS."""
        token, following = self.token, self.tokens[self.index + 1]
        text, size = token.value, 1
        if (token.kind == 'name' and text[-1] == '.'
                and following.kind == 'quoted'
                and following.position == token.position + len(token.text)):
            text, size = text + following.value, 2  # o."value.a b"
        is_field = text in FIELDS or text.startswith('value.')
        node = None
        if not is_field:
            node = self.named(text)
        elif self.alias_first:
            node = self.aliases.get(text)
        if node is None:
            node = self.qualified(text)
        if node is None and not is_field:
            node = self.inside_alias(text)
        if node is None:
            joined = len(self.names) > 1
            if is_field and joined:
                raise QueryError(
                    f'"{text}" is in several tables; write '
                    + ' or '.join(f'{name}.{text}' for name in self.names))
            if not is_field:
                self.fail(('the tables are ' + ', '.join(self.names)
                           + f', and their fields {self.names[0]}.key, '
                           f'{self.names[0]}.value.path…' if joined else
                           'fields are key, value, size or value.path')
                          + ', and text goes in single quotes')
            node = Node('field', text)
        self.index += size
        return node

    def named(self, text):
        """Expression with a name given with AS, or ``None``."""
        return self.aliases.get(text) or next(
            (node for name, node in self.aliases.items()
             if name.lower() == text.lower()), None)

    def inside_alias(self, text):
        """Field inside a value that has a name given with AS, or ``None``."""
        tables = [name.lower() for name in self.names]
        # The names may have dots, so the longest one goes first.
        for dot in reversed([*re.finditer(r'\.', text)]):
            alias, rest = text[:dot.start()], text[dot.end():]
            node = self.named(alias)
            if node is None or not rest or not self.is_value(node):
                continue
            if alias.lower() in tables and (
                    rest in FIELDS or rest.startswith('value.')):
                continue  # Rather the field of a table, in another case.
            return Node('field', f'{node.name}.{rest}')
        return None

    def is_value(self, node):
        """Tell whether a node is a whole value or something inside one."""
        return node.kind == 'field' and any(
            f'{node.name}.'.startswith(f'{table}value.')
            for table in ('', *(f'{name}.' for name in self.names[1:])))

    def function(self):
        """Function call."""
        name = self.token.value.lower()
        if name not in (*FUNCTIONS, *AGGREGATES, 'cast', 'now'):
            self.fail('unknown function')
        self.index += 2
        if name == 'cast':
            return self.cast()
        if name in AGGREGATES:
            return self.aggregate(name)
        arguments = []
        if not self.accept(')'):
            arguments = self.items(self.expression)
            self.expect(')')
        if name == 'now':
            least, most = 0, 0
        else:
            least, most, _ = FUNCTIONS[name]
        if len(arguments) < least or (most is not None
                                      and len(arguments) > most):
            raise QueryError(f'Wrong number of arguments in {name.upper()}')
        if name == 'now':
            # Fixed here, so that every row sees the same time.
            return literal(int(time.time()))
        return Node('call', name, tuple(arguments))

    def cast(self):
        """Type conversion."""
        node = self.expression()
        self.expect('as')
        name = str(self.token.value).lower()
        if self.token.kind != 'name' or name not in CASTS:
            self.fail('types are INTEGER, REAL and TEXT')
        self.index += 1
        self.expect(')')
        return Node('call', f'cast {name}', (node,))

    def aggregate(self, name):
        """Function that summarizes several rows."""
        if name == 'count' and self.accept('*'):
            self.expect(')')
            return Node('aggregate', name, value=False)
        distinct = self.accept('distinct') is not None
        arguments = [self.expression()]
        if any(find(arguments[0], 'aggregate')):
            raise QueryError(f'{name.upper()} cannot contain another '
                             'function of its kind')
        if name == 'group_concat' and self.accept(','):
            arguments.append(literal(self.text()))
        self.expect(')')
        return Node('aggregate', name, tuple(arguments), distinct)

    def case(self):
        """Conditions and results; an odd number of nodes ends in ELSE."""
        branches = []
        while self.accept('when'):
            branches.append(self.condition())
            self.expect('then')
            branches.append(self.expression())
        if not branches:
            self.fail('expected WHEN')
        if self.accept('else'):
            branches.append(self.expression())
        self.expect('end')
        return Node('case', arguments=tuple(branches))

    def text(self):
        """Text literal."""
        token = self.token
        if token.kind != 'string' or not isinstance(token.value, str):
            raise QueryError('That operator needs a text in single quotes')
        self.index += 1
        return token.value

    # -- Conditions --------------------------------------------------------

    def condition(self):
        """Conditions joined with OR."""
        operands = [self.conjunction()]
        while self.accept('or'):
            operands.append(self.conjunction())
        return operands[0] if len(operands) == 1 else Node(
            'or', arguments=tuple(operands))

    def conjunction(self):
        """Conditions joined with AND."""
        operands = [self.factor()]
        while self.accept('and'):
            operands.append(self.factor())
        return operands[0] if len(operands) == 1 else Node(
            'and', arguments=tuple(operands))

    def factor(self):
        """Negation, parentheses or simple condition."""
        if self.accept('not'):
            return Node('not', arguments=(self.factor(),))
        if self.encloses_condition():
            self.expect('(')
            inner = self.condition()
            self.expect(')')
            return inner
        return self.predicate()

    def encloses_condition(self):
        """Tell the parentheses of a condition from those of an expression.

        After the latter there is always an operator.
        """
        depth = 0
        for index in range(self.index, len(self.tokens)):
            token = self.tokens[index]
            if token.kind == 'op':
                depth += (token.value == '(') - (token.value == ')')
            if not depth:
                break
        if index == self.index:
            return False
        after = self.tokens[min(index + 1, len(self.tokens) - 1)]
        if after.kind == 'op':
            return after.value in (')', ',')
        return after.kind != 'keyword' or after.value not in (
            'is', 'not', 'in', 'between', 'like', 'ilike', 'matches',
            'prefix', 'contains')

    def predicate(self):
        """Simple condition on an expression."""
        subject = self.expression()
        if self.accept('is'):
            negated = self.accept('not')
            self.expect('null')
            node = Node('null', arguments=(subject,))
            return Node('not', arguments=(node,)) if negated else node
        if self.accept('not'):
            return Node('not', arguments=(self.comparison(subject),))
        return self.comparison(subject)

    def comparison(self, subject):
        """Operator and arguments of a simple condition."""
        operator = self.accept(*COMPARISONS)
        if operator:
            other = self.expression()
            if subject.kind == 'literal' and other.kind != 'literal':
                return Node(SWAPPED[operator], arguments=(other, subject))
            return Node(operator, arguments=(subject, other))
        if self.accept('between'):
            lower = Node('>=', arguments=(subject, self.expression()))
            self.expect('and')
            return Node('and', arguments=(
                lower, Node('<=', arguments=(subject, self.expression()))))
        if self.accept('in'):
            self.expect('(')
            values = self.items(self.expression)
            self.expect(')')
            return Node('or', arguments=tuple(
                Node('=', arguments=(subject, value)) for value in values))
        operator = self.accept('like', 'ilike', 'matches')
        if operator:
            pattern = self.text()
            return Node('regex', operator, (subject, literal(pattern)),
                        compile_pattern(operator, pattern))
        operator = self.accept('prefix', 'contains')
        if operator:
            return Node(operator, arguments=(subject, literal(self.text())))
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


def find_condition(name, value, stored=None):
    """Condition that finds a value, or ``None`` if there is none.

    It only has characters that are not lost on copying and pasting it.

    Args:
        name: The field, as it is written in a query.
        value: Its value in a result.
        stored: Its ``Stored`` bytes, if it is a whole key or value.
    """
    if value is None:
        return f'{name} IS NULL'
    if isinstance(value, bool):
        return f'{name} = {str(value).lower()}'
    if isinstance(value, int) or (isinstance(value, float)
                                  and math.isfinite(value)):
        return f'{name} = {value!r}'
    if isinstance(value, str) and value.isprintable():
        return f'{name} = ' + quote(value)
    if stored or isinstance(value, bytes):
        return f"{name} = X'{(stored.raw if stored else value).hex()}'"
    if isinstance(value, float):
        return None  # Infinite or not a number, which cannot be written.
    if not isinstance(value, str):
        value = json.dumps(value, ensure_ascii=False)
    pattern = ''.join(map(escape_character, value))
    return f'{name} MATCHES ' + quote(rf'\A{pattern}\Z')


def quote(text):
    """Literal of a text."""
    return "'" + text.replace("'", "''") + "'"


def escape_character(character):
    """Character in a regular expression, by its number if it is not seen."""
    if character in r'\.^$*+?{}[]|()':
        return '\\' + character
    if character.isprintable():
        return character
    code = ord(character)
    return (f'\\x{code:02x}' if code < 0x100 else f'\\u{code:04x}'
            if code < 0x10000 else f'\\U{code:08x}')


def parse(text):
    """Parse a query."""
    return Parser(text).parse()


# Key that is surely a text for ``auto`` and ``utf-8``, without decoding it.
# Beginning of a date as it is shown.
SHOWN_TIME_RE = re.compile(r'[0-9]{4}-[0-9]{2}-[0-9]{2}( [0-9]{2}:[0-9]{2}'
                           r'(:[0-9]{2}(\.[0-9]{1,6})?)?)?')
TEXT_KEY_RE = re.compile(
    rb'[^\x00-\x08\x0b\x0c\x0e-\x1f\x80-\xff\[{]'
    rb'[^\x00-\x08\x0b\x0c\x0e-\x1f\x80-\xff]*')


class Row:
    """Record that is decoded only when needed.

    The value may be a ``memoryview`` over the database, so that it is not
    even read from disk if the query does not use it.
    """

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
        key_codec, value_codec, flags, use = self.context
        if name == 'key':
            return decode(self.raw_key, key_codec, flags['integerkey'])
        if name == 'value':
            return decode(bytes(self.raw_value), value_codec,
                          flags['integerdup'])
        if name == 'size':
            return len(self.raw_value)
        value = self.get('value')
        use.searched = True
        if isinstance(value, (dict, list)):
            use.found = True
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
        if name == 'key':
            return self.raw_key
        return bytes(self.raw_value) if name == 'value' else None

    def stored(self, name):
        """Return a whole key or value as ``Stored``; ``None`` if other."""
        if name not in ('key', 'value'):
            return None
        key_codec, value_codec, flags, _ = self.context
        value, is_key = self.get(name), name == 'key'
        # If it could not be decoded, it is already the original bytes.
        raw = value if isinstance(value, bytes) else bytes(self.raw(name))
        return Stored(raw, key_codec if is_key else value_codec,
                      flags['integerkey' if is_key else 'integerdup'])


def byte_order(codec, flags):
    """Tell whether the table sorts the numbers of a format as such."""
    return codec.endswith(NATIVE_SUFFIX if flags['integerkey'] else 'be')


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
            # Texts are compared as such, so only those written as they are
            # shown are in the same order as the bytes.
            if codec == 'uuid' and not flags['integerkey']:
                raw = encode(literal, codec)
                return raw if decode(raw, codec) == literal else None
            if (codec in TIME_CODECS and byte_order(codec, flags)
                    and SHOWN_TIME_RE.fullmatch(literal)):
                return encode(literal, codec)
            return None
        if (isinstance(literal, int) and not isinstance(literal, bool)
                and (codec in INT_CODECS or codec in SIGNED_CODECS)):
            # Only valid if byte order matches numeric order.
            return (encode(str(literal), codec) if byte_order(codec, flags)
                    else None)
    except ValueError:
        pass
    return None


def is_signed(literal, codec):
    """Tell whether a literal is compared with numbers that have a sign."""
    return not isinstance(literal, bytes) and (
        codec in SIGNED_CODECS or codec in TIME_CODECS)


def signed_range(node, codec, flags):
    """Key bounds for the formats with sign, dates among them.

    The table puts the negative numbers after the others, so there is only a
    range if the conditions exclude one of the two groups.
    """
    lower = upper = None
    pending = [node] if node else []
    while pending:
        item = pending.pop()
        if item.kind == 'and':
            pending += item.arguments
        if (item.kind not in ('<', '<=', '>', '>=')
                or item.arguments[0] != Node('field', 'key')
                or item.arguments[1].kind != 'literal'
                or not is_signed(item.arguments[1].value, codec)):
            continue
        raw = encode_bound(item.arguments[1].value, codec, flags)
        if raw is None:
            continue
        order = ORDERS[codec[-2:]]
        bound, size = int.from_bytes(raw, order, signed=True), len(raw)
        if item.kind[0] == '>':
            lower = bound if lower is None else max(lower, bound)
        else:
            if item.kind == '<':  # So that "< 0" only has negatives.
                bound = max(bound - 1, -2 ** (size * 8 - 1))
            upper = bound if upper is None else min(upper, bound)
    if lower is not None and lower >= 0:
        upper = 2 ** (size * 8 - 1) - 1 if upper is None else upper
    elif upper is not None and upper < 0:
        lower = -2 ** (size * 8 - 1) if lower is None else lower
    else:
        return KeyRange()
    return KeyRange(*(bound.to_bytes(size, order, signed=True)
                      for bound in (lower, upper)))


def key_range(node, codec, flags):
    """Derive the key bounds from the conditions joined with AND."""
    limits = KeyRange()
    if node is None:
        return limits
    for item in node.arguments if node.kind == 'and' else [node]:
        if item.kind == 'and':
            inner = key_range(item, codec, flags)
            merge_range(limits, inner, flags)
            continue
        if (len(item.arguments) != 2
                or item.arguments[0] != Node('field', 'key')
                or item.arguments[1].kind != 'literal'):
            continue
        inner, argument = KeyRange(), item.arguments[1].value
        if item.kind in ('=', '<', '<=', '>', '>='):
            bound = (None if item.kind != '=' and is_signed(argument, codec)
                     else encode_bound(argument, codec, flags))
            if item.kind in ('=', '>', '>='):
                inner.lower = bound
            if item.kind in ('=', '<', '<='):
                inner.upper = bound
        elif isinstance(argument, str) and codec in FORMATS:
            pass  # The beginning of the text is not that of the bytes.
        elif item.kind == 'prefix':
            inner.prefix = encode_bound(argument, codec, flags) or b''
        elif item.kind == 'regex' and item.name == 'like':
            start = re.split('[%_]', argument)[0]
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


def key_points(node, codec, flags):
    """Only keys that can satisfy a condition, or ``None`` if unknown."""
    if node.kind == '=':
        subject, other = node.arguments
        if subject != Node('field', 'key') or other.kind != 'literal':
            return None
        bound = encode_bound(other.value, codec, flags)
        return None if bound is None else {bound}
    if node.kind not in ('and', 'or'):
        return None
    choices = [key_points(argument, codec, flags)
               for argument in node.arguments]
    if node.kind == 'or':
        return None if None in choices else set().union(*choices)
    # The other conditions are checked on each record.
    return min((keys for keys in choices if keys is not None), key=len,
               default=None)


def records_at(cursor, keys):
    """Yield the records with some keys, all the values of each one."""
    for wanted in keys:
        found = cursor.set_range(wanted)
        while found and cursor.key() == wanted:
            yield wanted, cursor.value()
            found = cursor.next()


def records_between(cursor, limits, flags):
    """Yield the records in a range of keys."""
    start = max(limits.lower or b'', limits.prefix,
                key=lambda raw: order_key(raw, flags))
    upper = (None if limits.upper is None
             else order_key(limits.upper, flags))
    found = cursor.set_range(start) if start else cursor.first()
    while found:
        key = bytes(cursor.key())
        if upper is not None and order_key(key, flags) > upper:
            break
        if not key.startswith(limits.prefix):
            break
        yield key, cursor.value()
        found = cursor.next()


def records_backward(cursor, limits, flags):
    """Yield the records in a range of keys, from last to first."""
    end, included = after_prefix(limits.prefix), False
    if limits.upper is not None and (
            end is None or order_key(limits.upper, flags)
            < order_key(end, flags)):
        end, included = limits.upper, True
    if end is None or not cursor.set_range(end):
        found = cursor.last()
    else:
        found = (included and cursor.key() == end) or cursor.prev()
    lower = order_key(limits.lower or b'', flags)
    while found:
        key = bytes(cursor.key())
        if order_key(key, flags) < lower or not key.startswith(
                limits.prefix):
            break
        yield key, cursor.value()
        found = cursor.prev()


@dataclass
class Plan:
    """How the records of a query are reached."""

    database: object
    flags: dict
    codecs: tuple
    limits: KeyRange
    points: list | None
    joined: list = field(default_factory=list)  # As ``Source``.

    @property
    def narrowed(self):
        """Tell whether only a part of the table is read."""
        return bool(self.points or self.limits.lower or self.limits.prefix
                    or self.limits.upper is not None)

    def records(self, cursor, backward=False):
        """Yield the records in the order of the table, or the opposite."""
        if self.points:
            keys = reversed(self.points) if backward else self.points
            return records_at(cursor, keys)
        read = records_backward if backward else records_between
        return read(cursor, self.limits, self.flags)


def open_source(env, txn, name, codecs):
    """Open a table and find out how its keys are."""
    database = open_table(env, txn, name)
    flags, size = table_flags(database, txn), None
    key_codec, value_codec = codecs
    for codec in codecs:
        if codec not in available_codecs():
            # As if it were another one, a condition could find any record.
            raise QueryError(f'The format {codec} is not available')
    if flags['integerkey']:
        # All keys in an integerkey table have the same size.
        with txn.cursor(database) as cursor:
            size = len(cursor.key()) if cursor.first() else 8
        if key_codec == 'auto':
            key_codec = f'u{size * 8}-{NATIVE_SUFFIX}'
    return Source(database, flags, (key_codec, value_codec), size)


def make_plan(env, txn, query, codecs):
    """Decide which keys a query has to read."""
    source = open_source(env, txn, query.table, codecs)
    database, flags = source.database, source.flags
    key_codec, value_codec = source.codecs
    limits = key_range(query.where, key_codec, flags)
    merge_range(limits, signed_range(query.where, key_codec, flags), flags)
    points = query.where and key_points(query.where, key_codec, flags)
    joined = []
    for join in query.joins:
        joined.append(open_source(env, txn, join.table, join.codecs))
        if is_read_only(join.codecs[0]):
            # No key could be looked up, so nothing would ever be found.
            raise QueryError(f'The keys of {join.name} cannot be looked up: '
                             f'the format {join.codecs[0]} is only for '
                             'reading')
    return Plan(database, flags, (key_codec, value_codec), limits,
                points and sorted(points,
                                  key=lambda raw: order_key(raw, flags)),
                joined)


def scan(env, txn, query, codecs, stats, cancel=None, backward=False):
    """Yield the rows that satisfy the condition of ``query``."""
    plan = make_plan(env, txn, query, codecs)
    stats.ranged = plan.narrowed
    context = make_context(plan.codecs, plan.flags, query.table, stats)
    joiner = Joiner(env, txn, query, plan.joined, Row, stats, cancel)
    with txn.cursor(plan.database) as cursor, closing(joiner):
        for key, value in plan.records(cursor, backward):
            if cancel is not None and cancel.is_set():
                raise CancelledError('Query cancelled')
            if not (query.table is None and is_subdb(env, txn, key, value)):
                stats.scanned += 1
                row = Row(key, value, context)
                if query.joins:
                    yield from joiner.complete(row)
                elif query.where is None or evaluate(query.where, row):
                    yield row


class Descending:
    """Sort key that reverses the order."""

    __slots__ = ('key',)

    def __init__(self, key):
        self.key = key

    def __eq__(self, other):
        return self.key == other.key

    def __lt__(self, other):
        return other.key < self.key


def order_values(order, row):
    """Sort key of a row for ORDER BY."""
    keys = []
    for item in order:
        key = sort_key(compute(item.node, row))
        if item.nulls_first is not None:
            keys.append((key[0] == 0) != item.nulls_first)
        keys.append(Descending(key) if item.descending else key)
    return keys


def distinct_rows(rows, columns):
    """Yield the rows whose columns have not appeared before."""
    seen = set()
    for row in rows:
        key = tuple(sort_key(compute(column.node, row))
                    for column in columns)
        if key not in seen:
            seen.add(key)
            yield row


def only_counts(query):
    """Tell whether a query only asks for the number of records."""
    # The main table does not qualify: it also holds the list of tables.
    return (query.grouped and query.where is None and not query.group
            and query.table is not None and not query.joins
            and query.aggregates == [Node('aggregate', 'count',
                                          value=False)])


def count_rows(env, txn, query):
    """Yield the group of all the records, which LMDB keeps counted."""
    database = open_table(env, txn, query.table)
    row = GroupRow([txn.stat(database)['entries']])
    if query.having is None or evaluate(query.having, row):
        yield row


def only_text_keys(txn, plan, cancel):
    """Tell whether every key a query has to read is shown as a text."""
    def is_text(key):
        return (TEXT_KEY_RE.fullmatch(key) is not None
                or isinstance(decode(key, codec), str))

    codec, limits = plan.codecs[0], plan.limits
    if plan.points:
        return all(map(is_text, plan.points))
    with txn.cursor(plan.database) as cursor:
        start = max(limits.lower or b'', limits.prefix)
        if not (cursor.set_range(start) if start else cursor.first()):
            return True
        # Without the values, which makes it much faster.
        for key in map(bytes, cursor.iternext(values=False)):
            if cancel is not None and cancel.is_set():
                raise CancelledError('Query cancelled')
            if (limits.upper is not None and key > limits.upper
                    or not key.startswith(limits.prefix)):
                break
            if not is_text(key):
                return False
    return True


@dataclass
class TableOrder:
    """How to follow the order of the table for ``ORDER BY key``."""

    backward: bool
    texts: bool  # Only if the keys are texts, which has to be checked.


def table_order(txn, plan, query):
    """Tell how the order of the table can be that of ``ORDER BY``, if so.

    ``ORDER BY`` compares decoded keys: numbers, then texts, then bytes, then
    JSON. Each kind is in the order of the table, except JSON, but they may be
    mixed.
    """
    order = query.order
    if (not order or order[0].node != Node('field', 'key') or query.grouped
            or query.distinct):
        return None
    flags, codec, backward = plan.flags, plan.codecs[0], order[0].descending
    if flags['reverse_key'] or (
            flags['dupsort'] and (backward or len(order) > 1)):
        return None  # Repeated keys: the order of their values matters.
    if len(order) > 1 and any(source.flags['dupsort']
                              for source in plan.joined):
        return None  # A key gives several rows, to sort by the rest.
    texts = codec in ('auto', 'utf-8') and not flags['integerkey']
    if flags['integerkey']:
        with txn.cursor(plan.database) as cursor:
            size = len(cursor.key()) if cursor.first() else None
        if codec not in INT_CODECS or not codec.endswith(NATIVE_SUFFIX) or (
                size not in (None, INT_CODECS[codec][0])):
            return None
    elif not texts and codec != 'hex':
        return None
    return TableOrder(backward, texts)


def first_by_key(env, txn, query, codecs, result, cancel, wanted):
    """First rows of a query sorted by key, without reading the others.

    Return ``None`` if the order of the table is not that of ``ORDER BY``.
    """
    plan = make_plan(env, txn, query, codecs)
    order = table_order(txn, plan, query)
    if order is None:
        return None
    texts, backward = order.texts, order.backward
    if texts and backward and not only_text_keys(txn, plan, cancel):
        return None
    selected, mixed = [], False
    with closing(scan(env, txn, query, codecs, result, cancel,
                      backward)) as rows:
        while len(selected) < wanted:
            row = next(rows, None)
            if row is None:
                break
            if texts and not isinstance(row.get('key'), str):
                mixed = True  # It goes after all the texts.
            else:
                selected.append(row)
    if mixed and len(selected) < wanted:
        result.scanned = 0
        return None
    return selected


def select_rows(env, txn, query, codecs, result, cancel, wanted):
    """First rows of a query, up to ``wanted``."""
    with closing(scan(env, txn, query, codecs, result, cancel)) as rows:
        if only_counts(query):
            result.counted = True
            rows = count_rows(env, txn, query)
        elif query.grouped:
            rows = group_rows(rows, query.group, query.aggregates,
                              query.having)
        if query.distinct:
            rows = distinct_rows(rows, query.columns)
        if query.order:
            return heapq.nsmallest(
                wanted, rows, key=lambda row: order_values(query.order, row))
        selected = []
        while len(selected) < wanted:
            row = next(rows, None)
            if row is None:
                break
            selected.append(row)
        return selected


def execute(manager, query, codecs=('auto', 'auto'), cancel=None,
            default_limit=DEFAULT_QUERY_LIMIT):
    """Run a SELECT over a snapshot of the database."""
    if query.action != 'select':
        raise QueryError('Only SELECT returns rows')
    result = Result([column.label for column in query.columns], [],
                    names=[column.name for column in query.columns])
    limit = default_limit if query.limit is None else query.limit
    # One extra row tells whether the default limit truncates.
    wanted = query.offset + limit + (query.limit is None)
    large = any(map(manager.has_large_values, [
        query.table, *(join.table for join in query.joins)]))
    with manager.read(large) as txn:
        arguments = (manager.env, txn, query, codecs, result, cancel, wanted)
        selected = first_by_key(*arguments)
        if selected is None:
            selected = select_rows(*arguments)
        result.truncated = (query.limit is None
                            and len(selected) == wanted)
        for row in selected[query.offset:query.offset + limit]:
            values = [compute(column.node, row) for column in query.columns]
            result.rows.append([None if value is MISSING else value
                                for value in values])
            result.stored.append([
                row.stored(column.node.name) if column.node.kind == 'field'
                else None for column in query.columns])
    return result


def execute_delete(manager, query, codecs=('auto', 'auto'), cancel=None,
                   dry_run=False, stats=None):
    """Delete whatever matches; ``dry_run`` only counts it.

    What is read is noted in ``stats``, a :class:`Result`.
    """
    if query.action != 'delete':
        raise QueryError('It is not a DELETE')
    stats = stats or Result([], [])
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
        large = manager.has_large_values(query.table)
        with manager.read(large) as txn:
            return sum(1 for _ in scan(manager.env, txn, query, codecs,
                                       stats, cancel))
    with manager.write() as txn:
        records = [(row.raw_key, row.raw_value) for row in scan(
            manager.env, txn, query, codecs, stats, cancel)]
        database = open_table(manager.env, txn, query.table)
        for record in records:
            txn.delete(*record, db=database)
    return len(records)
