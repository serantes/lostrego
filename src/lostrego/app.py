"""Command line and application startup."""

import argparse
import signal

import shiboken6
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QApplication

from . import __version__, core
from .constants import APP_ID, APP_NAME, ICON_PATH
from .main_window import MainWindow

DEFAULT_DB_PATH = None
DEFAULT_PAGE_SIZE = core.DEFAULT_PAGE_SIZE
DEFAULT_MAX_DBS = core.DEFAULT_MAX_DBS
DEFAULT_REFRESH_SECONDS = 2


def positive(text):
    """Integer greater than zero for argparse."""
    value = int(text)
    if value < 1:
        raise argparse.ArgumentTypeError('must be greater than zero')
    return value


def parse_args(arguments=None):
    """Command line options."""
    parser = argparse.ArgumentParser(
        description=f'{APP_NAME}: LMDB database manager')
    parser.add_argument('--version', action='version',
                        version=f'{APP_NAME} {__version__}')
    parser.add_argument('--db-path', default=DEFAULT_DB_PATH,
                        help='database to open at startup, instead of the '
                             'last one')
    parser.add_argument('--readonly',
                        action=argparse.BooleanOptionalAction,
                        help='open read-only, or not; if omitted, as chosen '
                             'in the settings')
    parser.add_argument('--page-size', type=positive,
                        default=DEFAULT_PAGE_SIZE,
                        help='records per page (%(default)s)')
    parser.add_argument('--max-dbs', type=positive, default=DEFAULT_MAX_DBS,
                        help='maximum number of tables (%(default)s)')
    parser.add_argument('--refresh-seconds', type=int,
                        default=DEFAULT_REFRESH_SECONDS,
                        help='interval between checks for changes; 0 '
                             'disables them (%(default)s)')
    return parser.parse_args(arguments)


def main():
    """Start the application."""
    options = parse_args()
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    app = QApplication([APP_ID])
    app.setApplicationName(APP_NAME)
    # Wayland takes the window icon from the desktop file with this name.
    app.setDesktopFileName(APP_ID)
    app.setWindowIcon(QIcon.fromTheme(APP_ID, QIcon(str(ICON_PATH))))
    window = MainWindow(options)
    window.restore_query_tabs()
    window.restore_layout()
    window.show()
    window.open_initial()
    code = app.exec()
    # Otherwise PySide deletes at exit what is left, in any order. Deleting a
    # button can then delete its window, and the button again, and crash.
    shiboken6.delete(window)
    return code
