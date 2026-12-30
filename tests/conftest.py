"""Shared test configuration."""

import atexit
import os
import shutil
import tempfile

# Must be set before any test module imports PySide6.
os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

# The windows save their settings on closing: never in those of the user.
CONFIG_HOME = tempfile.mkdtemp(prefix='lostrego-tests-')
os.environ['XDG_CONFIG_HOME'] = CONFIG_HOME
atexit.register(shutil.rmtree, CONFIG_HOME, ignore_errors=True)
