"""Headless window test, with changes made by another process."""

import subprocess
import sys
import time

import pytest
from PySide6.QtCore import QSettings, Qt
from PySide6.QtGui import QKeySequence
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from lostrego import __version__, core
from lostrego.app import parse_args
from lostrego.constants import ICON_PATH, MIB
from lostrego.dialogs import RecordDialog, SettingsDialog, ShortcutsDialog
from lostrego.main_window import MainWindow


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
    monkeypatch.setattr(MainWindow, 'confirm', lambda *_: True)
    window = MainWindow(parse_args(
        ['--page-size', '10', '--refresh-seconds', '1']))
    window.settings = QSettings(str(tmp_path / 'conf.ini'),
                                    QSettings.Format.IniFormat)
    window.apply_shortcuts()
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
    assert menus['Database'] == ['Refresh', 'Backup…', 'Restore…']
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


def test_icon_is_packaged():
    """The icon travels inside the package."""
    assert ICON_PATH.is_file()
