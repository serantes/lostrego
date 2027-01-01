"""Import of records from CSV and JSON files."""

import csv
import io
import json
import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from itertools import islice
from pathlib import Path

import lmdb

from .changes import Preview, to_bytes, value_format
from .core import CancelledError, ManagerError, check_cancel, unique_names
from .query import Query, make_plan
from .retyping import type_changes

DELIMITERS = {',': 'Comma', ';': 'Semicolon', '\t': 'Tab', '|': 'Bar'}
SAMPLE_CHARS = 2 ** 20
SAMPLE_ROWS = 100
MAX_FLOAT_DIGITS = 15  # More than these could be rounded.
# Without leading zeros: those of codes and telephones matter.
NUMBER_RE = re.compile(r'-?(?:0|[1-9]\d*)(\.\d+)?([eE][+-]?\d+)?')
WORDS = {'': None, 'null': None, 'true': True, 'false': False}

ON_REPEATED_STOP = 'stop'
ON_REPEATED_SKIP = 'skip'
ON_REPEATED_REPLACE = 'replace'

# The default limit, 128 KiB per cell, is too low for the values of LMDB.
csv.field_size_limit(2 ** 31 - 1)


@dataclass
class Options:
    """How to turn the rows of a file into records."""

    key: str  # Column.
    value: str | None = None  # ``None``: a document with the other columns.
    convert: bool = True  # Numbers and so on in the cells of a CSV.
    repeated: str = ON_REPEATED_STOP
    delimiter: str = ','
    header: bool = True


@dataclass
class Source:
    """File to import, already examined."""

    path: Path
    encoding: str
    is_csv: bool
    head: str = ''  # Beginning of a CSV.
    whole: bool = True  # Whether ``head`` is all of it.
    records: list = field(default_factory=list)  # Those of a JSON.
    place: str = ''  # Position of the last row read, for the messages.

    def names(self, options):
        """Names of the columns."""
        if self.is_csv:
            return column_names(next(self.head_rows(options), []), options)
        return list(dict.fromkeys(
            name for record in self.records for name in record))

    def head_rows(self, options):
        """Yield the first rows of a CSV, the one with the names included."""
        lines = io.StringIO(self.head, newline='')
        rows = [row for row in csv.reader(lines, delimiter=options.delimiter)
                if row]
        if not self.whole and len(rows) > 1:
            rows.pop()  # It may be cut.
        return iter(rows)

    def sample(self, options):
        """First rows, as dictionaries."""
        if not self.is_csv:
            return self.records[:SAMPLE_ROWS]
        names, rows = self.names(options), self.head_rows(options)
        return [dict(zip(names, row)) for row in islice(
            rows, int(options.header), SAMPLE_ROWS)]

    def rows(self, options):
        """Yield the contents of each row, by column."""
        self.place = self.path.name
        if not self.is_csv:
            for number, record in enumerate(self.records, 1):
                self.place = f'Record {number}'
                yield record
            return
        with open(self.path, encoding=self.encoding, newline='') as handle:
            # Strict, or an unclosed quote would swallow the other rows.
            reader = csv.reader(handle, delimiter=options.delimiter,
                                strict=True)
            names = None
            while True:
                self.place = f'Line {reader.line_num + 1}'
                row = next(reader, None)
                if row is None:
                    return
                if not row:
                    continue
                self.place = f'Line {reader.line_num}'
                if names is None:
                    names = column_names(row, options)
                    if options.header:
                        continue
                if len(row) != len(names):
                    raise ManagerError(f'there are {len(row)} cells, but '
                                       f'{len(names)} columns')
                yield dict(zip(names, row))


def column_names(first, options):
    """Names of the columns of a CSV, given its first row."""
    return unique_names([
        options.header and name.strip() or f'column {number}'
        for number, name in enumerate(first, 1)])


# -- Examining the file ----------------------------------------------------

def find_encoding(path):
    """Encoding of a text file: UTF-8, UTF-16 with a mark, or Western."""
    with open(path, 'rb') as handle:
        marked = handle.read(2) in (b'\xff\xfe', b'\xfe\xff')
    for encoding in ('utf-16',) if marked else ('utf-8-sig', 'cp1252'):
        try:
            with open(path, encoding=encoding, newline='') as handle:
                while handle.read(SAMPLE_CHARS):
                    pass
            return encoding
        except UnicodeDecodeError:
            pass
    if marked:
        raise ManagerError(f'{path.name} is not valid UTF-16')
    return 'latin-1'  # Any byte is valid.


def find_delimiter(source):
    """Separator that gives the most columns, the same in every row."""
    best, most = ',', 1
    for delimiter in DELIMITERS:
        try:
            sizes = {len(row) for row in islice(source.head_rows(
                Options('', delimiter=delimiter)), SAMPLE_ROWS)}
        except csv.Error:
            continue
        if len(sizes) == 1 and max(sizes) > most:
            best, most = delimiter, max(sizes)
    return best


def read_json(text):
    """Records of a JSON text, or of one with a document per line."""
    try:
        document = json.loads(text)
    except ValueError as error:
        try:
            document = [json.loads(line) for line in text.split('\n')
                        if line.strip()]
        except ValueError:
            raise ManagerError(f'It is not valid JSON: {error}') from error
    if isinstance(document, dict):
        # A single record, as copied by this program, or a value per key.
        document = [document] if set(document) == {'key', 'value'} else [
            {'key': key, 'value': value} for key, value in document.items()]
    if not isinstance(document, list) or not all(
            isinstance(record, dict) for record in document):
        raise ManagerError('It has to be a list of documents, a document per '
                           'line or a document with a value for each key')
    return document


def examine(path):
    """Examine a file (raises ``ManagerError`` if it cannot be imported)."""
    path = Path(path)
    source = Source(path, find_encoding(path), path.suffix.lower() not in (
        '.json', '.jsonl', '.ndjson'))
    with open(path, encoding=source.encoding, newline='') as handle:
        if source.is_csv:
            source.head = handle.read(SAMPLE_CHARS)
            source.whole = not handle.read(1)
        else:
            try:
                source.records = read_json(handle.read())
            except RecursionError as exc:
                raise ManagerError('The JSON is nested too deeply') from exc
    if not (source.head.strip() if source.is_csv else source.records):
        raise ManagerError(f'{path.name} has no records')
    return source


# -- Records ---------------------------------------------------------------

def convert(text):
    """Value of a cell: number, boolean, null or the same text."""
    if text in WORDS:
        return WORDS[text]
    match = NUMBER_RE.fullmatch(text)
    if not match:
        return text
    digits = sum(char.isdigit() for char in text)
    if not (match[1] or match[2]):
        return int(text) if digits <= 1000 else text
    value = float(text)
    exact = digits <= MAX_FLOAT_DIGITS and abs(value) != float('inf')
    return value if exact else text


def make_record(row, options, is_csv):
    """Key and value of a row."""
    for name in (options.key, options.value):
        if name is not None and name not in row:
            raise ManagerError(f'"{name}" is missing')
    if row[options.key] is None:
        raise ManagerError('The key cannot be null')
    if options.value is not None:
        return row[options.key], row[options.value]
    change = convert if is_csv and options.convert else lambda value: value
    return row[options.key], {name: change(value)
                              for name, value in row.items()
                              if name != options.key}


@contextmanager
def explained_errors(source):
    """Tell in the errors where the file has the problem."""
    source.place = source.path.name
    try:
        yield
    except lmdb.BadValsizeError as exc:
        raise ManagerError(f'{source.place}: the key or the value is too long '
                           'for the table, or has a wrong size. Nothing has '
                           'been imported') from exc
    except lmdb.IncompatibleError as exc:
        raise ManagerError(f'{source.place}: the key is the name of a table. '
                           'Nothing has been imported') from exc
    except csv.Error as exc:
        raise ManagerError(f'{source.place}: {exc}. Nothing has been '
                           'imported') from exc
    except CancelledError:
        raise
    except ManagerError as exc:
        raise ManagerError(f'{source.place}: {exc}. Nothing has been '
                           'imported') from exc


def read_records(source, options, codecs, cancel):
    """Yield the key of each row, as it is written, and the record in bytes."""
    for row in source.rows(options):
        check_cancel(cancel)
        name, value = make_record(row, options, source.is_csv)
        key = to_bytes(name, codecs[0], 'key')
        if not key:
            raise ManagerError('The key cannot be empty')
        yield name, key, to_bytes(value, codecs[1], 'value')


def preview_import(manager, table, source, options, codecs=('auto', 'auto'),
                   cancel=None):
    """Find the changes of type in the records that would be replaced."""
    preview = Preview()
    if options.repeated != ON_REPEATED_REPLACE:
        return preview
    with explained_errors(source), manager.read() as txn:
        plan = make_plan(manager.env, txn, Query('insert', table), codecs)
        if plan.flags['dupsort']:
            return preview  # Values are added to the key, not replaced.
        codec = value_format(txn, plan)
        written = 'utf-8' if codec == 'auto' else codec
        for _, key, value in read_records(
                source, options, (plan.codecs[0], codec), cancel):
            old = txn.get(key, db=plan.database)
            if old is not None and old != value:
                preview.count += 1
                preview.add_types(type_changes(
                    'value', old, value, (plan.codecs[1], written)))
    return preview


def import_records(manager, table, source, options, codecs=('auto', 'auto'),
                   cancel=None):
    """Import a file into a table; return ``(imported, skipped)``.

    Everything is done in one transaction: with any error nothing is imported.
    """
    imported = skipped = 0
    with explained_errors(source), manager.write() as txn:
        plan = make_plan(manager.env, txn, Query('insert', table), codecs)
        overwrite = (options.repeated == ON_REPEATED_REPLACE
                     or plan.flags['dupsort'])
        for name, key, value in read_records(
                source, options, (plan.codecs[0], value_format(txn, plan)),
                cancel):
            if txn.put(key, value, overwrite=overwrite, dupdata=False,
                       db=plan.database):
                imported += 1
            elif options.repeated == ON_REPEATED_STOP:
                raise ManagerError(f'"{name}" already exists')
            else:
                skipped += 1
    return imported, skipped
