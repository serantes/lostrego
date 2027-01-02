"""Formats of keys and values besides texts, JSON and unsigned integers.

Each one has a function that reads bytes and another that writes a text. Both
raise ``ValueError`` if the data does not fit, so that nothing is ever shown
or saved as something it is not.

The module ``plugins`` adds others to ``FORMATS`` while the program runs.
"""

import json
import math
import re
import struct
import zlib
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import partial
from uuid import UUID

try:
    from compression import zstd  # Python 3.14.
except ImportError:
    zstd = None
    try:
        import zstandard
    except ImportError:
        zstandard = None

EPOCH = datetime(1970, 1, 1)
TIME_RE = re.compile(r'\d{4}-\d\d-\d\d([ T]\d\d:\d\d(:\d\d(\.\d{1,6})?)?'
                     r'(Z|[+-]\d\d:\d\d)?)?')
MAX_CONTENT_BYTES = 64 * 1024 ** 2  # A few bytes can expand to gigabytes.
MAX_DEPTH = 200  # Of the MessagePack documents.
MSGPACK_TIME = -1  # Type of the extension with a date.
JSON_FORMATTED = 'json formatted'  # Only to view, so it is not a format.


@dataclass
class Format:
    """How to read and write a format."""

    read: object  # From bytes to the value shown and used in queries.
    write: object = None  # From the text of a form to bytes, if it can.
    text: object = None  # From bytes to the text of a form.
    plugin: bool = False  # Whether it is not one of the program.

    def to_text(self, raw):
        """Text of a form; writing it gives equivalent bytes."""
        return self.text(raw) if self.text else str(self.read(raw))

    def from_text(self, text):
        """Bytes of the text of a form."""
        if self.write is None:
            raise ValueError('This format is only for reading')
        return self.write(text)


# -- Numbers ---------------------------------------------------------------

def read_signed(size, order, raw):
    """Integer with sign."""
    if len(raw) != size:
        raise ValueError(f'{len(raw)} bytes instead of {size}')
    return int.from_bytes(raw, order, signed=True)


def write_signed(size, order, text):
    """Bytes of an integer with sign."""
    try:
        return int(text).to_bytes(size, order, signed=True)
    except OverflowError as exc:
        raise ValueError(f'The number does not fit in {size} bytes') from exc


def read_float(code, raw):
    """Floating point number."""
    try:
        value, = struct.unpack(code, raw)
    except struct.error as exc:
        raise ValueError(str(exc)) from exc
    if math.isnan(value):
        raise ValueError('Not a number')  # It could not be sorted.
    if code[1] == 'f' and math.isfinite(value):
        # The shortest number with the same bytes: 0.1, not 0.10000000149.
        for digits in range(6, 9):
            short = float(f'{value:.{digits}g}')
            try:
                if struct.pack(code, short) == raw:
                    return short
            except OverflowError:
                pass
    return value


def write_float(code, text):
    """Bytes of a floating point number."""
    value = float(text)
    if math.isnan(value):
        raise ValueError('Not a number')
    try:
        return struct.pack(code, value)
    except OverflowError as exc:
        raise ValueError('The number is too large') from exc


# -- Dates and UUID --------------------------------------------------------

def read_time(size, order, unit, raw):
    """UTC date of a Unix time, with ``unit`` parts per second."""
    count = read_signed(size, order, raw)
    try:
        date = EPOCH + timedelta(microseconds=count * (10 ** 6 // unit))
    except OverflowError as exc:
        raise ValueError('The date is out of range') from exc
    return date.isoformat(' ', {1: 'seconds', 1000: 'milliseconds'}.get(
        unit, 'microseconds'))


def write_time(size, order, unit, text):
    """Bytes of a date; UTC unless it has an offset."""
    text = text.strip()
    if not TIME_RE.fullmatch(text):
        raise ValueError('It has to be like 2026-01-31 23:59:59')
    date = datetime.fromisoformat(text)
    if date.tzinfo is not None:
        date = date.replace(tzinfo=None) - date.utcoffset()
    count, rest = divmod((date - EPOCH) // timedelta(microseconds=1),
                         10 ** 6 // unit)
    if rest:
        raise ValueError('The format does not keep so many decimals')
    return write_signed(size, order, count)


def write_seconds(codec, seconds):
    """Bytes of the Unix time given by a number of seconds."""
    size, order, unit = TIME_CODECS[codec]
    # A float is not exact: 0.123 could end up as 122 milliseconds.
    microseconds = round(seconds * 10 ** 6)
    return write_signed(size, order, microseconds // (10 ** 6 // unit))


def read_uuid(raw):
    """Text of a UUID."""
    return str(UUID(bytes=raw))


def write_uuid(text):
    """Bytes of a UUID."""
    return UUID(text.strip()).bytes


# -- MessagePack -----------------------------------------------------------

class Unpacker:
    """Read MessagePack as the types of JSON.

    With ``strict``, what JSON cannot hold (bytes, dates, other extensions and
    keys that are not texts) is an error; otherwise it is turned into text.
    """

    SIZES = {0xc4: 'B', 0xc5: 'H', 0xc6: 'I', 0xc7: 'B', 0xc8: 'H', 0xc9: 'I',
             0xd9: 'B', 0xda: 'H', 0xdb: 'I', 0xdc: 'H', 0xdd: 'I',
             0xde: 'H', 0xdf: 'I'}
    NUMBERS = {0xca: 'f', 0xcb: 'd', 0xcc: 'B', 0xcd: 'H', 0xce: 'I',
               0xcf: 'Q', 0xd0: 'b', 0xd1: 'h', 0xd2: 'i', 0xd3: 'q'}
    CONSTANTS = {0xc0: None, 0xc2: False, 0xc3: True}

    def __init__(self, raw, strict=False):
        self.raw, self.strict, self.position = raw, strict, 0

    def document(self):
        """The only object there has to be."""
        value = self.value(0)
        if self.position != len(self.raw):
            raise ValueError('There is something after the document')
        return value

    def take(self, size):
        """Next bytes."""
        start, self.position = self.position, self.position + size
        if self.position > len(self.raw):
            raise ValueError('The document is cut')
        return self.raw[start:self.position]

    def number(self, code):
        """Next number, given its ``struct`` code."""
        return struct.unpack(f'>{code}', self.take(struct.calcsize(code)))[0]

    def value(self, depth):
        """Next object."""
        if depth > MAX_DEPTH:
            raise ValueError('The document is nested too deeply')
        kind = self.take(1)[0]
        if kind < 0x80:
            return kind
        if kind >= 0xe0:
            return kind - 0x100
        if kind in self.CONSTANTS:
            return self.CONSTANTS[kind]
        if kind in self.NUMBERS:
            return self.number(self.NUMBERS[kind])
        if 0xd4 <= kind <= 0xd8:
            return self.extension(1 << (kind - 0xd4))
        if kind < 0x90:
            return self.mapping(kind & 0x0f, depth)
        if kind < 0xa0:
            return self.array(kind & 0x0f, depth)
        if kind < 0xc0:
            return self.take(kind & 0x1f).decode('utf-8')
        if kind not in self.SIZES:
            raise ValueError('It is not MessagePack')
        size = self.number(self.SIZES[kind])
        if kind <= 0xc6:
            return self.lossy('0x' + self.take(size).hex())
        if kind <= 0xc9:
            return self.extension(size)
        if kind <= 0xdb:
            return self.take(size).decode('utf-8')
        if kind <= 0xdd:
            return self.array(size, depth)
        return self.mapping(size, depth)

    def lossy(self, text):
        """Text in place of something that JSON does not have."""
        if self.strict:
            raise ValueError('It has data that JSON cannot represent')
        return text

    def array(self, size, depth):
        """List of objects."""
        return [self.value(depth + 1) for _ in range(size)]

    def mapping(self, size, depth):
        """Document."""
        result = {}
        for _ in range(size):
            key = self.value(depth + 1)
            if not isinstance(key, str):
                key = self.lossy(json.dumps(key, ensure_ascii=False))
            if key in result:
                self.lossy(key)  # Only the last one is kept.
            result[key] = self.value(depth + 1)
        return result

    def extension(self, size):
        """Date, or data of an unknown type."""
        kind, raw = self.number('b'), self.take(size)
        text = '0x' + raw.hex()
        if kind == MSGPACK_TIME and size in (4, 8, 12):
            if size == 12:
                nanoseconds, seconds = struct.unpack('>Iq', raw)
            else:
                count = int.from_bytes(raw)
                nanoseconds, seconds = ((0, count) if size == 4 else (
                    count >> 34, count & (1 << 34) - 1))
            try:
                date = EPOCH + timedelta(
                    seconds=seconds, microseconds=nanoseconds // 1000)
                text = date.isoformat(' ')
            except OverflowError:
                pass  # Out of range.
        return self.lossy(text)


def pack(value):
    """MessagePack bytes of a value with the types of JSON."""
    def header(size, short, limit, codes):
        """Beginning of something with a size, as short as possible."""
        if size < limit:
            return bytes([short | size])
        for code, letter in codes:
            if size < 1 << 8 * struct.calcsize(letter):
                return struct.pack(f'>B{letter}', code, size)
        raise ValueError('It is too large')

    if value is None or isinstance(value, bool):
        return {None: b'\xc0', False: b'\xc2', True: b'\xc3'}[value]
    if isinstance(value, int):
        if -32 <= value < 128:
            return struct.pack('b', value)
        for code, letter in ((0xcc, 'B'), (0xcd, 'H'), (0xce, 'I'),
                             (0xcf, 'Q')) if value > 0 else (
                                 (0xd0, 'b'), (0xd1, 'h'), (0xd2, 'i'),
                                 (0xd3, 'q')):
            try:
                return struct.pack(f'>B{letter}', code, value)
            except struct.error:
                pass
        raise ValueError(f'{value} does not fit in 64 bits')
    if isinstance(value, float):
        return struct.pack('>Bd', 0xcb, value)
    if isinstance(value, str):
        raw = value.encode('utf-8')
        return header(len(raw), 0xa0, 32, (
            (0xd9, 'B'), (0xda, 'H'), (0xdb, 'I'))) + raw
    if isinstance(value, list):
        return header(len(value), 0x90, 16, (
            (0xdc, 'H'), (0xdd, 'I'))) + b''.join(map(pack, value))
    return header(len(value), 0x80, 16, ((0xde, 'H'), (0xdf, 'I'))) + b''.join(
        pack(name) + pack(item) for name, item in value.items())


def read_msgpack(raw, strict=False):
    """Value of a MessagePack document."""
    return Unpacker(raw, strict).document()


def write_msgpack(text):
    """MessagePack bytes of a JSON text."""
    try:
        return pack(json.loads(text))
    except RecursionError as exc:
        raise ValueError('The JSON is nested too deeply') from exc


def msgpack_text(raw):
    """JSON text of a MessagePack document, if nothing is lost."""
    return json.dumps(read_msgpack(raw, strict=True), ensure_ascii=False)


# -- Compression -----------------------------------------------------------

def inflate(wbits, raw):
    """Decompress zlib or gzip."""
    worker = zlib.decompressobj(wbits)
    try:
        return finish(worker, worker.decompress(raw, MAX_CONTENT_BYTES))
    except zlib.error as exc:
        raise ValueError(str(exc)) from exc


def deflate(wbits, content):
    """Compress as zlib or gzip."""
    worker = zlib.compressobj(wbits=wbits)
    return worker.compress(content) + worker.flush()


def finish(worker, content):
    """Check that a content is complete and that nothing follows it."""
    if not worker.eof or worker.unused_data:
        raise ValueError('It is cut, too large or has something after it')
    return content


def zstd_decompress(raw):
    """Decompress Zstandard."""
    if zstd:
        worker, error = zstd.ZstdDecompressor(), zstd.ZstdError
    else:
        error = zstandard.ZstdError
    try:
        if zstd:
            return finish(worker, worker.decompress(raw, MAX_CONTENT_BYTES))
        # The size is optional, so this reads up to the limit.
        size = zstandard.frame_content_size(raw)
        if size > MAX_CONTENT_BYTES:
            raise ValueError('It is too large')
        worker = zstandard.ZstdDecompressor().decompressobj()
        content = bytearray()
        for start in range(0, len(raw), 1024):
            content += worker.decompress(raw[start:start + 1024])
            if len(content) > MAX_CONTENT_BYTES:
                raise ValueError('It is too large')
            if worker.eof and start + 1024 < len(raw):
                raise ValueError('It has something after it')
        return finish(worker, bytes(content))
    except error as exc:
        raise ValueError(str(exc)) from exc


def zstd_compress(content):
    """Compress as Zstandard."""
    return (zstd.compress(content) if zstd
            else zstandard.ZstdCompressor().compress(content))


@dataclass
class Compression:
    """How to compress and decompress."""

    decompress: object
    compress: object

    def text(self, raw):
        """Text inside."""
        return self.decompress(raw).decode('utf-8')

    def write(self, text):
        """Compress a text."""
        return self.compress(text.encode('utf-8'))


# -- Lists -----------------------------------------------------------------

ORDERS = {'be': 'big', 'le': 'little'}
SIGNED_CODECS = {f'i{size * 8}-{name}': (size, order)
                 for name, order in ORDERS.items() for size in (4, 8)}
FLOAT_CODECS = {f'f{size}-{name}': code + letter
                for name, code in (('be', '>'), ('le', '<'))
                for size, letter in ((32, 'f'), (64, 'd'))}
TIME_CODECS = {f'unix{kind}-{name}': (size, order, unit)
               for kind, size, unit in (
                   ('32', 4, 1), ('64', 8, 1), ('64-ms', 8, 1000),
                   ('64-us', 8, 10 ** 6))
               for name, order in ORDERS.items()}
COMPRESSIONS = {
    'zlib': Compression(partial(inflate, zlib.MAX_WBITS),
                        partial(deflate, zlib.MAX_WBITS)),
    'gzip': Compression(partial(inflate, zlib.MAX_WBITS | 16),
                        partial(deflate, zlib.MAX_WBITS | 16)),
}
if zstd or zstandard:
    COMPRESSIONS['zstd'] = Compression(zstd_decompress, zstd_compress)

FORMATS = {
    **{name: Format(partial(read_signed, *options),
                    partial(write_signed, *options))
       for name, options in SIGNED_CODECS.items()},
    **{name: Format(partial(read_float, code), partial(write_float, code))
       for name, code in FLOAT_CODECS.items()},
    **{name: Format(partial(read_time, *options),
                    partial(write_time, *options))
       for name, options in TIME_CODECS.items()},
    'uuid': Format(read_uuid, write_uuid),
    'msgpack': Format(read_msgpack, write_msgpack, msgpack_text),
    # ``core`` finds out whether there is a text or JSON inside.
    **{name: Format(item.text, item.write, item.text)
       for name, item in COMPRESSIONS.items()},
}
DOCUMENT_CODECS = ('msgpack', *COMPRESSIONS)  # They can hold a document.


def is_read_only(codec):
    """Tell whether a format cannot be written."""
    item = FORMATS.get(codec)
    return item is not None and item.write is None


def has_json_text(codec):
    """Tell whether the text of a form may be JSON, besides ``json``."""
    item = FORMATS.get(codec)
    return codec in DOCUMENT_CODECS or item is not None and item.plugin
