"""Manual, its window and the Help menu."""

import re
import runpy

import pytest
from PySide6.QtCore import QUrl
from PySide6.QtWidgets import QApplication, QMessageBox

from conftest import CONFIG_HOME
from lostrego import __version__, app, core, help, plugins, query
from lostrego.constants import MANUAL_PATH
from lostrego.main_window import MainWindow

MANUAL = MANUAL_PATH.read_text(encoding='utf-8')


@pytest.fixture(name='window')
def window_fixture():
    """Main window without a database."""
    instance = QApplication.instance() or QApplication([])
    window = MainWindow(app.parse_args(['--refresh-seconds', '0']))
    window.show()
    yield window
    window.close()
    assert instance is not None


@pytest.mark.parametrize('text', re.findall(r'```sql\n(.*?)```', MANUAL,
                                            re.DOTALL))
def test_manual_queries(text):
    """The queries in the manual are valid."""
    query.parse(text)


def test_manual_plugin(tmp_path, monkeypatch):
    """The plugin in the manual works."""
    source, = re.findall(r'```python\n(.*?)```', MANUAL, re.DOTALL)
    monkeypatch.setenv('XDG_DATA_HOME', str(tmp_path))
    plugins.user_folder().mkdir(parents=True)
    (plugins.user_folder() / 'images.py').write_text(source)
    assert '~/.local/share/iserantes/lostrego/plugins' in MANUAL
    plugin = plugins.load(['images'])[-1]
    try:
        assert plugin.description == 'Sizes of images.' and not plugin.problem
        raw = b'\1\0\2\0'
        assert core.decode(raw, 'image size') == {'width': 1, 'height': 2}
        assert core.encode(core.to_text(raw, 'image size'),
                           'image size') == raw
    finally:
        plugins.unload()


def test_manual_covers_the_program(window):
    """Options and configurable actions are mentioned."""
    for option in ('db-path', 'readonly', 'page-size', 'max-dbs',
                   'refresh-seconds', 'version'):
        assert f'--{option}' in MANUAL
    for button in window.maintenance_buttons.values():
        assert button.text().rstrip('…') in MANUAL
    included = runpy.run_path(str(plugins.INCLUDED_FOLDER / 'baloo.py'))
    for codec in (*core.CODECS, *included['FORMATS']):
        assert f'`{codec}`' in MANUAL
    for word in query.KEYWORDS:
        assert word.upper() in MANUAL or word in MANUAL


def test_manual_window(window):
    """Contents, links and search."""
    window.show_manual()
    manual = window.manual
    window.show_manual()
    assert window.manual is manual and manual.isVisible()
    links = re.findall(r'\]\(#([^)]+)\)', MANUAL)
    assert links
    assert set(links) <= manual.positions.keys()
    assert manual.contents.topLevelItemCount() == 2
    bar = manual.browser.verticalScrollBar()
    manual.open_link(QUrl('#lmdb-internals'))
    assert bar.value() > 0
    manual.search.setText('Glossary')
    manual.find_next()
    assert manual.browser.textCursor().selectedText() == 'Glossary'
    manual.search.setText('Quick start')  # It is before: wraps around.
    manual.find_next()
    first = manual.browser.textCursor().position()
    assert manual.browser.textCursor().selectedText() == 'Quick start'
    manual.find_previous()
    assert manual.browser.textCursor().position() == first
    manual.search.setText('no such text')
    manual.find_next()
    assert manual.browser.textCursor().position() == first


def test_about(window, monkeypatch):
    """The dialog shows the version."""
    shown = []
    monkeypatch.setattr(QMessageBox, 'about',
                        lambda *args: shown.append(args[2]))
    window.show_about()
    assert __version__ in shown[0]
    assert shown[0] == help.about_text()


def test_settings_of_the_user_are_not_used(window):
    """The tests must not read or change the real settings."""
    assert window.settings.fileName().startswith(CONFIG_HOME)
