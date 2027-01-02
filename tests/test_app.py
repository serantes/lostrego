"""Start and exit of the application."""

import os
import subprocess
import sys
from pathlib import Path

import lostrego

# Opens the dialogs with buttons, closes the window and looks at what is left.
SCRIPT = '''
import sys
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication
from lostrego import app, dialogs, main_window


def use(window):
    for dialog in (dialogs.SettingsDialog(1, False, True, False, (), window),
                   dialogs.RestoreDialog(True, window)):
        dialog.show()
        QApplication.processEvents()
        dialog.reject()
    window.close()


main_window.MainWindow.open_initial = (
    lambda window: QTimer.singleShot(0, lambda: use(window)))
sys.argv = ['lostrego']
code = app.main()
assert not QApplication.topLevelWidgets()
sys.exit(code)
'''


def test_exit(tmp_path):
    """No window is left for PySide to delete at exit, which can crash."""
    environment = os.environ | {
        'PYTHONPATH': str(Path(lostrego.__file__).parents[1]),
        'XDG_CONFIG_HOME': str(tmp_path)}
    done = subprocess.run([sys.executable, '-c', SCRIPT], env=environment,
                          capture_output=True, text=True, timeout=60)
    assert done.returncode == 0, done.stderr
    assert 'Traceback' not in done.stderr
