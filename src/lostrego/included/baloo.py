"""Index of Baloo, the file search of KDE.

Its values are only read: the tables of the index depend on one another, so a
value changed on its own would leave it damaged. Every function raises
``ValueError`` if the bytes are not what it expects.
"""

import re
import struct
from datetime import datetime, timedelta

EPOCH = datetime(1970, 1, 1)
# Each term ends in 00 or, if only what is added to the previous one is
# stored, in 01. The first one is always whole.
TERMS_RE = re.compile('[^\0\1]++\0(?:[^\0\1]++[\0\1])*+')
PIECE_RE = re.compile('([^\0\1]+)([\0\1])')
TYPES = {str(number): name for number, name in enumerate((
    'empty', 'archive', 'audio', 'video', 'image', 'document', 'spreadsheet',
    'presentation', 'text', 'folder'))}
# Names that KFileMetaData gives to its properties, by their number.
PROPERTIES = '''
    empty bitRate channels duration genre sampleRate trackNumber releaseYear
    comment artist album albumArtist composer lyricist author title subject
    generator pageCount wordCount lineCount language copyright publisher
    creationDate keywords width height aspectRatio frameRate manufacturer
    model imageDateTime imageOrientation photoFlash photoPixelXDimension
    photoPixelYDimension photoDateTimeOriginal photoFocalLength
    photoFocalLengthIn35mmFilm photoExposureTime photoFNumber
    photoApertureValue photoExposureBiasValue photoWhiteBalance
    photoMeteringMode photoISOSpeedRatings photoSaturation photoSharpness
    photoGpsLatitude photoGpsLongitude photoGpsAltitude translationUnitsTotal
    translationUnitsWithTranslation translationUnitsWithDraftTranslation
    translationLastAuthor translationLastUpDate translationTemplateDate
    originUrl originEmailSubject originEmailSender originEmailMessageId
    discNumber location performer ensemble arranger conductor opus label
    compilation license embeddedRating lyrics replayGainAlbumPeak
    replayGainAlbumGain replayGainTrackPeak replayGainTrackGain description
    videoCodec audioCodec pixelFormat colorSpace
    assistiveAlternateDescription
'''.split()


def split_terms(raw):
    """Whole terms of ``docterms``, ``docfilenameterms`` or the like."""
    text = raw.decode('utf-8')
    if not TERMS_RE.fullmatch(text):
        raise ValueError('They are not terms of Baloo')
    terms, term = [], ''
    for piece, end in PIECE_RE.findall(text):
        term = term + piece if end == '\1' else piece
        terms.append(term)
    return terms


def read_terms(raw):
    """Document with what the prefix of each term says.

    The words of the tags are left out, because the whole tags are there.
    """
    names, types, mime, tags, comment = [], [], [], [], []
    properties, words, other, rating = {}, [], [], None
    prefixes = {'F': names, 'M': mime, 'C': comment}
    for term in split_terms(raw):
        prefix, rest = term[0], term[1:]
        if prefix in prefixes:
            prefixes[prefix].append(rest)
        elif not 'A' <= prefix <= 'Z':
            words.append(term)
        elif prefix == 'X' and (match := re.match(r'([0-9]+)-', rest)):
            number = int(match[1])
            name = (PROPERTIES[number] if number < len(PROPERTIES)
                    else match[1])
            properties.setdefault(name, []).append(rest[match.end():])
        elif prefix == 'T' and rest in TYPES:
            types.append(TYPES[rest])
        elif term.startswith('TAG-'):
            tags.append(term[4:])
        elif prefix == 'R' and re.fullmatch('[0-9]+', rest):
            rating = int(rest)
        elif not term.startswith('TA'):
            other.append(term)
    document = {
        'name': names, 'type': types[0] if len(types) == 1 else types,
        'mime': mime, 'rating': rating, 'tags': tags, 'comment': comment,
        'properties': properties, 'words': words, 'other': other}
    return {name: value for name, value in document.items()
            if value not in (None, [], {})}


def read_entry(raw):
    """Document with a value of ``idfilename``: the folder and the name."""
    if len(raw) < 9:
        raise ValueError('There is no name')
    return {'parent': int.from_bytes(raw[:8], 'little'),
            'name': raw[8:].decode('utf-8')}


def read_children(raw):
    """Document with a value of ``idtree``: the files in a folder."""
    count, rest = divmod(len(raw), 8)
    if not count or rest:
        raise ValueError('They are not keys of 8 bytes')
    # The number goes first because the list can have thousands of them.
    return {'count': count,
            'children': list(struct.unpack(f'<{count}Q', raw))}


def read_times(raw):
    """Document with the dates, in UTC, of ``documenttimedb``."""
    if len(raw) != 8:
        raise ValueError(f'{len(raw)} bytes instead of 8')
    return {name: (EPOCH + timedelta(seconds=seconds)).isoformat(' ')
            for name, seconds in zip(('mtime', 'ctime'),
                                     struct.unpack('<II', raw))}


FORMATS = {'baloo': read_terms, 'idfilename': read_entry,
           'idtree': read_children, 'mtime/ctime': read_times}
