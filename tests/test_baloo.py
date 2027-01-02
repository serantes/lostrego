"""Included plugin with the formats of the index of Baloo."""

import json
import struct

import pytest
from PySide6.QtWidgets import QApplication

from lostrego import changes, core, plugins, query
from lostrego.dialogs import RecordDialog
from lostrego.formats import is_read_only
from lostrego.included import baloo

# Like the real ones: the terms are sorted and those that start with the
# previous one only have the rest, ended in 01.
XATTR = (b'C2\0.5\1Cdetail\0ed\1R10\0TAG-Viajes\0/Kioto\1TAG-\xc3\x81vila\0'
         b'TAkioto\0TAviajes\0')
TERMS = b'Mimage\0Mjpeg\0T4\0X14-ana\0X26-4000\0X999-x\0playa\0s\1'
ID = 53021371334145
VALUES = [
    ('baloo', XATTR, {
        'rating': 10, 'tags': ['Viajes', 'Viajes/Kioto', 'Ávila'],
        'comment': ['2', '2.5', 'detail', 'detailed']}),
    ('baloo', TERMS, {
        'type': 'image', 'mime': ['image', 'jpeg'],
        'properties': {'author': ['ana'], 'width': ['4000'], '999': ['x']},
        'words': ['playa', 'playas']}),
    ('baloo', b'F0\x009\x014121\x01Fpng\0', {
        'name': ['0', '09', '094121', 'png']}),
    ('baloo', b'T5\0T6\0', {'type': ['document', 'spreadsheet']}),
    # A piece that looks like another term, and prefixes not known.
    ('baloo', b'Cfoo\0TAG-x\1Q1\0T10\0', {
        'comment': ['foo', 'fooTAG-x'], 'other': ['Q1', 'T10']}),
    ('idtree', struct.pack('<QQ', 3, ID), {
        'count': 2, 'children': [3, ID]}),
    ('idfilename', struct.pack('<Q', ID) + 'playa ñ.jpg'.encode(), {
        'parent': ID, 'name': 'playa ñ.jpg'}),
    ('mtime/ctime', struct.pack('<II', 1750000000, 1750003600), {
        'mtime': '2025-06-15 15:06:40', 'ctime': '2025-06-15 16:06:40'}),
    ('mtime/ctime', b'\xff' * 8, {
        'mtime': '2106-02-07 06:28:15', 'ctime': '2106-02-07 06:28:15'})]


@pytest.fixture(autouse=True)
def plugin_fixture():
    """Load the plugin, which is disabled by default."""
    plugins.load(['included/baloo'])
    yield
    plugins.unload()


@pytest.fixture(name='db')
def db_fixture(tmp_path):
    """Small index, with the tables that are queried."""
    manager = core.LmdbManager()
    manager.create(tmp_path / 'db', map_size=2 ** 24)
    for table, records in {
            'idfilename': {1: bytes(8) + b'fotos',
                           ID: struct.pack('<Q', 1) + b'playa.jpg'},
            'docxatrrterms': {ID: XATTR},
            'idtree': {1: struct.pack('<QQ', 3, ID)},
            'documenttimedb': {1: bytes(8), ID: struct.pack(
                '<II', 1750000000, 1750003600)}}.items():
        manager.create_table(table, integerkey=True)
        for key, value in records.items():
            manager.save_record(table, struct.pack('<Q', key), value)
    yield manager
    manager.close()


@pytest.mark.parametrize('codec, raw, value', VALUES)
def test_read(codec, raw, value):
    """Each value is a document, which is only for reading."""
    assert core.decode(raw, codec) == value
    text = core.to_text(raw, codec)
    assert json.loads(text) == value
    with pytest.raises(ValueError, match='only for reading'):
        core.encode(text, codec)


@pytest.mark.parametrize('codec, values', [
    ('baloo', (b'', b'a', b'\0', b'a\1', b'a\0\0', b'a\0b', b'\0a\0',
               b'\xff\0')),
    ('idfilename', (b'', b'1234567', bytes(8), bytes(8) + b'\xff')),
    ('idtree', (b'', b'1234567', b'123456789')),
    ('mtime/ctime', (b'', b'1234567', b'123456789'))])
def test_damaged(codec, values):
    """What is not as expected is shown as bytes."""
    for raw in values:
        assert core.decode(raw, codec) == raw


def test_property_names():
    """Some numbers of KFileMetaData."""
    assert len(baloo.PROPERTIES) == 84
    for number, name in ((0, 'empty'), (27, 'height'), (41, 'photoFNumber'),
                         (62, 'discNumber'), (72, 'embeddedRating'),
                         (83, 'assistiveAlternateDescription')):
        assert baloo.PROPERTIES[number] == name


def test_queries(db):
    """The name, the folder, the date and the tags, in a single query."""
    parsed = query.parse('''
        SELECT f.value.name, folder.value.name, d.value.mtime,
               x.value.rating, x.value.tags.1
          FROM idfilename AS f
          JOIN idfilename AS folder ON folder.key = f.value.parent
          JOIN documenttimedb AS d ON d.key = f.key
          LEFT JOIN docxatrrterms AS x ON x.key = f.key
          WHERE d.value.mtime >= '2025-06-15' AND x.value.rating >= 8
            AND x.value.tags CONTAINS 'Kioto' LIMIT 5''')
    for join, codec in zip(parsed.joins, (
            'idfilename', 'mtime/ctime', 'baloo')):
        join.codecs = 'auto', codec
    result = query.execute(db, parsed, ('auto', 'idfilename'))
    assert result.rows == [
        ['playa.jpg', 'fotos', '2025-06-15 15:06:40', 10, 'Viajes/Kioto']]


def test_folders(db):
    """The number of files in a folder, and one of them."""
    parsed = query.parse('''
        SELECT f.value.name, t.value.count, child.value.name
          FROM idtree AS t
          JOIN idfilename AS f ON f.key = t.key
          JOIN idfilename AS child ON child.key = t.value.children.1
          WHERE t.value.count > 1 ORDER BY t.value.count DESC''')
    for join in parsed.joins:
        join.codecs = 'auto', 'idfilename'
    result = query.execute(db, parsed, ('auto', 'idtree'))
    assert result.rows == [['fotos', 2, 'playa.jpg']]


@pytest.mark.parametrize('table, codec, member', [
    ('docxatrrterms', 'baloo', 'rating'), ('idfilename', 'idfilename', 'name'),
    ('idtree', 'idtree', 'count'), ('documenttimedb', 'mtime/ctime', 'mtime')])
def test_queries_do_not_write(db, table, codec, member):
    """No query can replace the bytes with the document that is shown."""
    before = db.page(table).records
    codecs = 'auto', codec
    for text in (f'UPDATE {table} SET value.{member} = 1',
                 f"UPDATE {table} SET value = '{{}}'",
                 f'INSERT INTO {table} (key, value.{member}) VALUES (5, 1)',
                 f"INSERT INTO {table} (key, value) VALUES (5, '{{}}')"):
        parsed = query.parse(text)
        function = (changes.execute_update if parsed.action == 'update'
                    else changes.execute_insert)
        with pytest.raises(query.QueryError, match=codec):
            function(db, parsed, codecs)
    assert db.page(table).records == before
    # It changes nothing, and the bytes written as such are allowed.
    assert changes.execute_update(db, query.parse(
        f'UPDATE {table} SET value = value'), codecs) == 0
    assert changes.execute_insert(db, query.parse(
        f"INSERT INTO {table} (key, value) VALUES (5, X'00')"), codecs) == 1


@pytest.mark.parametrize('codec, raw', [
    (codec, raw) for codec, raw, _ in VALUES[:1] + VALUES[-4:-1]])
def test_form(codec, raw):
    """The form shows the document but does not let it be edited."""
    app = QApplication.instance() or QApplication([])
    flags = {'integerkey': False, 'integerdup': False}
    dialog = RecordDialog(('utf-8', codec), flags, (b'k', raw))
    edit, combo = dialog.value_edit, dialog.combos['value']
    assert combo.currentText() == codec
    assert json.loads(edit.toPlainText()) == core.decode(raw, codec)
    assert edit.isReadOnly() and not dialog.key_edit.isReadOnly()
    dialog.key_edit.setText('other')
    assert dialog.problem() is None
    assert dialog.values() == (b'other', raw)  # The same bytes.
    combo.setCurrentText('json formatted')
    assert edit.toPlainText().startswith('{\n  "') and edit.isReadOnly()
    assert dialog.values()[1] == raw
    combo.setCurrentText('hex')
    assert edit.toPlainText() == raw.hex() and not edit.isReadOnly()
    combo.setCurrentText(codec)
    assert edit.isReadOnly() and dialog.values()[1] == raw
    # A new record starts with a format that can be written.
    dialog = RecordDialog(('utf-8', codec), flags)
    assert dialog.combos['value'].currentText() == 'hex'
    assert not dialog.value_edit.isReadOnly() and is_read_only(codec)
    assert app is not None
