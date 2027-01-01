"""Detection of changes in the type of the data.

LMDB stores bytes without a type, so nothing stops a number from being
replaced by a text, and the applications that read it would fail. This module
compares a key or a value before and after a change, to warn about it.
"""

import json
from typing import NamedTuple

from .core import INT_CODECS, decode, detect, is_printable
from .expressions import type_name
from .formats import COMPRESSIONS, FORMATS, SIGNED_CODECS, TIME_CODECS

MAX_LINES = 8  # Of a message.
MAX_PATH = 60  # Longer ones are cut in the messages.
# Size and order of the formats that store an integer, and what it counts.
INTEGERS = {
    **{codec: (*options, None) for codec, options in INT_CODECS.items()},
    **{codec: (*options, None) for codec, options in SIGNED_CODECS.items()},
    **TIME_CODECS,
}


class JsonText(str):
    """Text in quotes, as JSON writes it, unlike a plain one."""


class TypeChange(NamedTuple):
    """Something whose type changes."""

    path: str
    old: str
    new: str

    def __str__(self):
        path = self.path
        if len(path) > MAX_PATH:
            path = path[:MAX_PATH] + '…'
        return f'{path}: {self.old} → {self.new}'


def describe(found, more=0):
    """Lines of a message with some changes.

    Args:
        found: Texts or changes.
        more: How many there are besides those.
    """
    more += max(len(found) - MAX_LINES, 0)
    lines = [f'• {change}' for change in found[:MAX_LINES]]
    return '\n'.join(lines + ([f'… and {more} more'] if more else []))


# -- Reading ---------------------------------------------------------------

def reject_constant(name):
    """NaN and Infinity are not JSON, but words."""
    raise ValueError(name)


DECODER = json.JSONDecoder(parse_constant=reject_constant)


def parse(text):
    """Value written in a text: that of its JSON, or the text itself."""
    try:
        value = DECODER.decode(text)
    except (ValueError, RecursionError):
        return text
    return JsonText(value) if isinstance(value, str) else value


def interpret(raw, codec, integer=False):
    """Return the format that fits some bytes, and their value.

    It is the given one if they can be read with it. Otherwise it is
    ``utf-8`` for any text, JSON included, or ``hex`` for other bytes.
    """
    if integer and codec in ('auto', 'hex'):
        codec = detect(raw, integer)[0]
    try:
        if codec in COMPRESSIONS:
            return codec, interpret(COMPRESSIONS[codec].decompress(raw),
                                    'auto')[1]
        if codec in FORMATS:
            return codec, FORMATS[codec].read(raw)
    except ValueError:
        pass
    if codec in INT_CODECS and len(raw) == INT_CODECS[codec][0]:
        return codec, decode(raw, codec)
    # Like ``detect``, which would read the JSON twice.
    try:
        text = raw.decode('utf-8')
    except UnicodeDecodeError:
        return 'hex', raw
    return ('utf-8', parse(text)) if is_printable(text) else ('hex', raw)


def label(codec, value):
    """Name of the type of a whole key or value."""
    if codec == 'hex' or isinstance(value, bytes):
        name = 'bytes'
    elif codec in TIME_CODECS:
        name = 'date'
    elif codec == 'uuid':
        return 'UUID'
    elif isinstance(value, JsonText):
        name = 'JSON text'
    elif isinstance(value, (dict, list)):
        name = f'JSON {type_name(value)}'
    else:
        name = type_name(value)
        if codec == 'utf-8' and name != 'text':
            name += ' written as text'
    return name if codec in ('utf-8', 'hex') else f'{name} ({codec})'


def same_storage(old_codec, new_codec, raw):
    """Tell whether some bytes mean the same in two formats."""
    if old_codec == new_codec:
        return True
    old, new = INTEGERS.get(old_codec), INTEGERS.get(new_codec)
    if not old or not new or old[:2] != new[:2]:
        return False
    if old[2] and new[2]:
        return old[2] == new[2]  # Seconds are not milliseconds.
    if old[2] or new[2]:
        return True  # A date is stored as an integer.
    return decode(raw, old_codec) == decode(raw, new_codec)


# -- Comparison ------------------------------------------------------------

def same(old, new):
    """Tell whether two items are equal, types included: 1 is not true."""
    try:
        return old == new and json.dumps(old) == json.dumps(new)
    except RecursionError:
        return False


def pair_items(old, new):
    """Yield the position and the items of two lists that correspond.

    If some are added or removed, those that are equal at the beginning and
    at the end are left out, for the rest not to be compared with others.
    """
    start, end = 0, 0
    if len(old) != len(new):
        shortest = min(len(old), len(new))
        while start < shortest and same(old[start], new[start]):
            start += 1
        while (end < shortest - start
               and same(old[-1 - end], new[-1 - end])):
            end += 1
    for index in range(start, min(len(old), len(new)) - end):
        yield index, old[index], new[index]


def compare_members(path, old, new):
    """Changes of type inside a document; added fields are not changes."""
    found, pending = [], [(path, old, new)]
    while pending:  # Not recursive: documents can be very deep.
        path, old, new = pending.pop()
        names = type_name(old), type_name(new)
        if names[0] != names[1]:
            found.append(TypeChange(path, *names))
        elif isinstance(old, dict):
            pending += [(f'{path}.{name}', item, new[name])
                        for name, item in reversed(old.items())
                        if name in new]
        elif isinstance(old, list):
            pending += [(f'{path}.{index}', *items) for index, *items in
                        reversed(list(pair_items(old, new)))]
    return found


def type_changes(path, old, new, codecs, integer=False):
    """Changes of type between the old bytes and the new ones.

    Args:
        path: Name for the messages: ``key`` or ``value``.
        old: Bytes before the change.
        new: Bytes after it.
        codecs: Format in which the old ones are read, and the one in which
            the new ones have been written. With ``hex`` the latter are read
            like the old ones.
        integer: Whether the table declares native integers.

    Returns:
        List of ``TypeChange``, empty if the types are the same.
    """
    if old == new:
        return []
    old_codec, old_value = interpret(old, codecs[0], integer)
    new_codec = codecs[1]
    if new_codec == 'hex':
        if old_codec == 'hex':
            return []  # Unknown before and after.
        new_codec = old_codec
    elif old_codec == 'hex':
        # Unknown bytes that fit the new format: it is what they were.
        again, value = interpret(old, new_codec)
        if again == new_codec:
            old_codec, old_value = again, value
    new_codec, new_value = interpret(new, new_codec)
    names = label(old_codec, old_value), label(new_codec, new_value)
    if not same_storage(old_codec, new_codec, new):
        return [TypeChange(path, *names)]
    if old_codec in INTEGERS:
        return []
    if names[0] != names[1]:
        return [TypeChange(path, *names)]
    if isinstance(old_value, (dict, list)):
        return compare_members(path, old_value, new_value)
    return []
