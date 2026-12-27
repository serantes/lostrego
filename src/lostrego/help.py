"""Manual window and program information."""

import platform
import re

import lmdb
import PySide6
from PySide6.QtCore import Qt, QUrl, qVersion
from PySide6.QtGui import QDesktopServices, QTextCursor
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLineEdit,
    QSplitter,
    QTextBrowser,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
)

from . import __version__
from .constants import APP_NAME, MANUAL_PATH
from .widgets import make_button


def slug(title):
    """Anchor of a heading, as GitHub builds it."""
    return re.sub(r'[^\w\- ]', '', title.lower()).replace(' ', '-')


def about_text():
    """Program information, as rich text."""
    lmdb_version = '.'.join(map(str, lmdb.version()))
    return (f'<h3>{APP_NAME} {__version__}</h3>'
            '<p>Graphical manager for LMDB databases that other '
            'applications are using.</p>'
            '<p><i>Lostrego</i> is Galician for "lightning", the L in '
            'LMDB.</p>'
            '<p>© 2026 Ignacio Serantes<br>'
            'License: GPL-3.0-or-later. This program comes with no '
            'warranty.</p>'
            f'<p>LMDB {lmdb_version} (py-lmdb {lmdb.__version__})<br>'
            f'Qt {qVersion()} (PySide6 {PySide6.__version__})<br>'
            f'Python {platform.python_version()}</p>')


class ManualWindow(QDialog):
    """Manual with its contents and a search field."""

    def __init__(self, parent=None):
        super().__init__(parent, Qt.WindowType.Window)
        self.setWindowTitle(f'{APP_NAME} manual')
        self.resize(1000, 720)
        self.browser = QTextBrowser()
        self.browser.setOpenLinks(False)
        self.browser.anchorClicked.connect(self.open_link)
        self.browser.setMarkdown(MANUAL_PATH.read_text(encoding='utf-8'))
        self.browser.document().setDocumentMargin(16)

        self.contents = QTreeWidget()
        self.contents.setHeaderHidden(True)
        self.contents.itemClicked.connect(
            lambda item: self.go_to(item.data(0, Qt.ItemDataRole.UserRole)))
        self.positions = {}
        self.fill_contents()

        self.search = QLineEdit()
        self.search.setPlaceholderText('Search the manual, then Enter')
        self.search.setClearButtonEnabled(True)
        self.search.returnPressed.connect(self.find_next)
        row = QHBoxLayout()
        row.addWidget(self.search)
        for text, slot in (('Previous', self.find_previous),
                           ('Next', self.find_next)):
            button = make_button(text, slot)
            # Otherwise Enter in the search field would also press it.
            button.setAutoDefault(False)
            row.addWidget(button)

        splitter = QSplitter()
        splitter.addWidget(self.contents)
        splitter.addWidget(self.browser)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([280, 720])
        layout = QVBoxLayout(self)
        layout.addLayout(row)
        layout.addWidget(splitter)

    def fill_contents(self):
        """Build the contents from the headings of the document."""
        parents = {0: self.contents.invisibleRootItem()}
        block = self.browser.document().begin()
        while block.isValid():
            level = block.blockFormat().headingLevel()
            if level:
                parent = parents[max(key for key in parents if key < level)]
                item = QTreeWidgetItem(parent, [block.text()])
                item.setData(0, Qt.ItemDataRole.UserRole, block.position())
                parents = {key: value for key, value in parents.items()
                           if key < level} | {level: item}
                self.positions[slug(block.text())] = block.position()
            block = block.next()
        self.contents.expandToDepth(0)

    def go_to(self, position):
        """Show a position of the document at the top of the view."""
        cursor = QTextCursor(self.browser.document())
        cursor.setPosition(position)
        self.browser.setTextCursor(cursor)
        bar = self.browser.verticalScrollBar()
        bar.setValue(bar.value() + self.browser.cursorRect().top())

    def open_link(self, url: QUrl):
        """Follow a link: to a section, or to the web browser."""
        if url.path() or url.host():
            QDesktopServices.openUrl(url)
        elif url.fragment() in self.positions:
            self.go_to(self.positions[url.fragment()])

    def find_next(self):
        """Go to the next match."""
        self.find(False)

    def find_previous(self):
        """Go to the previous match."""
        self.find(True)

    def find(self, backward):
        """Search the text, continuing from the other end if needed."""
        text = self.search.text()
        flags = self.browser.document().FindFlag(0)
        if backward:
            flags |= self.browser.document().FindFlag.FindBackward
        if not text or self.browser.find(text, flags):
            return
        previous = self.browser.textCursor()
        self.browser.moveCursor(
            QTextCursor.MoveOperation.End if backward
            else QTextCursor.MoveOperation.Start)
        if not self.browser.find(text, flags):
            self.browser.setTextCursor(previous)
