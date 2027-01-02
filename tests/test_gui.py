"""Headless window test, with changes made by another process."""

import json
import subprocess
import sys
import threading
import time

import lmdb
import pytest
from PySide6.QtCore import QPoint, QSettings, Qt
from PySide6.QtGui import QKeySequence, QTextCursor
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QComboBox,
    QDialogButtonBox,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
)

from lostrego import (
    __version__,
    changes,
    core,
    dialogs,
    importing,
    main_window,
    processes,
)
from lostrego import query as query_language
from lostrego.app import parse_args
from lostrego.constants import ICON_PATH, MIB
from lostrego.dialogs import (
    CompareDialog,
    GoToDialog,
    ImportDialog,
    ReadersDialog,
    RecordDialog,
    RestoreDialog,
    RowDialog,
    SavedQueryDialog,
    SettingsDialog,
    ShortcutsDialog,
    SourceDialog,
)
from lostrego.main_window import MainWindow
from lostrego.widgets import GridModel


@pytest.fixture(name='window')
def window_fixture(tmp_path, monkeypatch):
    """Window with an open database and dialogs that answer themselves."""
    app = QApplication.instance() or QApplication([])
    manager = core.LmdbManager()
    manager.create(tmp_path / 'db', map_size=4 * core.MAX_PAGE_BYTES // 64)
    manager.create_table('people')
    for index in range(25):
        manager.save_record('people', b'p:%03d' % index,
                            b'{"name": "Ana %d"}' % index)
    manager.close()
    messages = []
    monkeypatch.setattr(QMessageBox, 'critical',
                        lambda *args: messages.append(args[2]))
    monkeypatch.setattr(QMessageBox, 'information',
                        lambda *args: messages.append(args[2]))
    monkeypatch.setattr(QMessageBox, 'warning',
                        lambda *args: messages.append(args[2]))
    monkeypatch.setattr(MainWindow, 'confirm', lambda *_: True)
    monkeypatch.setattr(ReadersDialog, 'exec', lambda _: None)
    window = MainWindow(parse_args(
        ['--page-size', '10', '--refresh-seconds', '1', '--no-readonly']))
    window.settings = QSettings(str(tmp_path / 'conf.ini'),
                                    QSettings.Format.IniFormat)
    window.apply_shortcuts()
    window.fill_queries()
    window.fill_saved()
    window.messages = messages
    window.show()
    window.open_database(str(tmp_path / 'db'))
    settle(app, window)
    yield window
    window.close()


def settle(app, window, seconds=0.0):
    """Process events until no jobs are left."""
    end = time.monotonic() + seconds
    while window.pending or time.monotonic() < end:
        app.processEvents()
        time.sleep(0.005)


def test_value_filter(window):
    """Filter by value, alone, with the key, and when superseded."""
    app = QApplication.instance()

    def keys():
        settle(app, window)
        return [key for key, _ in window.page.records]

    window.value_filter.setText('Ana 2')
    window.apply_filter()
    assert keys() == [b'p:002', *(b'p:%03d' % n for n in range(20, 25))]
    window.filter.setText('p:02')
    window.apply_filter()
    assert keys() == [b'p:%03d' % n for n in range(20, 25)]
    window.filter.clear()
    assert len(keys()) == 6
    window.value_codec.setCurrentText('hex')
    assert keys() == []
    window.value_codec.setCurrentText('auto')
    assert len(keys()) == 6
    window.value_filter.setText('Ana')
    window.apply_filter()
    window.value_filter.clear()  # Replaces the search still queued.
    assert len(keys()) == 10
    assert window.page_filter == (b'', None)
    window.value_filter.setText('Ana 2')
    window.apply_filter()
    settle(app, window)
    window.select_table(None)
    assert keys() == []
    assert window.value_filter.text() == ''
    assert not window.messages


def test_late_results(window, monkeypatch):
    """What a job sends while the window is being closed is ignored."""
    errors, ended = [], threading.Event()
    monkeypatch.setattr(sys, 'excepthook', lambda *args: errors.append(args))
    window.submit('Good', lambda: None, errors.append)
    window.submit('Bad', lambda: 1 / 0, errors.append)
    window.submit('Last', ended.set, errors.append)
    assert ended.wait(10)
    window.close()
    QApplication.processEvents()
    assert not errors and not window.messages


def test_window(window, tmp_path):
    """Paging, queries, editing, conflict, full database and backup."""
    app = QApplication.instance()
    assert window.table == 'people'
    assert len(window.page.records) == 10
    window.next_page()
    settle(app, window)
    window.next_page()
    settle(app, window)
    assert len(window.page.records) == 5
    assert not window.next_button.isEnabled()
    window.previous_page()
    window.filter.setText('p:01')
    window.apply_filter()
    settle(app, window)
    assert window.page.records[0][0] == b'p:010'
    window.filter.clear()
    settle(app, window)
    assert window.page.records[0][0] == b'p:000'

    window.data_view.selectRow(2)
    record = window.page.records[2]
    subprocess.run([sys.executable, '-c', '''
import sys, lmdb
env = lmdb.open(sys.argv[1], max_dbs=4, map_size=0)
with env.begin(write=True) as txn:
    txn.put(b'p:002', b'theirs', db=env.open_db(b'people', txn=txn))
''', str(tmp_path / 'db')], check=True)
    settle(app, window, 2.5)
    assert window.page.records[2][1] == b'theirs'
    assert window.selected_rows() == [2]
    window.save_record('people', b'p:002', b'mine', record)
    settle(app, window, 0.2)
    assert window.page.records[2][1] == b'mine'

    window.query_edit.setPlainText(
        "SELECT value.name FROM people WHERE key > 'p:020'")
    window.run_query()
    settle(app, window)
    assert window.query_model.rows[0] == ['Ana 21']
    window.query_edit.setPlainText(
        "DELETE FROM people WHERE key > 'p:020'")
    window.run_query()
    settle(app, window, 0.2)
    assert window.tables['people'].entries == 21
    window.query_edit.setPlainText('SELECT nothing')
    window.run_query()
    assert 'fields' in window.query_label.text()

    window.save_record('people', b'large', b'x' * 5 * MIB, None)
    settle(app, window, 0.3)
    assert window.tables['people'].entries == 22
    window.submit('Backup', lambda: window.manager.backup(tmp_path / 'c'),
                  window.backed_up)
    window.check_database()
    window.show_readers()
    window.compact_database()
    settle(app, window, 0.2)
    assert '0 problems' in window.log.toPlainText()
    assert 'Compacted' in window.log.toPlainText()
    window.go_to_table('people')
    settle(app, window)
    assert window.table == 'people'
    window.submit('Drop', lambda: window.manager.drop_table('people'))
    window.load_page()
    settle(app, window, 0.2)
    assert window.table is None
    assert len(window.messages) == 1


def test_title(window):
    """The title shows the version, with and without an open database."""
    title = f'Lostrego {__version__}'
    assert window.windowTitle() == f'db — {title}'
    window.close_database()
    settle(QApplication.instance(), window)
    assert window.windowTitle() == title


def test_menus(window):
    """Each menu has its actions, in order."""
    menus = {menu.text().replace('&', ''):
             [action.text() for action in menu.menu().actions()]
             for menu in window.menuBar().actions()}
    assert list(menus) == ['File', 'Database', 'Settings', 'Help']
    assert menus['File'] == ['Open folder…', 'Open file…', 'New…', 'Close',
                             '', 'Quit']
    assert menus['Database'] == [
        'Refresh', 'Backup…', 'Restore…', 'Compare with a backup…']
    assert menus['Settings'] == ['Settings…', 'Keyboard shortcuts…']


def test_quit(window):
    """Ctrl+Q closes the window."""
    window.activateWindow()
    settle(QApplication.instance(), window)
    QTest.keyClick(window, Qt.Key.Key_Q, Qt.KeyboardModifier.ControlModifier)
    assert not window.isVisible()


def test_history(window, tmp_path, monkeypatch):
    """The history keeps the newest databases, up to the configured size."""
    def choose(size):
        def accept(dialog):
            dialog.history_size.setValue(size)
            return True
        monkeypatch.setattr(SettingsDialog, 'exec', accept)
        window.edit_settings()

    path = str(tmp_path / 'db')
    assert window.recent() == [path]
    for index in range(20):
        window.opened((f'/db{index}', False))
    assert window.recent() == [f'/db{index}' for index in range(19, 4, -1)]
    window.opened(('/db10', False))
    assert window.recent()[:2] == ['/db10', '/db19']
    assert len(window.recent()) == 15
    window.fill_recent()
    assert len(window.recent_menu.actions()) == 15
    choose(2)
    assert window.recent() == ['/db10', '/db19']
    window.opened(('/new', False))
    assert window.recent() == ['/new', '/db10']
    choose(0)
    assert window.recent() == []
    window.fill_recent()
    assert not window.recent_menu.actions()[0].isEnabled()


def test_delete_everything(window, monkeypatch):
    """DELETE without WHERE warns, and does nothing unless confirmed."""
    app = QApplication.instance()
    questions = []
    for answer, entries in ((False, 25), (True, 0)):
        monkeypatch.setattr(
            MainWindow, 'confirm', lambda *args, answer=answer:
            questions.append(args[2]) or answer)
        window.query_edit.setPlainText('DELETE FROM people')
        window.run_query()
        settle(app, window, 0.2)
        assert 'every record in "people" (25)' in questions[-1]
        assert window.tables['people'].entries == entries
    assert len(questions) == 2


def test_shortcuts(window, monkeypatch):
    """F9 runs the query until the user assigns another shortcut."""
    app = QApplication.instance()
    runs = []
    window.run_button.clicked.connect(lambda: runs.append(1))
    window.activateWindow()

    def press(key, modifier=Qt.KeyboardModifier.NoModifier):
        runs.clear()
        QTest.keyClick(window.query_edit, key, modifier)
        settle(app, window)
        return len(runs)

    def change(name, texts):
        def accept(dialog):
            dialog.set_values({name: texts})
            assert dialog.problem() is None
            return True
        monkeypatch.setattr(ShortcutsDialog, 'exec', accept)
        window.edit_shortcuts()

    window.query_edit.setPlainText('SELECT * FROM people')
    assert press(Qt.Key.Key_F9) == 0  # The Query tab is not visible.
    window.tabs.setCurrentIndex(1)
    window.query_edit.setFocus()
    settle(app, window)
    assert press(Qt.Key.Key_F9) == 1
    assert len(window.query_model.rows) == 25
    assert press(Qt.Key.Key_Return, Qt.KeyboardModifier.ControlModifier) == 1
    assert window.query_edit.toPlainText() == 'SELECT * FROM people'

    change('run', ['F8', ''])
    assert press(Qt.Key.Key_F9) == 0
    assert press(Qt.Key.Key_F8) == 1
    window.apply_shortcuts()  # As when starting again.
    assert press(Qt.Key.Key_F8) == 1
    change('run', ['', ''])
    assert press(Qt.Key.Key_F8) == 0
    change('run', window.default_shortcuts['run'])
    assert not window.settings.contains('shortcuts/run')
    assert press(Qt.Key.Key_F9) == 1


def test_shortcuts_dialog():
    """The same shortcut cannot be assigned to two actions."""
    app = QApplication.instance() or QApplication([])
    defaults = {'run': ['F9', ''], 'open': ['Ctrl+O', '']}
    dialog = ShortcutsDialog({'run': ('Run query', ['F9', '']),
                              'open': ('Open…', ['Ctrl+O', ''])}, defaults)
    assert dialog.problem() is None
    dialog.edits['open'][1].setKeySequence(QKeySequence('F9'))
    assert '"Run query" and "Open"' in dialog.problem()
    dialog.set_values(defaults)
    assert dialog.values() == defaults
    assert app is not None


def test_record_dialog():
    """Editing without changes keeps the exact bytes."""
    app = QApplication.instance() or QApplication([])
    flags = dict.fromkeys(core.TABLE_FLAGS, False)
    for record in ((b'k', b'a\r\nb'), (b'\x00\xff', b'{"a":  1}'),
                   (b'l\n', b''), (b'k', b'\x80')):
        dialog = RecordDialog(('auto', 'auto'), flags, record)
        assert dialog.values() == record
    dialog = RecordDialog(('u32-be', 'json'), flags)
    dialog.key_edit.setText('7')
    dialog.value_edit.setPlainText('{bad')
    assert 'json' in dialog.problem()
    dialog.value_edit.setPlainText('[1]')
    assert dialog.values() == (b'\x00\x00\x00\x07', b'[1]')
    assert app is not None


@pytest.mark.parametrize('text', [
    'a\u00a0b', 'a\u2028b', 'a\u2029b', 'a\ufdd0b', 'a\r\nb\rc'])
def test_record_dialog_keeps_characters(text):
    """Characters that Qt replaces are neither lost nor changed."""
    app = QApplication.instance() or QApplication([])
    flags = dict.fromkeys(core.TABLE_FLAGS, False)
    record = (b'k', text.encode())
    dialog = RecordDialog(('auto', 'auto'), flags, record)
    assert dialog.values() == record
    for codec in ('hex', 'utf-8', 'hex', 'json formatted', 'utf-8'):
        dialog.combos['value'].setCurrentText(codec)
        assert dialog.values() == record
    key = (text.encode(), b'v')
    assert RecordDialog(('auto', 'auto'), flags, key).values() == key
    assert app is not None


def test_record_dialog_edits_special_spaces():
    """Editing a value only changes what is typed."""
    app = QApplication.instance() or QApplication([])
    flags = dict.fromkeys(core.TABLE_FLAGS, False)
    dialog = RecordDialog(('auto', 'auto'), flags,
                          (b'k', 'a\u00a0b\u2028c\nd'.encode()))
    dialog.value_edit.moveCursor(QTextCursor.MoveOperation.End)
    dialog.value_edit.insertPlainText('!')
    assert dialog.values()[1].decode() == 'a\u00a0b\u2028c\nd!'
    # A character that the editor cannot hold is edited in hexadecimal.
    dialog = RecordDialog(('auto', 'auto'), flags,
                          (b'k', 'a\u2029b'.encode()))
    assert dialog.combos['value'].currentText() == 'hex'
    assert app is not None


def test_record_dialog_formatted_json():
    """Formatted JSON is only for viewing and is never saved."""
    app = QApplication.instance() or QApplication([])
    flags = dict.fromkeys(core.TABLE_FLAGS, False)
    record = (b'k', b'{"a":  [1], "b": "\\u00f1"}')
    dialog = RecordDialog(('auto', 'auto'), flags, record)
    combo = dialog.combos['value']
    assert combo.itemText(combo.findText('json') + 1) == 'json formatted'
    assert dialog.combos['key'].findText('json formatted') == -1
    combo.setCurrentText('json formatted')
    assert dialog.value_edit.isReadOnly()
    assert dialog.value_edit.toPlainText() == (
        '{\n  "a": [\n    1\n  ],\n  "b": "ñ"\n}')
    assert dialog.problem() is None and dialog.values() == record
    combo.setCurrentText('json')
    assert not dialog.value_edit.isReadOnly()
    assert dialog.value_edit.toPlainText().encode() == record[1]
    dialog.value_edit.setPlainText('{"a":2}')
    combo.setCurrentText('json formatted')
    assert dialog.values() == (b'k', b'{"a":2}')
    combo.setCurrentText('hex')
    assert dialog.value_edit.toPlainText() == b'{"a":2}'.hex()
    combo.setCurrentText('json')
    dialog.value_edit.setPlainText('{bad')
    combo.setCurrentText('json formatted')
    assert dialog.value_edit.toPlainText() == '{bad'
    assert 'json' in dialog.problem()
    assert app is not None


def test_view_query_row(window, monkeypatch):
    """The viewer shows the fields of the result, read-only."""
    app = QApplication.instance()
    shown = []
    monkeypatch.setattr(RowDialog, 'exec',
                        lambda dialog: shown.append(dialog))

    def view(text, row=0):
        window.query_edit.setPlainText(text)
        window.run_query()
        settle(app, window)
        assert not window.view_button.isEnabled()
        window.query_view.selectRow(row)
        window.view_button.click()
        assert all(edit.isReadOnly() for edit in shown[-1].edits)
        return shown[-1]

    window.tabs.setCurrentIndex(1)
    dialog = view('SELECT value.name, size FROM people '
                  'ORDER BY key DESC LIMIT 3 OFFSET 1', 1)
    assert [edit.text() for edit in dialog.edits] == ['Ana 22', '18']
    assert [field.formats for field in dialog.fields] == [[], []]
    window.query_view.doubleClicked.emit(window.query_model.index(1, 0))
    assert len(shown) == 2
    dialog = view('SELECT key, value FROM people LIMIT 1')
    assert dialog.edits[0].text() == 'p:000'
    edit = dialog.edits[1]
    assert edit.toPlainText() == '{"name": "Ana 0"}'
    dialog.set_format(1, 'json formatted')
    assert edit.toPlainText() == '{\n  "name": "Ana 0"\n}'
    assert edit.isReadOnly()
    dialog.set_format(1, 'json')
    assert edit.toPlainText() == '{"name": "Ana 0"}'
    # There is nothing to choose, nor a WHERE for an aggregate.
    dialog = view('SELECT COUNT(*) FROM people')
    assert dialog.edits[0].text() == '25'
    menu, _, _ = entries(lambda menu: dialog.fill_menu(0, menu))
    assert menu.isEmpty()
    window.reset()
    assert not window.view_button.isEnabled()


def test_view_query_row_formats(window, monkeypatch):
    """The viewer shows the stored bytes, also those that are not seen."""
    app = QApplication.instance()
    shown = []
    monkeypatch.setattr(RowDialog, 'exec',
                        lambda dialog: shown.append(dialog))
    manager = window.manager
    manager.create_table('terms', integerkey=True)
    manager.create_table('times', integerkey=True)
    for key, term in ((1, b'Fedrive\0'), (2, b'\xff\0')):
        manager.save_record('terms', key.to_bytes(8, sys.byteorder), term)
    manager.save_record('times', (1).to_bytes(8, sys.byteorder),
                        (7).to_bytes(4, 'big'))
    window.codecs = {'terms': ('auto', 'utf-8'), 'times': ('auto', 'u32-be')}
    window.tabs.setCurrentIndex(1)

    def view(where):
        window.query_edit.setPlainText(
            'SELECT terms.key, terms.value AS term, times.value, '
            'UPPER(terms.value) FROM terms '
            f'LEFT JOIN times ON times.key = terms.key WHERE {where}')
        window.run_query()
        settle(app, window)
        window.query_view.selectRow(0)
        window.view_row()
        return shown.pop()

    def texts(dialog):
        return [edit.text() if isinstance(edit, QLineEdit)
                else edit.toPlainText() for edit in dialog.edits]

    dialog = view("term PREFIX 'Fedrive'")
    native = f'u64-{core.NATIVE_SUFFIX}'
    assert [field.codec for field in dialog.fields] == [
        native, 'utf-8', 'u32-be', None]
    # Only the name and the text of each field.
    assert [label.text() for label in dialog.findChildren(QLabel)] == [
        'terms.key', 'term', 'times.value', 'UPPER(terms.value)']
    assert not dialog.findChildren(QComboBox)
    assert texts(dialog) == ['1', 'Fedrive\0', '7', 'FEDRIVE\0']
    for index in range(3):
        dialog.set_format(index, 'hex')
    assert texts(dialog) == [(1).to_bytes(8, sys.byteorder).hex(),
                             '4665647269766500', '00000007', 'FEDRIVE\0']
    dialog.set_format(1, 'uuid')  # It does not fit.
    assert texts(dialog)[1] == '4665647269766500'
    menu, actions, _ = entries(lambda menu: dialog.fill_menu(1, menu))
    assert list(actions) == ['Format', 'Copy WHERE condition']
    formats = {action.text(): action
               for action in actions['Format'].menu().actions()}
    assert [name for name, action in formats.items()
            if action.isChecked()] == ['hex']
    assert formats['utf-8'].isEnabled() and formats['f64-be'].isEnabled()
    assert not (formats['uuid'].isEnabled()
                or formats['json formatted'].isEnabled())
    formats['utf-8'].trigger()
    assert texts(dialog)[1] == 'Fedrive\0'
    # The condition finds the record; the text that is seen does not.
    actions['Copy WHERE condition'].trigger()
    condition = app.clipboard().text()
    assert condition == """"term" = X'4665647269766500'"""
    assert texts(view(condition))[0] == '1' and menu is not None
    window.query_edit.setPlainText(
        "SELECT key FROM terms WHERE value = 'Fedrive'")
    window.run_query()
    settle(app, window)
    assert window.result.rows == []
    # Bytes that are not a text, and a record that does not exist.
    dialog = view('times.value IS NULL')
    assert dialog.fields[1].codec == 'hex'
    assert texts(dialog) == ['2', 'ff00', 'null', 'null']
    assert dialog.fields[2].formats == []
    window.query_edit.setPlainText('EXPLAIN SELECT key FROM terms')
    window.run_query()
    settle(app, window)
    window.query_view.selectRow(0)
    window.view_row()
    dialog = shown.pop()
    menu, _, _ = entries(lambda menu: dialog.fill_menu(0, menu))
    assert menu.isEmpty()


def test_hidden_characters():
    """Those that are not drawn have a symbol in the tables."""
    app = QApplication.instance() or QApplication([])
    model = GridModel()
    model.load(['a'], [['Fedrive\0\x7f'], ['a\tb\nc']])
    roles = Qt.ItemDataRole
    assert model.data(model.index(0, 0)) == 'Fedrive\u2400\u2421'
    assert model.data(model.index(0, 0), roles.ToolTipRole) == (
        'Fedrive\u2400\u2421')
    assert model.rows[0] == ['Fedrive\0\x7f']  # What is copied.
    assert model.data(model.index(1, 0)) == 'a\tb c'

    assert app is not None


def test_field_menus():
    """The context menu of the fields, opened as with the mouse."""
    app = QApplication.instance() or QApplication([])
    flags = {'integerkey': False, 'integerdup': False}
    record = b'k', b'Fedrive\0'
    row = RowDialog(['a', 'b'], ['k', 'Fedrive\0'], None, [
        query_language.Stored(raw, 'utf-8', False) for raw in record],
        ['"a"', '"b"'])
    dialogs_shown = [
        (row, row.edits, ['"a" = ', '"b" = '], True)]
    for readonly in (False, True):
        dialog = RecordDialog(('auto', 'utf-8'), flags, record,
                              readonly=readonly)
        dialogs_shown.append((dialog, [dialog.key_edit, dialog.value_edit],
                              ['key = ', 'value = '], False))
    for dialog, edits, names, formats in dialogs_shown:
        dialog.show()
        for edit, name, literal in zip(
                edits, names, ("'k'", "X'4665647269766500'")):
            edit.customContextMenuRequested.emit(QPoint(2, 2))
            menu = app.activePopupWidget()
            actions = {action.text(): action for action in menu.actions()}
            assert ('Format' in actions) == formats
            assert len(actions) > 3  # Those of any text field are kept.
            actions['Copy WHERE condition'].trigger()
            assert app.clipboard().text() == name + literal
            menu.close()
        dialog.close()
    dialog = RecordDialog(('auto', 'auto'), flags)  # There is no record yet.
    assert dialog.condition('value') is None


def test_view_query_row_documents():
    """Compressed documents are indented too."""
    app = QApplication.instance() or QApplication([])
    raw = core.encode('{"a": 1}', 'zlib')
    dialog = RowDialog(['value'], [{'a': 1}], None,
                       [query_language.Stored(raw, 'zlib', False)])
    edit = dialog.edits[0]
    assert edit.toPlainText() == '{"a": 1}'
    dialog.set_format(0, 'json formatted')
    assert edit.toPlainText() == '{\n  "a": 1\n}'
    dialog.set_format(0, 'hex')
    assert edit.toPlainText() == raw.hex()
    assert edit.isReadOnly() and app is not None


def test_query_history(window, monkeypatch):
    """The last queries are kept in order, reused and removed."""
    app = QApplication.instance()
    monkeypatch.setattr(main_window, 'MAX_RECENT_QUERIES', 3)
    window.tabs.setCurrentIndex(1)
    view = window.query_list

    def run(text):
        window.query_edit.setPlainText(text)
        window.run_query()
        settle(app, window)

    def click(row, modifier=Qt.KeyboardModifier.NoModifier):
        QTest.mouseClick(view.viewport(), Qt.MouseButton.LeftButton, modifier,
                         view.visualItemRect(view.item(row)).center())

    first, *others = [f'SELECT key,\n  size FROM people LIMIT {n}'
                      for n in range(1, 5)]
    run(first)
    assert window.recent_queries() == [first]
    for text in others:
        run(text)
    assert window.recent_queries() == others[::-1]  # The oldest has left.
    run('SELECT nothing')
    assert window.recent_queries() == others[::-1]
    run(others[1])
    expected = [others[1], others[2], others[0]]
    assert window.recent_queries() == expected
    assert view.item(0).text() == 'SELECT key, size FROM people LIMIT 3'

    window.query_edit.setPlainText('draft')
    click(2)
    assert window.query_edit.toPlainText() == 'draft'  # Only selected.
    QTest.mouseDClick(view.viewport(), Qt.MouseButton.LeftButton,
                      pos=view.visualItemRect(view.item(2)).center())
    assert window.query_edit.toPlainText() == others[0]
    assert window.recent_queries() == expected  # Not run yet.
    window.query_edit.undo()
    assert window.query_edit.toPlainText() == 'draft'
    click(1, Qt.KeyboardModifier.ControlModifier)
    assert window.query_edit.toPlainText() == 'draft'
    window.forget_button.click()
    assert window.recent_queries() == [others[1]]
    assert not window.forget_button.isEnabled()
    click(0)
    view.setFocus()
    QTest.keyClick(view, Qt.Key.Key_Delete)
    assert window.recent_queries() == [] and view.count() == 0
    assert not window.forget_all_button.isEnabled()
    for text in others:
        run(text)
    monkeypatch.setattr(MainWindow, 'confirm', lambda *_: False)
    window.forget_all_button.click()
    assert view.count() == 3
    monkeypatch.setattr(MainWindow, 'confirm', lambda *_: True)
    window.forget_all_button.click()
    assert window.recent_queries() == [] and view.count() == 0
    assert not window.forget_all_button.isEnabled()
    # What is stored survives, line breaks and commas included.
    run(first)
    window.settings.sync()
    stored = QSettings(window.settings.fileName(),
                       QSettings.Format.IniFormat)
    assert stored.value('queries') in (first, [first])


@pytest.mark.parametrize('clear', [None, False, True])
def test_clear_queries_on_exit(window, monkeypatch, clear):
    """The last queries are only cleared on exit if so configured."""
    def accept(dialog):
        assert not dialog.clear_queries.isChecked()  # The default.
        dialog.clear_queries.setChecked(clear)
        return True

    if clear is not None:
        monkeypatch.setattr(SettingsDialog, 'exec', accept)
        window.edit_settings()
    window.remember_query('SELECT * FROM people')
    window.store_saved({'all': 'SELECT * FROM people'})
    window.close()
    monkeypatch.setattr(window, 'close', lambda: True)  # Already closed.
    window.settings.sync()
    stored = QSettings(window.settings.fileName(),
                       QSettings.Format.IniFormat)
    assert bool(stored.value('queries')) == (not clear)
    assert 'all' in stored.value('saved_queries')


def test_readonly_setting(window, monkeypatch):
    """Read-only is the default, and the setting moves the toolbar box."""
    assert window.opens_readonly()
    assert parse_args([]).readonly is None  # The setting decides.
    assert parse_args(['--readonly']).readonly is True

    def choose(readonly):
        def accept(dialog):
            dialog.readonly.setChecked(readonly)
            return True
        monkeypatch.setattr(SettingsDialog, 'exec', accept)
        window.edit_settings()

    choose(True)  # Unchanged: what was chosen in the toolbar stays.
    assert not window.open_readonly.isChecked()
    choose(False)
    assert not window.opens_readonly()
    choose(True)
    assert window.opens_readonly() and window.open_readonly.isChecked()
    assert not window.readonly  # The open database is not affected.


def test_readonly_disables_changes(window, tmp_path, monkeypatch):
    """Nothing that modifies the database is available in read-only mode."""
    app = QApplication.instance()

    def state():
        settle(app, window)
        window.data_view.selectRow(0)
        window.update_state()
        menu = QMenu()
        window.fill_table_menu(menu)
        buttons = {
            'new table': window.table_button, 'add': window.add_button,
            'edit': window.edit_button, 'delete': window.delete_button,
            **window.maintenance_buttons}
        return ({name for name, button in buttons.items()
                 if button.isEnabled()},
                {action.text() for action in menu.actions()
                 if action.isEnabled() and not action.isSeparator()})

    reading = {'check', 'readers', 'dump', 'edit'}  # It only shows it.
    changes = {'new table', 'add', 'delete', 'sync', 'resize',
               'compact'}
    entries = {'Query', 'Dump to text…'}
    assert state() == (reading | changes, entries | {
        'Import…', 'Rename…', 'Duplicate…', 'Empty…', 'Drop…'})
    window.open_readonly.setChecked(True)
    window.open_database(str(tmp_path / 'db'))
    assert state() == (reading, entries)
    assert window.readonly and window.menu_button.isEnabled()

    def unexpected(*_args, **_kwargs):
        raise AssertionError('Nothing should be asked')

    monkeypatch.setattr(MainWindow, 'save_record', unexpected)
    monkeypatch.setattr(MainWindow, 'confirm', unexpected)
    for text in ('DELETE FROM people', "UPDATE people SET value = 'x'",
                 "INSERT INTO people (key, value) VALUES ('k', 'v')"):
        window.query_label.clear()
        window.query_edit.setPlainText(text)
        window.run_query()
        settle(app, window)
        assert 'read-only' in window.query_label.text()
    here = []
    monkeypatch.setattr(RestoreDialog, 'exec',
                        lambda dialog: here.append(dialog.here.isEnabled()))
    window.restore()
    assert here == [False]
    assert window.tables['people'].entries == 25
    assert not window.messages


def test_open_last(window, tmp_path, monkeypatch):
    """The database open on exit is opened again, unless it was closed."""
    app = QApplication.instance()
    path = str(tmp_path / 'db')

    def choose(value):
        def accept(dialog):
            dialog.open_last.setChecked(value)
            return True
        monkeypatch.setattr(SettingsDialog, 'exec', accept)
        window.edit_settings()

    def last():
        return window.settings.value('last_database')

    def restart(*arguments):
        """Paths opened by a new window with the same settings."""
        opened = []
        monkeypatch.setattr(window, 'options', parse_args(list(arguments)))
        with monkeypatch.context() as patch:
            patch.setattr(window, 'open_database', opened.append)
            window.open_initial()
        return opened

    assert not window.opens_last() and last() == ''
    assert restart() == []
    choose(True)  # Also counts for the database already open.
    assert restart() == [path]
    assert restart('--db-path', '/other') == ['/other']
    window.close_database()
    settle(app, window)
    assert restart() == []
    window.open_database(path)
    settle(app, window)
    assert restart() == [path]
    window.open_database(str(tmp_path / 'missing'))
    settle(app, window)
    assert window.messages and restart() == []
    window.open_database(path)
    settle(app, window)
    window.close()
    monkeypatch.setattr(window, 'close', lambda: True)  # Already closed.
    assert restart() == [path]
    choose(False)
    assert last() == '' and restart() == []


def test_row_dialog_fields():
    """Every type of value is shown, whole."""
    app = QApplication.instance() or QApplication([])
    dialog = RowDialog(['a', 'a', 'b', 'c', 'd'],
                       [None, b'\x00\xff', 'x' * 5000, 'l1\nl2', '{bad'])
    assert [edit.text() if isinstance(edit, QLineEdit)
            else edit.toPlainText() for edit in dialog.edits] == [
        'null', '0x00ff', 'x' * 5000, 'l1\nl2', '{bad']
    assert [field.formats for field in dialog.fields] == [[]] * 5
    assert app is not None


def test_icon_is_packaged():
    """The icon travels inside the package."""
    assert ICON_PATH.is_file()


def test_suggestions(window, tmp_path):
    """Names appear while typing and are chosen with the keyboard."""
    app = QApplication.instance()
    window.save_record('people', b'q', json.dumps(
        {'home': {'city': 'Lugo', 'full name': {'x': 1}}}).encode(), None)
    settle(app, window)
    window.tabs.setCurrentIndex(1)
    window.activateWindow()
    edit, popup = window.query_edit, window.query_edit.popup
    edit.setFocus()
    settle(app, window)

    def labels():
        settle(app, window)
        return [popup.item(row).text() for row in range(popup.count())
                ] if popup.isVisible() else []

    def press(key, modifier=Qt.KeyboardModifier.NoModifier):
        QTest.keyClick(edit, key, modifier)

    QTest.keyClicks(edit, 'SELECT value.')
    assert labels() == ['home', 'name']  # Of the table selected.
    press(Qt.Key.Key_Return)
    assert edit.toPlainText() == 'SELECT value.home'
    assert labels() == []
    QTest.keyClicks(edit, '.')
    assert labels() == ['city', 'full name']
    press(Qt.Key.Key_Down)
    press(Qt.Key.Key_Tab)
    assert edit.toPlainText() == 'SELECT "value.home.full name"'
    QTest.keyClicks(edit, '"')  # Typing the closing quote steps over it.
    assert edit.toPlainText() == 'SELECT "value.home.full name"'
    assert edit.textCursor().atEnd()
    press(Qt.Key.Key_Left)
    QTest.keyClicks(edit, '.')  # Goes on inside the quotes.
    assert labels() == ['x']
    press(Qt.Key.Key_Return)
    QTest.keyClicks(edit, ' FROM ')
    assert edit.toPlainText() == 'SELECT "value.home.full name.x" FROM '
    assert labels() == ['@main', 'people']
    press(Qt.Key.Key_Escape)
    assert labels() == []
    press(Qt.Key.Key_Space, Qt.KeyboardModifier.ControlModifier)
    assert labels() == ['@main', 'people']
    QTest.keyClicks(edit, 'people')
    assert labels() == []  # Already complete.
    press(Qt.Key.Key_Return)
    assert edit.toPlainText().endswith('people\n')
    press(Qt.Key.Key_Tab)  # Without the list, it indents.
    assert edit.toPlainText().endswith('people\n  ')
    query_language.parse(edit.toPlainText())

    # An emoji before the word does not move the replacement.
    edit.setPlainText("SELECT '😀', ")
    edit.moveCursor(QTextCursor.MoveOperation.End)
    QTest.keyClicks(edit, 'value.na')
    assert labels() == ['name']
    popup.itemClicked.emit(popup.item(0))
    assert edit.toPlainText() == "SELECT '😀', value.name"
    QTest.keyClicks(edit, ', val')
    assert labels() == ['value']
    window.tabs.setCurrentIndex(0)
    assert labels() == []

    # New fields are noticed; those of a closed database are forgotten.
    window.save_record('people', b'r', b'{"newest": 1}', None)
    settle(app, window)
    window.tabs.setCurrentIndex(1)
    edit.setFocus()
    edit.setPlainText('SELECT ')
    edit.moveCursor(QTextCursor.MoveOperation.End)
    QTest.keyClicks(edit, 'value.ne')
    assert labels() == ['newest']
    window.close_database()
    assert labels() == []
    assert window.members == {}


def test_saved_queries(window, monkeypatch):
    """Saved queries are created, used, changed, renamed and deleted."""
    answers, problems, questions = [], [], []

    def accept(dialog):
        name, text = answers.pop(0)
        for value, field in ((name, dialog.name.setText),
                             (text, dialog.query.setPlainText)):
            if value is not None:
                field(value)
        problems.append(dialog.problem())
        return problems[-1] is None

    monkeypatch.setattr(SavedQueryDialog, 'exec', accept)
    monkeypatch.setattr(MainWindow, 'confirm',
                        lambda *args: questions.append(args[2]) or True)
    view, edit = window.saved_list, window.query_edit

    def listed():
        return [view.item(row).text() for row in range(view.count())]

    assert not window.edit_saved_button.isEnabled()
    text = 'SELECT key AS "a  b",\n  size FROM people'
    edit.setPlainText(text)
    answers.append(('Zeta, "ñ"', None))
    window.save_button.click()
    assert window.saved_queries() == {'Zeta, "ñ"': text}
    answers.append(('alpha', None))
    window.new_saved_button.click()  # Starts from the editor.
    assert window.saved_queries()['alpha'] == text
    answers.append((None, 'SELECT * FROM people'))
    window.edit_saved_button.click()
    assert listed() == ['alpha', 'Zeta, "ñ"']
    assert edit.toPlainText() == text  # New… does not touch the editor.

    window.use_saved(view.item(0))
    assert edit.toPlainText() == 'SELECT * FROM people'
    edit.setPlainText('SELECT size FROM people')
    answers.append((None, None))  # Same name: replaces it.
    window.save_button.click()
    assert window.saved_queries()['alpha'] == 'SELECT size FROM people'
    assert 'alpha' in questions[-1]

    assert view.currentItem().text() == 'alpha'
    answers.append(('ZETA, "Ñ"', None))
    window.edit_saved_button.click()
    assert 'already' in problems[-1]
    answers.append(('  ', None))
    window.edit_saved_button.click()
    assert problems[-1] == 'Enter a name.'
    answers.append(('zz last', 'SELECT 1 FROM people'))
    window.edit_saved_button.click()
    assert listed() == ['Zeta, "ñ"', 'zz last']
    assert view.currentItem().text() == 'zz last'
    answers.append((None, 'SELECT 2 FROM people'))
    window.edit_saved_button.click()
    assert window.saved_queries()['zz last'] == 'SELECT 2 FROM people'

    window.delete_saved_button.click()
    assert listed() == ['Zeta, "ñ"'] and window.query_page.saved_name == ''
    # It survives a restart.
    window.settings.sync()
    window.settings = QSettings(window.settings.fileName(),
                                QSettings.Format.IniFormat)
    window.fill_saved()
    assert window.saved_queries() == {'Zeta, "ñ"': text}
    window.settings.setValue('saved_queries', '[broken')
    assert window.saved_queries() == {}


def test_result_column_names(window):
    """Column names reach the grid and the row viewer untouched."""
    window.query_edit.setPlainText(
        'SELECT key AS "eS  ESPACIO", size AS "<b>a & b" FROM people LIMIT 1')
    window.run_query()
    settle(QApplication.instance(), window)
    assert window.query_model.columns == ['eS  ESPACIO', '<b>a & b']
    dialog = RowDialog(window.result.columns, window.result.rows[0])
    labels = {label.text(): label for label in dialog.findChildren(QLabel)}
    assert 'eS  ESPACIO' in labels
    assert labels['<b>a & b'].textFormat() == Qt.TextFormat.PlainText


def test_export(window, tmp_path, monkeypatch):
    """Nothing is lost on export, and a failure keeps the previous file."""
    app = QApplication.instance()
    path = tmp_path / 'out.csv'
    monkeypatch.setattr(main_window.QFileDialog, 'getSaveFileName',
                        lambda *_: (str(path), ''))
    window.submit('Save', lambda: window.manager.save_record(
        'people', b'a', b'{"name": "\\ud800"}'))
    settle(app, window)
    window.query_edit.setPlainText(
        'SELECT *, key, size AS key_2, value.name FROM people LIMIT 1')
    window.run_query()
    settle(app, window)
    window.export_result()
    lines = path.read_text(encoding='utf-8').splitlines()
    assert lines[0] == 'key,value,key,key_2,value.name'
    assert lines[1].endswith('\\ud800')
    path = tmp_path / 'out.json'
    window.export_result()
    exported = json.loads(path.read_text(encoding='utf-8'))
    assert exported == [{'key': 'a', 'value': {'name': '\ud800'},
                         'key_3': 'a', 'key_2': 18,
                         'value.name': '\ud800'}]
    assert not window.messages
    before = path.read_bytes()

    def fail(*_, **__):
        raise OSError('disk full')

    monkeypatch.setattr(main_window.json, 'dump', fail)
    window.export_result()
    assert window.messages == ['disk full']
    assert path.read_bytes() == before
    assert not list(tmp_path.glob('*.partial'))


def test_query_keeps_special_spaces(window):
    """A non-breaking space can be searched."""
    app = QApplication.instance()
    window.submit('Save', lambda: window.manager.save_record(
        'people', b'nbsp', 'a\u00a0b'.encode()))
    settle(app, window)
    window.query_edit.setPlainText(
        "SELECT key FROM people WHERE value = 'a\u00a0b'")
    window.run_query()
    settle(app, window)
    assert window.result.rows == [['nbsp']]


def test_deeply_nested_json(window):
    """JSON too deep to be read is shown as text and blocks nothing."""
    app = QApplication.instance()
    raw = b'[' * 50000 + b']' * 50000
    window.submit('Save', lambda: window.manager.save_record(
        'people', b'a', raw))
    window.refresh()
    settle(app, window)
    assert window.data_model.rows[0][:2] == ['a', raw.decode()]
    assert window.run_button.isEnabled()


def test_controls_after_an_error(window):
    """An unexpected error on showing a result leaves the controls usable."""
    def fail(_):
        raise RuntimeError('unexpected')

    job = main_window.Job('Test', None, fail, generation=window.generation)
    window.pending.append(job)
    window.update_state()
    assert not window.run_button.isEnabled()
    with pytest.raises(RuntimeError):
        window.job_succeeded(job, None)
    assert window.run_button.isEnabled()


def test_pages_are_formatted_in_the_worker(window, monkeypatch):
    """Formatting never runs in the thread of the window."""
    app = QApplication.instance()
    threads, display = set(), core.display

    def spy(value):
        threads.add(threading.current_thread())
        return display(value)

    monkeypatch.setattr(core, 'display', spy)
    window.refresh()
    settle(app, window)
    window.value_codec.setCurrentText('hex')
    settle(app, window)
    window.next_page()
    settle(app, window)
    assert threads and threading.main_thread() not in threads


def test_format_change_reuses_the_page(window, monkeypatch):
    """Another format does not read again, and keeps the selection."""
    app = QApplication.instance()
    page = window.page
    window.data_view.selectRow(3)
    window.change_label.setText('changed')
    monkeypatch.setattr(window.manager, 'page', None)
    window.value_codec.setCurrentText('hex')
    settle(app, window)
    assert window.page is page
    assert window.data_model.rows[0][1] == page.records[0][1].hex()
    assert window.selected_rows() == [3]
    assert window.change_label.text() == 'changed'
    assert not window.messages


def test_format_change_while_loading(window):
    """What is shown always has the last format chosen."""
    app = QApplication.instance()
    release = threading.Event()
    window.submit('Block', lambda: release.wait(10))
    window.next_page()
    window.value_codec.setCurrentText('hex')
    window.value_codec.setCurrentText('utf-8')
    window.value_codec.setCurrentText('hex')
    release.set()
    settle(app, window)
    assert window.data_model.rows[0][:2] == [
        'p:010', b'{"name": "Ana 10"}'.hex()]
    assert window.next_button.isEnabled() and not window.messages


def test_cancelled_format(window):
    """Formatting stops when nobody wants the page any more."""
    cancel = threading.Event()
    codecs = ('auto', 'auto')
    assert len(main_window.format_page(window.page, codecs, cancel)) == 10
    cancel.set()
    with pytest.raises(core.CancelledError):
        main_window.format_page(window.page, codecs, cancel)


def test_results_are_formatted_in_the_worker(window, monkeypatch):
    """Formatting a result does not block the window and can be cancelled."""
    app = QApplication.instance()
    threads, display = set(), core.display

    def spy(value):
        threads.add(threading.current_thread())
        return display(value)

    monkeypatch.setattr(core, 'display', spy)
    window.query_edit.setPlainText('SELECT key, value.name FROM people')
    window.run_query()
    settle(app, window)
    assert window.query_model.rows[1] == ['p:001', 'Ana 1']
    assert len(window.query_model.rows) == len(window.result.rows) == 25
    assert threads and threading.main_thread() not in threads
    previous = window.result

    def cancel(value):
        window.cancel.set()
        return display(value)

    monkeypatch.setattr(core, 'display', cancel)
    window.run_query()
    settle(app, window)
    assert window.query_label.text() == 'Query cancelled'
    # The previous result is still there, whole.
    assert window.result is previous and len(window.query_model.rows) == 25
    assert window.run_button.isEnabled() and not window.messages


def test_replaced_data_file(window, tmp_path):
    """Another data file in the same place is noticed and shown."""
    app = QApplication.instance()
    window.monitor.stop()
    data = tmp_path / 'db' / core.DATA_FILE

    def replace(name, key):
        manager = core.LmdbManager()
        manager.create(tmp_path / name, map_size=4 * MIB)
        manager.create_table('people')
        manager.save_record('people', key, b'x')
        manager.close()
        (tmp_path / name / core.DATA_FILE).replace(data)

    def check():
        window.check_changes()
        settle(app, window)
        return [key for key, _ in window.page.records]

    old = check()
    assert len(old) == 10 and not window.change_label.text()
    data.rename(tmp_path / 'away')
    assert check() == old
    assert window.change_label.text() == main_window.MISSING_FILE
    (tmp_path / 'away').rename(data)
    assert check() == old and not window.change_label.text()
    replace('one', b'first')
    assert check() == [b'first']
    assert window.log.toPlainText().count('has been replaced') == 1
    window.auto_refresh.setChecked(False)
    replace('two', b'second')
    assert check() == [b'first']
    assert 'has changed' in window.change_label.text()
    window.refresh()
    settle(app, window)
    assert check() == [b'second'] and not window.change_label.text()
    assert not window.messages


def test_copy_whole_cell(window):
    """Ctrl+C copies all the text, not the part that fits in the cell."""
    app = QApplication.instance()
    text = 'line\n' + 'x' * 5000
    window.submit('Save', lambda: window.manager.save_record(
        'people', b'a', text.encode()))
    window.refresh()
    settle(app, window)
    window.data_view.setCurrentIndex(window.data_model.index(0, 1))
    QTest.keySequence(window.data_view,
                      QKeySequence(QKeySequence.StandardKey.Copy))
    assert app.clipboard().text() == text


def test_tooltips_are_plain_text(window):
    """Text that looks like HTML is shown as it is."""
    role = Qt.ItemDataRole.ToolTipRole
    model = window.query_model
    model.load(['a'], [['<b>x</b> & <img src="y">'], ['a < b\nc']])
    shown = model.data(model.index(0, 0), role)
    assert '&lt;b&gt;x&lt;/b&gt; &amp; &lt;img' in shown
    assert model.data(model.index(1, 0), role) == 'a < b\nc'


def test_table_list_keeps_its_position(window):
    """A refresh does not scroll the list, but a new table is shown."""
    app = QApplication.instance()
    window.monitor.stop()

    def create():
        for index in range(80):
            window.manager.create_table(f't{index:02}')

    window.submit('Create', create)
    window.refresh()
    settle(app, window)
    bar = window.tree.verticalScrollBar()
    assert bar.maximum() > 20
    for position in (bar.maximum(), 7):
        bar.setValue(position)
        window.refresh(quiet=True)
        settle(app, window, 0.05)
        assert bar.value() == position
    window.go_to_table('t79')
    settle(app, window, 0.05)
    assert window.tree.currentItem().text(0) == 't79'
    assert bar.value() > 7


def test_view_record(window, tmp_path, monkeypatch):
    """In read-only mode a record can be seen but not edited."""
    app = QApplication.instance()
    shown = []

    def accept(dialog):
        shown.append(dialog)
        return True

    monkeypatch.setattr(RecordDialog, 'exec', accept)
    monkeypatch.setattr(MainWindow, 'save_record',
                        lambda *_: pytest.fail('Nothing can be saved'))
    assert window.edit_button.text() == 'Edit…'
    window.open_readonly.setChecked(True)
    window.open_database(str(tmp_path / 'db'))
    settle(app, window)
    assert window.table == 'people'  # Not @main, as on the first opening.
    assert window.edit_button.text() == 'View…'
    assert not window.edit_button.isEnabled()
    window.data_view.selectRow(1)
    window.edit_button.click()
    window.data_view.doubleClicked.emit(window.data_model.index(1, 0))
    assert len(shown) == 2
    dialog, buttons = shown[0], QDialogButtonBox.StandardButton
    assert dialog.windowTitle() == 'View record'
    assert dialog.buttons.standardButtons() == buttons.Close
    assert dialog.key_edit.text() == 'p:001'
    combo = dialog.combos['value']
    for codec, text in (
            ('json formatted', '{\n  "name": "Ana 1"\n}'),
            ('json', '{"name": "Ana 1"}'),
            ('u32-be', '{"name": "Ana 1"}'),  # Impossible: as it was.
            ('hex', b'{"name": "Ana 1"}'.hex())):
        combo.setCurrentText(codec)
        assert dialog.value_edit.toPlainText() == text
        assert dialog.value_edit.isReadOnly() and dialog.key_edit.isReadOnly()
    dialog.show()
    dialog.buttons.button(buttons.Close).click()
    assert not dialog.isVisible()
    window.open_readonly.setChecked(False)
    window.open_database(str(tmp_path / 'db'))
    settle(app, window)
    assert window.edit_button.text() == 'Edit…'


@pytest.mark.parametrize('operation', ['backup', 'dump', 'check'])
def test_cancel_operation(window, tmp_path, monkeypatch, operation):
    """Slow operations show a button that cancels them."""
    app = QApplication.instance()
    monkeypatch.setattr(main_window, 'SLOW_JOB_SECONDS', 0.05)
    monkeypatch.setattr(main_window.QFileDialog, 'getExistingDirectory',
                        lambda *_: str(tmp_path / 'out'))
    monkeypatch.setattr(main_window.QFileDialog, 'getSaveFileName',
                        lambda *_: (str(tmp_path / 'out.dump'), ''))
    check_cancel, started = core.check_cancel, threading.Event()

    def wait(cancel):
        started.set()
        cancel.wait(10)
        check_cancel(cancel)

    monkeypatch.setattr(core, 'check_cancel', wait)
    {'backup': window.backup, 'dump': window.dump_database,
     'check': window.check_database}[operation]()
    assert started.wait(10)
    time.sleep(0.1)
    window.update_progress()
    assert window.stop_button.isVisible() and window.stop_button.isEnabled()
    window.stop_button.click()
    assert not window.stop_button.isEnabled()
    assert 'cancelling' in window.statusBar().currentMessage()
    settle(app, window)
    assert not window.stop_button.isVisible()
    assert f'{operation.capitalize()}: cancelled' in window.log.toPlainText()
    assert not window.messages and window.run_button.isEnabled()
    assert not (tmp_path / 'out.dump').exists()
    assert not list((tmp_path / 'out').glob('*'))


def test_other_operations_have_no_cancel_button(window, monkeypatch):
    """What cannot be cancelled does not offer it."""
    app, release = QApplication.instance(), threading.Event()
    monkeypatch.setattr(main_window, 'SLOW_JOB_SECONDS', 0.05)
    window.submit('Slow', lambda: release.wait(10))
    time.sleep(0.2)
    window.update_progress()
    assert 'Slow' in window.statusBar().currentMessage()
    assert not window.stop_button.isVisible()
    release.set()
    settle(app, window)


def test_quit_cancels_after_asking(window, tmp_path, monkeypatch):
    """Quitting during a backup asks, and then removes the partial copy."""
    asked, wait = [], window.worker.wait
    monkeypatch.setattr(main_window.QFileDialog, 'getExistingDirectory',
                        lambda *_: str(tmp_path / 'out'))
    monkeypatch.setattr(MainWindow, 'confirm',
                        lambda *args: asked.append(args[1]) or True)
    monkeypatch.setattr(main_window.os, '_exit',
                        lambda _: pytest.fail('Not needed'))
    monkeypatch.setattr(window.worker, 'wait',
                        lambda time: wait(100 if time == 3000 else time))
    check_cancel = core.check_cancel

    def slow(cancel):
        cancel.wait(10)
        check_cancel(cancel)

    monkeypatch.setattr(core, 'check_cancel', slow)
    window.backup()
    window.close()
    assert asked == ['Quit'] and window.worker.isFinished()
    assert not list((tmp_path / 'out').glob('*'))


def entries(fill):
    """Entries of a menu, by their text without the shortcut."""
    menu = QMenu()
    fill(menu)
    actions = {action.text().partition('\t')[0]: action
               for action in menu.actions() if not action.isSeparator()}
    shortcut = [action.text().partition('\t')[0]
                for action in menu.actions() if '\t' in action.text()]
    return menu, actions, shortcut


def select_rows(view, rows, column):
    """Select rows in the given order; the last one is the current."""
    selection = view.selectionModel()
    flags = selection.SelectionFlag
    selection.clearSelection()
    for row in rows:
        selection.setCurrentIndex(view.model().index(row, column),
                                  flags.Select | flags.Rows)


def test_copy_records(window):
    """The menu of the records copies keys, values and rows."""
    app = QApplication.instance()
    clipboard, view = app.clipboard(), window.data_view

    def save():
        for key, value in ((b'a1', b'x' * 1000), (b'a2', b'one\ttwo\n"3"'),
                           (b'a3', b'\x00\xff')):
            window.manager.save_record('people', key, value)

    window.submit('Save', save)
    window.refresh()
    settle(app, window)
    view.clearSelection()
    assert not entries(window.fill_data_menu)[1]

    select_rows(view, [0], 1)
    menu, actions, shortcut = entries(window.fill_data_menu)
    assert list(actions) == ['Copy key', 'Copy value', 'Copy row',
                             'Copy row as JSON']
    assert shortcut == ['Copy value']
    actions['Copy key'].trigger()
    assert clipboard.text() == 'a1'
    actions['Copy value'].trigger()
    assert clipboard.text() == 'x' * 1000
    actions['Copy row'].trigger()
    assert clipboard.text() == 'a1\t' + 'x' * 1000

    select_rows(view, [3, 1, 2], 0)
    menu, actions, shortcut = entries(window.fill_data_menu)
    assert shortcut == ['Copy 3 rows']
    actions['Copy key'].trigger()
    assert clipboard.text() == 'a2\na3\np:000'
    rows = ('a2\t"one\ttwo\n""3"""\na3\t0x00ff\n'
            'p:000\t{"name": "Ana 0"}')
    actions['Copy 3 rows'].trigger()
    assert clipboard.text() == rows
    clipboard.clear()
    QTest.keySequence(view, QKeySequence(QKeySequence.StandardKey.Copy))
    assert clipboard.text() == rows
    actions['Copy 3 rows as JSON'].trigger()
    settle(app, window)
    assert json.loads(clipboard.text()) == [
        {'key': 'a2', 'value': 'one\ttwo\n"3"'},
        {'key': 'a3', 'value': '0x00ff'},
        {'key': 'p:000', 'value': {'name': 'Ana 0'}}]
    assert menu is not None and not window.messages


def test_copy_results(window):
    """The menu of a result copies the column clicked and the rows."""
    app = QApplication.instance()
    clipboard, view = app.clipboard(), window.query_view
    assert not entries(window.fill_result_menu)[1]
    window.submit('Save', lambda: window.manager.save_record(
        'people', b'a', b'{"name": "\\ud800"}'))
    window.query_edit.setPlainText(
        'SELECT key, size AS "a & b", value.none, value.name, key '
        'FROM people LIMIT 2')
    settle(app, window)
    window.run_query()
    settle(app, window)
    select_rows(view, [1], 1)
    menu, actions, shortcut = entries(window.fill_result_menu)
    assert list(actions) == ['Copy "a && b"', 'Copy row', 'Copy row as JSON']
    assert shortcut == ['Copy "a && b"']
    actions['Copy "a && b"'].trigger()
    assert clipboard.text() == '17'
    actions['Copy row'].trigger()
    assert clipboard.text() == 'p:000\t17\tnull\tAna 0\tp:000'
    actions['Copy row as JSON'].trigger()
    settle(app, window)
    assert json.loads(clipboard.text()) == {
        'key': 'p:000', 'a & b': 17, 'value.none': None,
        'value.name': 'Ana 0', 'key_2': 'p:000'}
    select_rows(view, [0], 0)
    menu, actions, _ = entries(window.fill_result_menu)
    actions['Copy row as JSON'].trigger()
    settle(app, window)
    assert json.loads(clipboard.text())['value.name'] == '\ud800'
    assert menu is not None and not window.messages


def test_copy_menu_opens(window):
    """The right button opens the menu for the row under it."""
    app = QApplication.instance()
    view = window.data_view
    position = view.visualRect(window.data_model.index(2, 1)).center()
    QTest.mouseClick(view.viewport(), Qt.MouseButton.RightButton,
                     pos=position)
    view.customContextMenuRequested.emit(position)
    menu = app.activePopupWidget()
    assert isinstance(menu, QMenu) and view.chosen_rows() == [2]
    assert menu.actions()[1].text().startswith('Copy value\t')
    window.check_changes()
    assert not window.pending  # Nothing changes under an open menu.
    app.clipboard().setText('kept')
    view.clearSelection()
    for action in menu.actions():
        action.trigger()
    assert app.clipboard().text() == 'kept' and not window.pending
    menu.close()


def test_layout_is_remembered(window):
    """The window and its panels keep their size in the next sessions."""
    app = QApplication.instance()

    def layout(window):
        app.processEvents()
        return window.size().toTuple(), {
            name: splitter.sizes()
            for name, splitter in window.splitters.items()}

    def let_shrink(window):
        # What the panels need depends on the fonts: without any, as when the
        # package is built, the sizes of this test would not fit.
        for splitter in window.splitters.values():
            for index in range(splitter.count()):
                splitter.widget(index).setMinimumSize(1, 1)
        # Each round of events tells only the next parent.
        for _ in range(10):
            app.processEvents()

    def start(settings):
        other = MainWindow(parse_args(['--refresh-seconds', '0']))
        let_shrink(other)
        other.settings = settings
        other.restore_layout()
        other.show()
        return other

    let_shrink(window)
    window.tabs.setCurrentIndex(1)
    window.resize(780, 610)
    app.processEvents()
    # With 230 for the tables, the rest may not fit: what it needs depends on
    # the open database.
    for name, first in (('tables', 186), ('query', 260), ('lists', 300)):
        splitter = window.splitters[name]
        splitter.setSizes([first, sum(splitter.sizes()) - first])
    expected, settings = layout(window), window.settings
    assert expected[0] == (780, 610)
    assert expected[1]['tables'][0] == 186
    assert expected[1]['query'][0] == 260
    window.close()
    # In the first one the Query tab is never shown.
    for visit in (False, True, True):
        other = start(settings)
        if visit:
            other.tabs.setCurrentIndex(1)
            assert layout(other) == expected
        other.close()

    for name in ('geometry', *window.splitters):
        settings.setValue(f'window/{name}', 'damaged')
    other = start(settings)
    assert all(sum(sizes) for sizes in layout(other)[1].values())
    other.close()


def test_formats_are_remembered(window, tmp_path, monkeypatch):
    """The formats of each table are kept for the next time."""
    app = QApplication.instance()
    path = str(tmp_path / 'db')

    def reopen():
        window.close_database()
        settle(app, window)
        window.open_database(path)
        settle(app, window)

    def choose(name, *codecs):
        window.select_table(name)
        window.key_codec.setCurrentText(codecs[0])
        window.value_codec.setCurrentText(codecs[1])
        settle(app, window)

    choose(None, 'hex', 'utf-8')
    choose('people', 'utf-8', 'hex')
    reopen()
    assert window.table == 'people'
    assert window.current_codecs() == ('utf-8', 'hex')
    assert window.data_model.rows[0][1] == b'{"name": "Ana 0"}'.hex()
    window.select_table(None)
    assert window.current_codecs() == ('hex', 'utf-8')
    settle(app, window)

    # They follow the table when it is renamed, duplicated or dropped.
    window.select_table('people')
    settle(app, window)
    for operation, name in ((window.rename_table, 'persons'),
                            (window.copy_table, 'other')):
        monkeypatch.setattr(MainWindow, 'ask_name', lambda *_, name=name: name)
        operation()
        settle(app, window)
        assert window.table == name
        assert window.current_codecs() == ('utf-8', 'hex')
    window.drop_table()
    settle(app, window)
    assert window.current_codecs() == ('hex', 'utf-8')
    window.submit('Create', lambda: window.manager.create_table('new'),
                  lambda _: window.go_to_table('new'))
    settle(app, window)
    assert window.current_codecs() == ('auto', 'auto')
    saved = {None: ('hex', 'utf-8'), 'persons': ('utf-8', 'hex')}
    reopen()
    assert window.codecs == saved

    # The default ones do not need to be stored.
    choose(None, 'auto', 'auto')
    assert window.saved_formats() == {path: [['persons', 'utf-8', 'hex']]}
    # Without the database in the history, neither its formats.
    window.settings.setValue('history_size', 0)
    window.save_recent(window.recent())
    assert window.saved_formats() == {}
    assert path not in window.settings.value('formats')
    assert not window.messages


@pytest.mark.parametrize('stored', [
    'damaged', '[]', '{"PATH": 3}', '{"PATH": [3]}', '{"PATH": [[]]}',
    '{"PATH": [["people", "auto"]]}', '{"PATH": [["people", 3, "hex"]]}',
    '{"PATH": [[["a"], "hex", "hex"]]}'])
def test_damaged_formats(window, tmp_path, stored):
    """Damaged settings do not prevent opening a database."""
    app = QApplication.instance()
    path = str(tmp_path / 'db')
    window.settings.setValue('formats', stored.replace('PATH', path))
    window.open_database(path)
    settle(app, window)
    assert window.codecs == {} and len(window.page.records) == 10
    assert not window.messages


def test_update_and_insert(window, monkeypatch):
    """UPDATE asks, showing the first change; INSERT does not need to."""
    app, asked, answer = QApplication.instance(), [], [False]

    def confirm(_window, title, text):
        asked.append((title, text))
        return answer[0]

    monkeypatch.setattr(MainWindow, 'confirm', confirm)

    def run(text):
        window.query_edit.setPlainText(text)
        window.run_query()
        settle(app, window)
        return window.query_label.text()

    update = ("UPDATE people SET value.name = '<b>' WHERE key >= 'p:020'")
    assert run(update) == '5 records would change'
    title, text = asked.pop()
    assert title == 'UPDATE' and 'Change 5 records' in text
    assert 'First one: p:020' in text and 'no WHERE' not in text
    assert 'Before: {"name": "Ana 20"}\nAfter: {"name": "<b>"}' in text
    assert run("SELECT COUNT(*) FROM people WHERE value.name = '<b>'"
               ).startswith('1 rows') and window.result.rows == [[0]]
    answer[0] = True
    assert run(update) == '5 records changed'
    assert 'UPDATE: 5 records' in window.log.toPlainText()
    asked.clear()
    assert run(update) == '0 records would change' and not asked
    run("UPDATE people SET value = 'x'")
    assert 'There is no WHERE' in asked.pop()[1]
    insert = "INSERT INTO people (key, value) VALUES ('a', '1'), ('b', '2')"
    assert run(insert) == '2 records added' and not asked
    assert [row[:2] for row in window.data_model.rows[:2]] == [
        ['a', '1'], ['b', '2']]
    assert 'already exists' in run(insert)
    assert not window.messages


def test_warning_of_the_format(window, monkeypatch):
    """It is told that the format of a table has no fields to look for."""
    app, asked = QApplication.instance(), []
    monkeypatch.setattr(MainWindow, 'confirm',
                        lambda *args: asked.append(args[2]))
    warning = ('\n⚠ people: no value read is a document with the format hex. '
               'Choose another one in the Data tab')

    def run(text):
        window.query_edit.setPlainText(text)
        window.run_query()
        settle(app, window)
        return window.query_label.text()

    where = "WHERE value.name = 'Ana 1'"
    assert '⚠' not in run(f'SELECT key FROM people {where}')
    window.value_codec.setCurrentText('hex')
    settle(app, window)
    shown = run(f'SELECT key FROM people {where}')
    assert shown.startswith('0 rows') and shown.endswith(warning)
    assert '⚠' not in run('SELECT key FROM people')
    for action in ('DELETE FROM people', "UPDATE people SET value = X'00'"):
        assert run(f'{action} {where}').endswith(warning) and not asked
        # The condition is true for all of them, because of the format.
        assert run(f'{action} WHERE value.name IS NULL').endswith(warning)
        assert f'{warning}\n\n' in asked.pop() and not asked
        run(f"{action} WHERE key = 'p:000'")
        assert '⚠' not in asked.pop() and not asked
    assert not window.messages


def test_confirm_shows_plain_text(window, monkeypatch):
    """Names and values that look like HTML are shown as they are."""
    monkeypatch.undo()
    shown = []

    def execute(box):
        shown.append(box)
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, 'exec', execute)
    assert window.confirm('Title', '<b>x</b>')
    box = shown[0]
    assert box.textFormat() == Qt.TextFormat.PlainText
    assert box.defaultButton() == box.button(QMessageBox.StandardButton.No)


def test_import_dialog(tmp_path):
    """The form proposes the columns and shows the result."""
    app = QApplication.instance() or QApplication([])
    path = tmp_path / 'people.csv'
    path.write_text('name;ID;zip\nAna;1;0150\nBrais;2;\n', encoding='utf-8')
    dialog = ImportDialog(importing.examine(path), 'people')
    assert dialog.delimiter.currentData() == ';'
    options = dialog.options()
    assert (options.key, options.value) == ('ID', None)
    assert dialog.preview.toPlainText() == (
        '1  →  {"name": "Ana", "zip": "0150"}\n'
        '2  →  {"name": "Brais", "zip": null}')
    dialog.convert.setChecked(False)
    assert dialog.preview.toPlainText().endswith('"zip": ""}')
    dialog.value.setCurrentText('name')
    assert dialog.preview.toPlainText() == '1  →  Ana\n2  →  Brais'
    assert not dialog.convert.isEnabled() and dialog.problem() is None
    dialog.header.setChecked(False)
    assert dialog.names == ['column 1', 'column 2', 'column 3']
    assert len(dialog.preview.toPlainText().split('\n')) == 3
    dialog.delimiter.setCurrentIndex(dialog.delimiter.findData('|'))
    assert 'no columns for the value' in dialog.problem()

    path = tmp_path / 'people.json'
    path.write_text('[{"key": "a", "value": 1}, {"value": 2}]')
    dialog = ImportDialog(importing.examine(path), 'people')
    assert (dialog.options().key, dialog.options().value) == ('key', 'value')
    assert dialog.preview.toPlainText() == 'a  →  1\n("key" is missing)'
    assert app is not None


def test_import_file(window, tmp_path, monkeypatch):
    """From the menu of the table to the records."""
    app = QApplication.instance()
    path, modes = tmp_path / 'new.csv', ['stop', 'skip', 'replace']
    path.write_text('key,value\np:000,x\na,1\n')
    monkeypatch.setattr(main_window.QFileDialog, 'getOpenFileName',
                        lambda *_: (str(path), ''))

    def accept(dialog):
        dialog.repeated.setCurrentIndex(
            dialog.repeated.findData(modes.pop(0)))
        return True

    monkeypatch.setattr(ImportDialog, 'exec', accept)

    def load():
        window.messages.clear()
        window.import_file()
        settle(app, window)
        return window.messages, window.data_model.rows[0][:2]

    messages, first = load()
    assert 'Line 2: "p:000" already exists' in messages[0]
    assert first[0] == 'p:000'
    messages, first = load()
    assert messages == ['1 records imported into "people", 1 skipped because '
                        'they already existed'] and first == ['a', '1']
    messages, _ = load()
    assert messages == ['2 records imported into "people"']
    assert window.data_model.rows[1][:2] == ['p:000', 'x']
    path.write_text('')
    messages, _ = load()
    assert messages == ['new.csv has no records']


def test_new_formats_in_the_form():
    """Values are edited as text and saved in their format."""
    app = QApplication.instance() or QApplication([])
    flags = dict.fromkeys(core.TABLE_FLAGS, False)
    raw = core.encode('{"a": 1}', 'msgpack')
    dialog = RecordDialog(('unix32-be', 'msgpack'), flags, (b'\0' * 4, raw))
    assert dialog.key_edit.text() == '1970-01-01 00:00:00'
    assert dialog.text('value') == '{"a": 1}'
    combo = dialog.combos['value']
    combo.setCurrentText('json formatted')
    assert dialog.value_edit.toPlainText() == '{\n  "a": 1\n}'
    assert dialog.problem() is None and dialog.values() == (b'\0' * 4, raw)
    combo.setCurrentText('msgpack')
    dialog.value_edit.setPlainText('{"a": 2}')
    combo.setCurrentText('zlib')
    dialog.key_edit.setText('1970-01-01 00:00:07')
    assert dialog.problem() is None
    key, value = dialog.values()
    assert key == b'\0\0\0\7' and core.decode(value, 'zlib') == {'a': 2}
    dialog.key_edit.setText('yesterday')
    assert 'not valid as unix32-be' in dialog.problem()
    # It has bytes, so editing it as JSON would change them.
    dialog = RecordDialog(('auto', 'msgpack'), flags,
                          (b'k', b'\xc4\x01\xff'))
    assert dialog.combos['value'].currentText() == 'hex'
    assert dialog.values() == (b'k', b'\xc4\x01\xff')
    assert app is not None


def test_prefix_with_new_formats(window):
    """The prefix of a UUID or a date is that of its text."""
    app = QApplication.instance()
    raw = bytes.fromhex('f81d4fae7dec11d0a76500a0c91e6bf6')
    window.manager.save_record('people', raw, b'x')
    window.key_codec.setCurrentText('uuid')
    window.filter.setText('f81d4fae-7')
    window.apply_filter()  # Half a byte.
    settle(app, window)
    assert len(window.data_model.rows) == 1
    window.filter.setText('f81d4fae-7dec')
    window.apply_filter()
    settle(app, window)
    assert [row[0] for row in window.data_model.rows] == [
        'f81d4fae-7dec-11d0-a765-00a0c91e6bf6']
    window.manager.save_record('people', (1).to_bytes(8, 'big'), b'x')
    window.key_codec.setCurrentText('unix64-be')
    window.filter.setText('1970-01')
    window.apply_filter()
    settle(app, window)
    assert [row[0] for row in window.data_model.rows] == [
        '1970-01-01 00:00:01']
    assert not window.messages


def test_moving_through_pages(window, monkeypatch):
    """Both ends, a key, and back from them."""
    app = QApplication.instance()
    typed = []

    def accept(dialog):
        dialog.edit.setText(typed.pop())
        return dialog.problem() is None

    def move(button, key=None):
        typed[:] = [key]
        assert button.isEnabled()
        button.click()
        settle(app, window)
        rows = [row[0] for row in window.data_model.rows]
        return rows[0], rows[-1], window.page_label.text()

    monkeypatch.setattr(GoToDialog, 'exec', accept)
    buttons = [window.first_button, window.previous_button,
               window.next_button, window.last_button]

    def enabled():
        return [button.isEnabled() for button in buttons]

    assert enabled() == [False, False, True, True]
    assert move(window.last_button) == ('p:015', 'p:024', '10 records')
    assert enabled() == [True, True, False, False]
    window.refresh()
    settle(app, window)
    assert window.data_model.rows[0][0] == 'p:015'
    assert move(window.previous_button)[:2] == ('p:005', 'p:014')
    assert move(window.next_button)[:2] == ('p:015', 'p:024')
    assert move(window.previous_button)[:2] == ('p:005', 'p:014')
    # There are not ten before: it is the first page, complete.
    assert move(window.previous_button) == ('p:000', 'p:009',
                                            'Page 1 · 10 records')
    assert enabled() == [False, False, True, True]

    assert move(window.goto_button, 'p:012')[0] == 'p:012'
    assert window.selected_rows() == [0]
    assert move(window.next_button)[0] == 'p:022'
    assert move(window.previous_button)[0] == 'p:012'
    assert move(window.previous_button)[0] == 'p:002'
    assert window.change_label.text() == ''
    assert move(window.goto_button, 'p:0125')[0] == 'p:013'
    assert window.change_label.text().startswith('Key not found')
    assert window.selected_rows() == []
    assert move(window.goto_button, 'z')[1] == 'p:024'
    assert window.change_label.text().startswith('There are no keys')
    assert move(window.first_button)[2] == 'Page 1 · 10 records'
    assert window.change_label.text() == ''
    assert move(window.goto_button, 'p:000')[2] == 'Page 1 · 10 records'
    assert window.selected_rows() == [0]

    window.filter.setText('p:01')
    window.apply_filter()
    settle(app, window)
    assert enabled() == [False] * 4
    assert move(window.goto_button, 'p:015')[:2] == ('p:015', 'p:019')
    assert move(window.goto_button, 'p:02')[1] == 'p:019'
    assert window.change_label.text().startswith('There are no keys')
    window.filter.setText('nothing')
    window.apply_filter()
    settle(app, window)
    assert not window.goto_button.isEnabled()
    assert not window.messages


def test_go_to_dialog():
    """The key has to fit the format and the table."""
    app = QApplication.instance() or QApplication([])
    dialog = GoToDialog('u32-be', 8)
    for codec, text, problem in (
            ('u32-be', 'x', 'not valid as u32-be'), ('utf-8', '', 'empty'),
            ('u32-be', '7', 'have 8 bytes, not 4'), ('u64-be', '7', None)):
        dialog.combo.setCurrentText(codec)
        dialog.edit.setText(text)
        assert (dialog.problem() is None if problem is None
                else problem in dialog.problem())
    assert dialog.key() == (7).to_bytes(8) and app is not None


def test_compare(window, tmp_path, monkeypatch):
    """From the menu to the differences, in the format of the table."""
    app = QApplication.instance()
    source = window.manager.backup(tmp_path / 'backups')
    shown, rows = [], []
    monkeypatch.setattr(RowDialog, 'exec',
                        lambda dialog: rows.append(dialog.edits[1].text()))

    def accept(dialog):
        assert dialog.problem()
        dialog.source.setText(str(source))
        return dialog.problem() is None

    def show(dialog):
        shown.append(dialog)

    monkeypatch.setattr(SourceDialog, 'exec', accept)
    monkeypatch.setattr(CompareDialog, 'exec', show)
    window.actions_map['compare'].trigger()
    settle(app, window)
    assert not shown and 'identical' in window.messages.pop()
    window.manager.save_record('people', b'p:000', b'<b>new</b>', force=True)
    window.manager.delete_records('people', [window.page.records[1]])
    window.manager.create_table('empty')
    window.key_codec.setCurrentText('hex')
    settle(app, window)
    window.actions_map['compare'].trigger()
    settle(app, window)
    dialog, = shown
    assert dialog.table_model.rows == [
        ['@main', '0', '0', '0', '0', 'Identical'],
        ['empty', '0', '0', '0', '0', 'Not in the backup'],
        ['people', '0', '1', '1', '23', '']]
    key = b'p:00'.hex()
    assert dialog.model.rows == [
        ['Changed', f'{key}30', '{"name": "Ana 0"}', '<b>new</b>'],
        ['Removed', f'{key}31', '{"name": "Ana 1"}', '']]
    assert dialog.note.text() == '2 differences'
    dialog.show_change(1)
    assert rows == [f'{key}31']
    dialog.table_view.selectRow(1)
    assert dialog.model.rows == [] and not window.messages


def test_explain(window, monkeypatch):
    """The plan is shown as a result, also in read-only mode."""
    app = QApplication.instance()
    monkeypatch.setattr(window, 'readonly', True)
    window.query_edit.setPlainText('EXPLAIN DELETE FROM people WHERE size > 1')
    window.run_query()
    settle(app, window)
    assert window.query_model.columns == ['Step', 'Detail']
    assert ['Records', '25 of 25'] in window.query_model.rows
    assert 'not been run' in window.query_label.text()
    assert window.export_button.isEnabled() and not window.messages
    assert len(window.manager.page('people').records) == 25


def test_readers(window, monkeypatch):
    """The window with the processes opens and is kept up to date."""
    app = QApplication.instance()
    shown = []
    monkeypatch.setattr(ReadersDialog, 'exec',
                        lambda dialog: shown.append(dialog))
    window.show_readers()
    settle(app, window)
    dialog, = shown
    own = str(processes.os.getpid())
    assert [row[0] for row in dialog.model.rows] == [own]
    assert dialog.model.rows[0][1].endswith('(this one)')
    assert dialog.note.text() == 'Nobody is reading an old version.'
    assert 'txnid' in window.log.toPlainText() or 'no active' in (
        window.log.toPlainText())
    asked = []
    dialog.ask = asked.append
    dialog.refresh()
    dialog.refresh()  # The first one has not been answered.
    assert len(asked) == 1
    dialog.view.selectRow(0)

    now = 1000.0
    monkeypatch.setattr(dialogs.time, 'monotonic', lambda: now)
    late = processes.Process(7, 'slow', started=0.0, slots=2, reading=[
        ('a', 90), ('b', 100)])
    usage = processes.Usage([late, processes.Process(int(own))], 100)
    asked[0](usage)
    assert dialog.model.rows[0][5:9] == ['2', '2', '0 s', '10']
    assert dialog.view.chosen_rows() == [1]  # The same process as before.
    assert dialog.note.text().startswith('slow (7) reads the oldest version, '
                                         'from 10 transactions ago')
    now += 75
    late.old_file = True
    dialog.show_usage(usage)
    assert dialog.model.rows[0][7] == '1 min 15 s'
    assert 'was replaced: 7.' in dialog.note.text()
    late.reading = [('a', 95)]  # Another read.
    now += 5
    dialog.show_usage(usage)
    assert dialog.model.rows[0][6:9] == ['1', '0 s', '5']
    assert dialogs.format_seconds(7265) == '2 h 1 min'


def test_query_tabs(window, monkeypatch):
    """Each tab has its own query, result and message."""
    app = QApplication.instance()
    window.tabs.setCurrentIndex(1)
    bar, asked = window.query_bar, []
    monkeypatch.setattr(MainWindow, 'confirm',
                        lambda *args: asked.append(args[2]))  # That is, no.

    def state():
        assert len(window.query_pages) == bar.count()
        assert window.query_edits.currentWidget() is window.query_edit
        assert window.query_views.currentWidget() is window.query_view
        return (window.query_edit.toPlainText(), len(window.query_model.rows),
                window.query_label.text().partition(' ')[0])

    def press(key, modifier=Qt.KeyboardModifier.ControlModifier):
        QTest.keyClick(window.query_edit, key, modifier)
        app.processEvents()

    assert bar.count() == 1 and not bar.tabsClosable()
    assert bar.tabText(0) == 'New query'
    window.query_edit.setPlainText('SELECT key FROM people LIMIT 3')
    window.run_query()
    settle(app, window)
    press(Qt.Key.Key_T)
    assert bar.count() == 2 and state() == ('', 0, '')
    assert not window.export_button.isEnabled()
    window.query_edit.setPlainText('SELECT  &\nfrom')
    assert bar.tabText(1) == 'SELECT && from'
    window.run_query()
    assert state() == ('SELECT  &\nfrom', 0, 'Cannot')
    press(Qt.Key.Key_PageUp)
    assert state() == ('SELECT key FROM people LIMIT 3', 3, '3')
    assert bar.tabText(0) == 'SELECT key FROM people L…'
    assert window.export_button.isEnabled()
    press(Qt.Key.Key_PageUp)
    assert bar.currentIndex() == 1
    bar.moveTab(1, 0)
    assert bar.currentIndex() == 0 and state()[2] == 'Cannot'

    # It has not been run, so it would be lost.
    press(Qt.Key.Key_W)
    assert bar.count() == 2 and 'SELECT  &' in asked.pop()
    window.query_edit.clear()
    press(Qt.Key.Key_W)
    assert bar.count() == 1 and state()[1:] == (3, '3') and not asked
    press(Qt.Key.Key_W)
    assert bar.count() == 1

    # The results leave with the database, but not the queries.
    window.new_query()
    window.query_edit.setPlainText('draft')
    window.close_database()
    settle(app, window)
    assert state() == ('draft', 0, '')
    window.move_query(1)
    assert state() == ('SELECT key FROM people LIMIT 3', 0, '')
    assert window.result is None


def test_results_go_to_their_tab(window, monkeypatch):
    """Changing or closing the tab while the query is running."""
    app = QApplication.instance()
    execute, go = query_language.execute, threading.Event()

    def slow(manager, query, codecs, cancel):
        go.wait(10)
        if cancel.is_set():
            raise core.CancelledError('Query cancelled')
        return execute(manager, query, codecs, cancel)

    monkeypatch.setattr(query_language, 'execute', slow)
    first = window.query_page
    first.edit.setPlainText('SELECT key FROM people')
    window.run_query()
    assert window.query_bar.tabText(0).startswith('▶')
    window.new_query()
    second = window.query_page
    assert not window.run_button.isEnabled()
    go.set()
    settle(app, window)
    assert len(first.model.rows) == 25 and second.result is None
    assert window.query_label.text() == ''
    assert not window.query_bar.tabText(0).startswith('▶')
    go.clear()
    second.edit.setPlainText('SELECT size FROM people')
    window.run_query()
    window.close_query(1)
    assert window.cancel.is_set() and window.query_page is first
    go.set()
    settle(app, window)
    assert window.query_label.text().startswith('25 rows')
    assert window.running_page is None and window.run_button.isEnabled()

    # What has to be confirmed is shown first.
    shown = []
    monkeypatch.setattr(MainWindow, 'confirm', lambda *_: shown.append(
        window.query_page) or True)
    first.edit.setPlainText("DELETE FROM people WHERE key = 'p:001'")
    window.run_query()
    window.new_query()
    settle(app, window)
    assert shown == [first] and window.tables['people'].entries == 24
    assert first.message == '1 records deleted' and not window.messages


def test_lists_and_tabs(window):
    """The lists put their queries in the visible tab or in a new one."""
    app = QApplication.instance()
    window.store_saved({'mine': 'SELECT size FROM people'}, 'mine')
    window.query_edit.setPlainText('draft')
    window.open_in_tab(window.saved_list, window.use_saved)
    assert window.query_bar.tabText(1) == 'mine'
    assert window.query_pages[0].text() == 'draft'
    window.rename_saved('mine', 'other')
    assert window.query_bar.tabText(1) == 'other'
    # This one is saved, so the query of the table takes its place.
    window.query_table()
    settle(app, window)
    assert len(window.query_pages) == 2 and len(window.result.rows) == 25
    window.query_edit.setPlainText('another draft')
    window.query_table()
    settle(app, window)
    assert [page.text() for page in window.query_pages][:2] == [
        'draft', 'another draft'] and len(window.query_pages) == 3
    # The suggestions work in every tab, and leave with it.
    window.tabs.setCurrentIndex(1)
    edit = window.query_edit
    edit.setPlainText('SELECT * FROM peo')
    edit.moveCursor(QTextCursor.MoveOperation.End)
    QTest.keyClick(edit, Qt.Key.Key_Space, Qt.KeyboardModifier.ControlModifier)
    assert edit.popup.isVisible()
    window.move_query(1)
    assert not edit.popup.isVisible()
    assert not window.messages


def test_shortcuts_fit_in_a_small_screen(window):
    """The dialog scrolls instead of growing with the actions."""
    dialog = ShortcutsDialog(
        {name: (action.text(), window.shortcut_texts(action))
         for name, action in window.shortcut_actions.items()},
        window.default_shortcuts, window)
    dialog.show()
    QApplication.processEvents()
    assert dialog.height() <= 600
    first = dialog.edits[next(iter(dialog.edits))][1]
    right = first.mapTo(dialog, first.rect().topRight()).x()
    assert right < dialog.width()
    assert dialog.values()['new_query'] == ['Ctrl+T', '']
    dialog.close()


def test_full_database_in_a_tab(window, monkeypatch):
    """The tab does not stay running if the map is not grown."""
    def full(*_):
        raise lmdb.MapFullError('full')

    monkeypatch.setattr(changes, 'execute_insert', full)
    monkeypatch.setattr(MainWindow, 'confirm', lambda *_: False)
    window.query_edit.setPlainText(
        "INSERT INTO people (key, value) VALUES ('a', 'b')")
    window.run_query()
    settle(QApplication.instance(), window)
    assert window.query_label.text() == 'The database is full'
    assert not window.query_bar.tabText(0).startswith('▶')


def test_query_tabs_are_remembered(window):
    """The tabs come back with their texts, unless queries are cleared."""
    settings = window.settings

    def start():
        other = MainWindow(parse_args(['--refresh-seconds', '0']))
        other.settings = settings
        other.restore_query_tabs()
        return other

    def tabs(window):
        return [(page.text(), page.saved_name) for page in window.query_pages]

    window.store_saved({'mine': 'SELECT 1', 'gone': 'SELECT 2'})
    window.query_edit.setPlainText('SELECT "ñ"\n  FROM people')
    for text, name in (('changed', 'mine'), ('', ''), ('other', 'gone')):
        window.new_query()
        window.query_page.saved_name = name
        window.query_edit.setPlainText(text)
    window.query_bar.setCurrentIndex(1)
    window.close()
    window.store_saved({'mine': 'SELECT 1'})
    expected = [('SELECT "ñ"\n  FROM people', ''), ('changed', 'mine'),
                ('other', '')]
    for _ in range(2):
        other = start()
        assert tabs(other) == expected
        assert other.query_bar.currentIndex() == 1
        assert other.query_bar.tabText(1) == 'mine'
        assert other.result is None and not other.pending
        other.close()

    for damaged in ('{', '[]', '{"tabs": [1], "current": 0}',
                    '{"tabs": [], "current": 7}'):
        settings.setValue('query_tabs', damaged)
        other = start()
        assert tabs(other) == [('', '')]
        other.close()
        assert not settings.contains('query_tabs')

    other = start()
    other.query_edit.setPlainText('secret')
    settings.setValue('clear_queries', True)
    other.close()
    assert not settings.contains('query_tabs')


@pytest.mark.parametrize('name', ['query_list', 'saved_list'])
def test_queries_need_a_double_click(window, monkeypatch, name):
    """A click only selects, and replacing a query has to be confirmed."""
    app = QApplication.instance()
    window.tabs.setCurrentIndex(1)
    window.remember_query('SELECT 1')
    window.store_saved({'mine': 'SELECT 1'})
    view, asked, answers = getattr(window, name), [], []
    if name == 'saved_list':
        tabs = view.parentWidget().parentWidget().parentWidget()
        tabs.setCurrentIndex(1)
    app.processEvents()
    monkeypatch.setattr(MainWindow, 'confirm', lambda *args: asked.append(
        args[2]) or answers.pop())
    saved_name = 'mine' if name == 'saved_list' else ''
    place = view.visualItemRect(view.item(0)).center()
    left = Qt.MouseButton.LeftButton

    def double_click():
        QTest.mouseClick(view.viewport(), left, pos=place)
        QTest.mouseDClick(view.viewport(), left, pos=place)
        return window.query_page.text(), window.query_page.saved_name

    QTest.mouseClick(view.viewport(), left, pos=place)
    assert view.currentRow() == 0 and window.query_page.text() == ''
    # Nothing to lose: an empty tab, and later the same query.
    assert double_click() == ('SELECT 1', saved_name)
    assert double_click() == ('SELECT 1', saved_name) and not asked

    window.query_page.saved_name = 'other'
    window.query_edit.setPlainText('draft')
    answers[:] = [False]
    assert double_click() == ('draft', 'other')
    assert len(asked) == 1 and 'draft' in asked[0]
    answers[:] = [True]
    assert double_click() == ('SELECT 1', saved_name)
    window.query_edit.undo()
    assert window.query_page.text() == 'draft'

    # Enter works too, and a new tab has nothing to replace.
    for key in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
        window.query_edit.setPlainText('draft')
        answers[:] = [True]
        view.setFocus()
        QTest.keyClick(view, key)
        assert window.query_page.text() == 'SELECT 1' and not answers
    window.query_edit.setPlainText('draft')
    view.actions()[1].trigger()
    assert [page.text() for page in window.query_pages] == [
        'draft', 'SELECT 1']


@pytest.mark.parametrize('original, text, expected', [
    ('a\nb', 'a\nc\nd', 'a\nc\nd'),
    ('a\r\nb\r\nc', 'a\nX\nc', 'a\r\nX\r\nc'),
    ('a\r\nb', 'a\nnew\nb\n', 'a\r\nnew\r\nb\r\n'),
    ('a\rb', 'a\nb\nc', 'a\rb\rc'),
    # Mixed: only what is around the change could have another ending.
    ('1\r\n2\n3\r\n4\n5', '1\n2\nX\n4\n5', '1\r\n2\nX\r\n4\n5'),
    ('1\r\n2\n3\n4\r\n5', '1\n2\nX\n3\n4\n5', '1\r\n2\nX\n3\n4\r\n5'),
    ('1\n2\r\n3\n4\r\n5\r\n', '1\n4\n5\n', '1\n4\r\n5\r\n'),
    ('a\u2029b\r\nc', 'a\nb\nd', 'a\u2029b\r\nd'),
    ('a\u2029b', 'a\nb\nc', 'a\u2029b\nc'),
    ('a\r\n', '', ''), ('a\r\n\r\n', 'a\n\n\n', 'a\r\n\r\n\r\n')])
def test_line_endings(original, text, expected):
    """An edited text keeps the line endings it had."""
    assert dialogs.restore_line_ends(text, original) == expected


def test_record_dialog_keeps_line_endings():
    """Also through changes of format, and without undoing them."""
    app = QApplication.instance() or QApplication([])
    flags = dict.fromkeys(core.TABLE_FLAGS, False)
    dialog = RecordDialog(('auto', 'auto'), flags, (b'k', b'a\r\nb\r\n'))
    combo, edit = dialog.combos['value'], dialog.value_edit
    edit.moveCursor(QTextCursor.MoveOperation.End)
    QTest.keyClicks(edit, 'c')
    QTest.keyClick(edit, Qt.Key.Key_Return)
    assert dialog.values() == (b'k', b'a\r\nb\r\nc\r\n')
    combo.setCurrentText('hex')
    assert dialog.values()[1] == b'a\r\nb\r\nc\r\n'
    # What is typed in hexadecimal is meant to be exactly that.
    edit.setPlainText(b'a\nb\nc'.hex())
    combo.setCurrentText('utf-8')
    assert dialog.values()[1] == b'a\nb\nc'
    # The indented JSON is not the text that is saved.
    dialog = RecordDialog(('auto', 'json'), flags, (b'k', b'{"a":\r\n1}'))
    dialog.value_edit.setPlainText('{"a":\n2}')
    dialog.combos['value'].setCurrentText('json formatted')
    assert dialog.values()[1] == b'{"a":\r\n2}'
    dialog.combos['value'].setCurrentText('json')
    assert dialog.values()[1] == b'{"a":\r\n2}'
    # A new record has no other endings to keep.
    dialog = RecordDialog(('auto', 'auto'), flags)
    dialog.value_edit.setPlainText('a\nb')
    assert dialog.values()[1] == b'a\nb'
    assert app is not None


def test_cancel_filter(window, monkeypatch):
    """Stopping a slow filter goes back to the records shown."""
    app = QApplication.instance()
    monkeypatch.setattr(main_window, 'SLOW_JOB_SECONDS', 0.05)
    read, slow, started = window.manager.page, [], threading.Event()

    def page(*args, cancel=None, **options):
        if slow:
            started.set()
            assert cancel.wait(10)
        return read(*args, cancel=cancel, **options)

    monkeypatch.setattr(window.manager, 'page', page)

    def keys():
        return [key for key, _ in window.page.records]

    def stop():
        assert started.wait(10)
        time.sleep(0.1)
        window.update_progress()
        assert window.stop_button.isVisible()
        window.stop_button.click()
        slow.clear()
        settle(app, window)
        started.clear()
        assert not window.stop_button.isVisible()
        assert 'Cancelled' in window.change_label.text()
        assert not window.page_loading and window.add_button.isEnabled()

    window.next_page()
    settle(app, window)
    second, state = keys(), (window.positions, window.page_filter)
    assert second[0] == b'p:010'
    slow.append(True)
    window.value_filter.setText('Ana 2')
    window.apply_filter()
    stop()
    assert keys() == second and state == (window.positions,
                                          window.page_filter)
    # Enter looks for it again.
    assert window.value_filter.text() == 'Ana 2'
    window.apply_filter()
    settle(app, window)
    assert len(keys()) == 6 and window.change_label.text() == ''
    # With another format, the same records are shown with it.
    slow.append(True)
    window.value_codec.setCurrentText('hex')
    stop()
    assert len(keys()) == 6 and window.page_filter[1] == ('Ana 2', 'auto')
    assert window.data_model.rows[0][1].startswith('7b')
    # A page that arrives just when it is being stopped is shown.
    window.value_codec.setCurrentText('auto')
    settle(app, window)
    window.value_filter.setText('Ana 1')
    window.apply_filter()
    while not window.worker.jobs.empty():
        time.sleep(0.01)
    time.sleep(0.2)
    window.stop_job()
    settle(app, window)
    assert not window.page_loading
    # The records of a table are never left under the name of another one.
    slow.append(True)
    window.select_table(None)
    assert started.wait(10)
    time.sleep(0.1)
    window.update_progress()
    assert not window.stop_button.isVisible()
    window.stop_job()
    assert not window.page_cancel.is_set()
    slow.clear()
    window.page_cancel.set()  # Only to release the test.
    settle(app, window)
    assert not window.messages


def test_joins_in_the_window(window):
    """Each table of a join uses the formats chosen for it."""
    app = QApplication.instance()
    window.manager.create_table('codes')
    window.manager.save_record('codes', b'\x00\x07', b'\x00\x01')
    window.manager.save_record('people', b'q', b'7')
    window.refresh()
    settle(app, window)
    window.set_codecs('codes', ('hex', 'hex'))
    window.tabs.setCurrentIndex(1)
    text = ("SELECT p.key, c.value FROM people p JOIN codes c "
            "ON c.key = '000' || p.value WHERE p.key = 'q'")
    window.query_edit.setPlainText(text)
    window.run_query()
    settle(app, window)
    assert window.result.columns == ['p.key', 'c.value']
    assert window.result.rows == [['q', '0001']]
    window.query_edit.setPlainText(f'EXPLAIN {text}')
    window.run_query()
    settle(app, window)
    assert 'key hex, value hex' in dict(window.result.rows)['Join c']
    # The suggestions are those of the table before the dot.
    edit = window.query_edit
    edit.setPlainText('SELECT * FROM codes c JOIN people p ON p.value.')
    edit.moveCursor(QTextCursor.MoveOperation.End)
    edit.suggest()
    settle(app, window)
    assert edit.popup.item(0).text() == 'name'
    # Or those of the value that has the name before the dot.
    edit.setPlainText('SELECT p.value AS "Person" FROM codes c '
                      'JOIN people p ON p.key = c.key WHERE ')
    edit.moveCursor(QTextCursor.MoveOperation.End)
    QTest.keyClicks(edit, '"Person.')
    settle(app, window)
    assert [edit.popup.item(row).text()
            for row in range(edit.popup.count())] == ['name']
    QTest.keyClick(edit, Qt.Key.Key_Return)
    assert edit.toPlainText().endswith('WHERE "Person.name"')
    query_language.parse(edit.toPlainText() + " = 'x'")
    assert not window.messages


def test_paste_a_number_in_the_filter(window):
    """A copied key is found, whatever its format."""
    app = QApplication.instance()
    window.manager.create_table('ints', integerkey=True)
    for number in (5, 10, 100, 256):
        window.manager.save_record('ints', number.to_bytes(8, sys.byteorder),
                                   b'%d' % number)
    window.refresh()
    settle(app, window)
    window.select_table('ints')
    settle(app, window)
    window.data_view.selectRow(3)
    menu = QMenu()
    window.fill_data_menu(menu)
    menu.actions()[0].trigger()
    assert QApplication.clipboard().text() == '256'

    def values():
        settle(app, window)
        return [value for _, value in window.page.records]

    window.filter.paste()
    window.apply_filter()
    assert values() == [b'256']
    window.filter.setText('10')
    window.apply_filter()
    assert values() == [b'10', b'100']
    # With another format, it looks for what is shown then.
    window.key_codec.setCurrentText('hex')
    assert values() == [] if sys.byteorder == 'little' else [b'256']
    window.key_codec.setCurrentText('auto')
    assert values() == [b'10', b'100']
    window.filter.clear()
    assert len(values()) == 4 and not window.messages


def test_new_tables_arrive_later(window, monkeypatch):
    """A table missed by an automatic refresh is shown without more changes."""
    app = QApplication.instance()
    window.monitor.stop()
    monkeypatch.setattr(core, 'RESCAN_FACTOR', 10 ** 9)

    def watch():
        window.check_changes()
        settle(app, window)
        return [window.tree.topLevelItem(row).text(0)
                for row in range(window.tree.topLevelItemCount())]

    window.refresh()
    settle(app, window)
    window.manager.create_table('new')
    assert watch() == ['@main', 'people'] and window.provisional
    assert watch() == ['@main', 'people'] and window.provisional
    window.manager._known.valid_until = 0
    page = window.page
    assert watch() == ['@main', 'new', 'people'] and not window.provisional
    assert window.table == 'people' and window.page.records == page.records
    # Nothing else to look for.
    page = window.page
    assert len(watch()) == 3 and window.page is page
    # On request, it is always complete.
    window.manager.create_table('newer')
    window.refresh()
    settle(app, window)
    assert 'newer' in window.tables and not window.messages


def test_record_dialog_warns_about_types(monkeypatch):
    """Accepting a change of type asks first; refusing goes back."""
    app = QApplication.instance() or QApplication([])
    flags = dict.fromkeys(core.TABLE_FLAGS, False)
    asked, answers = [], []

    def answer(box):
        asked.append(box.text())
        assert box.textFormat() == Qt.TextFormat.PlainText
        assert box.defaultButton() == box.button(
            QMessageBox.StandardButton.No)
        return answers.pop()

    monkeypatch.setattr(QMessageBox, 'exec', answer)
    number = (300).to_bytes(8, 'little')
    dialog = RecordDialog(('auto', 'u64-le'), flags, (b'k', number))
    dialog.combos['value'].setCurrentText('utf-8')
    dialog.validate()  # The bytes are still the same.
    assert dialog.result() and not asked
    dialog = RecordDialog(('auto', 'u64-le'), flags, (b'k', number))
    dialog.combos['value'].setCurrentText('utf-8')
    dialog.value_edit.setPlainText('301')
    answers.append(QMessageBox.StandardButton.No)
    dialog.validate()
    assert not dialog.result()
    assert dialog.value_edit.toPlainText() == '301'
    assert 'integer (u64-le) → integer written as text' in asked[-1]
    answers.append(QMessageBox.StandardButton.Yes)
    dialog.validate()
    assert dialog.result() and dialog.values() == (b'k', b'301')
    # Both parts are checked, and several fields are told at once.
    dialog = RecordDialog(('auto', 'auto'), flags,
                          (b'1', b'{"a": 1, "b": "x"}'))
    dialog.key_edit.setText('one')
    dialog.value_edit.setPlainText('{"a": "1", "b": 2}')
    answers.append(QMessageBox.StandardButton.No)
    dialog.validate()
    for text in ('key: integer written as text → text',
                 'value.a: integer → text', 'value.b: text → integer'):
        assert text in asked[-1]
    # Nothing to compare a new record with.
    dialog = RecordDialog(('auto', 'auto'), flags)
    dialog.key_edit.setText('k')
    dialog.validate()
    assert dialog.result() and len(asked) == 3
    assert app is not None


def test_type_warnings_in_the_window(window, monkeypatch):
    """An UPDATE and overwriting another record warn about the types."""
    app = QApplication.instance()
    asked = []
    monkeypatch.setattr(MainWindow, 'confirm',
                        lambda *args: asked.append(args[2]))
    window.save_record('people', b'p:000', b'[1]', None, written='utf-8')
    settle(app, window)
    assert 'value: JSON object → JSON array' in asked[-1]
    window.save_record('people', b'p:000', b'{}', None, written='utf-8')
    settle(app, window)
    assert 'already exists' in asked[-1] and 'type' not in asked[-1]
    window.tabs.setCurrentIndex(1)
    for value, warned in (('5', True), ("'x'", False)):
        window.query_edit.setPlainText(
            f'UPDATE people SET value.name = {value}')
        window.run_query()
        settle(app, window)
        assert ('WARNING' in asked[-1]) == warned
        assert ('value.name: text → integer (25)' in asked[-1]) == warned
    assert len(asked) == 4


def test_import_warns_about_types(window, tmp_path, monkeypatch):
    """Refusing imports nothing; without changes of type it does not ask."""
    app = QApplication.instance()
    path, asked, answers = tmp_path / 'new.csv', [], [False, True]
    monkeypatch.setattr(main_window.QFileDialog, 'getOpenFileName',
                        lambda *_: (str(path), ''))

    def confirm(*args):
        asked.append(args[2])
        return answers.pop(0)

    def accept(dialog):
        dialog.repeated.setCurrentIndex(dialog.repeated.findData('replace'))
        return True

    monkeypatch.setattr(MainWindow, 'confirm', confirm)
    monkeypatch.setattr(ImportDialog, 'exec', accept)

    def load(text):
        path.write_text(text)
        window.import_file()
        settle(app, window)
        return window.page.records[0][1]

    old = window.page.records[0][1]
    wrong = 'key,name,age\np:000,5,1\np:001,Brais,2\n'
    assert load(wrong) == old and not window.messages
    assert '1 of the 2 records' in asked[0]
    assert 'value.name: text → integer (1)' in asked[0]
    assert load(wrong) == b'{"name": 5, "age": 1}' and len(asked) == 2
    assert load('key,name,age\np:000,6,1\n') == b'{"name": 6, "age": 1}'
    assert len(asked) == 2
