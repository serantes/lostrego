"""Query editor that suggests names while typing."""

from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QFontDatabase, QTextCursor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QListWidget,
    QListWidgetItem,
)

from .completion import expects_table, find_context
from .highlighting import QueryHighlighter
from .widgets import TextEdit

MAX_VISIBLE = 10
MIN_LETTERS = 2  # Of a word, to suggest without being asked.
INDENT = '  '  # What the Tab key writes.


class QueryText(TextEdit):
    """Text editor for queries, with colors."""

    def __init__(self, text='', parent=None):
        super().__init__(text, parent)
        self.highlighter = None
        self.setFont(QFontDatabase.systemFont(
            QFontDatabase.SystemFont.FixedFont))
        self.highlighter = QueryHighlighter(self)

    def changeEvent(self, event):  # noqa: N802
        """Follow the changes between light and dark themes."""
        super().changeEvent(event)
        if event.type() == QEvent.Type.PaletteChange and self.highlighter:
            self.highlighter.update_colors(self.palette())

    def keyPressEvent(self, event):  # noqa: N802
        """Write spaces where Qt would write a tab."""
        if (event.text() == '\t' and not event.modifiers()
                & Qt.KeyboardModifier.ControlModifier):
            self.insertPlainText(INDENT)
            self.ensureCursorVisible()
            return
        super().keyPressEvent(event)


class QueryEdit(QueryText):
    """Text editor with a list of suggestions under the cursor.

    The list never takes the focus, so typing goes on as usual while it is
    visible.
    """

    def __init__(self, provider, parent=None):
        """Create the editor.

        Args:
            provider: Function that receives a completion context and
                returns its suggestions.
            parent: Parent widget.
        """
        super().__init__(parent=parent)
        self.provider = provider
        self.context = None
        self.asked = None  # Text, position and whether it was explicit.
        self.popup = QListWidget(self)
        self.popup.hide()
        self.popup.setFocusPolicy(Qt.FocusPolicy.NoFocus)
        self.popup.setFont(self.font())
        self.popup.setUniformItemSizes(True)
        self.popup.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection)
        self.popup.itemClicked.connect(self.insert_suggestion)
        self.verticalScrollBar().valueChanged.connect(self.hide_popup)

    def state(self):
        """Text and cursor position in it."""
        text, position = self.toPlainText(), self.textCursor().position()
        # Qt counts UTF-16 units; characters such as emojis take two.
        return text, len(text.encode('utf-16-le')[:position * 2].decode(
            'utf-16-le', 'ignore'))

    # -- Suggestions -------------------------------------------------------

    def suggest(self, explicit=True):
        """Show the suggestions for the word under the cursor."""
        context = find_context(*self.state())
        if context is None or not (explicit or self.is_specific(context)):
            self.hide_popup()
            return
        self.context = context
        self.asked = *self.state(), explicit
        self.show_popup(self.provider(context))

    @staticmethod
    def is_specific(context):
        """Tell whether enough has been typed to suggest unasked."""
        return (len(context.word) >= MIN_LETTERS
                or expects_table(context.before))

    def refresh_suggestions(self):
        """Suggest again, with new data, if nothing has changed since."""
        if self.asked and self.asked[:2] == self.state():
            self.suggest(self.asked[2])

    def show_popup(self, suggestions):
        """Fill the list and place it next to the cursor."""
        self.popup.clear()
        exact = None
        for suggestion in suggestions:
            item = QListWidgetItem(suggestion.label)
            item.setData(Qt.ItemDataRole.UserRole, suggestion)
            self.popup.addItem(item)
            if suggestion.completes(self.context.word):
                exact = item
        if not suggestions:
            self.popup.hide()
            return
        if exact is None:
            # With a complete word, Enter has to be a line break.
            self.popup.setCurrentRow(0)
        self.place_popup()
        self.popup.show()
        self.popup.raise_()

    def place_popup(self):
        """Below the cursor or, if it does not fit, above."""
        window = self.window()
        if self.popup.parentWidget() is not window:
            # Inside the editor it would be clipped by its borders.
            self.popup.setParent(window)
        popup = self.popup
        rows = min(popup.count(), MAX_VISIBLE)
        frame = 2 * popup.frameWidth()
        height = popup.sizeHintForRow(0) * rows + frame
        width = max(180, min(420, popup.sizeHintForColumn(0) + frame
                             + popup.verticalScrollBar().sizeHint().width()
                             + 8))
        rect = self.cursorRect()
        below = self.viewport().mapTo(window, rect.bottomLeft())
        above = self.viewport().mapTo(window, rect.topLeft())
        top = below.y() + 2
        if top + height > window.height() and above.y() - height >= 0:
            top = above.y() - height - 2
        left = max(0, min(below.x(), window.width() - width))
        popup.setGeometry(left, top, width, height)

    def hide_popup(self, *_):
        """Hide the list and forget what was asked."""
        self.asked = None
        self.popup.hide()

    def insert_suggestion(self, item):
        """Replace the word being typed with a suggestion."""
        suggestion = item.data(Qt.ItemDataRole.UserRole)
        text, quoted = suggestion.text, self.context.quoted
        typed = len(self.context.word.encode('utf-16-le')) // 2 + quoted
        if quoted and not text.startswith('"'):
            text = f'"{text}"'
        cursor = self.textCursor()
        cursor.setPosition(cursor.position() - typed,
                           QTextCursor.MoveMode.KeepAnchor)
        cursor.insertText(text)
        if text.endswith('"') and self.next_character() == '"':
            cursor.deleteChar()  # The closing quote was already there.
        if text.endswith('"') and suggestion.has_members:
            # Inside the quotes, to go on with the path.
            cursor.movePosition(QTextCursor.MoveOperation.Left)
        self.setTextCursor(cursor)
        self.hide_popup()

    def next_character(self):
        """Character after the cursor."""
        cursor = self.textCursor()
        cursor.clearSelection()
        cursor.movePosition(QTextCursor.MoveOperation.Right,
                            QTextCursor.MoveMode.KeepAnchor)
        return cursor.selectedText()

    # -- Events ------------------------------------------------------------

    def keyPressEvent(self, event):  # noqa: N802
        """Handle the list and suggest after typing."""
        key, keys = event.key(), Qt.Key
        if self.popup.isVisible():
            row, last = self.popup.currentRow(), self.popup.count() - 1
            rows = {keys.Key_Down: min(row + 1, last),
                    keys.Key_Up: max(row - 1, 0),
                    keys.Key_PageDown: min(row + MAX_VISIBLE, last),
                    keys.Key_PageUp: max(row - MAX_VISIBLE, 0)}
            if key in rows:
                self.popup.setCurrentRow(rows[key])
                return
            if key == keys.Key_Escape:
                self.hide_popup()
                return
            plain = event.modifiers() in (
                Qt.KeyboardModifier.NoModifier,
                Qt.KeyboardModifier.KeypadModifier)
            chosen = self.popup.currentItem()
            if key == keys.Key_Tab and chosen is None:
                chosen = self.popup.item(0)
            if plain and chosen and key in (keys.Key_Tab, keys.Key_Return,
                                            keys.Key_Enter):
                self.insert_suggestion(chosen)
                return
        if event.text() == '"' and self.closes_quote():
            self.moveCursor(QTextCursor.MoveOperation.Right)
            self.hide_popup()
            return
        before = self.toPlainText()
        super().keyPressEvent(event)
        if key in (keys.Key_Shift, keys.Key_Control, keys.Key_Alt,
                   keys.Key_AltGr, keys.Key_Meta):
            return
        typed = event.text().isprintable() and event.text()
        if (typed or key == keys.Key_Backspace
                and self.popup.isVisible()) and (
                    self.toPlainText() != before):
            self.suggest(explicit=False)
        else:
            self.hide_popup()

    def closes_quote(self):
        """Tell whether a quote typed here is the one already there."""
        if (self.textCursor().hasSelection()
                or self.next_character() != '"'):
            return False
        context = find_context(*self.state())
        return context is not None and context.quoted

    def inputMethodEvent(self, event):  # noqa: N802
        """Suggest also after accents and other composed characters."""
        super().inputMethodEvent(event)
        if event.commitString():
            self.suggest(explicit=False)

    def mousePressEvent(self, event):  # noqa: N802
        """Moving the cursor ends the suggestions."""
        self.hide_popup()
        super().mousePressEvent(event)

    def focusOutEvent(self, event):  # noqa: N802
        """Without the focus there is nothing to suggest."""
        self.hide_popup()
        super().focusOutEvent(event)

    def hideEvent(self, event):  # noqa: N802
        """The list belongs to the window, so it has to be hidden apart."""
        self.hide_popup()
        super().hideEvent(event)
