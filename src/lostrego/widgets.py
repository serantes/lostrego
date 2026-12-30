"""Table model and small widget helpers shared by the windows."""

from html import escape

from PySide6.QtCore import QAbstractTableModel, QModelIndex
from PySide6.QtGui import QIcon, QKeySequence, Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QPlainTextEdit,
    QPushButton,
    QTableView,
    QToolButton,
)

from . import core

MAX_CELL_CHARS = 300
JSON_FORMATTED = 'json formatted'  # Only to view, so it is not a codec.


class TextEdit(QPlainTextEdit):
    """Text editor that returns the text as it is.

    The one in Qt turns non-breaking spaces into normal ones and U+2028 into
    line breaks.
    """

    def toPlainText(self):  # noqa: N802
        """Text, where only the ends of paragraphs become line breaks."""
        return self.document().toRawText().replace('\u2029', '\n')


def plain_tooltip(text):
    """Tooltip that shows a text as it is, even if it looks like HTML."""
    if Qt.mightBeRichText(text):
        return f'<p style="white-space: pre-wrap">{escape(text)}</p>'
    return text


def unique_names(names):
    """Tell repeated names apart with a number: ``key``, ``key_2``."""
    result, used = [], set(names)
    for name in names:
        unique, number = name, 1
        while unique in result or (number > 1 and unique in used):
            number += 1
            unique = f'{name}_{number}'
        result.append(unique)
    return result


def format_size(size):
    """Human-readable size."""
    for unit in ('B', 'KiB', 'MiB', 'GiB'):
        if size < 1024 or unit == 'GiB':
            return f'{size:.0f} B' if unit == 'B' else f'{size:.1f} {unit}'
        size /= 1024
    return ''


class GridModel(QAbstractTableModel):
    """Read-only table with texts already prepared."""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.columns, self.rows = [], []

    def load(self, columns, rows):
        """Replace the contents."""
        self.beginResetModel()
        self.columns, self.rows = columns, rows
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):  # noqa: N802
        """Number of rows."""
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):  # noqa: N802
        """Number of columns."""
        return 0 if parent.isValid() else len(self.columns)

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        """Text of a cell."""
        if role in (Qt.ItemDataRole.DisplayRole,
                    Qt.ItemDataRole.ToolTipRole):
            text = self.rows[index.row()][index.column()]
            limit = (MAX_CELL_CHARS if role == Qt.ItemDataRole.DisplayRole
                     else MAX_CELL_CHARS * 5)
            text = text if len(text) <= limit else text[:limit] + '…'
            if role == Qt.ItemDataRole.DisplayRole:
                return ' '.join(text.split('\n'))
            return plain_tooltip(text)
        return None

    def headerData(self, section, orientation,  # noqa: N802
                   role=Qt.ItemDataRole.DisplayRole):
        """Column titles and row numbers."""
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if orientation == Qt.Orientation.Horizontal:
            return self.columns[section]
        return section + 1


def spreadsheet_cell(text):
    """Text of a cell, quoted only if it would break the row on pasting."""
    if text.startswith('"') or any(char in text for char in '\t\r\n'):
        return '"' + text.replace('"', '""') + '"'
    return text


class GridView(QTableView):
    """Table view that copies whole texts, not cut to fit the cells.

    Only the first ``copied`` columns are part of a copied row; ``None`` is
    all of them.
    """

    def __init__(self, copied=None):
        super().__init__()
        self.copied = copied

    def chosen_rows(self):
        """Numbers of the selected rows, from top to bottom."""
        return sorted(index.row() for index
                      in self.selectionModel().selectedRows())

    def copy_lines(self, lines):
        """Copy some lines; without any, the clipboard is left alone."""
        if lines:
            QApplication.clipboard().setText('\n'.join(lines))

    def copy_column(self, column):
        """Copy a column of the selected rows, one per line."""
        rows = self.model().rows
        self.copy_lines([rows[row][column] for row in self.chosen_rows()])

    def copy_rows(self):
        """Copy the selected rows, ready to paste in a spreadsheet."""
        rows = self.model().rows
        self.copy_lines([
            '\t'.join(map(spreadsheet_cell, rows[row][:self.copied]))
            for row in self.chosen_rows()])

    def keyPressEvent(self, event):  # noqa: N802
        """Copy the current cell or, if there are several rows, the rows."""
        if not event.matches(QKeySequence.StandardKey.Copy):
            super().keyPressEvent(event)
        elif len(self.chosen_rows()) > 1:
            self.copy_rows()
        elif self.chosen_rows():
            self.copy_column(self.currentIndex().column())


def make_grid(model, copied=None):
    """Table view with the common settings."""
    view = GridView(copied)
    view.setModel(model)
    view.setAlternatingRowColors(True)
    view.setWordWrap(False)
    view.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    view.horizontalHeader().setStretchLastSection(True)
    view.horizontalHeader().setDefaultSectionSize(220)
    view.verticalHeader().setDefaultSectionSize(24)
    return view


def make_codec_combo(current='auto', include_auto=True, formatted=False):
    """Codec drop-down."""
    combo = QComboBox()
    combo.addItems([codec for codec in core.CODECS
                    if include_auto or codec != 'auto'])
    if formatted:
        combo.insertItem(combo.findText('json') + 1, JSON_FORMATTED)
    combo.setCurrentText(current)
    return combo


def make_icon_button(name, fallback, text, slot):
    """Button with only an icon, whose ``text`` is the tooltip."""
    button = QToolButton()
    button.setIcon(QIcon.fromTheme(
        name, button.style().standardIcon(fallback)))
    button.setToolTip(text)
    button.setAccessibleName(text)
    button.clicked.connect(lambda: slot())
    return button


def make_button(text, slot, tooltip=''):
    """Button connected to ``slot``."""
    button = QPushButton(text)
    button.setToolTip(tooltip)
    button.clicked.connect(lambda: slot())
    return button
