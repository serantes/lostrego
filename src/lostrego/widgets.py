"""Table model and small widget helpers shared by the windows."""

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QPushButton,
    QTableView,
    QToolButton,
)

from . import core

MAX_CELL_CHARS = 300
JSON_FORMATTED = 'json formatted'  # Only to view, so it is not a codec.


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
            return text
        return None

    def headerData(self, section, orientation,  # noqa: N802
                   role=Qt.ItemDataRole.DisplayRole):
        """Column titles and row numbers."""
        if role != Qt.ItemDataRole.DisplayRole:
            return None
        if orientation == Qt.Orientation.Horizontal:
            return self.columns[section]
        return section + 1


def make_grid(model):
    """Table view with the common settings."""
    view = QTableView()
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
