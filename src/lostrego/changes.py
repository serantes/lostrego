"""UPDATE and INSERT queries.

Nothing is written unless everything can be: an expression without a result,
a value that does not fit its format or a repeated key cancel the whole query.
"""

import copy
import json
import math
from collections import Counter
from dataclasses import dataclass, field

from .core import (
    INT_CODECS,
    NATIVE_SUFFIX,
    ConflictError,
    check_cancel,
    decode,
    display,
    encode,
    open_table,
    table_flags,
    to_text,
)
from .expressions import (
    MISSING,
    QueryError,
    compute,
    is_number,
    number,
    text,
)
from .formats import (
    COMPRESSIONS,
    FLOAT_CODECS,
    SIGNED_CODECS,
    TIME_CODECS,
    has_json_text,
    is_read_only,
    pack,
    write_seconds,
)
from .query import Result, make_plan, scan
from .retyping import type_changes

MAX_SHOWN = 60
MAX_TYPE_CHANGES = 1000  # Different ones that are counted apart.
# Ways to write JSON, to keep that of each document.
JSON_STYLES = [
    {'ensure_ascii': ascii, 'indent': indent, 'separators': separators}
    for indent, separators in ((None, None), (None, (',', ':')), (2, None),
                               (4, None))
    for ascii in (False, True)]


@dataclass
class Preview:
    """What an UPDATE would do: number of records and the first change.

    ``retyped`` is the number of records where the type of something changes,
    and ``types`` has how many there are for each change of type.
    ``without_fields`` is that of the :class:`Result` of a query.
    """

    count: int = 0
    key: object = None
    old: object = None
    new: object = None
    retyped: int = 0
    types: Counter = field(default_factory=Counter)
    without_fields: list = field(default_factory=list)

    def add_types(self, found):
        """Count the changes of type of a record."""
        self.retyped += bool(found)
        self.types.update(change for change in found if change in self.types
                          or len(self.types) < MAX_TYPE_CHANGES)


def shorten(value):
    """Text of a value for a message."""
    shown = display(value)
    return shown if len(shown) <= MAX_SHOWN else shown[:MAX_SHOWN] + '…'


# -- Values ----------------------------------------------------------------

def calculate(node, row, target):
    """Value of an expression; one without a result is an error.

    Otherwise a mistake, such as adding to a text, would replace data with
    nulls.
    """
    value = compute(node, row)
    if value is MISSING:
        raise QueryError(
            f'{target} cannot be calculated: something is missing or is not '
            'of the right type. Use WHERE to skip those records, or COALESCE')
    if isinstance(value, float) and not math.isfinite(value):
        raise QueryError(f'{target} is too large')
    return value


def to_bytes(value, codec, target):
    """Bytes of a calculated value (raises ``QueryError``)."""
    if isinstance(value, bytes):
        return value
    try:
        if codec == 'json':
            return json.dumps(value, ensure_ascii=False).encode('utf-8')
        if codec == 'msgpack':
            return pack(value)
        if value is None:
            raise QueryError(f'{target} cannot be null')
        if codec in INT_CODECS or codec in SIGNED_CODECS:
            integer = number(value)
            if integer != int(integer):
                raise ValueError('Not an integer')
            return encode(str(int(integer)), codec)
        if codec in FLOAT_CODECS:
            return encode(repr(float(number(value))), codec)
        if codec in TIME_CODECS and is_number(value):
            return write_seconds(codec, value)
        if codec not in ('auto', 'utf-8'):
            return encode(text(value), codec)
        return text(value).encode('utf-8')
    except (ValueError, OverflowError, RecursionError) as exc:
        raise QueryError(
            f'{target}: {shorten(value)} is not valid as {codec}') from exc


def set_member(document, path, value):
    """Change a member of a JSON document, such as ``value.lines.0``."""
    *parents, last = path.split('.')[1:]

    def fail(name):
        raise QueryError(f'{path} does not exist: "{name}" is not in a '
                         'document or list')

    def position(node, name, extra=0):
        if not (name.isdecimal() and int(name) < len(node) + extra):
            fail(name)
        return int(name)

    node = document
    for name in parents:
        if isinstance(node, dict):
            node = node.setdefault(name, {})
        elif isinstance(node, list):
            node = node[position(node, name)]
        else:
            fail(name)
    if isinstance(node, dict):
        node[last] = value
    elif isinstance(node, list):
        index = position(node, last, extra=1)
        node[index:index + 1] = [value]  # The next one is added.
    else:
        fail(last)


class DocumentWriter:
    """Write JSON documents in the style they had."""

    def __init__(self):
        self.styles = list(JSON_STYLES)

    def style(self, raw, document):
        """Style of a document; the last one used if it is unknown."""
        content = raw.decode('utf-8').rstrip()
        for style in self.styles:
            if json.dumps(document, **style) == content:
                self.styles.remove(style)
                self.styles.insert(0, style)
                break
        return self.styles[0]

    def update(self, raw, document, changes):
        """Bytes of a document after some changes."""
        style = self.style(raw, document)
        for path, value in changes:
            if isinstance(value, bytes):
                raise QueryError(f'{path}: JSON cannot contain bytes')
            # A copy: the value may be part of the document itself.
            set_member(document, path, copy.deepcopy(value))
        ending = raw[len(raw.rstrip()):]
        result = json.dumps(document, **style)
        try:
            return result.encode('utf-8') + ending
        except UnicodeEncodeError:  # A lone surrogate has to be escaped.
            return json.dumps(document, **style | {
                'ensure_ascii': True}).encode('ascii') + ending


def update_document(writer, raw, codec, document, changes):
    """Bytes of the document in a value, after some changes."""
    if is_read_only(codec):
        raise QueryError(f'the format {codec} is only for reading')
    if codec in COMPRESSIONS:
        content = COMPRESSIONS[codec].decompress(raw)
        updated = writer.update(content, document, changes)
        return (raw if updated == content
                else COMPRESSIONS[codec].compress(updated))
    if not has_json_text(codec):
        return writer.update(raw, document, changes)
    for path, value in changes:
        if isinstance(value, bytes):
            raise QueryError(f'{path}: a document cannot contain bytes')
    try:
        # MessagePack rejects here what would be lost on writing it.
        document = json.loads(to_text(raw, codec))
        before = json.dumps(document, ensure_ascii=False)
        for path, value in changes:
            set_member(document, path, copy.deepcopy(value))
        after = json.dumps(document, ensure_ascii=False)
        return raw if before == after else encode(after, codec)
    except ValueError as exc:
        raise QueryError(str(exc)) from exc


def new_document(codec, changes):
    """Bytes of a document that only has the given members."""
    raw = DocumentWriter().update(b'{}', {}, changes)
    if codec in ('auto', 'json', 'utf-8'):
        return raw
    if not has_json_text(codec):
        raise QueryError(f'A JSON document is not valid as {codec}')
    try:
        return encode(raw.decode('utf-8'), codec)
    except ValueError as exc:
        raise QueryError(
            f'The document is not valid as {codec}: {exc}') from exc


# -- UPDATE ----------------------------------------------------------------

def changed_records(env, txn, query, codecs, cancel, stats=None):
    """Yield what changes: key, old value, new one and its format."""
    writer, nodes = DocumentWriter(), query.rows[0]
    whole = query.targets == ['value']
    stats = stats or Result([], [])
    for row in scan(env, txn, query, codecs, stats, cancel):
        _, value_codec, flags, _ = row.context
        old = bytes(row.raw_value)
        written = 'utf-8' if value_codec == 'auto' else value_codec
        try:
            values = [calculate(node, row, target)
                      for target, node in zip(query.targets, nodes)]
            if whole and values[0] is row.cache.get('value', MISSING):
                new = old  # As is, even if it cannot be written the same.
            elif whole:
                codec = value_codec
                if codec == 'auto' and flags['integerdup']:
                    codec = f'u{len(old) * 8}-{NATIVE_SUFFIX}'
                new = to_bytes(values[0], codec, 'value')
                if isinstance(values[0], bytes):
                    written = 'hex'  # As they are, whatever the format.
                elif codec != 'auto':
                    written = codec
            else:
                document = row.get('value')
                if not isinstance(document, (dict, list)):
                    raise QueryError('the value is not a JSON document')
                new = update_document(writer, old, value_codec, document,
                                      list(zip(query.targets, values)))
        except QueryError as exc:
            raise QueryError(f'Record {shorten(row.get("key"))}: {exc}. '
                             'Nothing has been changed') from exc
        if new != old:
            yield row.raw_key, old, new, written


def preview_update(manager, query, codecs=('auto', 'auto'), cancel=None):
    """Tell what an UPDATE would change, without changing it."""
    preview, stats = Preview(), Result([], [])
    with manager.read() as txn:
        plan = make_plan(manager.env, txn, query, codecs)
        flag = plan.flags['integerdup']
        for key, old, new, written in changed_records(
                manager.env, txn, query, codecs, cancel, stats):
            if not preview.count:
                preview.key = decode(key, plan.codecs[0],
                                     plan.flags['integerkey'])
                preview.old = decode(old, plan.codecs[1], flag)
                preview.new = decode(new, plan.codecs[1], flag)
            preview.count += 1
            preview.add_types(type_changes(
                'value', old, new, (plan.codecs[1], written), flag))
    preview.without_fields = stats.without_fields()
    return preview


def execute_update(manager, query, codecs=('auto', 'auto'), cancel=None):
    """Change the records and return how many."""
    if query.action != 'update':
        raise QueryError('It is not an UPDATE')
    with manager.write() as txn:
        records = list(changed_records(manager.env, txn, query, codecs,
                                       cancel))
        database = open_table(manager.env, txn, query.table)
        if table_flags(database, txn)['dupsort']:
            # All the old values leave first: a new one may be equal to
            # another that is also going to change.
            for key, old, *_ in records:
                check_cancel(cancel)
                txn.delete(key, old, db=database)
        for key, _, new, _ in records:
            check_cancel(cancel)
            if not txn.put(key, new, dupdata=False, db=database):
                raise ConflictError(
                    f'The key {shorten(decode(key))} would have the same '
                    'value twice. Nothing has been changed')
    return len(records)


def value_format(txn, plan):
    """Format in which the new values of a table are written."""
    codec = plan.codecs[1]
    if codec == 'auto' and plan.flags['integerdup']:
        with txn.cursor(plan.database) as cursor:
            size = len(cursor.value()) if cursor.first() else 8
        codec = f'u{size * 8}-{NATIVE_SUFFIX}'
    return codec


# -- INSERT ----------------------------------------------------------------

def execute_insert(manager, query, codecs=('auto', 'auto'), cancel=None):
    """Add the records and return how many. None can exist already."""
    if query.action != 'insert':
        raise QueryError('It is not an INSERT')
    with manager.write() as txn:
        plan = make_plan(manager.env, txn, query, codecs)
        key_codec, value_codec = plan.codecs[0], value_format(txn, plan)
        for nodes in query.rows:
            check_cancel(cancel)
            values = {target: calculate(node, None, target)
                      for target, node in zip(query.targets, nodes)}
            key = to_bytes(values.pop('key'), key_codec, 'key')
            if not key:
                raise QueryError('The key cannot be empty')
            if 'value' in values:
                value = to_bytes(values['value'], value_codec, 'value')
            else:
                value = new_document(value_codec, list(values.items()))
            if not txn.put(key, value, db=plan.database, dupdata=False,
                           overwrite=plan.flags['dupsort']):
                raise ConflictError(
                    f'A record with the key {shorten(decode(key, key_codec))}'
                    ' already exists. Nothing has been added')
    return len(query.rows)
