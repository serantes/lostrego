"""Plugins: Python files that add formats to those of the program.

A plugin has a dictionary ``FORMATS`` with the name of each format and the
function that reads it, or a tuple with that one and the one that writes it::

    FORMATS = {'name': read, 'other': (read, write)}

``read`` receives bytes and returns something that JSON has. ``write`` receives
the text of a form, which is JSON except if ``read`` returns a text, and
returns bytes. Both raise ``ValueError`` if the data does not fit.

They are programs, so only those that the user has chosen are run, and they are
only looked for in two folders: never next to a database, which may come from
someone else.
"""

import ast
import json
import math
import os
import struct
import sys
import traceback
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from types import ModuleType, NoneType

from .constants import APP_ID, ORGANIZATION
from .core import CODECS
from .formats import FORMATS, JSON_FORMATTED, Format

INCLUDED_FOLDER = Path(__file__).resolve().parent / 'included'
MODULE_PREFIX = f'{__package__}.plugin:'
# What a faulty plugin can raise. It cannot end the program either.
ERRORS = (Exception, SystemExit)
PLAIN_TYPES = frozenset((str, bool, NoneType))


class PluginError(Exception):
    """The plugin is not as it has to be."""


@dataclass
class Plugin:
    """Plugin that has been found, or that was chosen and is missing."""

    key: str  # Name that the settings store.
    path: Path
    enabled: bool = False
    description: str = ''
    formats: tuple = ()  # Names of those it has added.
    problem: str = ''  # Why it does not work, or its first error.


def user_folder():
    """Folder where the user puts plugins; it may not exist."""
    home = Path(os.environ.get('XDG_DATA_HOME', ''))
    if not home.is_absolute():
        home = Path.home() / '.local' / 'share'
    return home / ORGANIZATION / APP_ID / 'plugins'


def find(enabled=()):
    """Return the plugins there are, without running them.

    Args:
        enabled: Keys of the chosen ones. Those that are not there are also
            returned, for the user to know.
    """
    plugins = []
    for folder, prefix in ((INCLUDED_FOLDER, 'included/'),
                           (user_folder(), '')):
        for path in sorted(folder.glob('*.py')):
            if not path.name.startswith(('_', '.')):
                plugin = Plugin(prefix + path.stem, path)
                describe(plugin)
                plugins.append(plugin)
    found = {plugin.key: plugin for plugin in plugins}
    for key in dict.fromkeys(enabled):
        if key not in found:
            path = user_folder() / f'{key}.py'
            found[key] = Plugin(key, path, problem='The file is missing')
        found[key].enabled = True
    return list(found.values())


def describe(plugin):
    """Take the description from the first line of the docstring."""
    try:
        text = ast.get_docstring(ast.parse(plugin.path.read_bytes()))
    except Exception as exc:  # Not only SyntaxError, if it is not Python.
        plugin.problem = explain(exc, plugin.path)
    else:
        plugin.description = text.partition('\n')[0] if text else ''


def explain(error, path):
    """Text of an error, with its line in the plugin."""
    if isinstance(error, PluginError):
        return str(error)
    if isinstance(error, SyntaxError):
        line, text = error.lineno, error.msg
    else:
        lines = [number for frame, number
                 in traceback.walk_tb(error.__traceback__)
                 if frame.f_code.co_filename == str(path)]
        line, text = lines[-1] if lines else None, str(error)
    text = f'{type(error).__name__}: {text}' if text else type(error).__name__
    return f'{text} (line {line})' if line else text


# -- Execution -------------------------------------------------------------

def load(enabled=()):
    """Replace the formats of the plugins by those of the chosen ones.

    A plugin that fails is left out, with its ``problem``, and the others work.

    Args:
        enabled: Keys of the chosen plugins.

    Returns:
        All the plugins, like :func:`find`.
    """
    unload()
    plugins = find(enabled)
    for plugin in plugins:
        if plugin.enabled and not plugin.problem:
            try:
                formats = make_formats(plugin, run(plugin))
            except ERRORS as exc:
                plugin.problem = explain(exc, plugin.path)
                sys.modules.pop(MODULE_PREFIX + plugin.key, None)
            else:
                FORMATS.update(formats)
                plugin.formats = tuple(formats)
    return plugins


def unload():
    """Remove what the plugins have added."""
    for name in [name for name, item in FORMATS.items() if item.plugin]:
        del FORMATS[name]
    for name in [name for name in sys.modules
                 if name.startswith(MODULE_PREFIX)]:
        del sys.modules[name]


def run(plugin):
    """Run a plugin and return its dictionary of formats."""
    # Without importing it: nothing is written in its folder, and it cannot
    # hide another module with the same name.
    module = ModuleType(MODULE_PREFIX + plugin.key)
    module.__file__ = str(plugin.path)
    sys.modules[module.__name__] = module  # The dataclasses look for it.
    code = compile(plugin.path.read_bytes(), str(plugin.path), 'exec',
                   dont_inherit=True)
    exec(code, module.__dict__)
    return module.__dict__.get('FORMATS')


def make_formats(plugin, functions):
    """Formats of the dictionary of a plugin (raises ``PluginError``)."""
    if not isinstance(functions, dict) or not functions:
        raise PluginError('It has no dictionary FORMATS with its formats')
    formats = {}
    for name, item in functions.items():
        if (not isinstance(name, str) or not name.isprintable()
                or not name.strip()):
            raise PluginError(f'{name!r} cannot be the name of a format')
        if name in (*CODECS, *FORMATS, JSON_FORMATTED):
            raise PluginError(f'There is already a format {name}')
        read, write = (item if isinstance(item, tuple) and len(item) == 2
                       else (item, None))
        if not callable(read) or not (write is None or callable(write)):
            raise PluginError(f'The format {name} needs a function that reads '
                              'it, or a tuple with that one and the one that '
                              'writes it')
        read = partial(call, plugin, read, check_value)
        formats[name] = Format(
            read, write and partial(call, plugin, write, check_bytes),
            partial(form_text, read), plugin=True)
    return formats


def call(plugin, function, check, data):
    """Call a function of a plugin; it only raises ``ValueError``.

    Any other error is noted in the plugin. In both cases the value is shown as
    bytes, for a single one not to spoil a whole query.
    """
    try:
        return check(function(data))
    except ValueError:
        raise
    except struct.error as exc:  # The usual one if the size is not right.
        raise ValueError(str(exc)) from exc
    except ERRORS as exc:
        text = explain(exc, plugin.path)
        plugin.problem = plugin.problem or text
        raise ValueError(f'The plugin has failed: {text}') from exc


def check_value(value):
    """Return a value that queries understand: one that JSON could have."""
    if is_plain(value):
        return value
    # It turns the tuples into lists and the names into texts, and rejects as
    # ``ValueError`` what is not a number.
    return json.loads(json.dumps(value, allow_nan=False))


def is_plain(value):
    """Tell whether a value is as JSON would give it.

    It is not exhaustive, but much faster than converting every value.
    """
    kind = type(value)
    if kind in PLAIN_TYPES:
        return True
    if kind is int:
        return value.bit_length() <= 64
    if kind is float:
        return math.isfinite(value)
    if kind is dict:
        for name, item in value.items():
            if type(name) is not str or not (
                    type(item) in PLAIN_TYPES or is_plain(item)):
                return False
        return True
    if kind is list:
        for item in value:
            if not (type(item) in PLAIN_TYPES or is_plain(item)):
                return False
        return True
    return False


def check_bytes(value):
    """Return the bytes of what a plugin has written."""
    if not isinstance(value, (bytes, bytearray, memoryview)):
        raise TypeError(f'It has to return bytes, not {type(value).__name__}')
    return bytes(value)


def form_text(read, raw):
    """Text of a form: that of the value, or its JSON."""
    value = read(raw)
    return (value if isinstance(value, str)
            else json.dumps(value, ensure_ascii=False))
