"""Dialogs to create databases, tables and records, and to restore."""

import re
import time
from collections import Counter
from contextlib import suppress

from PySide6.QtCore import Qt, QTimer, QUrl
from PySide6.QtGui import (
    QActionGroup,
    QDesktopServices,
    QFontDatabase,
    QKeySequence,
)
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QFrame,
    QGroupBox,
    QHBoxLayout,
    QKeySequenceEdit,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPlainTextEdit,
    QRadioButton,
    QScrollArea,
    QSpinBox,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from . import core, importing, plugins
from .changes import shorten
from .comparing import ADDED, CHANGED, REMOVED
from .constants import MIB
from .editor import QueryText
from .formats import has_json_text, is_read_only
from .query import Stored, find_condition
from .retyping import describe, type_changes
from .widgets import (
    JSON_FORMATTED,
    GridModel,
    TextEdit,
    add_condition,
    codec_names,
    extend_menu,
    make_button,
    make_codec_combo,
    make_grid,
    plain_tooltip,
)

COUNTED = (ADDED, REMOVED, CHANGED)
MIN_FORM_WIDTH = 500
MAX_LINE_CHARS = 80  # Longer texts get a multi-line field.
MAX_CHECKED_BYTES = MIB  # Of a value, to find out which formats it has.
# Characters that the editor always turns into line breaks.
PARAGRAPH_RE = re.compile('[\u2029\ufdd0\ufdd1]')
LINE_END_RE = re.compile('(\r\n|[\r\n\u2029\ufdd0\ufdd1])')


def restore_line_ends(text, original):
    """Give an edited text the line endings it had before.

    The editor unifies them. The lines that have not changed keep theirs, and
    the new ones get the most usual one.
    """
    parts = LINE_END_RE.split(original)
    old, ends = parts[::2], parts[1::2]
    if set(ends) <= {'\n'}:
        return text
    new = text.split('\n')
    count, common = len(new) - 1, min(len(old), len(new))
    first = last = 0  # Equal lines at the beginning and at the end.
    while first < common and old[first] == new[first]:
        first += 1
    while last < common - first and old[-1 - last] == new[-1 - last]:
        last += 1
    usual = Counter(end for end in ends
                    if not PARAGRAPH_RE.match(end)).most_common(1)
    usual = usual[0][0] if usual else '\n'
    result = []
    for index, line in enumerate(new[:-1]):
        left = count - index
        if index < min(first, len(ends)) or (
                left > last and count == len(ends)):
            end = ends[index]
        elif left <= min(last, len(ends)):
            end = ends[-left]
        else:
            end = usual
        result += line, end
    return ''.join([*result, new[-1]])


class FormDialog(QDialog):
    """Dialog with a form and OK/Cancel buttons."""

    def __init__(self, title, parent=None):
        super().__init__(parent)
        self.setWindowTitle(title)
        self.form = QFormLayout()
        self.form.setFieldGrowthPolicy(
            QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        self.buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok
            | QDialogButtonBox.StandardButton.Cancel)
        self.buttons.accepted.connect(self.validate)
        self.buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        # Not the minimum width of the window, which would be used instead of
        # that of the contents, even if they need more with a large font.
        layout.addStrut(MIN_FORM_WIDTH)
        layout.addLayout(self.form)
        layout.addWidget(self.buttons)

    def problem(self):
        """Return a message if the form is not valid."""
        return None

    def validate(self):
        """Accept the dialog if it is valid."""
        message = self.problem()
        if message:
            QMessageBox.warning(self, self.windowTitle(), message)
        else:
            self.accept()

    def add_path(self, label, browse):
        """Add a path field with a button to choose it."""
        edit = QLineEdit()
        row = QHBoxLayout()
        row.addWidget(edit)
        row.addWidget(make_button('Browse…', lambda: browse(edit)))
        self.form.addRow(label, row)
        return edit


class SettingsDialog(FormDialog):
    """Application settings."""

    def __init__(self, history_size, clear_queries, readonly, open_last,
                 found=(), parent=None):
        """Create the dialog.

        Args:
            history_size: Number of databases to remember.
            clear_queries: Whether the last queries are cleared on exit.
            readonly: Whether the databases are opened read-only.
            open_last: Whether the last database is opened at startup.
            found: Each :class:`plugins.Plugin` there is.
            parent: Parent widget.
        """
        super().__init__('Settings', parent)
        self.history_size = QSpinBox()
        self.history_size.setRange(0, 100)
        self.history_size.setSpecialValueText('No history')
        self.history_size.setValue(history_size)
        self.history_size.setToolTip(
            'Reducing it forgets the oldest databases')
        self.form.addRow('Recent databases to remember', self.history_size)
        self.clear_queries = QCheckBox('Clear the last queries on exit')
        self.clear_queries.setChecked(clear_queries)
        self.clear_queries.setToolTip(
            'The query tabs are not remembered either. The saved queries '
            'are kept')
        self.form.addRow(self.clear_queries)
        self.readonly = QCheckBox('Open databases read-only by default')
        self.readonly.setChecked(readonly)
        self.readonly.setToolTip(
            'It can be changed for each database in the toolbar')
        self.form.addRow(self.readonly)
        self.open_last = QCheckBox('Open the last database at startup')
        self.open_last.setChecked(open_last)
        self.open_last.setToolTip(
            'None is opened if you closed it before quitting')
        self.form.addRow(self.open_last)
        self.form.addRow(self.make_plugins(found))
        # Otherwise Qt opens it with up to two thirds of the screen, which may
        # not be enough for the list.
        self.resize(self.sizeHint())

    def make_plugins(self, found):
        """Group with the list of plugins, as wide as the window."""
        self.plugins = QListWidget()
        self.plugins.setWordWrap(True)
        self.plugins.setSpacing(3)
        self.plugins.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.plugins.setVerticalScrollMode(
            QAbstractItemView.ScrollMode.ScrollPerPixel)
        self.plugins.setResizeMode(QListWidget.ResizeMode.Adjust)
        self.plugins.setSelectionMode(
            QAbstractItemView.SelectionMode.NoSelection)
        metrics = self.plugins.fontMetrics()
        self.plugins.setMinimumSize(metrics.averageCharWidth() * 64,
                                    metrics.lineSpacing() * 8)
        for plugin in found:
            self.add_plugin(plugin)
        note = QLabel('Plugins are programs: choose only those you trust.')
        row = QHBoxLayout()
        row.addWidget(make_button(
            'Open the folder of plugins', self.open_folder,
            'The files you put there appear the next time you open this '
            'window'))
        row.addStretch()
        group = QGroupBox('Plugins that add formats')
        layout = QVBoxLayout(group)
        layout.addWidget(self.plugins, 1)
        layout.addWidget(note)
        layout.addLayout(row)
        return group

    def add_plugin(self, plugin):
        """Add a plugin to the list, with a box to choose it."""
        lines = [plugin.key + (f': {plugin.description}'
                               if plugin.description else '')]
        if plugin.formats:
            lines.append(f'Formats: {", ".join(plugin.formats)}')
        if plugin.problem:
            lines.append(f'⚠ {plugin.problem}')
        item = QListWidgetItem('\n'.join(lines), self.plugins)
        item.setData(Qt.ItemDataRole.UserRole, plugin.key)
        item.setToolTip(plain_tooltip(str(plugin.path)))
        item.setFlags(Qt.ItemFlag.ItemIsEnabled
                      | Qt.ItemFlag.ItemIsUserCheckable)
        item.setCheckState(Qt.CheckState.Checked if plugin.enabled
                           else Qt.CheckState.Unchecked)

    def enabled_plugins(self):
        """Keys of the chosen plugins."""
        items = map(self.plugins.item, range(self.plugins.count()))
        return [item.data(Qt.ItemDataRole.UserRole) for item in items
                if item.checkState() == Qt.CheckState.Checked]

    def open_folder(self):
        """Show the folder of the plugins, creating it if needed."""
        folder = plugins.user_folder()
        try:
            folder.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            QMessageBox.warning(self, 'Plugins', str(exc))
        else:
            QDesktopServices.openUrl(QUrl.fromLocalFile(str(folder)))


class ShortcutsDialog(FormDialog):
    """Keyboard shortcuts: a main and an alternative one per action."""

    def __init__(self, shortcuts, defaults, parent=None):
        super().__init__('Keyboard shortcuts', parent)
        # There are too many actions for a small screen.
        panel, area = QWidget(), QScrollArea()
        self.layout().removeItem(self.form)
        self.form.setParent(None)
        panel.setLayout(self.form)
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.Shape.NoFrame)
        area.setHorizontalScrollBarPolicy(
            Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        area.setWidget(panel)
        self.layout().insertWidget(0, area)
        self.defaults = defaults
        self.labels, self.edits = {}, {}
        for name, (label, texts) in shortcuts.items():
            self.labels[name] = label.rstrip('…')
            self.edits[name] = [QKeySequenceEdit(), QKeySequenceEdit()]
            row = QHBoxLayout()
            for edit in self.edits[name]:
                edit.setMaximumSequenceLength(1)
                edit.setClearButtonEnabled(True)
                row.addWidget(edit)
            self.form.addRow(self.labels[name], row)
        self.set_values({name: texts
                         for name, (_, texts) in shortcuts.items()})
        self.buttons.addButton(
            QDialogButtonBox.StandardButton.RestoreDefaults
        ).clicked.connect(lambda: self.set_values(self.defaults))
        self.resize(600, 560)

    def set_values(self, shortcuts):
        """Show the given shortcuts."""
        for name, texts in shortcuts.items():
            for edit, text in zip(self.edits[name], texts):
                edit.setKeySequence(QKeySequence(text))

    def problem(self):
        """Reject a shortcut assigned to two actions."""
        used = {}
        for name, texts in self.values().items():
            for text in filter(None, texts):
                if used.setdefault(text, name) != name:
                    return (f'{text} is assigned to both '
                            f'"{self.labels[used[text]]}" and '
                            f'"{self.labels[name]}".')
        return None

    def values(self):
        """Chosen shortcuts of each action."""
        return {name: [edit.keySequence().toString() for edit in edits]
                for name, edits in self.edits.items()}


class CreateDialog(FormDialog):
    """Creation of a new database."""

    def __init__(self, parent=None):
        super().__init__('New database', parent)
        self.path = self.add_path('Path', self.browse)
        self.path.setPlaceholderText('/path/to/database')
        self.subdir = QCheckBox('Folder with data.mdb and lock.mdb')
        self.subdir.setChecked(True)
        self.subdir.setToolTip('If unchecked, a single file is created, plus '
                               'its "-lock" file')
        self.map_size = QSpinBox()
        self.map_size.setRange(1, 16 * MIB)
        self.map_size.setSuffix(' MiB')
        self.map_size.setValue(core.DEFAULT_MAP_SIZE // MIB)
        self.map_size.setToolTip('This is the growth limit, not the space '
                                 'used on creation')
        self.max_readers = QSpinBox()
        self.max_readers.setRange(1, 10000)
        self.max_readers.setValue(core.DEFAULT_MAX_READERS)
        self.form.addRow('Format', self.subdir)
        self.form.addRow('Maximum size', self.map_size)
        self.form.addRow('Maximum readers', self.max_readers)

    def browse(self, edit):
        """Choose where to create the database."""
        path, _ = QFileDialog.getSaveFileName(
            self, 'New database', edit.text())
        if path:
            edit.setText(path)

    def problem(self):
        """Require a path."""
        return None if self.path.text().strip() else 'Enter a path.'


class TableDialog(FormDialog):
    """Creation of a table."""

    FLAG_TEXTS = {
        'dupsort': 'Several values per key (dupsort)',
        'integerkey': 'Native integer keys (integerkey)',
        'dupfixed': 'Duplicate values of equal size (dupfixed)',
        'integerdup': 'Integer duplicate values (integerdup)',
        'reverse_key': 'Sort keys from the end (reverse_key)',
    }

    def __init__(self, parent=None):
        super().__init__('New table', parent)
        self.name = QLineEdit()
        self.form.addRow('Name', self.name)
        self.flags = {}
        for flag, text in self.FLAG_TEXTS.items():
            self.flags[flag] = QCheckBox(text)
            self.form.addRow('', self.flags[flag])

    def problem(self):
        """Require a name."""
        return None if self.name.text() else 'Enter a name.'

    def values(self):
        """Chosen name and options."""
        return self.name.text(), {flag: box.isChecked()
                                  for flag, box in self.flags.items()}


class RecordDialog(FormDialog):
    """Creation and editing of a record, or only viewing it."""

    def __init__(self, codecs, flags, record=None, parent=None,
                 readonly=False):
        title = 'Edit record' if record else 'New record'
        super().__init__('View record' if readonly else title, parent)
        self.resize(680, 460)
        self.record = record
        self.codecs, self.flags = codecs, flags
        # Bytes that the text of each part comes from.
        self.source = dict(zip(('key', 'value'), record or (None, None)))
        self.readonly = readonly
        # Text of the value while its formatted JSON is shown instead.
        self.typed = None
        fixed = QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont)
        self.key_edit, self.value_edit = QLineEdit(), TextEdit()
        self.key_edit.setFont(fixed)
        self.value_edit.setFont(fixed)
        if readonly:
            self.key_edit.setReadOnly(True)
            self.value_edit.setReadOnly(True)
            self.buttons.setStandardButtons(
                QDialogButtonBox.StandardButton.Close)
        self.combos, self.current = {}, {}
        for part, index, flag in (('key', 0, 'integerkey'),
                                  ('value', 1, 'integerdup')):
            codec = codecs[index]
            if record:
                codec = core.resolve_codec(record[index], codec, flags[flag])
                try:
                    if PARAGRAPH_RE.search(
                            core.to_text(record[index], codec)):
                        codec = 'hex'  # Editing the text would lose them.
                except ValueError:
                    codec = 'hex'
                if part == 'key' and any(
                        char in record[index] for char in b'\r\n'):
                    codec = 'hex'  # A one-line field would lose them.
            elif codec == 'auto':
                codec = (f'u64-{core.NATIVE_SUFFIX}' if flags[flag]
                         else 'utf-8')
            elif is_read_only(codec):
                codec = 'hex'
            self.combos[part] = make_codec_combo(
                codec, include_auto=False, formatted=part == 'value')
            self.current[part] = codec
            self.combos[part].currentTextChanged.connect(
                lambda codec, part=part: self.change_codec(part, codec))
        if record:
            self.set_text('key', core.to_text(record[0],
                                              self.current['key']))
            self.set_text('value', core.to_text(record[1],
                                                self.current['value']))
        for part, edit in (('key', self.key_edit),
                           ('value', self.value_edit)):
            self.form.addRow(f'{part.capitalize()} format',
                             self.combos[part])
            self.form.addRow(part.capitalize(), edit)
            self.lock(part)
            extend_menu(edit, lambda menu, part=part: add_condition(
                menu, self.condition(part)))

    def lock(self, part):
        """Allow typing only in the formats that can be written."""
        edit = self.key_edit if part == 'key' else self.value_edit
        edit.setReadOnly(self.readonly or is_read_only(self.current[part]))

    def condition(self, part):
        """Condition that finds the key or the value, as it is stored."""
        if not self.record:
            return None
        index, flag = ((0, 'integerkey') if part == 'key'
                       else (1, 'integerdup'))
        stored = Stored(self.record[index], self.codecs[index],
                        self.flags[flag])
        return find_condition(part, core.decode(*stored), stored)

    def text(self, part):
        """Typed text."""
        if part == 'key':
            return self.key_edit.text()
        return (self.value_edit.toPlainText() if self.typed is None
                else self.typed)

    def set_text(self, part, text):
        """Change the text."""
        if part == 'key':
            self.key_edit.setText(text)
        else:
            self.value_edit.setPlainText(text)

    def change_codec(self, part, codec):
        """Convert the typed text to the new format, if possible."""
        if part == 'value' and self.typed is not None:
            self.set_text(part, self.typed)
            self.typed = None
        formatted = codec == JSON_FORMATTED
        if formatted:
            # The current codec does not change: it is that of this text,
            # which is what gets saved.
            self.typed = self.text(part)
            self.value_edit.setReadOnly(True)
        try:
            # When only viewing, the text always comes from the record.
            raw = (self.record[part == 'value'] if self.readonly
                   else self.encoded(part))
            if formatted and has_json_text(self.current[part]):
                raw = core.to_text(raw, self.current[part]).encode('utf-8')
            text = (core.format_json(raw) if formatted
                    else core.to_text(raw, codec))
            self.set_text(part, text)
            if not formatted:
                self.source[part] = raw
        except ValueError:
            pass  # Keep the text; it is validated on OK.
        if not formatted:
            self.current[part] = codec
            self.lock(part)

    def encoded(self, part):
        """Bytes of the field; the original ones if left untouched."""
        codec, text = self.current[part], self.text(part)
        raw = self.source[part]
        if raw is not None:
            try:
                original = core.to_text(raw, codec)
            except ValueError:
                pass
            else:
                text = restore_line_ends(text, original)
                if text == original:
                    return raw
        return core.encode(text, codec)

    def problem(self):
        """Check that key and value fit their format."""
        for part, label in (('key', 'The key'), ('value', 'The value')):
            try:
                raw = self.encoded(part)
            except ValueError as exc:
                return f'{label} is not valid as {self.current[part]}: ' \
                       f'{exc}'
            if part == 'key' and not raw:
                return 'The key cannot be empty.'
        return None

    def type_changes(self):
        """What would change its type, compared with the original record."""
        if not self.record:
            return []
        found = []
        for index, (part, flag) in enumerate((('key', 'integerkey'),
                                              ('value', 'integerdup'))):
            found += type_changes(
                part, self.record[index], self.encoded(part),
                (self.codecs[index], self.current[part]), self.flags[flag])
        return found

    def validate(self):
        """Accept the record if it is valid, warning if a type changes."""
        if not self.readonly and not self.problem():
            found = self.type_changes()
            if found and not self.confirm_types(found):
                return  # Back to the form, with what was typed.
        super().validate()

    def confirm_types(self, found):
        """Ask whether to save in spite of the changes of type."""
        buttons = QMessageBox.StandardButton
        box = QMessageBox(
            QMessageBox.Icon.Warning, 'Change of type',
            'The type of the data is going to change:\n\n'
            f'{describe(found)}\n\nThe applications that use this record may '
            'not be able to read it. Save it anyway?',
            buttons.Yes | buttons.No, self)
        box.setDefaultButton(buttons.No)
        # The names of the fields may look like HTML.
        box.setTextFormat(Qt.TextFormat.PlainText)
        return box.exec() == buttons.Yes

    def values(self):
        """Key and value as bytes."""
        return self.encoded('key'), self.encoded('value')


class GoToDialog(FormDialog):
    """Ask for a key of the table."""

    def __init__(self, codec, size=None, parent=None):
        """Create the dialog.

        Args:
            codec: Format proposed for the key.
            size: Size of the keys, if they all have to be equal.
            parent: Parent widget.
        """
        super().__init__('Go to key', parent)
        self.size = size
        self.combo = make_codec_combo(codec, include_auto=False)
        self.edit = QLineEdit()
        self.edit.setFont(QFontDatabase.systemFont(
            QFontDatabase.SystemFont.FixedFont))
        self.edit.setPlaceholderText(
            'If it does not exist, the next one is shown')
        self.form.addRow('Format', self.combo)
        self.form.addRow('Key', self.edit)
        self.edit.setFocus()

    def key(self):
        """Bytes of the key (raises ``ValueError``)."""
        return core.encode(self.edit.text(), self.combo.currentText())

    def problem(self):
        """Check that the key fits its format and the table."""
        try:
            raw = self.key()
        except ValueError as exc:
            return f'The key is not valid as {self.combo.currentText()}: ' \
                   f'{exc}'
        if not raw:
            return 'The key cannot be empty.'
        if self.size and len(raw) != self.size:
            return f'The keys of this table have {self.size} bytes, not ' \
                   f'{len(raw)}. Choose another format.'
        return None


class RowField:
    """Value shown in a :class:`RowDialog`, in the format chosen."""

    def __init__(self, value, stored=None):
        """Find out its formats.

        Args:
            value: The value.
            stored: Its ``Stored`` bytes, to show them in any format. Without
                them only the JSON documents have a choice.
        """
        self.stored, self.shown = stored, core.display(value)
        self.formats, self.codec = [], None
        if stored:
            self.raw = stored.raw
            self.formats = codec_names(include_auto=False, formatted=True)
            self.codec = ('hex' if isinstance(value, bytes)
                          else core.resolve_codec(*stored))
            if not self.fits(self.codec):
                self.codec = 'hex'
        else:
            self.raw = self.shown.encode('utf-8', 'replace')
            if core.resolve_codec(self.raw, 'auto') == 'json':
                self.formats, self.codec = ['json', JSON_FORMATTED], 'json'
        self.base = self.codec  # That of the document which is indented.

    def is_document(self):
        """Tell whether it can be a JSON document."""
        return self.codec == 'json' or has_json_text(self.codec)

    def text(self, codec):
        """Text in a format (raises ``ValueError`` if it does not fit)."""
        if codec == JSON_FORMATTED:
            raw = self.raw
            if has_json_text(self.base):
                raw = core.to_text(raw, self.base).encode('utf-8')
            return core.format_json(raw)
        return core.to_text(self.raw, codec) if self.stored else self.shown

    def fits(self, codec):
        """Tell whether the bytes can be shown in a format."""
        try:
            self.text(codec)
        except ValueError:
            return False
        return True

    def choose(self, codec):
        """Change the format and return the text (raises ``ValueError``)."""
        text = self.text(codec)
        self.codec = codec
        if codec != JSON_FORMATTED:
            self.base = codec
        return text


class RowDialog(QDialog):
    """Read-only view of the fields in a row of a query result.

    The context menu of each one has its formats and copies the condition
    that finds it.
    """

    def __init__(self, columns, row, parent=None, stored=None, names=None):
        """Create the dialog.

        Args:
            columns: Names of the fields.
            row: Their values.
            parent: Parent widget.
            stored: For each field, its ``Stored`` bytes, to see them in any
                format, or ``None`` if it only has a value.
            names: For each field, how WHERE has to call it, or ``None`` if it
                cannot.
        """
        super().__init__(parent)
        self.setWindowTitle('View row')
        self.resize(680, 460)
        self.row = row
        self.names = names or [None] * len(row)
        self.fields = [RowField(*pair) for pair
                       in zip(row, stored or [None] * len(row))]
        self.edits = []
        content = QWidget()
        form = QFormLayout(content)
        form.setFieldGrowthPolicy(
            QFormLayout.FieldGrowthPolicy.ExpandingFieldsGrow)
        for index, name in enumerate(columns):
            self.edits.append(self.make_edit(index))
            form.addRow(self.label(name), self.edits[index])
        area = QScrollArea()
        area.setWidgetResizable(True)
        area.setFrameShape(QFrame.Shape.NoFrame)
        area.setWidget(content)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(area)
        layout.addWidget(buttons)

    def make_edit(self, index):
        """Text of a field, with its context menu."""
        field = self.fields[index]
        text = field.text(field.codec) if field.codec else field.shown
        if (field.is_document() or len(text) > MAX_LINE_CHARS
                or not text.isprintable()):
            edit = QPlainTextEdit(text)
        else:
            edit = QLineEdit(text)
            edit.setCursorPosition(0)
        edit.setReadOnly(True)
        edit.setFont(QFontDatabase.systemFont(
            QFontDatabase.SystemFont.FixedFont))
        extend_menu(edit, lambda menu: self.fill_menu(index, menu))
        if self.names[index]:
            edit.setToolTip('The context menu has the formats and the '
                            'condition for a WHERE' if field.formats else
                            'The context menu has the condition for a WHERE')
        return edit

    def fill_menu(self, index, menu):
        """Add the formats of a field and the condition that finds it."""
        field = self.fields[index]
        if field.formats:
            formats = menu.addMenu('Format')
            group = QActionGroup(formats)
            large = len(field.raw) > MAX_CHECKED_BYTES
            for codec in field.formats:
                action = formats.addAction(
                    codec, lambda *_, codec=codec: self.set_format(
                        index, codec))
                action.setCheckable(True)
                action.setChecked(codec == field.codec)
                action.setEnabled(large or field.fits(codec))
                group.addAction(action)
        if self.names[index]:
            add_condition(menu, find_condition(
                self.names[index], self.row[index], field.stored))

    def set_format(self, index, codec):
        """Show a field in another format, if it fits."""
        edit = self.edits[index]
        with suppress(ValueError):
            text = self.fields[index].choose(codec)
            if isinstance(edit, QLineEdit):
                edit.setText(text)
                edit.setCursorPosition(0)
            else:
                edit.setPlainText(text)

    @staticmethod
    def label(text):
        """Label that shows a column name as it is."""
        label = QLabel(text)
        label.setTextFormat(Qt.TextFormat.PlainText)
        return label


class ImportDialog(FormDialog):
    """How to import a file: columns, format and repeated keys."""

    REPEATED = {
        importing.ON_REPEATED_STOP: 'Stop without importing anything',
        importing.ON_REPEATED_SKIP: 'Keep the existing record',
        importing.ON_REPEATED_REPLACE: 'Replace the existing record',
    }
    ENCODINGS = {'utf-8-sig': 'UTF-8', 'utf-16': 'UTF-16',
                 'cp1252': 'Windows-1252', 'latin-1': 'ISO-8859-1'}
    PREVIEW_ROWS = 5

    def __init__(self, source, table, parent=None):
        """Create the dialog.

        Args:
            source: File, already examined.
            table: Visible name of the table.
            parent: Parent widget.
        """
        super().__init__('Import', parent)
        self.resize(680, 460)
        self.source = source
        self.names = []
        self.form.addRow('File', RowDialog.label(source.path.name))
        self.form.addRow('Table', RowDialog.label(table))
        self.delimiter, self.header = QComboBox(), QCheckBox(
            'The first row has the names of the columns')
        self.key, self.value = QComboBox(), QComboBox()
        self.convert = QCheckBox('Recognize numbers, true, false and null')
        self.convert.setToolTip('Otherwise every cell is a text. Numbers with '
                                'leading zeros are always texts')
        self.repeated = QComboBox()
        self.preview = QPlainTextEdit()
        for text, name in importing.DELIMITERS.items():
            self.delimiter.addItem(name, text)
        self.header.setChecked(True)
        self.convert.setChecked(True)
        for mode, text in self.REPEATED.items():
            self.repeated.addItem(text, mode)
        self.preview.setReadOnly(True)
        self.preview.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.preview.setFont(QFontDatabase.systemFont(
            QFontDatabase.SystemFont.FixedFont))
        if source.is_csv:
            self.delimiter.setCurrentIndex(self.delimiter.findData(
                importing.find_delimiter(source)))
            self.form.addRow('Encoding', QLabel(
                self.ENCODINGS[source.encoding]))
            self.form.addRow('Separator', self.delimiter)
            self.form.addRow('', self.header)
        self.form.addRow('Key', self.key)
        self.form.addRow('Value', self.value)
        if source.is_csv:
            self.form.addRow('', self.convert)
        self.form.addRow('If the key exists', self.repeated)
        self.form.addRow('First records', self.preview)
        self.fill_columns()
        self.delimiter.currentIndexChanged.connect(self.fill_columns)
        self.header.toggled.connect(self.fill_columns)
        for combo in (self.key, self.value):
            combo.currentIndexChanged.connect(self.show_preview)
        self.convert.toggled.connect(self.show_preview)

    def options(self):
        """Chosen options."""
        key, value = self.key.currentIndex(), self.value.currentIndex()
        return importing.Options(
            self.names[key] if key >= 0 and self.names else '',
            self.names[value - 1] if value > 0 else None,
            self.convert.isChecked(), self.repeated.currentData(),
            self.delimiter.currentData(), self.header.isChecked())

    def fill_columns(self, *_):
        """Offer the columns, proposing the most likely ones."""
        try:
            self.names = self.source.names(self.options())
        except importing.csv.Error:
            self.names = []
        for combo in (self.key, self.value):
            combo.blockSignals(True)
            combo.clear()
        self.key.addItems(self.names)
        self.value.addItems(['JSON document with the other columns',
                             *self.names])
        lowered = [name.lower() for name in self.names]
        for name in ('key', 'id'):
            if name in lowered:
                self.key.setCurrentIndex(lowered.index(name))
                break
        if 'value' in lowered:
            self.value.setCurrentIndex(lowered.index('value') + 1)
        for combo in (self.key, self.value):
            combo.blockSignals(False)
        self.show_preview()

    def show_preview(self, *_):
        """Show the first records as they will be imported."""
        options, lines = self.options(), []
        self.convert.setEnabled(options.value is None)
        try:
            for row in self.source.sample(options)[:self.PREVIEW_ROWS]:
                try:
                    key, value = importing.make_record(
                        row, options, self.source.is_csv)
                    lines.append(f'{shorten(key)}  →  {shorten(value)}')
                except core.ManagerError as exc:
                    lines.append(f'({exc})')
        except importing.csv.Error as exc:
            lines = [f'({exc})']
        self.preview.setPlainText('\n'.join(lines))

    def problem(self):
        """Require columns for the key and the value."""
        options = self.options()
        if not self.names:
            return 'No columns have been found.'
        if options.value is None and len(self.names) < 2:
            return 'There are no columns for the value.'
        return None


class SavedQueryDialog(FormDialog):
    """Name and text of a saved query."""

    def __init__(self, title, name='', text='', used=(), parent=None):
        """Create the dialog.

        Args:
            title: Window title.
            name: Initial name.
            text: Initial query.
            used: Names that cannot be chosen.
            parent: Parent widget.
        """
        super().__init__(title, parent)
        self.resize(680, 360)
        self.used = {name.casefold() for name in used}
        self.name = QLineEdit(name)
        self.name.selectAll()
        self.query = QueryText(text)
        self.form.addRow('Name', self.name)
        self.form.addRow('Query', self.query)

    def problem(self):
        """Require a new name and a query."""
        name, text = self.values()
        if not name:
            return 'Enter a name.'
        if name.casefold() in self.used:
            return f'There is already a query called "{name}".'
        return None if text else 'Enter the query.'

    def values(self):
        """Chosen name and query."""
        return self.name.text().strip(), self.query.toPlainText().strip()


class SourceDialog(FormDialog):
    """Ask for a backup or a dump."""

    def __init__(self, title, folder='', parent=None):
        """Create the dialog.

        Args:
            title: Title of the window.
            folder: Where to start looking for the backup.
            parent: Parent widget.
        """
        super().__init__(title, parent)
        self.folder = folder
        self.source = self.add_path('Backup', self.browse_file)
        self.source.setPlaceholderText('Folder, LMDB file or dump')
        self.form.addRow('', make_button('Browse folder…',
                                         self.browse_folder))

    def browse_file(self, edit):
        """Choose a file."""
        path, _ = QFileDialog.getOpenFileName(self, 'Backup',
                                              edit.text() or self.folder)
        if path:
            edit.setText(path)

    def browse_folder(self):
        """Choose a folder."""
        path = QFileDialog.getExistingDirectory(
            self, 'Backup', self.source.text() or self.folder)
        if path:
            self.source.setText(path)

    def problem(self):
        """Require a backup."""
        return (None if self.source.text().strip()
                else 'Enter the path of the backup.')


class CompareDialog(QDialog):
    """Differences between the database and a backup."""

    def __init__(self, source, tables, parent=None):
        """Create the dialog.

        Args:
            source: Path of the backup.
            tables: ``(TableDiff, rows)`` pairs, with the texts to show.
            parent: Parent widget.
        """
        super().__init__(parent)
        self.setWindowTitle('Compare with a backup')
        self.resize(900, 600)
        self.tables = tables
        self.table_model, self.model = GridModel(self), GridModel(self)
        self.table_model.load(
            ['Table', *COUNTED, 'Equal', 'Notes'],
            [[diff.label, *(f'{diff.counts[kind]:n}' for kind in COUNTED),
              f'{diff.same:n}', diff.status or (
                  '' if diff.total else 'Identical')]
             for diff, _ in tables])
        self.table_view = make_grid(self.table_model)
        self.view = make_grid(self.model)
        self.note = QLabel()
        for view in (self.table_view, self.view):
            view.horizontalHeader().setDefaultSectionSize(110)
        self.table_view.setColumnWidth(0, 220)
        self.table_view.setSelectionMode(
            QAbstractItemView.SelectionMode.SingleSelection)
        self.table_view.selectionModel().selectionChanged.connect(
            lambda *_: self.show_table())
        self.view.doubleClicked.connect(
            lambda index: self.show_change(index.row()))
        self.view.setToolTip('Double click to see it whole')
        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.addWidget(self.table_view)
        splitter.addWidget(self.view)
        splitter.setSizes([200, 400])
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(RowDialog.label(f'Backup: {source}'))
        layout.addWidget(QLabel('Changes in the database since the backup:'))
        layout.addWidget(splitter, 1)
        layout.addWidget(self.note)
        layout.addWidget(buttons)
        self.table_view.selectRow(next(
            (row for row, (diff, _) in enumerate(tables) if diff.total), 0))

    def show_table(self):
        """Show the differences of the selected table."""
        chosen = self.table_view.chosen_rows()
        if not chosen:
            return
        diff, rows = self.tables[chosen[0]]
        self.model.load(['Change', 'Key', 'In the backup',
                         'In the database'], rows)
        for column, width in ((1, 180), (2, 280)):
            self.view.setColumnWidth(column, width)
        self.note.setText(
            f'Showing {len(rows):n} of {diff.total:n} differences'
            if len(rows) < diff.total else f'{diff.total:n} differences')

    def show_change(self, row):
        """Show a difference whole."""
        RowDialog(self.model.columns, self.model.rows[row], self).exec()


def format_seconds(seconds):
    """Text of a duration."""
    minutes, seconds = divmod(int(seconds), 60)
    hours, minutes = divmod(minutes, 60)
    if hours:
        return f'{hours} h {minutes} min'
    return f'{minutes} min {seconds} s' if minutes else f'{seconds} s'


class ReadersDialog(QDialog):
    """Processes that use the database, updated while it is open."""

    COLUMNS = ['Process', 'Program', 'User', 'Started', 'Access', 'Slots',
               'Reading', 'For at least', 'Behind', 'Command']
    INTERVAL = 2000  # Milliseconds.

    def __init__(self, usage, ask, parent=None):
        """Create the dialog.

        Args:
            usage: First ``Usage`` to show.
            ask: Function that receives another one, to call it later with a
                new ``Usage``.
            parent: Parent widget.
        """
        super().__init__(parent)
        self.setWindowTitle('Readers')
        self.resize(900, 420)
        self.ask, self.waiting = ask, False
        self.seen = {}  # When each read in progress was first seen.
        self.model = GridModel(self)
        self.view = make_grid(self.model)
        self.view.setToolTip('Double click to see the whole row')
        self.view.doubleClicked.connect(lambda index: RowDialog(
            self.COLUMNS, self.model.rows[index.row()], self).exec())
        self.note = RowDialog.label('')
        self.note.setWordWrap(True)
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.reject)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel('Processes that have the database open:'))
        layout.addWidget(self.view)
        layout.addWidget(self.note)
        layout.addWidget(buttons)
        self.show_usage(usage)
        for column, width in enumerate((70, 120, 90, 130, 110, 50, 65, 100,
                                        65)):
            self.view.setColumnWidth(column, width)
        self.timer = QTimer(self)
        self.timer.timeout.connect(self.refresh)
        self.timer.start(self.INTERVAL)
        self.finished.connect(self.timer.stop)

    def refresh(self):
        """Ask again, unless the previous answer has not come yet."""
        if not self.waiting:
            self.waiting = True
            self.ask(self.show_usage)

    def show_usage(self, usage):
        """Show who uses the database now."""
        self.waiting = False
        now = time.monotonic()
        # A read is the same one if nothing in it has changed.
        self.seen = {
            (process.pid, *read): self.seen.get((process.pid, *read), now)
            for process in usage.processes for read in process.reading}
        rows = []
        for process in usage.processes:
            since = [self.seen[process.pid, *read]
                     for read in process.reading]
            rows.append([
                str(process.pid),
                process.name + (' (this one)' if process.own else ''),
                process.user,
                '' if process.started is None else time.strftime(
                    '%Y-%m-%d %H:%M', time.localtime(process.started)),
                process.access + (', old file' if process.old_file else ''),
                str(process.slots), str(len(since) or ''),
                format_seconds(now - min(since)) if since else '',
                f'{usage.behind(process):n}' if since else '',
                process.command])
        if rows != self.model.rows:
            chosen = {self.model.rows[row][0]
                      for row in self.view.chosen_rows()}
            self.model.load(self.COLUMNS, rows)
            selection = self.view.selectionModel()
            flag = selection.SelectionFlag
            for number, row in enumerate(rows):
                if row[0] in chosen:
                    selection.select(self.model.index(number, 0),
                                     flag.Select | flag.Rows)
        self.note.setText(self.explain(usage))

    @staticmethod
    def explain(usage):
        """Tell what matters of the list."""
        notes, holder = [], usage.holder()
        if holder:
            notes.append(
                f'{holder.name or "Process"} ({holder.pid}) reads the oldest '
                f'version, from {usage.behind(holder):n} transactions ago. '
                'Until it finishes, the space freed since then cannot be '
                'reused and the file may grow.')
        else:
            notes.append('Nobody is reading an old version.')
        old = [str(process.pid) for process in usage.processes
               if process.old_file]
        if old:
            notes.append(
                f'Still using a data file that was replaced: {", ".join(old)}.'
                ' What they write is lost; they have to open it again.')
        return '\n'.join(notes)


class RestoreDialog(SourceDialog):
    """Restore options."""

    MODES = {
        core.RESTORE_REPLACE:
            'Replace the tables in the backup and keep the others',
        core.RESTORE_MIRROR:
            'Make the database match the backup (drops other tables)',
        core.RESTORE_MERGE:
            'Merge: add and update records without deleting',
    }

    def __init__(self, can_restore_here, parent=None):
        super().__init__('Restore', parent=parent)
        self.here = QRadioButton('Into the open database')
        self.here.setToolTip('Done in a single transaction: other '
                             'applications keep working')
        self.elsewhere = QRadioButton('To a new path')
        self.here.setEnabled(can_restore_here)
        self.here.setChecked(can_restore_here)
        self.elsewhere.setChecked(not can_restore_here)
        self.form.addRow('Destination', self.here)
        self.mode = QComboBox()
        for mode, text in self.MODES.items():
            self.mode.addItem(text, mode)
        self.form.addRow('', self.mode)
        self.safety = QCheckBox('Make a backup first')
        self.safety.setChecked(True)
        self.form.addRow('', self.safety)
        self.form.addRow('', self.elsewhere)
        self.target = self.add_path('New path', self.browse_target)
        self.here.toggled.connect(self.update_state)
        self.update_state()

    def update_state(self):
        """Enable the fields of the chosen destination."""
        self.mode.setEnabled(self.here.isChecked())
        self.safety.setEnabled(self.here.isChecked())
        self.target.setEnabled(not self.here.isChecked())

    def browse_target(self, edit):
        """Choose the new path."""
        path, _ = QFileDialog.getSaveFileName(self, 'New path',
                                              edit.text())
        if path:
            edit.setText(path)

    def problem(self):
        """Require the necessary paths."""
        if problem := super().problem():
            return problem
        if self.elsewhere.isChecked() and not self.target.text().strip():
            return 'Enter the new path.'
        return None
