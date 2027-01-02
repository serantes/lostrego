"""Names suggested while a query is typed: tables, fields and syntax."""

import re
import time
from dataclasses import dataclass

import lmdb

from .core import (
    MAIN_LABEL,
    ManagerError,
    decode,
    is_subdb,
    open_table,
    table_flags,
)
from .expressions import AGGREGATES, FUNCTIONS
from .joining import FIELDS
from .query import (
    JOIN_WORDS,
    KEYWORDS,
    OTHER_JOINS,
    RESERVED,
    TOKEN_RE,
    Token,
)

SAMPLE_RECORDS = 300  # From each end of the table.
SAMPLE_SECONDS = 0.2  # For each end of the table.
MAX_DEPTH = 12
MAX_MEMBERS = 500
MAX_ELEMENTS = 10
NAME_RE = re.compile(r'@?[^\W\d](?:[\w.]|-(?!-))*')
SYNTAX = [
    *(f'{name.upper()}(' for name in sorted(
        {*FUNCTIONS, *AGGREGATES, 'cast', 'now'})),
    'GROUP BY', 'ORDER BY', 'NULLS FIRST', 'NULLS LAST',
    *(word.upper() for word in sorted(KEYWORDS - {'by', 'group', 'order'})),
]
# Words that only make sense in some queries, given the first one.
OWN_WORDS = {'select': ['JOIN', 'LEFT JOIN', 'ON'], 'update': ['SET'],
             'insert': ['VALUES']}


@dataclass
class Suggestion:
    """Name offered to the user and text that would be written."""

    label: str
    text: str
    has_members: bool = False

    def completes(self, word):
        """Tell whether ``word`` already is this suggestion."""
        return self.text.strip('"').lower() == word.lower()


# -- Fields of a table -----------------------------------------------------

def add_members(members, value, depth=0):
    """Add to a tree of names those inside a JSON value."""
    if depth >= MAX_DEPTH:
        return
    if isinstance(value, dict):
        items = value.items()
    elif isinstance(value, list):
        items = ((str(index), item) for index, item
                 in enumerate(value[:MAX_ELEMENTS]))
    else:
        return
    for name, item in items:
        # A path cannot express these names.
        if not name or '.' in name or '"' in name:
            continue
        if name in members or len(members) < MAX_MEMBERS:
            add_members(members.setdefault(name, {}), item, depth + 1)


def sample_fields(manager, table, codec='auto'):
    """Names in the JSON values of a table, as a tree of dictionaries.

    Only the records at both ends of the table are read, so that it is quick
    whatever its size.
    """
    members = {}
    try:
        with manager.read() as txn:
            database = open_table(manager.env, txn, table)
            integer = table_flags(database, txn)['integerdup']
            with txn.cursor(database) as cursor:
                for start, advance in ((cursor.first, cursor.next),
                                       (cursor.last, cursor.prev)):
                    deadline = time.monotonic() + SAMPLE_SECONDS
                    found = start()
                    for _ in range(SAMPLE_RECORDS):
                        if not found or time.monotonic() > deadline:
                            break
                        key, value = cursor.item()
                        if table is not None or not is_subdb(
                                manager.env, txn, key, value):
                            add_members(members,
                                        decode(value, codec, integer))
                        found = advance()
    except (ManagerError, lmdb.Error):
        pass  # The table may have just been dropped.
    return members


# -- Position in the query -------------------------------------------------

def read_tokens(text):
    """Tokens of an incomplete query, ignoring what is not understood."""
    tokens, position = [], 0
    while position < len(text):
        match = TOKEN_RE.match(text, position)
        if not match:
            tokens.append(Token('unknown', text[position], position,
                                text[position]))
            position += 1
            continue
        kind, value = match.lastgroup, match.group()
        if kind == 'quoted':
            value = value[1:-1]
        elif kind == 'name' and value.lower() in KEYWORDS:
            kind, value = 'keyword', value.lower()
        tokens.append(Token(kind, value, position, match.group()))
        position = match.end()
    return tokens


@dataclass
class Context:
    """What is being typed at a position of the query."""

    start: int  # Where the word begins, quote included.
    word: str
    quoted: bool
    before: list  # Tokens before the word, without spaces.
    after: list


def find_context(text, position):
    """Context of a position; ``None`` inside texts and comments."""
    tokens = read_tokens(text[:position])
    for index, token in enumerate(tokens):
        if token.kind != 'unknown':
            continue
        if token.value == "'" or text.startswith('/*', token.position):
            return None
        if token.value == '"':
            start = token.position
            return Context(start, text[start + 1:position], True,
                           visible(tokens[:index]),
                           visible(read_tokens(text[position:])))
    word, start = '', position
    if tokens:
        last = tokens[-1]
        if last.text.startswith('--') and '\n' not in last.text:
            return None
        if last.kind in ('string', 'blob', 'number', 'quoted'):
            return None
        if last.kind in ('name', 'keyword') or last.value == '@':
            word, start = last.text, last.position
            tokens.pop()
    return Context(start, word, False, visible(tokens),
                   visible(read_tokens(text[position:])))


def visible(tokens):
    """Tokens that are not spaces or comments."""
    return [token for token in tokens if token.kind != 'space']


def is_keyword(token, *words):
    """Tell whether a token is one of some keywords."""
    return token.kind == 'keyword' and token.value in words


def without_explain(tokens):
    """Tokens of the query that EXPLAIN is about."""
    if tokens and tokens[0].text.lower() == 'explain':
        return tokens[1:]
    return tokens


def expects_table(before):
    """Tell whether a table goes after some tokens."""
    before = without_explain(before)
    if not before:
        return False
    words = [token.text.lower() for token in before[:3]]
    return (is_keyword(before[-1], 'from') or follows_join(before)
            or words in (['update'], ['insert', 'into']))


def follows_join(before):
    """Tell whether the last token is JOIN, and not a table called so."""
    return (len(before) > 1 and before[-1].kind == 'name'
            and before[-1].text.lower() == 'join'
            and any(is_keyword(token, 'from') for token in before[:-1])
            and not is_keyword(before[-2], 'from', 'as'))


def query_sources(context):
    """Tables after FROM and JOIN, by their name in the query."""
    sources = {}
    for tokens in (context.before, context.after):
        # After the word being typed there may be only some of the joins.
        seen = any(is_keyword(token, 'from') for token in context.before)
        for index, token in enumerate(tokens[1:], 1):
            previous = tokens[index - 1]
            if token.kind not in ('name', 'quoted', 'keyword') or not (
                    is_keyword(previous, 'from')
                    or follows_join(tokens[:index])
                    or seen and previous.text.lower() == 'join'):
                continue
            table = (None if token.text == MAIN_LABEL else token.text
                     if token.kind == 'keyword' else token.value)
            following = tokens[index + 1:index + 3]
            explicit = following and is_keyword(following[0], 'as')
            following = following[1:] if explicit else following[:1]
            name = MAIN_LABEL if table is None else table
            if following and following[0].kind in ('name', 'quoted') and (
                    following[0].text.lower()
                    not in JOIN_WORDS | OTHER_JOINS):
                name = following[0].value
            sources[name] = table
    return sources


def query_aliases(context, sources):
    """Values with a name given with AS: their table and field, by name."""
    aliases, tokens = {}, context.before
    for before, field, word, name in zip(tokens, tokens[1:], tokens[2:],
                                         tokens[3:]):
        if (is_keyword(word, 'as') and field.kind in ('name', 'quoted')
                and name.kind in ('name', 'quoted')
                and (before.text == ','
                     or is_keyword(before, 'select', 'distinct'))):
            # It may be a value that already has a name, or be inside it.
            source, path = (find_alias(field.value, aliases)
                            or split_field(field.value, sources, aliases))
            if f'{path}.'.startswith('value.'):
                aliases.setdefault(name.value, (source, path))
    return aliases


def find_alias(name, aliases):
    """Table and field with a name given with AS, or ``None``."""
    return aliases.get(name) or next(
        (found for alias, found in aliases.items()
         if alias.lower() == name.lower()), None)


def split_field(text, sources, aliases):
    """Name of a table, with its dot, and field that a text leads to.

    As in the queries, the name of a value is the beginning of its path, except
    if it is that of a table and a field of the table follows.
    """
    name, dot, rest = text.partition('.')
    source = name + dot if (dot and name not in FIELDS
                            and name in sources) else ''
    if not source and name in FIELDS or source and (
            matching(FIELDS, rest) or rest.startswith('value.')):
        return source, text[len(source):]
    for match in reversed([*re.finditer(r'\.', text)]):  # The longest first.
        found = find_alias(text[:match.start()], aliases)
        if found:
            return found[0], found[1] + text[match.start():]
    return source, text[len(source):]


def split_source(context):
    """Table, with its dot, and field that the word leads to."""
    sources = query_sources(context)
    return split_field(context.word, sources,
                       query_aliases(context, sources))


def query_table(context, default=None):
    """Table that the word belongs to.

    Without the name of one of them, it is the first of the query, or
    ``default`` if it is not written yet.
    """
    source, _ = split_source(context)
    if source:
        return query_sources(context)[source[:-1]]
    for tokens in (context.before, context.after):
        for index, following in enumerate(tokens[1:], 1):
            if expects_table(tokens[:index]) and following.kind in (
                    'name', 'quoted', 'keyword'):
                if following.text == MAIN_LABEL:
                    return None
                return (following.text if following.kind == 'keyword'
                        else following.value)
    return default


# -- Suggestions -----------------------------------------------------------

def quote(name):
    """Write a name, in double quotes only if it needs them."""
    if NAME_RE.fullmatch(name) and name.lower() not in RESERVED:
        return name
    return f'"{name}"'


def matching(names, word):
    """Names that start with a word, ignoring case."""
    return [name for name in names if name.lower().startswith(word.lower())]


def suggest_tables(word, tables):
    """Tables whose name starts with ``word``."""
    result = []
    for name in tables:
        label = MAIN_LABEL if name is None else name
        if '"' in label or not matching([label], word):
            continue
        text = f'"{name}"' if name == MAIN_LABEL else quote(label)
        result.append(Suggestion(label, text))
    return result


def suggest_members(field, members, word):
    """Names inside the JSON value, following the path of a field.

    They are written after what ``word`` has until its last dot.
    """
    _, *path, last = field.split('.')
    for name in path:
        members = members.get(name, {})
    names = sorted(matching(members, last), key=lambda name: (
        (0, int(name), '') if name.isdecimal() else (1, 0, name.lower())))
    parent = word[:len(word) - len(last)]
    return [Suggestion(name, quote(parent + name),
                       bool(members[name]))
            for name in names]


def suggest_words(context):
    """Fields, names given with AS, functions and keywords."""
    word, before = context.word, without_explain(context.before)
    if not before:
        names = ['SELECT', 'DELETE FROM', 'INSERT INTO', 'UPDATE']
        if not context.before:
            names.append('EXPLAIN')
        fields = []
    else:
        own = OWN_WORDS.get(before[0].text.lower())
        names = [*own, *SYNTAX] if own else SYNTAX
        sources = query_sources(context)
        aliases = [following.value for tokens in (context.before,
                                                  context.after)
                   for token, following in zip(tokens, tokens[1:])
                   if is_keyword(token, 'as')
                   and following.kind in ('name', 'quoted')
                   and following.value not in sources]
        # With several tables, the fields need the name of theirs.
        own = FIELDS if len(sources) < 2 else ()
        fields = dict.fromkeys([*own, *aliases])
    result = [Suggestion(name, quote(name))
              for name in matching(fields, word)]
    if before and (len(sources) > 1 or any(
            name not in (table, MAIN_LABEL)
            for name, table in sources.items())):
        result += [Suggestion(f'{name}.', quote(f'{name}.'), True)
                   for name in matching(sources, word)]
    if not context.quoted:
        for name in matching(names, word):
            text = name.lower() if word.islower() else name
            result.append(Suggestion(text, text))
    return result


def suggest(context, tables, members):
    """Suggestions for a context.

    Args:
        context: What :func:`find_context` returned.
        tables: Names of the tables; ``None`` is the main one.
        members: Tree of names in the JSON values of the table.

    Returns:
        The suggestions, the most likely ones first. There are none if the
        word is already complete.
    """
    before = context.before
    source, rest = split_source(context)
    if expects_table(before):
        result = suggest_tables(context.word, tables)
    elif before and is_keyword(before[-1], 'as'):
        return []  # It is a new name.
    elif rest.startswith('value.'):
        result = suggest_members(rest, members, context.word)
    elif source:
        result = [Suggestion(name, quote(source + name))
                  for name in matching(FIELDS, rest)]
    else:
        result = suggest_words(context)
    if len(result) == 1 and result[0].completes(context.word):
        return []
    return result
