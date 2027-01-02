"""Shared test configuration."""

import atexit
import os
import shutil
import tempfile

import pytest

# Must be set before any test module imports PySide6.
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

# The windows save their settings on closing: never in those of the user.
CONFIG_HOME = tempfile.mkdtemp(prefix='lostrego-tests-')
os.environ['XDG_CONFIG_HOME'] = CONFIG_HOME
# Nor do the tests run the plugins of the user.
os.environ['XDG_DATA_HOME'] = os.path.join(CONFIG_HOME, 'data')
atexit.register(shutil.rmtree, CONFIG_HOME, ignore_errors=True)


@pytest.fixture(scope='session', autouse=True)
def delete_windows():
    """Delete the windows before the exit, as the application does.

    Those left are deleted by PySide in any order, and it can crash.
    """
    yield
    import shiboken6
    from PySide6.QtWidgets import QApplication
    if QApplication.instance():
        for widget in QApplication.topLevelWidgets():
            if shiboken6.isValid(widget):  # Not deleted with its parent.
                shiboken6.delete(widget)
