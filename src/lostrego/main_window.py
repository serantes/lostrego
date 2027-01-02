"""Main window.

All LMDB access happens in a single worker thread. This keeps the window
responsive while another application holds the write lock, and satisfies
the LMDB rule against opening tables from several threads at once.
"""

import csv
import json
import os
import threading
import time
from pathlib import Path

import lmdb
from PySide6.QtCore import QByteArray, QSettings, Qt, QTimer
from PySide6.QtGui import QAction, QFontDatabase, QKeySequence, QTextCursor
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMainWindow,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QStackedWidget,
    QStyle,
    QTabBar,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QToolButton,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from . import (
    __version__,
    changes,
    comparing,
    completion,
    core,
    explaining,
    importing,
    plugins,
    processes,
    retyping,
)
from . import query as query_language
from .constants import APP_NAME, MIB, ORGANIZATION, SETTINGS_NAME
from .dialogs import (
    CompareDialog,
    CreateDialog,
    GoToDialog,
    ImportDialog,
    ReadersDialog,
    RecordDialog,
    RestoreDialog,
    RowDialog,
    SavedQueryDialog,
    SettingsDialog,
    ShortcutsDialog,
    SourceDialog,
    TableDialog,
)
from .help import ManualWindow, about_text
from .query_page import QueryPage
from .widgets import (
    GridModel,
    codec_names,
    format_size,
    make_button,
    make_codec_combo,
    make_grid,
    make_icon_button,
    plain_tooltip,
)
from .worker import Job, Worker

WINDOW_TITLE = f'{APP_NAME} {__version__}'
DEFAULT_HISTORY_SIZE = 15
MAX_RECENT_QUERIES = 50
SLOW_JOB_SECONDS = 1.0
# What to show on arriving at a page, besides the key that was looked for.
LAST_PAGE = 'last'
PAST_THE_END = 'past'  # Also the last one, but looking for a key.
MISSING_FILE = '● The data file no longer exists'
MISSING_FORMAT = '● Format'  # Beginning of the text.

QUERY_HELP = '''<p><b>Syntax</b></p>
<pre>SELECT [DISTINCT] * | expression [AS name], ...
  FROM table [WHERE condition]
  [GROUP BY expression, ...] [HAVING condition]
  [ORDER BY expression [ASC | DESC] [NULLS FIRST | LAST], ...]
  [LIMIT n [OFFSET n]]
DELETE FROM table [WHERE condition]
UPDATE table SET value.path = expression, ... [WHERE condition]
INSERT INTO table (key, value) VALUES (expression, expression), ...
EXPLAIN query</pre>
<p><b>DELETE and UPDATE without WHERE affect every record in the
table.</b></p>
<p><b>Fields:</b> key, value, size and, if the value is JSON,
value.customer.name or value.lines.0.price</p>
<p><b>Names:</b> value.name AS "Full name", which can then be used in the
rest of the query</p>
<p><b>Operators:</b> = != &lt; &lt;= &gt; &gt;= PREFIX CONTAINS LIKE ILIKE
MATCHES BETWEEN IN IS NULL AND OR NOT</p>
<p><b>Calculations:</b> + - * / % and || to join texts. Leave spaces around
the hyphen.</p>
<p><b>Aggregates:</b> COUNT(*) COUNT SUM AVG MIN MAX GROUP_CONCAT, also with
DISTINCT</p>
<p><b>Functions:</b> ABS COALESCE DATE DATETIME LENGTH LOWER NOW REPLACE ROUND
SPLIT SUBSTR TRIM TYPEOF UPPER, CAST(x AS INTEGER | REAL | TEXT),
CASE WHEN condition THEN x ELSE y END</p>
<p><b>Values:</b> 'text', 12, 1.5, true, false, null, X'00ff'</p>
<p><b>Comments:</b> -- to the end of the line, /* block */</p>
<p>The main table is <b>@main</b>. Names with special characters go in
double quotes.</p>
<pre>SELECT value.city AS "City", COUNT(*) AS people FROM people
  WHERE key PREFIX 'p:' AND value.age &gt;= 18
  GROUP BY value.city ORDER BY people DESC, "City" LIMIT 50</pre>
<p>Conditions on key joined with AND, key IN (...) and COUNT(*) without WHERE
are fast. Anything else scans the whole table. EXPLAIN tells how a query would
be run, without running it.</p>
<p><b>Ctrl+Space</b> suggests tables, fields and keywords.</p>'''


def format_page(page, codecs, cancel):
    """Texts of a page of records; it runs in the worker thread.

    With large values it takes a while, so it stops if ``cancel`` is set.
    """
    rows = []
    for key, value in page.records:
        if cancel.is_set():
            raise core.CancelledError('Read cancelled')
        rows.append([
            core.display(core.decode(key, codecs[0],
                                     page.flags['integerkey'])),
            core.display(core.decode(value, codecs[1],
                                     page.flags['integerdup'])),
            format_size(len(value))])
    return rows


def format_result(result, cancel):
    """Texts of the result of a query; it runs in the worker thread."""
    rows = []
    for row in result.rows:
        if cancel.is_set():
            raise core.CancelledError('Query cancelled')
        rows.append([core.display(value) for value in row])
    return rows


def rows_as_json(names, rows):
    """JSON of some rows: a document, or a list if there are several."""
    names = core.unique_names(names)
    documents = [dict(zip(names, row)) for row in rows]
    text = json.dumps(documents if len(documents) > 1 else documents[0],
                      ensure_ascii=False, indent=2, default=core.display)
    # A lone surrogate cannot be copied, but JSON can express it.
    return text.encode('utf-8', 'backslashreplace').decode('utf-8')


def types_warning(preview):
    """Paragraph with the changes of type of a query or an import, if any."""
    if not preview.retyped:
        return ''
    common = [f'{change} ({times})'
              for change, times in preview.types.most_common()]
    return (f'WARNING: the type of the data changes in {preview.retyped} of '
            f'the {preview.count} records that would be modified:\n'
            f'{retyping.describe(common)}\n\n')


def format_warning(tables):
    """Lines about the tables whose format is probably not the right one.

    Args:
        tables: What :meth:`query.Result.without_fields` returned.
    """
    return ''.join(
        f'\n⚠ {core.MAIN_LABEL if name is None else name}: no value read is '
        f'a document with the format {codec}. Choose another one in the Data '
        'tab' for name, codec in tables)


class MainWindow(QMainWindow):
    """Main window."""

    def __init__(self, options):
        super().__init__()
        self.options = options
        self.settings = QSettings(ORGANIZATION, SETTINGS_NAME)
        # Only the worker thread uses the manager.
        self.manager = core.LmdbManager()
        self.worker = Worker(self)
        self.worker.succeeded.connect(self.job_succeeded)
        self.worker.errored.connect(self.job_failed)
        self.worker.start()
        self.pending = []
        self.generation = 0
        self.cancel = threading.Event()

        self.is_open = False
        self.readonly = False
        self.db_path = ''
        self.tables = {}
        self.table = None
        self.shown_version = None
        self.page = None
        self.positions = [None]
        self.page_filter = (b'', None)
        self.arrival = None  # What :meth:`arrive` has to do.
        self.page_cancel = threading.Event()
        self.page_loading = False
        self.provisional = False  # A new table could be missing.
        self.shown = None  # What the page shown was asked with.
        self.codecs = {}
        self.plugins = []  # Those found the last time they were loaded.
        self.failed_plugins = set()  # Those already reported.
        self.manual = None
        self.members = {}  # Names in the JSON of each table, to suggest.
        self.members_asked = set()

        self.setWindowTitle(WINDOW_TITLE)
        self.resize(1180, 720)
        self.build_actions()
        self.build_ui()
        self.build_shortcuts()
        self.update_state()

        self.clock = QTimer(self, interval=300)
        self.clock.timeout.connect(self.update_progress)
        self.clock.start()
        self.monitor = QTimer(self, interval=options.refresh_seconds * 1000)
        self.monitor.timeout.connect(self.check_changes)
        if options.refresh_seconds:
            self.monitor.start()
        if self.enabled_plugins():
            self.load_plugins()

    # -- Construction ------------------------------------------------------

    def build_actions(self):
        """Create the toolbar and the menus."""
        bar = self.addToolBar('Main')
        bar.setMovable(False)
        bar.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextBesideIcon)
        menu = file_menu = self.menuBar().addMenu('&File')
        icons = QStyle.StandardPixmap
        self.actions_map = {}
        for name, text, icon, shortcut, slot in (
                ('open', 'Open folder…', icons.SP_DirOpenIcon,
                 QKeySequence.StandardKey.Open, self.open_folder),
                ('open_file', 'Open file…', icons.SP_FileIcon, None,
                 self.open_file),
                ('create', 'New…', icons.SP_FileDialogNewFolder,
                 QKeySequence.StandardKey.New, self.create_database),
                ('close', 'Close', icons.SP_DialogCloseButton, None,
                 self.close_database),
                (None,) * 5,
                ('refresh', 'Refresh', icons.SP_BrowserReload,
                 QKeySequence.StandardKey.Refresh, self.refresh),
                ('backup', 'Backup…', icons.SP_DialogSaveButton, None,
                 self.backup),
                ('restore', 'Restore…', icons.SP_DialogResetButton, None,
                 self.restore)):
            if name is None:
                bar.addSeparator()
                menu = self.menuBar().addMenu('&Database')
                continue
            action = QAction(self.style().standardIcon(icon), text, self)
            if shortcut is not None:
                action.setShortcut(shortcut)
            action.triggered.connect(lambda _=False, slot=slot: slot())
            bar.addAction(action)
            menu.addAction(action)
            self.actions_map[name] = action
        # Only in the menu: the toolbar would force a wide window.
        self.actions_map['compare'] = menu.addAction(
            'Compare with a backup…', self.compare)
        file_menu.addSeparator()
        quit_action = file_menu.addAction('Quit', self.close)
        quit_action.setShortcut('Ctrl+Q')
        self.actions_map['quit'] = quit_action
        self.recent_menu = QMenu(self)
        self.recent_menu.aboutToShow.connect(self.fill_recent)
        open_button = bar.widgetForAction(self.actions_map['open'])
        open_button.setMenu(self.recent_menu)
        open_button.setPopupMode(
            QToolButton.ToolButtonPopupMode.MenuButtonPopup)
        settings_menu = self.menuBar().addMenu('&Settings')
        settings = settings_menu.addAction('Settings…', self.edit_settings)
        settings.setShortcut(QKeySequence.StandardKey.Preferences)
        self.actions_map['settings'] = settings
        settings_menu.addAction('Keyboard shortcuts…', self.edit_shortcuts)
        help_menu = self.menuBar().addMenu('&Help')
        manual = help_menu.addAction('Manual', self.show_manual)
        manual.setShortcut(QKeySequence.StandardKey.HelpContents)
        self.actions_map['manual'] = manual
        help_menu.addAction('Query syntax', self.show_help)
        help_menu.addSeparator()
        help_menu.addAction(f'About {APP_NAME}', self.show_about)
        bar.addSeparator()
        self.open_readonly = QCheckBox('Open read-only')
        self.open_readonly.setChecked(
            self.opens_readonly() if self.options.readonly is None
            else self.options.readonly)
        bar.addWidget(self.open_readonly)

    def build_ui(self):
        """Create the window contents."""
        self.splitters = {}  # Those whose position is remembered.
        self.tree = QTreeWidget()
        self.tree.setHeaderLabels(['Table', 'Records'])
        self.tree.setRootIsDecorated(False)
        self.tree.header().setStretchLastSection(False)
        self.tree.header().setSectionResizeMode(
            0, QHeaderView.ResizeMode.Stretch)
        self.tree.setContextMenuPolicy(
            Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self.table_menu)
        self.tree.currentItemChanged.connect(self.table_selected)
        self.table_button = make_button('New table…', self.create_table)
        self.menu_button = QPushButton('Actions')
        self.menu_button.setMenu(QMenu(self))
        self.menu_button.menu().aboutToShow.connect(
            lambda: self.fill_table_menu(self.menu_button.menu()))
        side = QWidget()
        layout = QVBoxLayout(side)
        layout.addWidget(self.tree)
        row = QHBoxLayout()
        row.addWidget(self.table_button)
        row.addWidget(self.menu_button)
        layout.addLayout(row)

        self.tabs = QTabWidget()
        self.tabs.addTab(self.build_data_tab(), 'Data')
        self.tabs.addTab(self.build_query_tab(), 'Query')
        self.tabs.addTab(self.build_maintenance_tab(), 'Maintenance')
        self.tabs.currentChanged.connect(self.tab_changed)

        splitter = QSplitter()
        splitter.addWidget(side)
        splitter.addWidget(self.tabs)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([280, 900])
        self.splitters['tables'] = splitter
        self.setCentralWidget(splitter)

        self.path_label = QLabel()
        self.change_label = QLabel()
        self.statusBar().addWidget(self.path_label, 1)
        self.statusBar().addPermanentWidget(self.change_label)
        self.stop_button = make_button('Cancel', self.stop_job)
        self.stop_button.hide()
        self.statusBar().addPermanentWidget(self.stop_button)

    def build_data_tab(self):
        """Records tab."""
        tab = QWidget()
        layout = QVBoxLayout(tab)
        row = QHBoxLayout()
        self.key_codec, self.value_codec = (make_codec_combo(),
                                            make_codec_combo())
        for text, combo in (('Key', self.key_codec),
                            ('Value', self.value_codec)):
            row.addWidget(QLabel(text))
            row.addWidget(combo)
            combo.currentTextChanged.connect(self.codec_changed)
        self.filter, self.value_filter = QLineEdit(), QLineEdit()
        for edit, text in ((self.filter, 'Key prefix, then Enter'),
                           (self.value_filter,
                            'Text in the value, then Enter')):
            edit.setPlaceholderText(text)
            edit.setClearButtonEnabled(True)
            edit.returnPressed.connect(self.apply_filter)
            edit.textChanged.connect(
                lambda text: None if text else self.apply_filter())
            row.addWidget(edit, 1)
        self.filter.setToolTip(
            'Beginning of the key as it is shown, or a whole copied one')
        self.value_filter.setToolTip(
            'Case-sensitive. It may have to read the whole table')
        self.auto_refresh = QCheckBox('Auto-refresh')
        self.auto_refresh.setToolTip('Reload when another application '
                                     'changes the database')
        self.auto_refresh.setChecked(True)
        row.addWidget(self.auto_refresh)
        layout.addLayout(row)

        self.data_model = GridModel(self)
        self.data_view = make_grid(self.data_model, copied=2)
        self.add_copy_menu(self.data_view, self.fill_data_menu)
        self.data_view.doubleClicked.connect(lambda _: self.edit_record())
        self.data_view.selectionModel().selectionChanged.connect(
            lambda *_: self.update_state())
        layout.addWidget(self.data_view)

        row = QHBoxLayout()
        self.add_button = make_button('Add…', self.add_record)
        self.edit_button = make_button('Edit…', self.edit_record)
        self.delete_button = make_button('Delete', self.delete_records)
        icons = QStyle.StandardPixmap
        self.goto_button = make_button('Go to key…', self.go_to_key)
        self.first_button, self.previous_button, self.next_button, \
            self.last_button = (
                make_icon_button(f'go-{name}', fallback, text, slot)
                for name, fallback, text, slot in (
                    ('first', icons.SP_MediaSkipBackward, 'First page',
                     self.first_page),
                    ('previous', icons.SP_ArrowBack, 'Previous page',
                     self.previous_page),
                    ('next', icons.SP_ArrowForward, 'Next page',
                     self.next_page),
                    ('last', icons.SP_MediaSkipForward, 'Last page',
                     self.last_page)))
        self.page_label = QLabel()
        self.page_label.setAlignment(Qt.AlignmentFlag.AlignRight
                                     | Qt.AlignmentFlag.AlignVCenter)
        self.page_label.setTextFormat(Qt.TextFormat.PlainText)
        for button in (self.add_button, self.edit_button,
                       self.delete_button):
            row.addWidget(button)
        row.addWidget(self.page_label, 1)
        for button in (self.goto_button, self.first_button,
                       self.previous_button, self.next_button,
                       self.last_button):
            row.addWidget(button)
        layout.addLayout(row)
        return tab

    def build_query_tab(self):
        """Query tab."""
        tab = QWidget()
        layout = QVBoxLayout(tab)
        splitter = QSplitter(Qt.Orientation.Vertical)
        self.query_pages, self.running_page = [], None
        self.query_bar = QTabBar()
        self.query_bar.setExpanding(False)
        self.query_bar.setMovable(True)
        self.query_bar.setDrawBase(False)
        self.query_bar.tabMoved.connect(
            lambda start, end: self.query_pages.insert(
                end, self.query_pages.pop(start)))
        self.query_bar.tabCloseRequested.connect(self.close_query)
        self.query_bar.currentChanged.connect(self.query_changed)
        self.new_query_button = make_icon_button(
            'tab-new', QStyle.StandardPixmap.SP_FileIcon, 'New query tab',
            self.new_query)
        row = QHBoxLayout()
        row.addWidget(self.query_bar)
        row.addWidget(self.new_query_button)
        row.addStretch()
        layout.addLayout(row)
        # Each tab has its own editor and result; the rest is shared.
        self.query_edits, self.query_views = (QStackedWidget(),
                                              QStackedWidget())
        upper = QSplitter(Qt.Orientation.Horizontal)
        upper.addWidget(self.query_edits)
        lists = QTabWidget()
        lists.addTab(self.build_query_history(), 'Last queries')
        lists.addTab(self.build_saved_queries(), 'Saved')
        upper.addWidget(lists)
        upper.setStretchFactor(0, 1)
        upper.setSizes([620, 280])
        self.splitters['lists'] = upper
        splitter.addWidget(upper)

        lower = QWidget()
        lower_layout = QVBoxLayout(lower)
        lower_layout.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout()
        self.run_button = make_button('Run', self.run_query)
        self.cancel_button = make_button('Cancel', self.cancel.set)
        self.view_button = make_button('View…', self.view_row,
                                       'Shows the fields of the row')
        self.export_button = make_button('Export…', self.export_result)
        self.save_button = make_button(
            'Save…', self.save_query,
            'Saves the query in the editor with a name')
        self.help_button = make_button('Help', self.show_help)
        self.query_label = QLabel()
        self.query_label.setWordWrap(True)
        for button in (self.run_button, self.cancel_button,
                       self.view_button, self.export_button,
                       self.save_button, self.help_button):
            row.addWidget(button)
        row.addWidget(self.query_label, 1)
        lower_layout.addLayout(row)
        lower_layout.addWidget(self.query_views)
        splitter.addWidget(lower)
        splitter.setSizes([180, 420])
        self.splitters['query'] = splitter
        layout.addWidget(splitter, 1)
        self.new_query()
        return tab

    def build_query_history(self):
        """List of the last queries run, next to the editor."""
        panel = QWidget()
        layout = QHBoxLayout(panel)
        self.query_list = QListWidget()
        self.query_list.setAlternatingRowColors(True)
        self.query_list.setSelectionMode(
            QAbstractItemView.SelectionMode.ExtendedSelection)
        # Not itemActivated: some desktops emit it with a single click.
        self.query_list.itemDoubleClicked.connect(self.use_query)
        icons = QStyle.StandardPixmap
        self.forget_button = make_icon_button(
            'edit-delete', icons.SP_DialogCloseButton,
            'Remove the selected queries from the list (Del)',
            self.forget_queries)
        self.forget_all_button = make_icon_button(
            'edit-clear-history', icons.SP_TrashIcon,
            'Remove all the queries from the list', self.forget_all)
        column = QVBoxLayout()
        column.addWidget(self.forget_button)
        column.addWidget(self.forget_all_button)
        column.addStretch()
        self.add_list_action(self.query_list, 'Put in the editor',
                             lambda: self.use_current(self.query_list,
                                                      self.use_query),
                             Qt.Key.Key_Return, Qt.Key.Key_Enter)
        self.add_list_action(self.query_list, 'Open in a new tab',
                             lambda: self.open_in_tab(self.query_list,
                                                      self.use_query))
        self.add_list_action(self.query_list, 'Remove from list',
                             self.forget_queries, Qt.Key.Key_Delete)
        self.query_list.itemSelectionChanged.connect(
            lambda: self.forget_button.setEnabled(
                bool(self.query_list.selectedItems())))
        layout.addWidget(self.query_list)
        layout.addLayout(column)
        self.fill_queries()
        return panel

    @staticmethod
    def add_list_action(view, text, slot, *keys):
        """Add an action to the context menu of a list."""
        action = QAction(text, view)
        action.setShortcuts([QKeySequence(key) for key in keys])
        action.setShortcutContext(Qt.ShortcutContext.WidgetShortcut)
        action.triggered.connect(lambda _=False: slot())
        view.addAction(action)
        view.setContextMenuPolicy(Qt.ContextMenuPolicy.ActionsContextMenu)

    def build_saved_queries(self):
        """List of the queries saved with a name."""
        panel = QWidget()
        layout = QHBoxLayout(panel)
        self.saved_list = QListWidget()
        self.saved_list.setAlternatingRowColors(True)
        # Not itemActivated: some desktops emit it with a single click.
        self.saved_list.itemDoubleClicked.connect(self.use_saved)
        icons = QStyle.StandardPixmap
        self.new_saved_button = make_icon_button(
            'document-new', icons.SP_FileIcon, 'New…', self.new_saved)
        self.edit_saved_button = make_icon_button(
            'document-edit', icons.SP_FileDialogDetailedView, 'Edit… (F2)',
            self.edit_saved)
        self.delete_saved_button = make_icon_button(
            'edit-delete', icons.SP_TrashIcon, 'Delete (Del)',
            self.delete_saved)
        column = QVBoxLayout()
        for button in (self.new_saved_button, self.edit_saved_button,
                       self.delete_saved_button):
            column.addWidget(button)
        column.addStretch()
        self.add_list_action(self.saved_list, 'Put in the editor',
                             lambda: self.use_current(self.saved_list,
                                                      self.use_saved),
                             Qt.Key.Key_Return, Qt.Key.Key_Enter)
        self.add_list_action(self.saved_list, 'Open in a new tab',
                             lambda: self.open_in_tab(self.saved_list,
                                                      self.use_saved))
        self.add_list_action(self.saved_list, 'Edit…', self.edit_saved,
                             Qt.Key.Key_F2)
        self.add_list_action(self.saved_list, 'Delete', self.delete_saved,
                             Qt.Key.Key_Delete)
        self.saved_list.currentItemChanged.connect(
            lambda *_: self.update_saved_buttons())
        layout.addWidget(self.saved_list)
        layout.addLayout(column)
        self.fill_saved()
        return panel

    def build_maintenance_tab(self):
        """Maintenance tab."""
        tab = QWidget()
        layout = QVBoxLayout(tab)
        self.stats_form = QFormLayout()
        self.stats_labels = {}
        for name, text in (
                ('path', 'Path'), ('file', 'File'), ('map', 'Map'),
                ('free', 'Reusable'), ('txn', 'Last transaction'),
                ('readers', 'Reader slots'),
                ('key', 'Longest key')):
            self.stats_labels[name] = QLabel('—')
            self.stats_labels[name].setTextInteractionFlags(
                Qt.TextInteractionFlag.TextSelectableByMouse)
            self.stats_form.addRow(text, self.stats_labels[name])
        layout.addLayout(self.stats_form)
        self.stats_table = QTableWidget(0, 5)
        self.stats_table.setHorizontalHeaderLabels(
            ['Table', 'Records', 'Size', 'Levels', 'Options'])
        self.stats_table.setEditTriggers(
            QAbstractItemView.EditTrigger.NoEditTriggers)
        self.stats_table.verticalHeader().hide()
        self.stats_table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(self.stats_table, 2)

        row = QHBoxLayout()
        self.maintenance_buttons = {
            'check': make_button(
                'Check', self.check_database,
                'Reads every record and verifies the counts'),
            'readers': make_button(
                'Readers', self.show_readers,
                'Shows who has the database open and what they are reading, '
                'and releases the readers of dead processes'),
            'sync': make_button('Sync', self.sync_database,
                                'Forces a flush to disk'),
            'resize': make_button('Resize…', self.resize_database),
            'compact': make_button(
                'Compact…', self.compact_database,
                'Requires that no other application has the database open'),
            'dump': make_button('Dump to text…', self.dump_database,
                                'mdb_dump and mdb_load format'),
        }
        for button in self.maintenance_buttons.values():
            row.addWidget(button)
        row.addStretch()
        layout.addLayout(row)
        self.log = QPlainTextEdit()
        self.log.setReadOnly(True)
        self.log.setFont(QFontDatabase.systemFont(
            QFontDatabase.SystemFont.FixedFont))
        self.log.setPlaceholderText('Operation log')
        layout.addWidget(self.log, 1)
        return tab

    # -- Keyboard shortcuts ------------------------------------------------

    def build_shortcuts(self):
        """Collect the actions whose shortcuts can be configured."""
        self.shortcut_actions = dict(self.actions_map)
        for name, text, button, keys in (
                ('run', 'Run query', self.run_button, ['F9', 'Ctrl+Return']),
                ('cancel', 'Cancel query', self.cancel_button, []),
                ('view', 'View row…', self.view_button, []),
                ('export', 'Export result…', self.export_button, []),
                ('save_query', 'Save query…', self.save_button, ['Ctrl+S']),
                ('add', 'Add record…', self.add_button, []),
                ('edit', 'Edit or view record…', self.edit_button, []),
                ('delete', 'Delete records', self.delete_button, []),
                ('goto', 'Go to key…', self.goto_button, ['Ctrl+G']),
                ('first', 'First page', self.first_button, []),
                ('previous', 'Previous page', self.previous_button, []),
                ('next', 'Next page', self.next_button, []),
                ('last', 'Last page', self.last_button, [])):
            action = QAction(text, self)
            action.setShortcuts([QKeySequence(key) for key in keys])
            # A disabled button ignores click().
            action.triggered.connect(lambda _=False, button=button:
                                     button.click())
            # Attached to its tab, it only works while the tab is visible.
            button.parentWidget().addAction(action)
            self.shortcut_actions[name] = action
        for name, text, keys, slot in (
                ('new_query', 'New query tab', 'Ctrl+T', self.new_query),
                ('close_query', 'Close query tab', 'Ctrl+W',
                 lambda: self.close_query(self.query_bar.currentIndex())),
                ('previous_query', 'Previous query tab', 'Ctrl+PgUp',
                 lambda: self.move_query(-1)),
                ('next_query', 'Next query tab', 'Ctrl+PgDown',
                 lambda: self.move_query(1))):
            action = QAction(text, self)
            action.setShortcut(keys)
            action.triggered.connect(lambda _=False, slot=slot: slot())
            self.run_button.parentWidget().addAction(action)
            self.shortcut_actions[name] = action
        action = QAction('Suggest names', self)
        action.setShortcut('Ctrl+Space')
        action.setShortcutContext(Qt.ShortcutContext.WidgetShortcut)
        action.triggered.connect(lambda _=False: self.query_edit.suggest())
        for page in self.query_pages:
            page.edit.addAction(action)
        self.shortcut_actions['suggest'] = action
        self.default_shortcuts = {
            name: self.shortcut_texts(action)
            for name, action in self.shortcut_actions.items()}
        self.apply_shortcuts()

    @staticmethod
    def shortcut_texts(action):
        """Main and alternative shortcuts; empty if not assigned."""
        texts = [keys.toString() for keys in action.shortcuts()]
        return (texts + ['', ''])[:2]

    def apply_shortcuts(self):
        """Assign the configured shortcuts, or the default ones."""
        for name, action in self.shortcut_actions.items():
            texts = self.settings.value(f'shortcuts/{name}',
                                        self.default_shortcuts[name])
            action.setShortcuts([QKeySequence(text) for text in texts
                                 if text])
        self.run_button.setToolTip(', '.join(
            keys.toString(QKeySequence.SequenceFormat.NativeText)
            for keys in self.shortcut_actions['run'].shortcuts()))

    def edit_shortcuts(self):
        """Change the keyboard shortcuts."""
        dialog = ShortcutsDialog(
            {name: (action.text(), self.shortcut_texts(action))
             for name, action in self.shortcut_actions.items()},
            self.default_shortcuts, self)
        if dialog.exec():
            for name, texts in dialog.values().items():
                if texts == self.default_shortcuts[name]:
                    self.settings.remove(f'shortcuts/{name}')
                else:
                    self.settings.setValue(f'shortcuts/{name}', texts)
            self.apply_shortcuts()

    # -- Help --------------------------------------------------------------

    def show_manual(self):
        """Show the manual, in a window that does not block this one."""
        if self.manual is None:
            self.manual = ManualWindow(self)
        self.manual.show()
        self.manual.raise_()
        self.manual.activateWindow()

    def show_about(self):
        """Show the program information."""
        QMessageBox.about(self, f'About {APP_NAME}', about_text())

    # -- Jobs --------------------------------------------------------------

    def submit(self, title, function, done=None, failed=None, quiet=False,
               cancel=None, always=False):
        """Queue a job. ``done`` receives the result in the window.

        If it takes long, there is a button to set the event ``cancel``. With
        ``always``, the result arrives even if another database is opened.
        """
        job = Job(title, function, done, failed, quiet, self.generation,
                  cancel=cancel, always=always)
        self.pending.append(job)
        self.worker.jobs.put(job)
        self.update_state()

    def job_succeeded(self, job, result):
        """Deliver the result of a job."""
        if job not in self.pending:
            return  # It was on its way when the window was closed.
        self.pending.remove(job)
        self.update_progress()
        # Ignore requests made for a database that is no longer open.
        try:
            if job.done and (job.always
                             or job.generation == self.generation):
                job.done(result)
            self.report_plugins()
        finally:
            # Whatever happens, the controls must not stay disabled.
            self.update_state()

    def job_failed(self, job, error):
        """Report the error of a job."""
        if job not in self.pending:
            return  # It was on its way when the window was closed.
        self.pending.remove(job)
        self.update_progress()
        self.update_state()
        self.report_plugins()
        if job.quiet or not (job.always
                             or job.generation == self.generation):
            return
        if job.failed and job.failed(error):
            return
        if isinstance(error, core.CancelledError):
            self.write_log(f'{job.title}: cancelled')
            return
        if isinstance(error, lmdb.MapFullError):
            self.offer_resize(job)
            return
        self.write_log(f'{job.title}: {error}')
        QMessageBox.critical(self, job.title, str(error))

    def offer_resize(self, job):
        """Offer to grow the map and repeat the operation."""
        def show(stats):
            size = stats.map_size * 2
            if self.confirm(
                    'Database full',
                    f'The maximum size has been reached '
                    f'({format_size(stats.map_size)}). Nothing from this '
                    'operation was saved.\n\n'
                    f'Grow to {format_size(size)} and repeat it?\n\n'
                    'Other applications must support the change '
                    '(MDB_MAP_RESIZED) or reopen the database.'):
                self.submit('Grow', lambda: self.manager.resize(size))
                self.submit(job.title, job.function, job.done, job.failed,
                            cancel=job.cancel)
        self.submit('Read size', self.manager.stats, show)

    def update_progress(self):
        """Show what the worker thread is doing."""
        visible = [job for job in self.pending if not job.quiet]
        self.stop_button.setVisible(False)
        if not visible:
            if self.statusBar().currentMessage():
                self.statusBar().clearMessage()
            return
        job = visible[0]
        elapsed = time.monotonic() - job.started if job.started else 0
        if elapsed <= SLOW_JOB_SECONDS:
            return
        if job.cancel is not None:
            cancelled = job.cancel.is_set()
            self.stop_button.setVisible(True)
            self.stop_button.setEnabled(not cancelled)
            self.statusBar().showMessage(
                f'{job.title}: cancelling…' if cancelled
                else f'{job.title}: {elapsed:.0f} s')
        elif job.always:
            self.statusBar().showMessage(f'{job.title}: {elapsed:.0f} s')
        else:
            self.statusBar().showMessage(
                f'{job.title}: {elapsed:.0f} s. If another application is '
                'writing, this has to wait until it finishes.')

    def stop_job(self):
        """Cancel the operation in progress, if it can be."""
        for job in self.pending:
            if job.cancel is not None:
                job.cancel.set()
        self.update_progress()

    def confirm(self, title, text):
        """Ask for confirmation, with "No" as the default."""
        buttons = QMessageBox.StandardButton
        box = QMessageBox(QMessageBox.Icon.Question, title, text,
                          buttons.Yes | buttons.No, self)
        box.setDefaultButton(buttons.No)
        # The text may include names and values that look like HTML.
        box.setTextFormat(Qt.TextFormat.PlainText)
        return box.exec() == buttons.Yes

    def write_log(self, text):
        """Add a line to the operation log."""
        self.log.appendPlainText(f'{time.strftime("%H:%M:%S")}  {text}')

    def update_state(self):
        """Enable or disable controls according to the state."""
        busy = any(not job.quiet for job in self.pending)
        ready = self.is_open and not busy
        writable = ready and not self.readonly
        selected = len(self.selected_rows())
        for name in ('close', 'refresh', 'backup', 'compare'):
            self.actions_map[name].setEnabled(ready)
        for name in ('open', 'open_file', 'create', 'restore'):
            self.actions_map[name].setEnabled(not busy)
        self.recent_menu.setEnabled(not busy)
        self.table_button.setEnabled(writable)
        self.menu_button.setEnabled(ready)
        self.add_button.setEnabled(writable and self.page is not None)
        self.edit_button.setText('View…' if self.readonly else 'Edit…')
        self.edit_button.setEnabled(ready and selected == 1)
        self.delete_button.setEnabled(writable and selected > 0)
        before = self.positions != [None]
        after = self.page is not None and self.page.next_pos is not None
        self.goto_button.setEnabled(ready and self.page is not None and (
            before or bool(self.page.records)))
        for button in (self.first_button, self.previous_button):
            button.setEnabled(ready and before)
        for button in (self.next_button, self.last_button):
            button.setEnabled(ready and after)
        self.run_button.setEnabled(ready)
        self.cancel_button.setEnabled(
            any(job.title == 'Query' for job in self.pending))
        self.update_query_titles()
        self.view_button.setEnabled(
            bool(self.result)
            and len(self.query_view.selectionModel().selectedRows()) == 1)
        self.export_button.setEnabled(bool(self.result
                                           and self.result.rows))
        for name, button in self.maintenance_buttons.items():
            button.setEnabled(ready if name in ('check', 'readers', 'dump')
                              else writable)
        mode = ' (read-only)' if self.readonly else ''
        self.path_label.setText(f'{self.db_path}{mode}' if self.is_open
                                else 'No database open')

    # -- Settings ----------------------------------------------------------

    def enabled_plugins(self):
        """Keys of the plugins that the user has chosen."""
        try:
            keys = json.loads(self.settings.value('plugins', '[]'))
        except (TypeError, ValueError):
            return []
        return ([key for key in keys if isinstance(key, str)]
                if isinstance(keys, list) else [])

    def load_plugins(self):
        """Run the chosen plugins again, in case they have changed.

        The worker thread does it, so that no query sees its formats change.
        """
        keys = self.enabled_plugins()
        self.submit('Load plugins', lambda: plugins.load(keys),
                    self.plugins_loaded, always=True)

    def plugins_loaded(self, found):
        """Update the lists of formats and tell which plugins fail."""
        self.plugins, self.failed_plugins = found, set()
        self.members = {}
        for combo in (self.key_codec, self.value_codec):
            combo.blockSignals(True)
            combo.clear()
            combo.addItems(codec_names())
            combo.blockSignals(False)
        self.show_codecs()
        self.codec_changed()
        failed = [f'{plugin.key}: {plugin.problem}' for plugin in found
                  if plugin.enabled and plugin.problem]
        self.report_plugins()
        if failed:
            QMessageBox.warning(
                self, 'Plugins', 'Some plugins do not work, so their formats '
                'are not available:\n\n' + '\n'.join(failed))

    def report_plugins(self):
        """Tell, only once, which plugins have failed."""
        for plugin in self.plugins:
            if (plugin.enabled and plugin.problem
                    and plugin.key not in self.failed_plugins):
                self.failed_plugins.add(plugin.key)
                self.write_log(f'Plugin {plugin.key}: {plugin.problem}')
                self.change_label.setText(
                    f'● Plugin {plugin.key} failed: see Maintenance')

    def edit_settings(self):
        """Change the application settings."""
        enabled = self.enabled_plugins()
        # Those that are loaded know their formats and their errors.
        loaded = {plugin.key: plugin for plugin in self.plugins
                  if plugin.enabled}
        found = [plugin if plugin.problem
                 else loaded.get(plugin.key, plugin)
                 for plugin in plugins.find(enabled)]
        dialog = SettingsDialog(self.history_size(),
                                self.clears_queries(),
                                self.opens_readonly(),
                                self.opens_last(), found, self)
        if dialog.exec():
            self.settings.setValue('history_size',
                                   dialog.history_size.value())
            self.settings.setValue('clear_queries',
                                   dialog.clear_queries.isChecked())
            readonly = dialog.readonly.isChecked()
            if readonly != self.opens_readonly():
                self.settings.setValue('open_readonly', readonly)
                self.open_readonly.setChecked(readonly)
            self.settings.setValue('open_last',
                                   dialog.open_last.isChecked())
            self.remember_last()
            self.save_recent(self.recent())
            if enabled or dialog.enabled_plugins():
                self.settings.setValue(
                    'plugins', json.dumps(dialog.enabled_plugins()))
                self.load_plugins()

    # -- Opening -----------------------------------------------------------

    def open_folder(self):
        """Choose a folder-based database."""
        path = QFileDialog.getExistingDirectory(self, 'Open LMDB database',
                                                self.last_folder())
        if path:
            self.open_database(path)

    def open_file(self):
        """Choose a single-file database or a data.mdb file."""
        path, _ = QFileDialog.getOpenFileName(
            self, 'Open LMDB database', self.last_folder(),
            'LMDB (*.mdb *.lmdb *.db);;All files (*)')
        if path:
            self.open_database(path)

    def last_folder(self):
        """Initial folder of the dialogs."""
        recent = self.recent()
        return str(Path(recent[0]).parent) if recent else ''

    def recent(self):
        """Recently opened databases."""
        value = self.settings.value('recent', [])
        return [value] if isinstance(value, str) else list(value or [])

    def history_size(self):
        """Maximum number of recent databases to remember."""
        return self.settings.value('history_size', DEFAULT_HISTORY_SIZE,
                                   type=int)

    def clears_queries(self):
        """Whether the last queries are forgotten on exit."""
        return self.settings.value('clear_queries', False, type=bool)

    def opens_readonly(self):
        """Whether databases are opened read-only by default."""
        return self.settings.value('open_readonly', True, type=bool)

    def opens_last(self):
        """Whether the database open on exit is opened at startup."""
        return self.settings.value('open_last', False, type=bool)

    def remember_last(self):
        """Store the open database, or none, for the next startup."""
        self.settings.setValue('last_database',
                               self.db_path if self.opens_last() else '')

    def save_recent(self, paths):
        """Store the recent databases, up to the configured number."""
        self.settings.setValue('recent', paths[:self.history_size()])
        self.store_formats(self.saved_formats())

    def saved_formats(self):
        """Formats of the tables of each database, by its path.

        They are lists of table (``None`` is the main one), format of the key
        and format of the value.
        """
        try:
            formats = json.loads(self.settings.value('formats', '{}'))
        except (TypeError, ValueError):
            return {}
        return formats if isinstance(formats, dict) else {}

    def store_formats(self, formats):
        """Store the formats, only for the recent databases."""
        recent = set(self.recent())
        self.settings.setValue('formats', json.dumps({
            path: tables for path, tables in formats.items()
            if path in recent and tables}))

    def load_codecs(self):
        """Formats chosen in the past for the open database."""
        codecs = {}
        try:
            for name, *chosen in self.saved_formats().get(self.db_path, []):
                # Those of a missing plugin are kept: it could come back.
                if len(chosen) == 2 and all(isinstance(codec, str)
                                            for codec in chosen):
                    codecs[name] = tuple(chosen)
        except (TypeError, ValueError):
            pass  # Damaged settings.
        return codecs

    def set_codecs(self, name, codecs):
        """Remember the formats of a table; ``None`` forgets them."""
        self.codecs.pop(name, None)
        if codecs and codecs != ('auto', 'auto'):
            self.codecs[name] = codecs
        self.store_formats(self.saved_formats() | {self.db_path: [
            [table, *chosen] for table, chosen in self.codecs.items()]})

    def missing_codec(self, name):
        """Format of a table whose plugin is not loaded, or ``None``."""
        available = core.available_codecs()
        return next((codec for codec in self.codecs.get(name, ())
                     if codec not in available), None)

    def table_codecs(self, name):
        """Formats to show a table with: ``auto`` instead of a missing one."""
        available = core.available_codecs()
        return tuple(codec if codec in available else 'auto'
                     for codec in self.codecs.get(name, ('auto', 'auto')))

    def chosen_codecs(self):
        """Formats to remember for the table.

        A missing one stays until another one is chosen.
        """
        available = core.available_codecs()
        saved = self.codecs.get(self.table, ('auto', 'auto'))
        return tuple(
            old if new == 'auto' and old not in available else new
            for old, new in zip(saved, self.current_codecs()))

    def check_codecs(self, *names):
        """Return a message if a format of some tables is missing.

        As ``auto``, a condition could find other records, and what is written
        would not be what the applications expect.
        """
        for name in names:
            codec = self.missing_codec(name)
            if codec:
                label = core.MAIN_LABEL if name is None else name
                return (f'The format {codec} of {label} is not available: '
                        'choose its plugin in Settings > Settings…, or '
                        'another format in the Data tab')
        return None

    def show_missing_codec(self):
        """Tell in the status bar whether the table lacks its format."""
        codec = self.missing_codec(self.table)
        if codec:
            self.change_label.setText(
                f'{MISSING_FORMAT} {codec} not available: see Settings')
        elif self.change_label.text().startswith(MISSING_FORMAT):
            self.change_label.clear()

    def fill_recent(self):
        """Fill the recent databases menu of the Open button."""
        self.recent_menu.clear()
        if not self.recent():
            self.recent_menu.addAction('No recent databases').setEnabled(
                False)
        for path in self.recent():
            self.recent_menu.addAction(
                path, lambda path=path: self.open_database(path))

    def open_initial(self):
        """Open the database of the command line or the last one."""
        path = self.options.db_path
        if not path and self.opens_last():
            path = self.settings.value('last_database', '')
        if path:
            self.open_database(path)

    def open_database(self, path, readonly=None):
        """Open an existing database."""
        if readonly is None:
            readonly = self.open_readonly.isChecked()
        self.reset()

        def work():
            return self._open(lambda: self.manager.open(
                path, readonly=readonly, max_dbs=self.options.max_dbs))

        self.submit('Open', work, self.opened)

    def create_database(self):
        """Create a new database."""
        dialog = CreateDialog(self)
        if not dialog.exec():
            return
        path, subdir = dialog.path.text().strip(), dialog.subdir.isChecked()
        map_size = dialog.map_size.value() * MIB
        max_readers = dialog.max_readers.value()
        self.reset()

        def work():
            return self._open(lambda: self.manager.create(
                path, subdir, map_size, self.options.max_dbs, max_readers))

        self.submit('Create', work, self.opened)

    def _open(self, function):
        """Runs in the worker thread."""
        self.manager.close()
        function()
        return str(self.manager.path), self.manager.readonly

    def opened(self, state):
        """The database is now open."""
        self.db_path, self.readonly = state
        self.is_open = True
        recent = [self.db_path] + [path for path in self.recent()
                                   if path != self.db_path]
        self.save_recent(recent)
        self.codecs = self.load_codecs()
        self.remember_last()
        self.setWindowTitle(f'{Path(self.db_path).name} — {WINDOW_TITLE}')
        self.write_log(f'Opened {self.db_path}')
        self.refresh()

    def close_database(self):
        """Close the database."""
        self.reset()
        self.submit('Close', self.manager.close)

    def reset(self):
        """Forget everything about the open database."""
        self.running_page = None
        self.generation += 1
        self.page_cancel.set()
        self.is_open, self.readonly = False, False
        self.db_path, self.tables, self.table = '', {}, None
        self.remember_last()
        self.page, self.positions = None, [None]
        self.page_loading, self.shown = False, None
        self.provisional = False
        self.page_filter, self.codecs = (b'', None), {}
        for page in self.query_pages:
            page.clear_result()
        self.members, self.members_asked = {}, set()
        self.shown_version = None
        # While it is emptied, the tree would select the remaining tables.
        self.tree.blockSignals(True)
        self.tree.clear()
        self.tree.blockSignals(False)
        self.data_model.load([], [])
        self.stats_table.setRowCount(0)
        for label in (*self.stats_labels.values(),):
            label.setText('—')
        for label in (self.page_label, self.query_label,
                      self.change_label):
            label.clear()
        self.setWindowTitle(WINDOW_TITLE)
        self.update_state()

    # -- Tables ------------------------------------------------------------

    def refresh(self, quiet=False):
        """Reload the tables and the current page."""
        if self.is_open:
            self.submit('Read tables', lambda: self.manager.stats(quiet),
                        lambda stats: self.show_tables(stats, quiet),
                        quiet=quiet)

    def show_tables(self, stats, quiet=False):
        """Show the table list and the statistics."""
        self.show_stats(stats)
        self.provisional = stats.provisional
        previous = self.table
        current = self.tree.currentItem()
        marked = current and current.data(0, Qt.ItemDataRole.UserRole)
        scroll = self.tree.verticalScrollBar().value()
        self.tables = {table.name: table for table in stats.tables}
        self.tree.blockSignals(True)
        self.tree.clear()
        selected = None
        for table in stats.tables:
            item = QTreeWidgetItem([table.label, f'{table.entries:n}'])
            item.setData(0, Qt.ItemDataRole.UserRole, (table.name,))
            item.setTextAlignment(1, Qt.AlignmentFlag.AlignRight)
            flags = [flag for flag, active in table.flags.items() if active]
            item.setToolTip(0, ', '.join(flags) or 'No options')
            self.tree.addTopLevelItem(item)
            if table.name == previous:
                selected = item
        if self.page is None and len(stats.tables) > 1:
            # On opening, the first named table is usually the useful one.
            selected = self.tree.topLevelItem(1)
        if selected is None:
            selected = self.tree.topLevelItem(0)
        self.tree.setCurrentItem(selected)
        self.tree.blockSignals(False)
        name = selected.data(0, Qt.ItemDataRole.UserRole)[0]
        if marked and marked[0] == name:
            # Selecting it scrolled the list; leave it where the user had it.
            self.tree.verticalScrollBar().setValue(scroll)
        if self.page is None or name != previous:
            self.select_table(name)
        else:
            self.load_page(quiet)

    def table_selected(self, item, _previous=None):
        """The user chose a table."""
        if item is not None:
            self.select_table(item.data(0, Qt.ItemDataRole.UserRole)[0])

    def select_table(self, name):
        """Show a table from the beginning."""
        self.prepare_table(name)
        self.load_page()

    def prepare_table(self, name):
        """Set the controls for a table: its formats and no filters."""
        self.table = name
        self.positions, self.page_filter = [None], (b'', None)
        self.arrival = None
        for edit in (self.filter, self.value_filter):
            edit.blockSignals(True)
            edit.clear()
            edit.blockSignals(False)
        self.show_codecs()

    def show_codecs(self):
        """Put the formats of the table in their lists."""
        for combo, codec in zip((self.key_codec, self.value_codec),
                                self.table_codecs(self.table)):
            combo.blockSignals(True)
            combo.setCurrentText(codec)
            combo.blockSignals(False)

    def table_menu(self, position):
        """Context menu of a table."""
        if self.tree.itemAt(position) and self.menu_button.isEnabled():
            menu = QMenu(self)
            self.fill_table_menu(menu)
            menu.exec(self.tree.viewport().mapToGlobal(position))

    def fill_table_menu(self, menu):
        """Actions on the selected table; read-only, those that only read."""
        menu.clear()
        menu.addAction('Query', self.query_table)
        menu.addAction('Dump to text…',
                       lambda: self.dump_database([self.table]))
        load = menu.addAction('Import…', self.import_file)
        menu.addSeparator()
        rename = menu.addAction('Rename…', self.rename_table)
        copy = menu.addAction('Duplicate…', self.copy_table)
        menu.addSeparator()
        clear = menu.addAction('Empty…', self.clear_table)
        drop = menu.addAction('Drop…', self.drop_table)
        for action in (load, copy, clear):
            action.setEnabled(not self.readonly)
        for action in (rename, drop):
            action.setEnabled(not self.readonly and self.table is not None)

    def table_label(self):
        """Visible name of the selected table."""
        return core.MAIN_LABEL if self.table is None else self.table

    def create_table(self):
        """Create a table."""
        dialog = TableDialog(self)
        if dialog.exec():
            name, flags = dialog.values()
            self.submit('Create table',
                        lambda: self.manager.create_table(name, **flags),
                        lambda _: self.go_to_table(name))

    def go_to_table(self, name):
        """Refresh and leave ``name`` selected."""
        self.prepare_table(name)
        self.refresh()

    def ask_name(self, title, text):
        """Ask for a table name."""
        name, accepted = QInputDialog.getText(self, title, 'New name:',
                                              text=text)
        return name if accepted and name != self.table else ''

    def rename_table(self):
        """Rename the selected table."""
        name = self.ask_name('Rename table', self.table)
        source = self.table

        def done(_):
            codecs = self.codecs.get(source)
            self.set_codecs(source, None)
            self.set_codecs(name, codecs)
            self.go_to_table(name)

        if name and self.confirm(
                'Rename table',
                f'LMDB cannot rename: "{source}" will be copied to "{name}" '
                'and the original dropped, all in one transaction. '
                'Applications using the old name will no longer find it.'
                '\n\nContinue?'):
            self.submit('Rename table',
                        lambda: self.manager.rename_table(source, name),
                        done)

    def copy_table(self):
        """Duplicate the selected table."""
        name = self.ask_name('Duplicate table', f'{self.table_label()}_copy')
        source = self.table

        def done(_):
            self.set_codecs(name, self.codecs.get(source))
            self.go_to_table(name)

        if name:
            self.submit('Duplicate table',
                        lambda: self.manager.copy_table(source, name),
                        done)

    def import_file(self):
        """Import a CSV or JSON file into the selected table."""
        problem = self.check_codecs(self.table)
        if problem:
            QMessageBox.warning(self, 'Import', problem)
            return
        path, _ = QFileDialog.getOpenFileName(
            self, 'Import', self.settings.value('import_folder',
                                                self.last_folder()),
            'CSV and JSON (*.csv *.tsv *.txt *.json *.jsonl *.ndjson);;'
            'All files (*)')
        if path:
            self.settings.setValue('import_folder', str(Path(path).parent))
            table, label = self.table, self.table_label()
            self.submit('Read file', lambda: importing.examine(path),
                        lambda source: self.ask_import(source, table, label))

    def ask_import(self, source, table, label):
        """Ask how to import a file, already examined."""
        dialog = ImportDialog(source, label, self)
        if not dialog.exec():
            return
        options, cancel = dialog.options(), threading.Event()
        codecs = self.codecs.get(table, ('auto', 'auto'))

        def done(result):
            text = f'{result[0]} records imported into "{label}"'
            if result[1]:
                text += f', {result[1]} skipped because they already existed'
            self.write_log(f'{source.path.name}: {text}')
            QMessageBox.information(self, 'Import', text)
            self.refresh()

        def confirm(preview):
            if not preview.retyped or self.confirm('Import', (
                    f'{types_warning(preview)}'
                    'The applications that use these records may not be able '
                    'to read them. There is no undo. Import anyway?')):
                self.submit('Import', lambda: importing.import_records(
                    self.manager, table, source, options, codecs, cancel),
                    done, cancel=cancel)

        self.submit('Check types', lambda: importing.preview_import(
            self.manager, table, source, options, codecs, cancel), confirm,
            cancel=cancel)

    def clear_table(self):
        """Empty the selected table."""
        name, label = self.table, self.table_label()
        if self.confirm('Empty table',
                        f'Every record in "{label}" will be deleted for '
                        'all applications. Continue?'):
            self.submit('Empty table',
                        lambda: self.manager.clear_table(name),
                        lambda _: self.go_to_table(name))

    def drop_table(self):
        """Drop the selected table."""
        name = self.table

        def done(_):
            self.set_codecs(name, None)
            self.go_to_table(None)

        if self.confirm('Drop table',
                        f'"{name}" will be dropped with all its records. '
                        'Applications using it will fail. '
                        'Continue?'):
            self.submit('Drop table',
                        lambda: self.manager.drop_table(name),
                        done)

    # -- Records -----------------------------------------------------------

    def load_page(self, quiet=False, page=None):
        """Read the current page in a short transaction and show it.

        Given a ``page`` already read, it is only formatted again.
        """
        request = (self.table, self.positions[-1], *self.page_filter)
        codecs = self.current_codecs()
        limit = self.options.page_size
        # A new request makes any earlier one pointless.
        self.page_cancel.set()
        cancel = self.page_cancel = threading.Event()
        self.page_loading = True
        # Stopping it goes back to the page shown, which has to be of the same
        # table. An automatic refresh is not announced.
        can_stop = not (quiet or page or self.page is None
                        or self.shown is None or self.shown[0] != self.table)

        def work():
            # The transaction is already closed while formatting.
            current = page or self.manager.page(*request, limit=limit,
                                                cancel=cancel)
            return current, format_page(current, codecs, cancel)

        def done(result):
            if cancel is not self.page_cancel:
                return  # Another request has replaced this one.
            self.page_loading = False
            if request == (self.table, self.positions[-1],
                           *self.page_filter):
                if len(self.positions) == 1:
                    # After a jump, now it is known where the page starts.
                    self.positions = [result[0].start]
                self.show_page(*result)
                self.shown = (self.table, self.positions, self.page_filter,
                              codecs)
                self.arrive()

        def failed(error):
            if isinstance(error, core.CancelledError):
                if can_stop and cancel is self.page_cancel:
                    self.page_stopped()
                return True
            return self.page_failed(error)

        self.submit('Format records' if page else 'Read records', work, done,
                    failed, quiet, cancel=cancel if can_stop else None)

    def page_stopped(self):
        """The user has stopped the reading: go back to the page shown."""
        self.page_loading, self.arrival = False, None
        _, self.positions, self.page_filter, codecs = self.shown
        self.change_label.setText('Cancelled: showing the previous records')
        if codecs != self.current_codecs():
            self.load_page(page=self.page)

    def page_failed(self, error):
        """If another application dropped the table, refresh the list."""
        self.page_loading = False
        if isinstance(error, core.ManagerError):
            self.write_log(str(error))
            self.table, self.page = None, None
            self.refresh()
            return True
        return False

    def show_page(self, page, rows):
        """Show a page and its texts, keeping the selection."""
        records = {self.page.records[row] for row in self.selected_rows()
                   } if self.page else set()
        keys = {record[0] for record in records}
        scroll = self.data_view.verticalScrollBar().value()
        same_page = self.page is not None and records
        if page is not self.page:
            self.change_label.clear()
            self.show_missing_codec()
        if self.page is not None and page.file_id != self.page.file_id:
            self.write_log('The data file has been replaced; the new one is '
                           'shown')
        self.page = page
        self.shown_version = page.version
        self.fill_grid(rows)
        if same_page:
            selection = self.data_view.selectionModel()
            flag = selection.SelectionFlag
            for row, record in enumerate(page.records):
                if record in records or (not page.flags['dupsort']
                                         and record[0] in keys):
                    selection.select(self.data_model.index(row, 0),
                                     flag.Select | flag.Rows)
            self.data_view.verticalScrollBar().setValue(scroll)
        self.update_state()

    def fill_grid(self, rows):
        """Put the texts of the page in the table."""
        self.data_model.load(['Key', 'Value', 'Size'], rows)
        header = self.data_view.horizontalHeader()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        self.data_view.setColumnWidth(2, 90)
        # After a jump there is no telling how many pages are before.
        number = (f'Page {len(self.positions)} · '
                  if self.positions[0] is None else '')
        self.page_label.setText(f'{number}{len(rows)} records')

    def selected_rows(self):
        """Selected rows."""
        if self.page is None:
            return []
        return [index.row() for index
                in self.data_view.selectionModel().selectedRows()]

    def codec_changed(self):
        """Change how the data is interpreted."""
        if self.is_open:
            self.set_codecs(self.table, self.chosen_codecs())
            self.show_missing_codec()
        prefix, contains = self.page_filter
        # The filters may look at the text shown, which changes.
        if isinstance(prefix, tuple):
            prefix = prefix[0], self.key_codec.currentText()
        if contains:
            contains = contains[0], self.value_codec.currentText()
        if (prefix, contains) != self.page_filter:
            self.page_filter = prefix, contains
            self.positions, self.arrival = [None], None
            self.load_page()
        elif self.page_loading:
            self.load_page()  # The one on its way has the previous format.
        elif self.page is not None:
            self.load_page(page=self.page)

    def apply_filter(self):
        """Filter by key prefix and by text in the value."""
        if not self.is_open or self.page is None:
            return
        prefix = b''
        if self.filter.text().strip():
            prefix = core.key_prefix(self.filter.text(),
                                     self.key_codec.currentText(),
                                     self.page.flags['integerkey'])
        text = self.value_filter.text()
        filters = prefix, ((text, self.value_codec.currentText()) if text
                           else None)
        if filters != self.page_filter:
            self.page_filter, self.positions = filters, [None]
            self.arrival = None
            self.load_page()

    # -- Moving through the pages ------------------------------------------

    def move_to(self, positions, arrival=None):
        """Show another page.

        Args:
            positions: Where the pages up to the new one start.
            arrival: Key to select, ``LAST_PAGE`` or ``PAST_THE_END``.
        """
        self.positions, self.arrival = positions, arrival
        self.data_view.clearSelection()
        self.load_page()

    def first_page(self):
        """First page."""
        self.move_to([None])

    def next_page(self):
        """Next page."""
        self.move_to([*self.positions, self.page.next_pos])

    def previous_page(self):
        """Previous page; after a jump, the records before the current one."""
        self.move_to(self.positions[:-1]
                     or [core.Before(self.positions[0])])

    def last_page(self):
        """Last page."""
        self.move_to([core.Before()], LAST_PAGE)

    def go_to_key(self):
        """Ask for a key and show the page that starts with it."""
        page, codec = self.page, self.key_codec.currentText()
        integer = page.flags['integerkey']
        sample = page.records[0][0] if page.records else None
        if codec == 'auto':
            codec = ('utf-8' if sample is None
                     else core.resolve_codec(sample, 'auto', integer))
        dialog = GoToDialog(codec, len(sample) if integer and sample
                            else None, self)
        if dialog.exec():
            key = dialog.key()
            self.move_to([(key, None)], key)

    def arrive(self):
        """Select the key that was looked for, or show the last record."""
        arrival, self.arrival = self.arrival, None
        records = self.page.records
        if arrival is None:
            return
        if arrival in (LAST_PAGE, PAST_THE_END):
            self.data_view.scrollToBottom()
            if arrival == PAST_THE_END:
                self.change_label.setText(
                    'There are no keys from that one on')
        elif records and records[0][0] == arrival:
            self.data_view.selectRow(0)
        elif records:
            self.change_label.setText('Key not found: showing the next one')
        else:
            self.move_to([core.Before()], PAST_THE_END)

    def current_codecs(self):
        """Codecs chosen for key and value."""
        return self.key_codec.currentText(), self.value_codec.currentText()

    def add_record(self):
        """Add a record."""
        dialog = RecordDialog(self.current_codecs(), self.page.flags,
                              parent=self)
        if dialog.exec():
            self.save_record(self.table, *dialog.values(), None,
                             written=dialog.current['value'])

    def edit_record(self):
        """Edit the selected record; in read-only mode, only show it."""
        if not self.edit_button.isEnabled():
            return
        table, page = self.table, self.page
        record = page.records[self.selected_rows()[0]]
        dialog = RecordDialog(self.current_codecs(), page.flags, record,
                              self, self.readonly)
        if dialog.exec() and not self.readonly and dialog.values() != record:
            self.save_record(table, *dialog.values(), record,
                             written=dialog.current['value'])

    def save_record(self, table, key, value, original, force=False,
                    written='hex'):
        """Save and, if there is a conflict, ask.

        ``written`` is the format of the value, to warn if it replaces
        another one of a different type.
        """
        codec, flags = self.current_codecs()[1], self.page.flags

        def failed(error):
            if not isinstance(error, core.ConflictError):
                return False
            found = [] if error.current is None else retyping.type_changes(
                'value', error.current, value, (codec, written),
                flags['integerdup'])
            warning = ('The type of the data is going to change:\n\n'
                       f'{retyping.describe(found)}\n\n' if found else '')
            if self.confirm('Conflict', f'{error}\n\n{warning}Overwrite it '
                            'with your data?'):
                self.save_record(table, key, value, original, True)
            else:
                self.refresh()
            return True

        self.submit('Save record', lambda: self.manager.save_record(
            table, key, value, original, force),
            lambda _: self.refresh(), failed)

    def delete_records(self):
        """Delete the selected records."""
        table = self.table
        records = [self.page.records[row] for row in self.selected_rows()]

        def done(result):
            if result[1]:
                QMessageBox.warning(
                    self, 'Delete', f'{result[1]} records were not deleted '
                    'because another application changed them.')
            self.refresh()

        if self.confirm('Delete', f'Delete {len(records)} records from '
                                  f'"{self.table_label()}"?'):
            self.submit('Delete records',
                        lambda: self.manager.delete_records(table, records),
                        done)

    # -- Copying -----------------------------------------------------------

    def add_copy_menu(self, view, fill):
        """Give a table a context menu that ``fill`` prepares."""
        def show(position):
            menu = QMenu(self)
            menu.setAttribute(Qt.WidgetAttribute.WA_DeleteOnClose)
            fill(menu)
            if not menu.isEmpty():
                menu.popup(view.viewport().mapToGlobal(position))

        view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        view.customContextMenuRequested.connect(show)

    def fill_data_menu(self, menu):
        """Ways to copy the selected records."""
        def values():
            page, codecs = self.page, self.current_codecs()
            records = [page.records[row]
                       for row in self.data_view.chosen_rows()]
            return ['key', 'value'], lambda: [
                [core.decode(key, codecs[0], page.flags['integerkey']),
                 core.decode(value, codecs[1], page.flags['integerdup'])]
                for key, value in records]

        self.fill_copy_menu(menu, self.data_view,
                            {0: 'Copy key', 1: 'Copy value'}, values)

    def fill_result_menu(self, menu):
        """Ways to copy the selected rows of the result of a query."""
        def values():
            rows = [self.result.rows[row]
                    for row in self.query_view.chosen_rows()]
            return self.result.columns, lambda: rows

        column = self.query_view.currentIndex().column()
        if self.result and column >= 0:
            name = ' '.join(self.result.columns[column].split())
            name = name if len(name) <= 40 else name[:40] + '…'
            self.fill_copy_menu(menu, self.query_view, {
                column: f'Copy "{name}"'.replace('&', '&&')}, values)

    def fill_copy_menu(self, menu, view, columns, values):
        """Add the entries common to every table.

        Args:
            menu: Menu to fill; it stays empty if nothing is selected.
            view: Table.
            columns: Text of the entry of each column that can be copied.
            values: Function that returns the names of the columns and
                another one, for the worker thread, that returns the rows.
        """
        count = len(view.chosen_rows())
        if not count:
            return
        rows = 'row' if count == 1 else f'{count} rows'
        keys = '\t' + QKeySequence(QKeySequence.StandardKey.Copy).toString(
            QKeySequence.SequenceFormat.NativeText)
        current = view.currentIndex().column()
        for column, text in columns.items():
            menu.addAction(
                text + keys * (count == 1 and column == current),
                lambda column=column: view.copy_column(column))
        menu.addSeparator()
        menu.addAction(f'Copy {rows}' + keys * (count > 1), view.copy_rows)
        # A refresh already on its way may have removed the selected rows.
        menu.addAction(f'Copy {rows} as JSON', lambda: view.chosen_rows()
                       and self.copy_json(*values()))

    def copy_json(self, names, read):
        """Copy rows as JSON, prepared in the worker thread."""
        self.submit('Copy', lambda: rows_as_json(names, read()),
                    lambda text: QApplication.clipboard().setText(text))

    # -- Changes made by other applications --------------------------------

    def check_changes(self):
        """Check whether any process has committed a transaction."""
        # An open menu acts on the selected rows, which must not change.
        waiting = (QApplication.activeModalWidget()
                   or QApplication.activePopupWidget()) is not None
        if self.is_open and not self.pending and not waiting:
            self.submit('Watch', self.manager.version, self.show_change,
                        quiet=True)

    def show_change(self, version):
        """Announce the changes or load them."""
        if self.page is None:
            return
        if version == self.shown_version:
            if self.change_label.text() == MISSING_FILE:
                self.change_label.clear()  # The same file is back.
            if self.provisional:
                self.submit('Read tables', lambda: self.manager.stats(True),
                            self.complete_tables, quiet=True)
        elif version[0] is None:
            # Perhaps only for a moment, while it is being replaced.
            self.change_label.setText(MISSING_FILE)
        elif self.auto_refresh.isChecked():
            self.refresh(quiet=True)
        else:
            self.change_label.setText('● The database has changed')

    def complete_tables(self, stats):
        """Look for the tables that the last refresh could have missed."""
        if [table.name for table in stats.tables] != list(self.tables):
            self.show_tables(stats, quiet=True)
        self.provisional = stats.provisional

    # -- Tabs of the queries -----------------------------------------------

    @property
    def query_page(self):
        """Visible query."""
        return self.query_pages[max(0, self.query_bar.currentIndex())]

    @property
    def query_edit(self):
        """Editor of the visible query."""
        return self.query_page.edit

    @property
    def query_view(self):
        """Table with the result of the visible query."""
        return self.query_page.view

    @property
    def query_model(self):
        """Texts of the result of the visible query."""
        return self.query_page.model

    @property
    def result(self):
        """Result of the visible query."""
        return self.query_page.result

    def new_query(self):
        """Open an empty query in another tab."""
        page = QueryPage(self.suggest)
        self.add_copy_menu(page.view, self.fill_result_menu)
        page.view.doubleClicked.connect(lambda _: self.view_row())
        page.view.selectionModel().selectionChanged.connect(
            lambda *_: self.update_state())
        page.edit.textChanged.connect(self.update_query_titles)
        if self.query_pages:  # Those of the first one do not exist yet.
            page.edit.addAction(self.shortcut_actions['suggest'])
        self.query_edits.addWidget(page.edit)
        self.query_views.addWidget(page.view)
        self.query_pages.append(page)
        self.query_bar.setCurrentIndex(self.query_bar.addTab(page.title()))
        self.query_bar.setTabsClosable(len(self.query_pages) > 1)
        page.edit.setFocus()

    def query_changed(self, _=None):
        """Show the query of the chosen tab."""
        for page in self.query_pages:
            page.edit.hide_popup()
        page = self.query_page
        self.query_edits.setCurrentWidget(page.edit)
        self.query_views.setCurrentWidget(page.view)
        self.query_label.setText(page.message)
        if len(self.query_pages) > 1:
            self.update_state()

    def show_query(self, page):
        """Bring a query to the front."""
        self.tabs.setCurrentIndex(1)
        self.query_bar.setCurrentIndex(self.query_pages.index(page))

    def move_query(self, step):
        """Go to the next tab, or to the previous one, around the ends."""
        self.query_bar.setCurrentIndex(
            (self.query_bar.currentIndex() + step) % len(self.query_pages))
        self.query_edit.setFocus()

    def close_query(self, index):
        """Close a tab; there is always one left."""
        if len(self.query_pages) < 2:
            return
        page = self.query_pages[index]
        if self.is_unsaved(page) and not self.confirm(
                'Close query', 'This query has not been run or saved, so it '
                f'will be lost:\n\n{changes.shorten(page.text())}\n\n'
                'Close it?'):
            return
        if page is self.running_page:
            self.cancel.set()
        del self.query_pages[index]
        self.query_bar.removeTab(index)
        self.query_bar.setTabsClosable(len(self.query_pages) > 1)
        self.query_edits.removeWidget(page.edit)
        self.query_views.removeWidget(page.view)
        page.delete()
        self.query_changed()
        self.update_state()

    def is_unsaved(self, page):
        """Tell whether the text of a query is nowhere else."""
        text = page.text().strip()
        return bool(text) and text not in self.recent_queries() and (
            text not in (str(saved).strip() for saved
                         in self.saved_queries().values()))

    def update_query_titles(self):
        """Name the tabs after their queries."""
        for index, page in enumerate(self.query_pages):
            if index < self.query_bar.count():
                title = page.title().replace('&', '&&')
                if page is self.running_page:
                    title = f'▶ {title}'
                if title != self.query_bar.tabText(index):
                    self.query_bar.setTabText(index, title)
                self.query_bar.setTabToolTip(
                    index, plain_tooltip(page.text()[:1000]))

    def save_query_tabs(self):
        """Remember the texts of the tabs, unless queries are not kept."""
        pages = [page for page in self.query_pages if page.text().strip()]
        if self.clears_queries() or not pages:
            self.settings.remove('query_tabs')
            return
        self.settings.setValue('query_tabs', json.dumps({
            'tabs': [[page.text(), page.saved_name] for page in pages],
            'current': (pages.index(self.query_page)
                        if self.query_page in pages else 0)},
            ensure_ascii=False))

    def restore_query_tabs(self):
        """Open the tabs of the last session, without running them."""
        try:
            stored = json.loads(self.settings.value('query_tabs', ''))
            tabs = [(str(text), str(name)) for text, name in stored['tabs']]
            current = int(stored['current'])
        except (KeyError, TypeError, ValueError):
            return
        saved = self.saved_queries()
        for index, (text, name) in enumerate(tabs):
            if index:
                self.new_query()
            self.query_page.saved_name = name if name in saved else ''
            self.query_edit.setPlainText(text)
        if 0 <= current < len(tabs):
            self.query_bar.setCurrentIndex(current)
        self.update_query_titles()

    def open_in_tab(self, view, use):
        """Put the current query of a list in another tab."""
        item = view.currentItem()
        if item is not None:
            view.setCurrentItem(item)  # Only that one.
            if self.query_edit.toPlainText().strip():
                self.new_query()
            use(item)

    def set_message(self, page, text):
        """Show a text next to the buttons while a query is visible."""
        page.message = text
        if page is self.query_page:
            self.query_label.setText(text)

    # -- Queries -----------------------------------------------------------

    def query_table(self):
        """Prepare a query on the selected table."""
        name = (core.MAIN_LABEL if self.table is None
                else f'"{self.table}"')
        if self.running_page is self.query_page or self.is_unsaved(
                self.query_page):
            self.new_query()
        self.query_page.saved_name = ''
        self.query_edit.setPlainText(f'SELECT * FROM {name} LIMIT 100')
        self.tabs.setCurrentIndex(1)
        self.run_query()

    def recent_queries(self):
        """Last queries run, the most recent first."""
        value = self.settings.value('queries', [])
        return [value] if isinstance(value, str) else list(value or [])

    def fill_queries(self):
        """Show the last queries."""
        self.query_list.clear()
        for text in self.recent_queries():
            item = QListWidgetItem(' '.join(text.split()))
            item.setToolTip(plain_tooltip(text))
            item.setData(Qt.ItemDataRole.UserRole, text)
            self.query_list.addItem(item)
        self.forget_button.setEnabled(False)
        self.forget_all_button.setEnabled(self.query_list.count() > 0)

    def remember_query(self, text):
        """Put a query first; when the queue is full the oldest leaves."""
        text = text.strip()
        queries = [text] + [query for query in self.recent_queries()
                            if query != text]
        self.settings.setValue('queries', queries[:MAX_RECENT_QUERIES])
        self.fill_queries()

    def use_query(self, item):
        """Put a query from the list in the editor, without running it."""
        if len(self.query_list.selectedItems()) > 1:
            return  # Selecting several, to remove them.
        self.put_query(item.data(Qt.ItemDataRole.UserRole))

    @staticmethod
    def use_current(view, use):
        """Put the current query of a list in the editor."""
        if view.currentItem() is not None:
            use(view.currentItem())

    def put_query(self, text, saved_name=''):
        """Replace the text of the editor, after asking if there is one."""
        current = self.query_edit.toPlainText()
        if current.strip() and current.strip() != text.strip() and (
                not self.confirm(
                    'Replace query', 'There is already a query in this tab:'
                    f'\n\n{changes.shorten(current)}\n\nReplace it?')):
            return
        self.query_page.saved_name = saved_name
        if text != current:
            # Unlike setPlainText, this can be undone.
            cursor = self.query_edit.textCursor()
            cursor.select(QTextCursor.SelectionType.Document)
            cursor.insertText(text)
        self.update_query_titles()

    def forget_queries(self):
        """Remove the selected queries from the list."""
        removed = {item.data(Qt.ItemDataRole.UserRole)
                   for item in self.query_list.selectedItems()}
        self.settings.setValue('queries', [
            query for query in self.recent_queries()
            if query not in removed])
        self.fill_queries()

    def forget_all(self):
        """Remove every query from the list; the saved ones are kept."""
        if self.confirm('Last queries', 'Remove all the queries from the '
                        'list? The saved ones are kept.'):
            self.settings.setValue('queries', [])
            self.fill_queries()

    def saved_queries(self):
        """Queries saved by the user: text of each name."""
        try:
            queries = json.loads(self.settings.value('saved_queries', '{}'))
        except (TypeError, ValueError):
            return {}
        return queries if isinstance(queries, dict) else {}

    def store_saved(self, queries, current=''):
        """Store the saved queries and select one."""
        self.settings.setValue('saved_queries',
                               json.dumps(queries, ensure_ascii=False))
        self.fill_saved(current)

    def fill_saved(self, current=''):
        """Show the saved queries, sorted by name."""
        self.saved_list.clear()
        for name, text in sorted(self.saved_queries().items(),
                                 key=lambda item: item[0].casefold()):
            item = QListWidgetItem(name)
            item.setToolTip(plain_tooltip(text))
            self.saved_list.addItem(item)
            if name == current:
                self.saved_list.setCurrentItem(item)
        self.update_saved_buttons()

    def update_saved_buttons(self):
        """Editing and deleting need a selected query."""
        selected = self.saved_list.currentItem() is not None
        self.edit_saved_button.setEnabled(selected)
        self.delete_saved_button.setEnabled(selected)

    def use_saved(self, item):
        """Put a saved query in the editor, without running it."""
        self.put_query(self.saved_queries().get(item.text(), ''), item.text())

    def save_query(self):
        """Save the query in the editor, new or replacing another."""
        dialog = SavedQueryDialog('Save query', self.query_page.saved_name,
                                  self.query_edit.toPlainText(), parent=self)
        if not dialog.exec():
            return
        name, text = dialog.values()
        queries = self.saved_queries()
        existing = next((other for other in queries
                         if other.casefold() == name.casefold()), None)
        if existing is not None:
            if queries[existing] != text and not self.confirm(
                    'Save query', f'There is already a query called '
                    f'"{existing}". Replace it?'):
                return
            del queries[existing]
        self.query_page.saved_name = name
        self.update_query_titles()
        self.store_saved(queries | {name: text}, name)

    def new_saved(self):
        """Save another query, starting from the one in the editor."""
        queries = self.saved_queries()
        dialog = SavedQueryDialog(
            'New saved query', text=self.query_edit.toPlainText(),
            used=queries, parent=self)
        if dialog.exec():
            name, text = dialog.values()
            self.store_saved(queries | {name: text}, name)

    def edit_saved(self):
        """Change the name and the text of a saved query."""
        item = self.saved_list.currentItem()
        if item is None:
            return
        old, queries = item.text(), self.saved_queries()
        text = queries.pop(old, '')
        dialog = SavedQueryDialog('Edit saved query', old, text, queries,
                                  self)
        if dialog.exec():
            name, new_text = dialog.values()
            self.rename_saved(old, name)
            self.store_saved(queries | {name: new_text}, name)

    def delete_saved(self):
        """Delete a saved query."""
        item = self.saved_list.currentItem()
        if item is None or not self.confirm(
                'Delete saved query', f'Delete the query "{item.text()}"?'):
            return
        name, queries = item.text(), self.saved_queries()
        queries.pop(name, None)
        self.rename_saved(name, '')
        self.store_saved(queries)

    def rename_saved(self, old, name):
        """Update the tabs that come from a saved query."""
        for page in self.query_pages:
            if page.saved_name == old:
                page.saved_name = name
        self.update_query_titles()

    def suggest(self, context):
        """Names that can go at a position of the query."""
        table = completion.query_table(context, self.table)
        members = {}
        if table in self.tables:
            members = self.table_members(table)
        return completion.suggest(context, self.tables, members)

    def table_members(self, table):
        """Names in the JSON values of a table, as far as is known.

        They are read in the worker thread, the first time and whenever the
        database has changed; the suggestions are updated on arrival.
        """
        codec = self.table_codecs(table)[1]
        source = table, codec
        version, members = self.members.get(source, (None, {}))
        if version != self.shown_version and source not in self.members_asked:
            self.members_asked.add(source)
            current = self.shown_version

            def done(result):
                self.members_asked.discard(source)
                self.members[source] = current, result
                if result != members:
                    self.query_edit.refresh_suggestions()

            self.submit('Read fields', lambda: completion.sample_fields(
                self.manager, table, codec), done, quiet=True)
        return members

    def submit_query(self, page, work, done, always=False):
        """Queue a query.

        Args:
            page: Tab it belongs to, even if another one is visible later.
            work: Function for the worker thread.
            done: Function that receives its result.
            always: Call ``done`` even if the tab has been closed.
        """
        def finished(result):
            self.running_page = None
            if always or page in self.query_pages:
                done(result)

        def failed(error):
            self.running_page = None
            self.update_query_titles()
            if isinstance(error, lmdb.MapFullError):
                self.set_message(page, 'The database is full')
                return False
            self.set_message(page, str(error))
            return True

        self.running_page = page
        self.submit('Query', work, finished, failed)

    def run_query(self):
        """Run the typed query."""
        page = self.query_page
        page.edit.hide_popup()
        try:
            query = query_language.parse(page.text())
        except query_language.QueryError as exc:
            self.set_message(page, str(exc))
            return
        self.remember_query(page.text())
        if self.readonly and query.action not in ('select', 'explain'):
            self.set_message(page, 'The database is open read-only')
            return
        joins = (query.explained or query).joins
        problem = self.check_codecs(query.table,
                                    *(join.table for join in joins))
        if problem:
            self.set_message(page, problem)
            return
        codecs = self.table_codecs(query.table)
        for join in joins:
            join.codecs = self.table_codecs(join.table)
        self.cancel.clear()
        self.set_message(page, 'Running…')
        start = time.monotonic()

        def select():
            result = query_language.execute(self.manager, query, codecs,
                                            self.cancel)
            elapsed = time.monotonic() - start
            return result, format_result(result, self.cancel), elapsed

        def explain():
            result = explaining.explain(self.manager, query.explained, codecs,
                                        self.cancel)
            return result, format_result(result, self.cancel)

        if query.action == 'delete':
            stats = query_language.Result([], [])
            self.submit_query(page, lambda: query_language.execute_delete(
                self.manager, query, codecs, self.cancel, True, stats),
                lambda count: self.confirm_delete(
                    page, query, codecs, count,
                    format_warning(stats.without_fields())))
        elif query.action == 'update':
            self.submit_query(page, lambda: changes.preview_update(
                self.manager, query, codecs, self.cancel),
                lambda preview: self.confirm_update(page, query, codecs,
                                                    preview))
        elif query.action == 'insert':
            self.submit_query(page, lambda: changes.execute_insert(
                self.manager, query, codecs, self.cancel),
                lambda count: self.changed(page, 'INSERT', count, 'added'),
                always=True)
        elif query.action == 'explain':
            self.submit_query(page, explain,
                              lambda shown: self.show_plan(page, *shown))
        else:
            self.submit_query(page, select,
                              lambda shown: self.show_result(page, *shown))

    def show_result(self, page, result, rows, elapsed):
        """Show the result of a query and its texts."""
        page.show_result(result, rows)
        text = (f'{len(result.rows)} rows · {result.scanned} records '
                f'read · {elapsed * 1000:.0f} ms')
        if not (result.ranged or result.counted):
            text += ' · not narrowed by key'
        if result.truncated:
            text += ' · there are more; add LIMIT to see them'
        self.set_message(page, text + format_warning(result.without_fields()))

    def show_plan(self, page, result, rows):
        """Show how a query would be run."""
        page.show_result(result, rows)
        self.set_message(page, 'This is the plan; the query has not been run')

    def view_row(self):
        """Show the fields of the selected row, without editing them."""
        if not self.view_button.isEnabled():
            return
        row = self.query_view.selectionModel().selectedRows()[0].row()
        result = self.result
        # The plan of EXPLAIN has no stored bytes.
        stored = result.stored[row] if result.stored else None
        RowDialog(result.columns, result.rows[row], self, stored,
                  result.names).exec()

    def confirm_delete(self, page, query, codecs, count, warning=''):
        """Confirm a DELETE showing the number of affected records."""
        if query.where is None:
            label = core.MAIN_LABEL if query.table is None else query.table
            self.set_message(page, f'{count} records in the table')
            text = (f'There is no WHERE: every record in "{label}" '
                    f'({count}) will be deleted for all applications, '
                    'including any added before you confirm. Continue?')
        else:
            self.set_message(
                page, f'{count} records match the condition{warning}')
            text = (f'Delete {count} records?\n{warning and warning + "\n"}\n'
                    'If another application writes before you confirm, the '
                    'condition will be applied to the data as it is at that '
                    'moment.')
        if not count:
            return
        self.show_query(page)  # Another one may be visible now.
        if self.confirm('DELETE', text):
            self.submit_query(page, lambda: query_language.execute_delete(
                self.manager, query, codecs, self.cancel),
                lambda count: self.changed(page, 'DELETE', count, 'deleted'),
                always=True)

    def confirm_update(self, page, query, codecs, preview):
        """Confirm an UPDATE showing its extent and the first change."""
        count, warning = preview.count, format_warning(preview.without_fields)
        self.set_message(page, f'{count} records would change{warning}')
        if not count:
            return
        self.show_query(page)
        where = '' if query.where else ('There is no WHERE: it applies to '
                                        'the whole table.\n\n')
        key, old, new = map(changes.shorten,
                            (preview.key, preview.old, preview.new))
        if self.confirm('UPDATE', (
                f'{where}Change {count} records? There is no undo.\n'
                f'{warning and warning + "\n"}\n'
                f'First one: {key}\nBefore: {old}\nAfter: {new}\n\n'
                f'{types_warning(preview)}'
                'If another application writes before you confirm, it will '
                'be applied to the data as it is at that moment.')):
            self.submit_query(page, lambda: changes.execute_update(
                self.manager, query, codecs, self.cancel),
                lambda count: self.changed(page, 'UPDATE', count, 'changed'),
                always=True)

    def changed(self, page, action, count, done):
        """A query that modifies data has finished."""
        self.set_message(page, f'{count} records {done}')
        self.write_log(f'{action}: {count} records')
        self.refresh()

    def export_result(self):
        """Save the result as CSV or JSON."""
        path, _ = QFileDialog.getSaveFileName(
            self, 'Export', 'query.csv', 'CSV (*.csv);;JSON (*.json)')
        if not path:
            return
        try:
            self.write_result(Path(path))
        except (OSError, ValueError, RecursionError) as exc:
            QMessageBox.critical(self, 'Export', str(exc))

    def write_result(self, path):
        """Write the result; an existing file is only replaced at the end."""
        partial = path.with_name(path.name + '.partial')
        try:
            # A lone surrogate, which JSON allows, cannot be written as UTF-8;
            # with this option it is written like in JSON: \ud800.
            with open(partial, 'w', encoding='utf-8', newline='',
                      errors='backslashreplace') as handle:
                if path.suffix.lower() == '.json':
                    names = core.unique_names(self.result.columns)
                    json.dump([dict(zip(names, row))
                               for row in self.result.rows], handle,
                              ensure_ascii=False, indent=2,
                              default=core.display)
                else:
                    writer = csv.writer(handle)
                    writer.writerow(self.result.columns)
                    writer.writerows(self.query_model.rows)
            os.replace(partial, path)
        finally:
            partial.unlink(missing_ok=True)

    def show_help(self):
        """Syntax help."""
        QMessageBox.information(self, 'Queries', QUERY_HELP)

    # -- Backups -----------------------------------------------------------

    def backup(self):
        """Hot backup."""
        folder = QFileDialog.getExistingDirectory(
            self, 'Backup folder',
            self.settings.value('backup_folder', self.last_folder()))
        if folder:
            self.settings.setValue('backup_folder', folder)
            cancel = threading.Event()
            self.submit('Backup', lambda: self.manager.backup(
                folder, cancel=cancel), self.backed_up, cancel=cancel)

    def backed_up(self, path):
        """The backup has finished."""
        self.write_log(f'Backup created and checked: {path}')
        QMessageBox.information(self, 'Backup', f'Backup created at:\n{path}')

    def dump_database(self, names=None):
        """Dump the database, or some tables, to text."""
        path, _ = QFileDialog.getSaveFileName(
            self, 'Dump to text', f'{Path(self.db_path).name}.dump')
        if path:
            cancel = threading.Event()
            self.submit('Dump', lambda: self.manager.dump(
                path, names, cancel), lambda total: self.write_log(
                    f'{total} records dumped to {path}'), cancel=cancel)

    def compare(self):
        """Compare the database with a backup or a dump."""
        dialog = SourceDialog(
            'Compare with a backup',
            self.settings.value('backup_folder', self.last_folder()), self)
        if not dialog.exec():
            return
        source, cancel = dialog.source.text().strip(), threading.Event()
        codecs = {name: self.table_codecs(name) for name in self.codecs}

        def work():
            return [(diff, comparing.format_changes(
                diff, codecs.get(diff.name, ('auto', 'auto')), cancel))
                for diff in comparing.compare(self.manager, source, cancel)]

        self.submit('Compare', work,
                    lambda tables: self.compared(source, tables),
                    cancel=cancel)

    def compared(self, source, tables):
        """The comparison has finished."""
        different = sum(not diff.equal for diff, _ in tables)
        if different:
            self.write_log(f'Compared with {source}: {different} tables with '
                           'differences')
            CompareDialog(source, tables, self).exec()
        else:
            text = f'The database is identical to {source}'
            self.write_log(text)
            QMessageBox.information(self, 'Compare', text)

    def restore(self):
        """Restore a backup or a dump."""
        dialog = RestoreDialog(self.is_open and not self.readonly, self)
        if not dialog.exec():
            return
        source = dialog.source.text().strip()
        if dialog.elsewhere.isChecked():
            target = dialog.target.text().strip()
            self.submit('Restore',
                        lambda: core.restore_to(source, target),
                        lambda _: self.restored_elsewhere(target))
            return
        mode, safety = dialog.mode.currentData(), dialog.safety.isChecked()
        folder = None
        if safety:
            folder = QFileDialog.getExistingDirectory(
                self, 'Folder for the prior backup',
                self.settings.value('backup_folder', self.last_folder()))
            if not folder:
                return
        if not self.confirm(
                'Restore', f'{dialog.mode.currentText()}.\n\nThe change '
                f'affects every application using {self.db_path}. '
                'Continue?'):
            return

        def work():
            saved = self.manager.backup(folder) if folder else None
            return saved, *self.manager.restore(source, mode)

        self.submit('Restore', work, self.restored)

    def restored(self, result):
        """The restore has finished."""
        saved, tables, records = result
        if saved:
            self.write_log(f'Prior backup: {saved}')
        text = f'Restored {tables} tables and {records} records'
        self.write_log(text)
        QMessageBox.information(self, 'Restore', text)
        self.refresh()

    def restored_elsewhere(self, target):
        """Offer to open the database restored elsewhere."""
        self.write_log(f'Restored to {target}')
        if self.confirm('Restore', f'Restored to {target}. Open it?'):
            self.open_database(target)

    # -- Maintenance -------------------------------------------------------

    def tab_changed(self, index):
        """Refresh the statistics when entering Maintenance."""
        if index == 2 and self.is_open:
            self.submit('Statistics', self.manager.stats, self.show_stats,
                        quiet=True)

    def show_stats(self, stats):
        """Show the statistics."""
        used = stats.used_pages * stats.page_size
        free = stats.free_pages * stats.page_size
        labels = self.stats_labels
        labels['path'].setText(stats.path)
        labels['file'].setText(format_size(stats.file_size))
        labels['map'].setText(
            f'{format_size(used)} of {format_size(stats.map_size)} '
            f'({used / stats.map_size:.1%})')
        labels['free'].setText(
            f'{format_size(free)} in free pages, approx.')
        labels['txn'].setText(str(stats.last_txnid))
        labels['readers'].setText(
            f'{stats.num_readers} used of {stats.max_readers}')
        labels['key'].setText(f'{stats.max_key_size} bytes')
        self.stats_table.setRowCount(len(stats.tables))
        for row, table in enumerate(stats.tables):
            flags = [flag for flag, active in table.flags.items() if active]
            for column, text in enumerate((
                    table.label, f'{table.entries:n}',
                    format_size(table.pages * stats.page_size),
                    str(table.depth), ', '.join(flags))):
                item = QTableWidgetItem(text)
                if column in (1, 2, 3):
                    item.setTextAlignment(Qt.AlignmentFlag.AlignRight
                                          | Qt.AlignmentFlag.AlignVCenter)
                self.stats_table.setItem(row, column, item)

    def check_database(self):
        """Check the database."""
        def done(result):
            total, problems = result
            self.write_log(f'Check: {total} records read, '
                           f'{len(problems)} problems')
            for problem in problems:
                self.write_log(f'  {problem}')
        cancel = threading.Event()
        self.submit('Check', lambda: self.manager.check(cancel), done,
                    cancel=cancel)

    def show_readers(self):
        """Show who uses the database and release the dead readers."""
        def work():
            return processes.find_usage(self.manager)

        def done(usage):
            self.write_log(f'Dead readers released: {usage.released}')
            self.log.appendPlainText(usage.listing.strip())
            ReadersDialog(usage, lambda show: self.submit(
                'Readers', work, show, quiet=True), self).exec()

        self.submit('Readers', work, done)

    def sync_database(self):
        """Force a flush to disk."""
        self.submit('Sync', self.manager.sync,
                    lambda _: self.write_log('Synced to disk'))

    def resize_database(self):
        """Change the maximum size."""
        self.submit('Read size', self.manager.stats, self.ask_size)

    def ask_size(self, stats):
        """Ask for the new size."""
        size, accepted = QInputDialog.getInt(
            self, 'Resize',
            'Maximum size in MiB.\nOther applications must support '
            'the change or reopen the database.',
            stats.map_size // MIB, 1, 16 * MIB)
        if accepted:
            self.submit('Resize',
                        lambda: self.manager.resize(size * MIB),
                        lambda _: self.resized(size))

    def resized(self, size):
        """The size has changed."""
        self.write_log(f'Maximum size: {size} MiB')
        self.refresh()

    def compact_database(self):
        """Compact in place, if nobody else is using the database."""
        def done(result):
            before, after, keep = result
            self.write_log(f'Compacted: {format_size(before)} → '
                           f'{format_size(after)}')
            self.write_log(f'Original file kept at {keep}')
            self.refresh()
        if self.confirm(
                'Compact',
                'The database will be rewritten without its free pages. No '
                'other application may have it open; if one does, nothing '
                'will be touched.\n\nThe original file is kept next to it '
                'with the extension .old; delete it when no longer needed. '
                'Continue?'):
            self.submit('Compact', self.manager.compact_in_place, done)

    # -- Window layout -----------------------------------------------------

    def save_layout(self):
        """Remember the size of the window and of its panels."""
        self.settings.setValue('window/geometry', self.saveGeometry())
        for name, splitter in self.splitters.items():
            self.settings.setValue(f'window/{name}', splitter.saveState())

    def restore_layout(self):
        """Give the window and its panels the size they had on exit."""
        restore = {'geometry': self.restoreGeometry} | {
            name: splitter.restoreState
            for name, splitter in self.splitters.items()}
        for name, function in restore.items():
            state = self.settings.value(f'window/{name}')
            if isinstance(state, QByteArray):
                function(state)  # It ignores what it does not understand.

    # -- Shutdown ----------------------------------------------------------

    def closeEvent(self, event):  # noqa: N802
        """Close the database before quitting."""
        self.save_layout()
        self.save_query_tabs()
        if self.clears_queries():
            self.settings.setValue('queries', [])
        self.cancel.set()
        self.page_cancel.set()
        self.monitor.stop()
        self.worker.jobs.put(Job('Close', self.manager.close))
        self.worker.jobs.put(None)
        cancels = [job.cancel for job in self.pending if job.cancel]
        self.pending = []
        self.generation += 1
        self.worker.succeeded.disconnect()
        self.worker.errored.disconnect()
        while not self.worker.wait(3000):
            if self.confirm(
                    'Quit', 'An operation is in progress, perhaps waiting for '
                    'another application to finish writing.\n\nQuit without '
                    'waiting? Anything not yet committed will not be saved; '
                    'the database will not be damaged.'):
                for cancel in cancels:
                    cancel.set()
                if cancels and self.worker.wait(5000):
                    break  # It has stopped and removed what it had written.
                self.settings.sync()
                # The thread is waiting inside LMDB and cannot be interrupted.
                os._exit(0)
        event.accept()
