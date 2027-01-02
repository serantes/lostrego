"""Plugins that add formats, and the window where they are chosen."""

import json
import struct

import pytest
from PySide6.QtCore import QPoint, QRect, QSettings, QSize, Qt
from PySide6.QtGui import QDesktopServices
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QCheckBox,
    QFileDialog,
    QLabel,
    QMessageBox,
    QPushButton,
)

from lostrego import changes, core, formats, plugins, query
from lostrego.app import parse_args
from lostrego.dialogs import RecordDialog, RowDialog, SettingsDialog
from lostrego.main_window import MainWindow

BALOO = 'included/baloo'
# The first format cannot be written; the second one is a document that can.
SAMPLE = '''
"""Points of a map.

More text.
"""
import json
import struct


def read_name(raw):
    return raw.decode('utf-8').upper()


def read_point(raw):
    x, y = struct.unpack('<hh', raw)
    return {'x': x, 'y': y}


def write_point(text):
    point = json.loads(text)
    return struct.pack('<hh', point['x'], point['y'])


FORMATS = {'name': read_name, 'point': (read_point, write_point)}
'''
POINT = struct.pack('<hh', 3, -4)


@pytest.fixture(name='folder')
def folder_fixture(tmp_path, monkeypatch):
    """Folder of the plugins, with one called ``points``."""
    monkeypatch.setenv('XDG_DATA_HOME', str(tmp_path / 'data'))
    folder = plugins.user_folder()
    folder.mkdir(parents=True)
    (folder / 'points.py').write_text(SAMPLE, encoding='utf-8')
    yield folder
    plugins.unload()


@pytest.fixture(name='db')
def db_fixture(tmp_path):
    """Database with a table of points."""
    manager = core.LmdbManager()
    manager.create(tmp_path / 'db', map_size=2 ** 24)
    manager.create_table('points')
    manager.save_record('points', b'a', POINT)
    manager.save_record('points', b'b', struct.pack('<hh', 10, 20))
    yield manager
    manager.close()


def load_source(folder, source):
    """Load a plugin with only a source, and return it."""
    (folder / 'new.py').write_text(source, encoding='utf-8')
    return next(plugin for plugin in plugins.load(['new'])
                if plugin.key == 'new')


# -- Loading ---------------------------------------------------------------

def test_user_folder(tmp_path, monkeypatch):
    """The folder is the one of the data of the user."""
    end = ('iserantes', 'lostrego', 'plugins')
    monkeypatch.setenv('XDG_DATA_HOME', str(tmp_path))
    assert plugins.user_folder() == tmp_path.joinpath(*end)
    monkeypatch.setenv('HOME', str(tmp_path / 'home'))
    for value in ('', 'relative'):  # The specification says to ignore them.
        monkeypatch.setenv('XDG_DATA_HOME', value)
        assert plugins.user_folder() == (
            tmp_path / 'home' / '.local' / 'share').joinpath(*end)


def test_find(folder):
    """They are listed without being run, and those missing are told."""
    (folder / 'danger.py').write_text('raise SystemExit')
    (folder / 'wrong.py').write_text('def')
    (folder / 'binary.py').write_bytes(b'\0\xff')
    for name in ('_helper.py', '.hidden.py', 'notes.txt'):
        (folder / name).write_text('')
    found = {plugin.key: plugin for plugin in plugins.find(['points', 'old'])}
    assert list(found) == [BALOO, 'binary', 'danger', 'points', 'wrong',
                           'old']
    assert [key for key, plugin in found.items() if plugin.enabled] == [
        'points', 'old']
    assert found['points'].description == 'Points of a map.'
    assert found[BALOO].description.startswith('Index of Baloo')
    assert found['wrong'].problem.startswith('SyntaxError')
    assert found['binary'].problem and not found['danger'].problem
    assert found['old'].problem == 'The file is missing'
    assert not any(item.plugin for item in formats.FORMATS.values())


def test_no_folder(tmp_path, monkeypatch):
    """Only the included one is there, and it is not enabled."""
    monkeypatch.setenv('XDG_DATA_HOME', str(tmp_path / 'none'))
    plugin, = plugins.load()
    assert plugin.key == BALOO and not plugin.enabled and not plugin.formats
    assert core.available_codecs() == core.CODECS


def test_load(folder):
    """Only the chosen ones are run, and they can be removed."""
    found = {plugin.key: plugin for plugin in plugins.load(['points'])}
    assert found['points'].formats == ('name', 'point')
    assert not found['points'].problem and not found[BALOO].formats
    assert core.available_codecs() == (*core.CODECS, 'name', 'point')
    assert core.decode(b'ana', 'name') == 'ANA'
    assert core.to_text(b'ana', 'name') == 'ANA'
    assert core.decode(POINT, 'point') == {'x': 3, 'y': -4}
    assert core.to_text(POINT, 'point') == '{"x": 3, "y": -4}'
    assert core.encode('{"y": -4, "x": 3}', 'point') == POINT
    with pytest.raises(ValueError, match='only for reading'):
        core.encode('ANA', 'name')
    assert formats.is_read_only('name') and not formats.is_read_only('point')
    # Nothing is written next to the plugins.
    assert [path.name for path in folder.iterdir()] == ['points.py']
    plugins.load([BALOO])
    assert core.available_codecs() == (*core.CODECS, 'baloo', 'idfilename',
                                       'idtree', 'mtime/ctime')
    plugins.unload()
    assert core.available_codecs() == core.CODECS


def test_changed_file(folder):
    """Loading again takes the current contents."""
    load_source(folder, 'FORMATS = {"new": lambda raw: 1}')
    assert core.decode(b'', 'new') == 1
    load_source(folder, 'FORMATS = {"new": lambda raw: 2}')
    assert core.decode(b'', 'new') == 2


@pytest.mark.parametrize('source, problem', [
    ('def', 'SyntaxError'),
    ('\n1 / 0', 'ZeroDivisionError: division by zero (line 2)'),
    ('import not_installed', 'ModuleNotFoundError'),
    ('import sys\nsys.exit()', 'SystemExit (line 2)'),
    ('', 'no dictionary FORMATS'),
    ('FORMATS = [len]', 'no dictionary FORMATS'),
    ('FORMATS = {}', 'no dictionary FORMATS'),
    ('FORMATS = {3: len}', '3 cannot be the name'),
    ('FORMATS = {"": len}', 'cannot be the name'),
    ('FORMATS = {"a\\n": len}', 'cannot be the name'),
    ('FORMATS = {"auto": len}', 'already a format auto'),
    ('FORMATS = {"uuid": len}', 'already a format uuid'),
    ('FORMATS = {"json formatted": len}', 'already a format json formatted'),
    ('FORMATS = {"point": len}', 'already a format point'),
    ('FORMATS = {"ok": len, "new": "len"}', 'needs a function'),
    ('FORMATS = {"new": (len, len, len)}', 'needs a function'),
    ('FORMATS = {"new": (len, 3)}', 'needs a function')])
def test_faulty_plugins(folder, source, problem):
    """A plugin that fails adds nothing, and the others work."""
    (folder / 'zzz.py').write_text(source, encoding='utf-8')
    found = {plugin.key: plugin
             for plugin in plugins.load(['zzz', 'points', BALOO])}
    assert problem in found['zzz'].problem and not found['zzz'].formats
    assert core.available_codecs() == (
        *core.CODECS, 'baloo', 'idfilename', 'idtree', 'mtime/ctime', 'name',
        'point')


def test_dataclasses(folder):
    """A plugin can use what needs its module to be registered."""
    plugin = load_source(folder, '''
from __future__ import annotations
from dataclasses import asdict, dataclass

@dataclass
class Size:
    size: int

FORMATS = {'new': lambda raw: asdict(Size(len(raw)))}
''')
    assert not plugin.problem
    assert core.decode(b'abc', 'new') == {'size': 3}


# -- Data ------------------------------------------------------------------

@pytest.mark.parametrize('result, value', [
    ('(1, "a")', [1, 'a']), ('{1: (2,)}', {'1': [2]}), ('None', None),
    ('True', True), ('1.5', 1.5), ('2 ** 70', 2 ** 70), ('"a"', 'a'),
    ('{"a": [1, {"b": (1.5, None)}]}', {'a': [1, {'b': [1.5, None]}]}),
    ('[[2 ** 70, {"a": {}}]]', [[2 ** 70, {'a': {}}]])])
def test_values(folder, result, value):
    """What is returned has the types of JSON."""
    plugin = load_source(folder, f'FORMATS = {{"new": lambda raw: {result}}}')
    found = core.decode(b'x', 'new')
    assert found == value and type(found) is type(value)
    core.display(found)
    assert not plugin.problem


@pytest.mark.parametrize('result, problem', [
    # They are the way to say that the data does not fit.
    ('int("x")', ''), ('raw.decode("utf-8")', ''), ('float("nan")', ''),
    ('struct.unpack("<I", raw)', ''), ('10 ** 5000', ''),
    ('{"a": [float("inf")]}', ''), ('[10 ** 5000]', ''),
    # These are mistakes of the plugin.
    ('raw[9]', 'IndexError: index out of range (line 2)'),
    ('sys.exit()', 'SystemExit (line 2)'),
    ('b"a"', 'TypeError: Object of type bytes is not JSON serializable'),
    ('{"a": {1}}', 'TypeError: Object of type set is not JSON')])
def test_errors(folder, result, problem):
    """The value is shown as bytes, and only the mistakes are noted."""
    plugin = load_source(
        folder, f'import struct, sys\nread = lambda raw: {result}\n'
        'FORMATS = {"new": read}')
    assert core.decode(b'\xff', 'new') == b'\xff'
    with pytest.raises(ValueError):
        core.to_text(b'\xff', 'new')
    assert plugin.problem.startswith(problem)
    assert bool(plugin.problem) == bool(problem)


def test_first_error(folder):
    """Of several errors, the first one is kept."""
    plugin = load_source(folder, 'FORMATS = {"new": lambda raw: {}[raw]}')
    core.decode(b'a', 'new')
    core.decode(b'b', 'new')
    assert plugin.problem == "KeyError: b'a' (line 1)"


@pytest.mark.parametrize('result, raw', [
    ('b"a"', b'a'), ('bytearray(b"a")', b'a'), ('text', None),
    ('None', None), ('{}["a"]', None)])
def test_writing(folder, result, raw):
    """Only bytes can be written."""
    plugin = load_source(
        folder, f'FORMATS = {{"new": (bytes.hex, lambda text: {result})}}')
    if raw is not None:
        assert core.encode('x', 'new') == raw and not plugin.problem
    else:
        with pytest.raises(ValueError, match='The plugin has failed'):
            core.encode('x', 'new')
        assert plugin.problem


# -- Queries ---------------------------------------------------------------

def run(manager, text, codecs=('auto', 'point')):
    """Run a query."""
    parsed = query.parse(text)
    function = {'update': changes.execute_update,
                'insert': changes.execute_insert}.get(parsed.action,
                                                      query.execute)
    return function(manager, parsed, codecs)


def test_query_changes(db, folder):
    """The documents of a format with both functions can be changed."""
    assert folder and plugins.load(['points'])
    assert run(db, 'SELECT key, value.y FROM points WHERE value.x > 2 '
                   'ORDER BY value.y DESC').rows == [['b', 20], ['a', -4]]
    assert run(db, 'UPDATE points SET value.x = value.x + 1 '
                   "WHERE key = 'a'") == 1
    assert run(db, 'UPDATE points SET value.x = value.x') == 0
    assert run(db, "INSERT INTO points (key, value.x, value.y) "
                   "VALUES ('c', 1, 2)") == 1
    assert run(db, "INSERT INTO points (key, value) "
                   "VALUES ('d', '{\"x\": 5, \"y\": 6}')") == 1
    assert db.page('points').records == [
        (b'a', struct.pack('<hh', 4, -4)), (b'b', struct.pack('<hh', 10, 20)),
        (b'c', struct.pack('<hh', 1, 2)), (b'd', struct.pack('<hh', 5, 6))]


@pytest.mark.parametrize('text', [
    "UPDATE points SET value.x = 'a'", 'UPDATE points SET value.x = 99999',
    "UPDATE points SET value.x = X'00'", "UPDATE points SET value = 'a'",
    "INSERT INTO points (key, value.x) VALUES ('c', 1)"])
def test_invalid_changes(db, folder, text):
    """What the plugin does not accept cancels the whole query."""
    assert folder and plugins.load(['points'])
    before = db.page('points').records
    with pytest.raises(query.QueryError):
        run(db, text)
    assert db.page('points').records == before


def test_missing_format(db, folder):
    """Without its plugin, a format is not taken for another one."""
    assert folder
    for text in ('SELECT * FROM points', 'UPDATE points SET value.x = 1',
                 "INSERT INTO points (key, value) VALUES ('c', 1)"):
        for codecs in (('auto', 'point'), ('point', 'auto')):
            with pytest.raises(query.QueryError, match='point is not avail'):
                run(db, text, codecs)
    for function, data in ((core.encode, 'a'), (core.to_text, b'a')):
        with pytest.raises(ValueError, match='not available'):
            function(data, 'point')


def test_joins(db, folder):
    """A key is only found if the format can write it."""
    assert folder and plugins.load(['points'])
    db.create_table('keys')
    db.save_record('keys', POINT, b'found')
    parsed = query.parse(
        'SELECT p.key, k.value FROM points AS p JOIN keys AS k '
        "ON k.key = 'ANA'")
    parsed.joins[0].codecs = 'name', 'auto'
    with pytest.raises(query.QueryError, match='cannot be looked up'):
        query.execute(db, parsed, ('auto', 'point'))


# -- Window ----------------------------------------------------------------

def settle(window):
    """Process events until there are no jobs left."""
    for _ in range(1000):
        QApplication.instance().processEvents()
        if not window.pending:
            return
        QTest.qWait(5)
    raise AssertionError('The jobs have not finished')


@pytest.fixture(name='start')
def start_fixture(tmp_path, db, folder, monkeypatch):
    """Function that opens a window, with the same settings each time."""
    app = QApplication.instance() or QApplication([])
    path = str(tmp_path / 'db')
    db.close()
    messages, windows = [], []
    monkeypatch.setattr(QMessageBox, 'warning',
                        lambda *args: messages.append(args[2]))
    monkeypatch.setattr(
        'lostrego.main_window.QSettings', lambda *_: QSettings(
            str(tmp_path / 'conf.ini'), QSettings.Format.IniFormat))

    def start(*enabled, wait=True):
        for window in windows:
            window.close()
        if enabled:
            settings = QSettings(str(tmp_path / 'conf.ini'),
                                 QSettings.Format.IniFormat)
            settings.setValue('plugins', json.dumps(enabled))
            settings.sync()
        window = MainWindow(parse_args(
            ['--refresh-seconds', '0', '--no-readonly', '--db-path', path]))
        window.messages = messages
        windows.append(window)
        window.show()
        window.open_initial()
        if wait:
            settle(window)
        return window

    assert folder and app
    yield start
    for window in windows:
        window.close()


def choose(window, monkeypatch, *keys):
    """Choose some plugins in the settings; return the texts of the list."""
    shown = []

    def accept(dialog):
        for index in range(dialog.plugins.count()):
            item = dialog.plugins.item(index)
            shown.append(item.text())
            item.setCheckState(
                Qt.CheckState.Checked if item.data(Qt.ItemDataRole.UserRole)
                in keys else Qt.CheckState.Unchecked)
        return True

    monkeypatch.setattr(SettingsDialog, 'exec', accept)
    window.edit_settings()
    settle(window)
    return shown


def names(window):
    """Formats that the list of the values has."""
    return [window.value_codec.itemText(index)
            for index in range(window.value_codec.count())]


def test_settings(start, monkeypatch):
    """The formats appear and disappear with the plugin."""
    window = start()
    assert window.table == 'points' and names(window) == [*core.CODECS]
    shown = choose(window, monkeypatch)
    assert shown == [f'{BALOO}: Index of Baloo, the file search of KDE.',
                     'points: Points of a map.']
    assert window.settings.value('plugins') is None  # Nothing to load.

    choose(window, monkeypatch, 'points')
    assert names(window) == [*core.CODECS, 'name', 'point']
    assert window.current_codecs() == ('auto', 'auto')
    window.value_codec.setCurrentText('point')
    settle(window)
    assert window.data_model.rows[0][1] == '{"x": 3, "y": -4}'
    assert 'Formats: name, point' in choose(window, monkeypatch, 'points')[1]
    assert window.current_codecs() == ('auto', 'point')
    assert window.data_model.rows[0][1] == '{"x": 3, "y": -4}'

    # Without it, the format of the table is not forgotten.
    choose(window, monkeypatch)
    assert names(window) == [*core.CODECS]
    assert window.current_codecs() == ('auto', 'auto')
    assert window.change_label.text() == (
        '● Format point not available: see Settings')
    assert window.data_model.rows[0][1] == '0x0300fcff'
    assert window.codecs == {'points': ('auto', 'point')}
    window.key_codec.setCurrentText('hex')
    settle(window)
    assert window.codecs == {'points': ('hex', 'point')}
    window = start()
    assert window.codecs == {'points': ('hex', 'point')}
    assert window.current_codecs() == ('hex', 'auto')
    assert 'not available' in window.change_label.text()
    choose(window, monkeypatch, 'points')
    assert window.current_codecs() == ('hex', 'point')
    assert not window.change_label.text() and not window.messages

    # Another one replaces it.
    choose(window, monkeypatch)
    window.value_codec.setCurrentText('hex')
    window.value_codec.setCurrentText('auto')
    settle(window)
    assert window.codecs == {'points': ('hex', 'auto')}
    assert not window.change_label.text()


def test_missing_format_in_window(start, monkeypatch):
    """Nothing is queried or imported as if it had another format."""
    window = start('points')
    window.value_codec.setCurrentText('point')
    settle(window)

    def ask(text):
        window.query_edit.setPlainText(text)
        window.run_query()
        settle(window)
        return window.query_label.text()

    assert ask('SELECT value.x FROM points').startswith('2 rows')
    assert window.query_model.rows == [['3'], ['10']]
    choose(window, monkeypatch)
    for text in ('SELECT * FROM points', 'EXPLAIN SELECT * FROM points',
                 'DELETE FROM points WHERE value.x IS NULL',
                 'SELECT * FROM @main AS m JOIN points AS p ON p.key = m.key'):
        assert ask(text).startswith(
            'The format point of points is not available')
    assert ask('SELECT COUNT(*) FROM @main').startswith('1 rows')
    monkeypatch.setattr(QFileDialog, 'getOpenFileName',
                        lambda *_: pytest.fail('It should not ask'))
    window.import_file()
    assert window.messages.pop().startswith('The format point of points')
    assert not window.messages


def test_startup(start, folder):
    """They are loaded before the database, and a failure is told."""
    (folder / 'bad.py').write_text('import not_installed')
    window = start('points', 'bad', 'gone', wait=False)
    settle(window)
    assert names(window) == [*core.CODECS, 'name', 'point']
    assert window.table == 'points' and window.data_model.rows
    message, = window.messages
    assert 'bad: ModuleNotFoundError' in message
    assert 'gone: The file is missing' in message
    log = window.log.toPlainText()
    assert log.count('Plugin bad: ModuleNotFoundError') == 1
    assert log.count('Plugin gone: The file is missing') == 1


def test_failure_with_data(start, folder, monkeypatch):
    """An error with some data is told once, and the rest works."""
    (folder / 'bad.py').write_text(
        'FORMATS = {"bad": lambda raw: raw.decode("latin-1")[5:][0]}')
    window = start('bad')
    assert not window.messages
    window.value_codec.setCurrentText('bad')
    settle(window)
    assert window.data_model.rows[0][1] == '0x0300fcff'
    assert window.change_label.text() == '● Plugin bad failed: see Maintenance'
    window.refresh()
    settle(window)
    assert window.log.toPlainText().count('Plugin bad: IndexError') == 1
    shown = choose(window, monkeypatch, 'bad')
    assert '⚠ IndexError' in shown[1]
    assert not window.messages


@pytest.mark.parametrize('stored', ['damaged', '3', '{"a": 1}', '[3, null]'])
def test_damaged_setting(start, stored):
    """Damaged settings are as none."""
    window = start()
    window.settings.setValue('plugins', stored)
    assert window.enabled_plugins() == []


def test_folder_button(tmp_path, monkeypatch):
    """The folder is created to put plugins in it."""
    app = QApplication.instance() or QApplication([])
    opened, messages = [], []
    monkeypatch.setenv('XDG_DATA_HOME', str(tmp_path))
    monkeypatch.setattr(QDesktopServices, 'openUrl', opened.append)
    monkeypatch.setattr(QMessageBox, 'warning',
                        lambda *args: messages.append(args[2]))
    dialog = SettingsDialog(1, False, True, False)
    dialog.open_folder()
    assert plugins.user_folder().is_dir()
    assert opened[0].toLocalFile() == str(plugins.user_folder())
    (tmp_path / 'file').write_text('')
    monkeypatch.setenv('XDG_DATA_HOME', str(tmp_path / 'file'))
    dialog.open_folder()
    assert len(opened) == len(messages) == 1 and app is not None


@pytest.mark.parametrize('points', [9, 20])
def test_settings_size(folder, points):
    """Nothing is cut nor overlaps, even as small as the window can be."""
    app = QApplication.instance() or QApplication([])
    previous, font = app.font(), app.font()
    font.setPointSize(points)
    app.setFont(font)
    try:
        dialog = SettingsDialog(1, False, True, False, plugins.find())
        dialog.show()
        for size in (dialog.size(), QSize(1, 1)):
            dialog.resize(size)
            app.processEvents()
            controls = [dialog.plugins, *(
                widget for kind in (QLabel, QCheckBox, QPushButton)
                for widget in dialog.findChildren(kind)
                if widget.isVisible())]
            assert len(controls) >= 8
            areas = []
            for widget in controls:
                if widget is not dialog.plugins:
                    assert widget.width() >= widget.sizeHint().width()
                    assert widget.height() >= widget.sizeHint().height()
                area = QRect(widget.mapTo(dialog, QPoint()), widget.size())
                assert dialog.rect().contains(area)
                assert not any(area.intersects(other) for other in areas)
                areas.append(area)
            # Several plugins can be seen, and the text is not cut.
            line = dialog.plugins.fontMetrics().lineSpacing()
            assert dialog.plugins.viewport().height() > 6 * line
            assert not dialog.plugins.horizontalScrollBar().isVisible()
        dialog.close()
    finally:
        app.setFont(previous)
    assert folder


def test_forms(folder):
    """The forms let the formats with both functions be edited."""
    app = QApplication.instance() or QApplication([])
    assert folder and plugins.load(['points'])
    flags = {'integerkey': False, 'integerdup': False}
    dialog = RecordDialog(('auto', 'point'), flags, (b'k', POINT))
    assert dialog.value_edit.toPlainText() == '{"x": 3, "y": -4}'
    assert not dialog.value_edit.isReadOnly()
    dialog.value_edit.setPlainText('{"x": 5, "y": -4}')
    assert dialog.problem() is None
    assert dialog.values() == (b'k', struct.pack('<hh', 5, -4))
    dialog.value_edit.setPlainText('{"x": 5}')
    assert "KeyError: 'y'" in dialog.problem()
    dialog = RecordDialog(('auto', 'name'), flags, (b'k', b'ana'))
    assert dialog.value_edit.toPlainText() == 'ANA'
    assert dialog.value_edit.isReadOnly() and dialog.values() == (b'k', b'ana')
    stored = query.Stored(POINT, 'point', False)
    dialog = RowDialog(['value'], [core.decode(POINT, 'point')],
                       stored=[stored])
    field, = dialog.fields
    assert field.codec == 'point' and field.fits('json formatted')
    assert not field.fits('baloo') and field.fits('hex')
    assert app is not None
