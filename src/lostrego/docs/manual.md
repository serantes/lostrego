# Lostrego manual

Lostrego is a graphical manager for LMDB databases. It is designed for
databases that other applications are using at the same time: it opens them
with locking, keeps its transactions short and never overwrites a record that
another application has changed in the meantime.

This manual has two parts. The first one describes the program. The second
one, [LMDB internals](#lmdb-internals), explains how LMDB works inside, which
is what makes many of the program's messages and limits understandable.

## Quick start

1. Choose *File > Open folder…* and select the folder that contains
   `data.mdb`. If your database is a single file, use *Open file…*.
2. Select a table on the left. Its records appear in the *Data* tab.
3. Type the beginning of a key, or a text contained in the value, in the
   filters and press Enter to narrow the list. The *Query* tab allows more
   complex searches.
4. Before changing anything important, use *Backup…*. It can be done while
   other applications are working.

Databases are opened read-only, so there is no risk of changing something. To
modify one, untick *Open read-only* in the toolbar before opening it.

## Command line

```
lostrego [--db-path PATH] [--readonly | --no-readonly] [--page-size N]
         [--max-dbs N] [--refresh-seconds N] [--version] [--help]
```

All of them are optional:

| Option | Default | Meaning |
| --- | --- | --- |
| `--db-path` | none, or the last one if so chosen in [Settings](#settings) | Database to open at startup: a folder or a file |
| `--readonly`, `--no-readonly` | as in [Settings](#settings) | Start with *Open read-only* ticked, or unticked |
| `--page-size` | 500 | Records shown per page in the *Data* tab |
| `--max-dbs` | 512 | Maximum number of tables that can be opened |
| `--refresh-seconds` | 2 | Interval between checks for changes made by other applications; 0 disables them |

`--page-size` is unrelated to the page size of LMDB. If a database has more
tables than `--max-dbs`, they cannot be listed and the error `MDB_DBS_FULL`
appears; start the program with a larger value.

## Opening and creating databases

### The two formats

LMDB stores a database in one of two ways:

| Format | Data | Lock file | How to open it |
| --- | --- | --- | --- |
| Folder | `folder/data.mdb` | `folder/lock.mdb` | *Open folder…* |
| Single file | `name` | `name-lock` | *Open file…* |

If you choose a `data.mdb` file with *Open file…*, Lostrego opens its folder.
This is deliberate: opened as a single file it would use a different lock
file, the other applications would not see the locks and the data could be
corrupted.

### Opening

The maximum size is taken from the database itself, so opening does not change
it. The database must exist; opening never creates one.

The arrow next to *Open folder…* in the toolbar lists the most recently opened
databases, newest first. The list includes the ones you create. How many are
remembered is set in [Settings](#settings).

### Read-only

*Open read-only* applies to the next database you open, not to the current
one: to modify a database that is already open, untick it and open the database
again. It is ticked when the program starts, unless you change it in
[Settings](#settings). Databases you create are opened for writing.

In this mode LMDB itself rejects writes, the buttons and menu entries that
modify data are disabled and `DELETE`, `UPDATE` and `INSERT` do not run. The status bar shows
*(read-only)*.

A read-only database still needs its lock file, because readers register in
it. You therefore need write permission on the lock file, unless the whole
file system is mounted read-only.

### Creating

*File > New…* asks for:

- **Path**: the folder or file to create. It must not contain a database.
- **Format**: a folder with `data.mdb` and `lock.mdb`, or a single file.
- **Maximum size**: the growth limit, 1 GiB by default. It is not the space
  used on creation, which is a few KiB on Linux. It can be raised later with
  [Resize](#resize).
- **Maximum readers**: how many simultaneous readers there can be, adding up
  all applications; 126 by default.

## The main window

- **Menus**: *File* opens, creates and closes databases, and quits the
  program; *Database* refreshes, backs up, restores and compares; *Settings* has the
  settings and the keyboard shortcuts; and *Help* has this manual.
- **Toolbar**: the actions of the *File* and *Database* menus, except *Quit* and
  *Compare with a backup…*.
- **Table list**, on the left: every table with its number of records. The
  first one, `@main`, is the [main table](#tables-and-the-main-table).
- **Tabs**: *Data*, *Query* and *Maintenance*.
- **Status bar**: the path of the database and, when something takes more than
  a second, what is running and for how long.

All operations run one after another in a separate thread, so the window keeps
responding even if one of them has to wait. The usual reason for a wait is
another application holding the write lock: LMDB allows a single writer.

## Tables

*New table…* creates a table. The *Actions* button, or right-clicking a table,
offers the rest. In read-only mode only *Query* and *Dump to text…* are
available.

| Action | What it does |
| --- | --- |
| Query | Runs `SELECT * FROM table LIMIT 100` in the *Query* tab |
| Dump to text… | Writes this table in [text format](#text-dumps) |
| Import… | Adds the records of a [CSV or JSON file](#importing-files) |
| Rename… | Copies the table under a new name and drops the original |
| Duplicate… | Copies the table under a new name |
| Empty… | Deletes every record and keeps the table |
| Drop… | Deletes the table and its records |

LMDB cannot rename tables, which is why *Rename…* copies. It is done in a
single transaction: the other applications see either the old name or the new
one, never both or neither. The copy temporarily needs free space for a second
copy of the table.

`@main` cannot be renamed or dropped. Emptying it deletes its own records and
leaves the other tables alone.

### Table options

They are chosen on creation and cannot be changed afterwards.

| Option | LMDB flag | Effect |
| --- | --- | --- |
| dupsort | `MDB_DUPSORT` | A key can have several values, kept sorted |
| dupfixed | `MDB_DUPFIXED` | The values of a key all have the same size, and are stored more compactly |
| integerdup | `MDB_INTEGERDUP` | The duplicate values are native integers |
| integerkey | `MDB_INTEGERKEY` | The keys are native integers and sort as numbers |
| reverse_key | `MDB_REVERSEKEY` | Keys are compared from the last byte to the first |

*integerdup* implies *dupfixed*, and *dupfixed* implies *dupsort*; Lostrego
adds them for you. Hovering over a table in the list shows its options.

With *dupsort* the values are limited to 511 bytes, the same as keys. With
*integerkey* all the keys of the table must have the same size, 4 or 8 bytes.

### Importing files

*Import…* adds to the table the records of a file:

- **CSV**, with commas, semicolons, tabs or bars. The separator and the
  encoding are detected.
- **JSON**, if the name ends in `.json`, `.jsonl` or `.ndjson`: a list of
  documents, a document per line, or a single document with a value for each
  key.

The form shows the first records as they will be, and asks for:

- **Key**: the column with the key.
- **Value**: a column, or a JSON document with all the others.
- **Recognize numbers, true, false and null**: only for the documents made from
  a CSV. Empty cells are null. Numbers with leading zeros, such as postal
  codes, or with more digits than can be kept, remain texts.
- **If the key exists**: stop, keep the existing record or replace it. In a
  *dupsort* table the key gets another value, and only a repeated value counts
  as existing.

If replacing would change the type of the data in any record, as explained in
[Adding, editing and deleting](#adding-editing-and-deleting), it tells which
fields and in how many records, and asks before importing anything.

Keys and values are written in the format chosen for the table in the *Data*
tab, as in [INSERT](#adding-records-with-a-query). Choose `hex` before importing
binary data exported as `0x00ff`.

Everything is done in one transaction, so with any error nothing is imported,
and the message says in which line or record it is. Meanwhile the other
applications can read but not write. It can be cancelled.

A CSV or JSON exported from a query with `key` and `value` can be imported as
it is.

## Data tab

### Browsing

Records are shown in key order, a page at a time. The arrows at the
bottom go to the first, previous, next and last page; the last one is as quick
as the first. A page ends earlier than usual if it exceeds 64 MiB. Cells show at most 300
characters; hover for more, or open the record.

No transaction stays open between pages. If another application adds or
deletes records meanwhile, the next page reflects it.

*Go to key…* (Ctrl+G) asks for a key and shows the page that starts with it,
selected. If it does not exist, the page starts with the one that follows; if
none does, the last page is shown. The status bar tells you so. Type the key in the format of the list,
which can be other than that of the table. A date without its time, or the
beginning of a text, is enough to get near. In a *reverse_key* table, what
follows is in the order of that table.

After going to a key or to the last page, the number of the page is not shown:
finding it out would require counting all the records before. Going back works
as usual. With a filter, these buttons move among the records that meet it, and
with one on the value they may have to read the whole table.

### Filters

There are two, and a record must meet both. Press Enter to apply them; clearing
one removes it.

**Key prefix** shows the keys that start with a text, as they are shown with the
chosen *Key* format. You can copy a key and paste it here to find it, also if it
is a number, a date or bytes such as `0x00ff`. As it is a beginning, `10` finds
the keys 10, 100 and 1000; for a range, use a query such as `key >= 100`.

**Text in the value** shows the values that contain a text anywhere,
distinguishing upper and lower case. It searches the text as shown with the
chosen *Value* format, including the part that does not fit in the cell.

The key filter is immediate with texts, `hex` and `uuid`. With numbers, dates and
other formats, bytes among texts, and in a *reverse_key* table, it has to go
through the keys, because the table is not sorted by what is shown. The value
filter has to read the records one by one, up to the whole table if there are
few matches; adding an immediate key prefix narrows the search. Changing or clearing a filter interrupts a search in
progress.

If it takes more than a second, the status bar shows a *Cancel* button, also
when moving through the pages. Cancelling leaves the records that were shown.
What you typed stays in the filter: press Enter to search again. The automatic
refresh does not show the button; clear the filter to interrupt it.

### Formats

LMDB stores bytes and knows nothing about types. The *Key* and *Value* lists
tell Lostrego how to interpret them; changing them never changes the data. The
choice is kept for each table, also for the next time you open the database,
and queries use it too. It is forgotten when the database leaves the list of
recent ones.

| Format | Interpretation |
| --- | --- |
| `auto` | Chosen for each record, as described below |
| `utf-8` | Text |
| `json` | JSON document |
| `hex` | Bytes in hexadecimal |
| `u32-be`, `u64-be` | Unsigned integer of 4 or 8 bytes, big-endian |
| `u32-le`, `u64-le` | Unsigned integer of 4 or 8 bytes, little-endian |
| `i32-be`, `i32-le`, `i64-be`, `i64-le` | Integer with sign, of 4 or 8 bytes |
| `f32-be`, `f32-le`, `f64-be`, `f64-le` | Floating point number of 4 or 8 bytes |
| `unix32-be`, `unix32-le`, `unix64-be`, `unix64-le` | Date: seconds since 1970, in 4 or 8 bytes |
| `unix64-ms-be`, `unix64-ms-le`, `unix64-us-be`, `unix64-us-le` | Date: milliseconds or microseconds since 1970 |
| `uuid` | UUID of 16 bytes |
| `msgpack` | MessagePack document |
| `zlib`, `gzip`, `zstd` | Compressed text or JSON |

The names ending in `-be` are big-endian and those in `-le`, little-endian.
`zstd` is only there with Python 3.14, or if the `zstandard` package is
installed. [Plugins](#plugins) add others, which go at the end of the lists.

`auto` works like this:

1. If the table declares native integers and the size is 4 or 8 bytes, it is
   an integer.
2. If it is not valid UTF-8, or has control characters, it is shown as bytes:
   `0x00ff`.
3. If it starts with `{` or `[` and is valid JSON, it is JSON, unless it is
   nested too deeply to be read.
4. Otherwise it is text.

Data that does not fit the chosen format is shown as bytes.

- **Dates** are in UTC, such as `2026-01-31 23:59:59`, and queries see them as
  that text: `key >= '2026-01-31'`. When writing one, the time is optional and
  an offset, such as `+01:00`, is converted. `UPDATE` and `INSERT` also accept
  the number of seconds, so `NOW()` works.
- **MessagePack** is shown as JSON, and typed as JSON in the form. If it holds
  something that JSON does not have, such as bytes, dates or keys that are not
  texts, it is shown as text in the table and in queries, but the form uses
  `hex` and `UPDATE` does not change its fields, so as not to lose data.
- **Compressed** values are compressed again when saved. Those that are not a
  text inside, or take more than 64 MiB, are shown as the bytes stored.

### Plugins

Many applications store data in a format of their own. A plugin teaches
Lostrego to read it, and optionally to write it, and then it works like the
other formats: in the *Data* tab, in the forms, in queries and their
suggestions, and when exporting or importing.

A plugin is a Python file in `~/.local/share/iserantes/lostrego/plugins`, or in
the same folder inside `$XDG_DATA_HOME`. *Settings > Settings…* has a button to
open that folder, and the list of plugins for you to
[choose](#choosing-the-plugins): none is run until then. This one adds the
format `image size`, for values with two numbers of 2 bytes:

```python
"""Sizes of images."""

import json
import struct


def read(raw):
    width, height = struct.unpack('<HH', raw)
    return {'width': width, 'height': height}


def write(text):
    size = json.loads(text)
    return struct.pack('<HH', size['width'], size['height'])


FORMATS = {'image size': (read, write)}
```

Now `value.width > 1000` can be used in a query, and `UPDATE` can change
`value.width`.

- `FORMATS` is the only thing that Lostrego looks for: a dictionary with the
  name of each format and its two functions. If there is only one, without
  parentheses, the format is only for reading: `{'image size': read}`.
- The function that reads receives the bytes of a key or value, and returns a
  text, a number, `True`, `False`, `None`, or a list or dictionary of them, as
  in JSON. It cannot return bytes, nor dates except as text.
- The one that writes receives what the form shows, and returns bytes. It is
  the JSON of what the other one returned or, if that was a text, the text as
  it is. It gets the whole document: if the other function leaves something
  out, it will be lost on saving.
- Both have to raise `ValueError` if the data is not what they expect.
  `struct.error` is taken as such. The value is then shown as bytes, like in any
  other format.
- Any other error also shows the value as bytes, without stopping the query,
  but it is taken for a mistake in the plugin. The first one is told in the
  status bar, in the log of the *Maintenance* tab and in *Settings*.
- The first line of the docstring is the description shown in *Settings*. Files
  whose name starts with `_` are ignored.
- A name cannot be that of another format. If two plugins add the same one,
  the second plugin is not loaded.
- They can import the standard library and the Python packages that Lostrego
  sees. With `install.sh`, those are the ones of the distribution.
- In a `JOIN`, the key of the joined table needs a format that can be written,
  because its bytes are what is looked up.

If a plugin is missing, or is no longer chosen, its formats stop being
available. The tables that had them are shown with `auto`, and the status bar
says so, but their format is remembered, so it comes back with the plugin. In
the meantime those tables cannot be queried or imported to: with another
format, a `DELETE` could find other records.

A plugin is a program, which can do anything that you can do. Lostrego only
looks for them in that folder, never next to a database, and only runs those
you choose.

### Index of Baloo

Baloo, the file search of KDE, keeps its index in LMDB. The plugin
`included/baloo` comes with Lostrego, but you have to choose it in
*Settings > Settings…*. It adds four formats that show its values as JSON
documents, so that queries can use what is inside them:

| Format | Tables | Fields |
| --- | --- | --- |
| `baloo` | `docterms`, `docfilenameterms`, `docxatrrterms` | `name`, `type`, `mime`, `rating`, `tags`, `comment`, `properties`, `words` |
| `idfilename` | `idfilename` | `parent`, the key of the folder, and `name` |
| `idtree` | `idtree` | `count`, how many files and folders there are in a folder, and `children`, their keys |
| `mtime/ctime` | `documenttimedb` | `mtime` and `ctime`, two dates of 4 bytes |

```sql
SELECT f.value.name AS Name, folder.value.name AS Folder,
       d.value.mtime AS Modified, x.value.rating AS Rating,
       x.value.tags AS Tags
  FROM docxatrrterms AS x
  JOIN idfilename AS f ON f.key = x.key
  JOIN idfilename AS folder ON folder.key = f.value.parent
  JOIN documenttimedb AS d ON d.key = x.key
  WHERE x.value.rating >= 8 AND x.value.tags CONTAINS 'Kyoto'
```

The folders with the most files and folders directly inside:

```sql
SELECT f.value.name AS Folder, t.value.count AS Files
  FROM idtree AS t
  JOIN idfilename AS f ON f.key = t.key
  ORDER BY Files DESC LIMIT 20
```

- Choosing the plugin is not enough: select each table in the *Data* tab and
  choose its format in *Value*. `auto` does not recognize them, and `baloo` is
  not valid for all the tables.
- `baloo` only shows the fields that a value has. `name`, `comment` and `words`
  are lists of words in alphabetical order, in lower case and without accents,
  because Baloo does not keep the original text. `type` is `archive`, `audio`,
  `document`, `empty`, `folder`, `image`, `presentation`, `spreadsheet`, `text`
  or `video`, or a list if there are several; `value.type CONTAINS 'document'`
  finds both. `properties` has the words of each property, such as
  `value.properties.author`. The separate words of the tags are left out, and a
  term that is not known goes to `other`.
- The keys of `children` can be looked up in `idfilename`. To list what is in a
  folder, a condition on `value.parent` in `idfilename` is easier.
- The dates are in UTC, like those of the other formats.
- They cannot be written, neither in the form nor with `UPDATE` or `INSERT`,
  because the tables of the index depend on one another. *Edit…* lets you
  choose another format, such as `hex`.

### Adding, editing and deleting

*Add…* and *Edit…* (or a double click) open the record form, with a format for
the key and another for the value. Changing the format converts what is
already typed, if possible. On accepting, both are checked against their
format. If you do not touch a field, its exact bytes are kept.

LMDB does not keep the type of the data, so an application may fail if it finds
another one. If accepting would change it, the form says what changes and asks
before saving; *No*, the default, goes back to the form. It warns when:

- the format is not the one the record had, such as a number of 8 bytes saved as
  text or with 4 bytes;
- a JSON document stops being valid and would be saved as text;
- a text that is a number, a logical value or `null` stops being so, or the
  reverse;
- a field inside a document, at any depth, gets another type, as `TYPEOF` names
  them: `30` is an integer, `30.5` a real and `"30"` a text.

Adding or removing fields is not a change of type. Bytes whose format is unknown
cannot be checked, unless you choose one. The same warning appears before
overwriting a record that already exists or that another application has changed.

When you edit a text, the lines you do not change keep their line endings, be
they `\n`, `\r\n` or `\r`. The new ones get the most usual ending in that value.

For the value there is also `json formatted`, after `json`, which shows the
document indented. It is only for viewing: the value cannot be edited while it
is chosen, and accepting saves the value as it was, not the indented text. To
edit, choose another format. If the value is not valid JSON, it is shown
unchanged.

In read-only mode the button is called *View…*. It opens the same form, where
you can change the format but not the data.

*Copy WHERE condition*, in the context menu of the key and of the value, copies
the condition that finds the record in a [query](#query-tab), as it is stored.

*Delete* removes the selected records after asking; several can be selected
with Ctrl or Shift.

Keys cannot be empty nor longer than 511 bytes.

### Copying

The context menu of the records, with the right button, copies the whole text,
even what does not fit in the cell:

- *Copy key* and *Copy value*, one per line if several records are selected;
- *Copy row*, or *Copy n rows*, with a tab between key and value, ready to
  paste in a spreadsheet;
- *Copy row as JSON*, which keeps the type of the values. Several rows make a
  list. Bytes are written as `0x00ff`.

They are copied as shown with the chosen formats. Ctrl+C copies the current
cell or, if several rows are selected, the rows. The results of the queries
have the same menu, where the first entry copies the column you clicked.

### Changes made by other applications

**Conflicts.** When you save, Lostrego checks, inside the write transaction,
that the record is still as you read it. If another application has changed or
deleted it, or if the new key already exists, it tells you and asks whether to
overwrite it. When deleting, records that have changed are skipped and you are
told how many.

**Automatic refresh.** Every two seconds, by default, Lostrego looks at the
number of the last transaction. If it has changed:

- with *Auto-refresh* ticked, it reloads the page, keeping your selection;
- otherwise, the status bar says *The database has changed*, and you decide
  when to press *Refresh*.

It also notices if another program puts a different data file in the same
place, for example when restoring a backup or compacting. The new file is
opened and the log says so. Any operation checks it first, so nothing is
written to the old file. If the file is missing, the status bar warns you.

The names of the tables are among the records of `@main`, so finding them
requires reading it whole. If it has hundreds of thousands of records, the
automatic refresh only does it from time to time, and a table that another
application creates may take some seconds to appear. *Refresh* always does it.

## Query tab

Type a query and press **F9**, **Ctrl+Enter** or *Run*. *Cancel* interrupts a
long one. *Help* shows a summary of the syntax.

A query sees a snapshot of the database: changes committed while it runs do
not affect it.

### Several queries

The button next to the tabs above the editor, or **Ctrl+T**, opens another
query. Each tab has its own text, result and undo history; the lists on the
right and the buttons are shared and act on the visible one. Tabs are named
after the saved query they come from or after the beginning of their text, and
can be dragged to sort them.

- **Ctrl+PgUp** and **Ctrl+PgDown** go to the previous and the next tab.
- **Ctrl+W**, or the cross of the tab, closes it. If its text has not been run
  or saved, it asks before.
- *Open in a new tab*, in the context menu of *Last queries* and *Saved*, keeps
  the visible query as it is.
- *Query*, in the *Actions* of a table, also opens a new tab if the visible
  query would be lost.

One query runs at a time, marked with ▶. You can go on writing in other tabs
meanwhile; the result goes to the tab that asked for it, and closing that tab
cancels the query. Closing the database clears the results, not the texts.

The tabs are remembered on quitting: the next time they open with their texts,
in the same order and without running them. The results and the undo history
are not kept, nor the empty tabs. With several windows of the program, the tabs
of the last one to quit are kept. If *Clear the last queries on exit* is
checked in the settings, the tabs are not remembered.

### Colors

Keywords, functions, fields, texts, numbers and comments have different colors,
also when editing a saved query. They follow the light or dark theme.

They help to find mistakes: a word that does not get the color of the keywords
is not one, a quote or a comment that is not closed colors all that follows,
and characters that queries do not have are underlined in red. The query is
only checked as a whole on running it.

### Indentation

The Tab key writes two spaces, also when editing a saved query. If the list of
suggestions is open, it writes the chosen name instead. The tabs of a pasted
text are kept.

### Suggestions

While you type, a list offers the names that fit where the cursor is:

- after `FROM`, the tables;
- after `value.`, the fields of the JSON values. Choose one, type another
  period and the list shows what is inside it, and so on until the path is
  complete: `value.address.city`;
- the same after the [name given to a value](#names-for-the-columns) with `AS`:
  `home.city`;
- elsewhere, `key`, `value`, `size`, the names given with `AS`, the functions
  and the keywords.

**Ctrl+Space** shows the list at any time. The arrow keys move through it,
Enter or Tab writes the chosen name, Esc closes the list and typing narrows
it. Names that need double quotes are written with them.

The fields are those of the table in `FROM` or, if it is not written yet, of
the table selected on the left. To be quick, only the first and the last 300
records are read, so a field that only appears in the middle of the table may
be missing from the list; it can be used all the same. Of each JSON list, the
first 10 elements are offered. While another query is running the fields take
until it finishes to appear.

### Last queries

The *Last queries* list, to the right of the editor, keeps the last 50 queries run, the most
recent first. When it is full, the oldest one leaves. Running a query that is
already in the list moves it to the top, and those with syntax errors are not
kept.

Double-click a query, or press Enter on it, to put it in the editor; it does
not run until you ask for it. If the visible tab already has another query, it
asks before replacing it; Ctrl+Z in the editor brings back what was there. The
first button beside the list, or the Del key, removes the selected ones; several
can be selected with Ctrl or Shift. The second one removes them all, after
asking. The list is the same for every database and is kept when
you quit, unless you choose to clear it in [Settings](#settings).

### Saved queries

The *Saved* list, next to *Last queries*, keeps the queries you want to have
at hand, sorted by name. They are the same for every database and never leave
the list by themselves.

- *Save…*, under the editor, or **Ctrl+S** saves the query in the editor. If
  it came from a saved query, that name is proposed; using an existing name
  replaces its query, after asking.

The buttons beside the list, from top to bottom:

- *New…* saves another one. The form starts with the query in the editor, which
  does not change.
- *Edit…*, or F2, changes the name and the text of the selected one.
- *Delete*, or the Del key, deletes it, after asking.

Double-click a saved query, or press Enter on it, to put it in the editor. As
with the last queries, it asks before replacing another one.

### Syntax

```
SELECT [DISTINCT] * | expression [AS name] [, ...]
    FROM table [[AS] name]
    [[LEFT] JOIN table [[AS] name] ON condition [...]]
    [WHERE condition]
    [GROUP BY expression [, ...]] [HAVING condition]
    [ORDER BY expression [ASC | DESC] [NULLS FIRST | NULLS LAST] [, ...]]
    [LIMIT n [OFFSET n]]

DELETE FROM table [WHERE condition]

UPDATE table SET value[.path] = expression [, ...] [WHERE condition]

INSERT INTO table (key, value[.path] [, ...])
    VALUES (expression [, ...]) [, ...]

EXPLAIN query
```

Keywords can be written in upper or lower case, and a final `;` is optional.
Only one query runs at a time. There are no subqueries or `UNION`, and
[joins](#joins) are by key.

### Tables and fields

The main table is `@main`. A table name must go in double quotes if it has
spaces or special characters, contains two hyphens in a row, starts with a
digit or is one of the main keywords:

```sql
SELECT * FROM "my table"
```

| Field | Contents |
| --- | --- |
| `key` | The key |
| `value` | The whole value |
| `size` | Size of the value in bytes |
| `value.a.b` | Inside a JSON value, member `b` of member `a` |
| `value.list.0` | Inside a JSON value, first element of `list` |

A path that needs special characters also goes in double quotes, including the
beginning: `"value.first name"`. `*` is the same as `key, value`.

### Names for the columns

`AS` gives a name to a column. With spaces or special characters, it goes in
double quotes and is kept exactly as written:

```sql
SELECT value.name AS "Full  name", value.age AS age FROM people
  WHERE age >= 18 ORDER BY age DESC, "Full  name"
```

The name can be used in the rest of the query. If it is also the name of a
field, `ORDER BY` uses the column and the other clauses use the field.

If the column is a JSON value, or something inside it, the name can be followed
by the path to a field:

```sql
SELECT key, value.address AS home FROM people
  WHERE home.city = 'Vigo' ORDER BY home.street
```

### Order

`ORDER BY` takes one or more criteria separated by commas, each one with its
own `ASC` (the default) or `DESC`. A criterion can be a field, a name given
with `AS`, the number of a column or any expression:

```sql
SELECT key, value.city, value.age FROM people
  ORDER BY value.city ASC, value.age DESC, 1
```

Null or missing fields go first, or last with `DESC`. `NULLS FIRST` and `NULLS
LAST` change it. After them come the numbers, the texts and the rest.

### Literals

| Literal | Example |
| --- | --- |
| Text | `'Ana'`; a quote is written twice: `'it''s'` |
| Number | `12`, `-3`, `1.5`, `2e6` |
| Logical | `true`, `false` |
| Null | `null` |
| Bytes | `X'00ff'`, compared with the original bytes |

### Operators

| Operator | True if |
| --- | --- |
| `=` `!=` `<>` `<` `<=` `>` `>=` | The comparison holds |
| `BETWEEN a AND b` | It is between both, inclusive |
| `IN (a, b, …)` | It is equal to any of them |
| `PREFIX 'text'` | It starts with the text |
| `CONTAINS 'text'` | It contains the text |
| `LIKE 'pattern'` | It matches; `%` is any text and `_` any character |
| `ILIKE 'pattern'` | Like `LIKE`, ignoring case |
| `MATCHES 'regex'` | The Python regular expression is found in it |
| `IS NULL`, `IS NOT NULL` | The field is null or missing, or the opposite |

They are combined with `AND`, `OR`, `NOT` and parentheses. `NOT` can also go
before the operator: `key NOT LIKE 'a%'`. `AND` binds more tightly than `OR`.

Some details worth knowing:

- Different types are never equal: a number is not equal to a logical value.
  The exception is a number stored as text, which is compared as a number if
  the literal is a number.
- If a JSON path is missing in a record, every comparison is false, including
  `!=`. Use `IS NULL` to find those records.
- `CONTAINS`, `LIKE` and the like, applied to a value that is a JSON document,
  search its text.

Both sides can be any expression: `value.sold > value.stock * 2`.

### Calculations and functions

`+`, `-`, `*`, `/` and `%` (remainder) work with numbers, also if they are
stored as text, and `||` joins texts. A name can contain hyphens, so leave
spaces around the minus sign: `value.a - value.b`. A division between integers
is only an integer if it is exact.

| Function | Result |
| --- | --- |
| `LOWER(x)`, `UPPER(x)` | In lower or upper case |
| `TRIM(x)` | Without spaces at the ends |
| `SUBSTR(x, start, length)` | Part of a text. The first character is 1; a negative start counts from the end; the length is optional |
| `SPLIT(x, ',', 1, 3, …)` | Divides a text by a separator and takes one or more elements, joined by the same separator |
| `REPLACE(x, 'a', 'b')` | With every `a` replaced by `b` |
| `LENGTH(x)` | Characters of a text, elements of a list or document |
| `ABS(x)`, `ROUND(x, digits)` | Absolute value, and rounded; the digits are optional |
| `COALESCE(a, b, …)` | The first one that is not null |
| `TYPEOF(x)` | `text`, `integer`, `real`, `boolean`, `array`, `object`, `bytes` or `null` |
| `CAST(x AS type)` | Converted to `INTEGER`, `REAL` or `TEXT` |
| `DATE(x)`, `DATETIME(x)` | UTC date, or date and time, of a Unix time in seconds; if it is in milliseconds, divide it by 1000 |
| `NOW()` | Current Unix time in seconds |
| `CASE WHEN condition THEN a ELSE b END` | One value or another; `WHEN` can be repeated and `ELSE` is optional |

In `SPLIT`, the first element is 1 and a negative position counts from the end.
An element that does not exist is empty: with `'a-b'`, `SPLIT(x, '-', 5)` is an
empty text and `SPLIT(x, '-', 1, 5)` is `a-`. `SPLIT_PART`, the PostgreSQL name,
is the same function.

```sql
SELECT SPLIT(key, ':', 1) AS type, SPLIT(key, ':', 2, 3) AS id FROM sessions
```

If an operand is null, or does not suit the function, the result is null.

```sql
SELECT key, value.price * value.units AS total,
       CASE WHEN value.units > 100 THEN 'large' ELSE 'small' END AS "Order size"
  FROM orders WHERE DATE(value.created / 1000) >= '2026-01-01'
```

### Groups

These functions summarize several rows. They ignore nulls:

| Function | Result |
| --- | --- |
| `COUNT(*)` | Number of records |
| `COUNT(x)` | Number of records where it is not null |
| `SUM(x)`, `AVG(x)` | Sum and average of the numbers |
| `MIN(x)`, `MAX(x)` | Lowest and highest value |
| `GROUP_CONCAT(x, ', ')` | The values joined; the separator is optional |

With `DISTINCT` each different value counts once: `COUNT(DISTINCT value.city)`.

`GROUP BY` gives a row for each different value of its expressions; without
it, there is a single row. `HAVING` is a condition on the groups, as `WHERE`
is on the records. Any field outside those functions must be in `GROUP BY`.

```sql
SELECT value.city AS city, COUNT(*) AS people, ROUND(AVG(value.age), 1)
  FROM people WHERE value.active = true
  GROUP BY city HAVING people > 10 ORDER BY people DESC, city
```

`SELECT DISTINCT` leaves out the repeated rows:

```sql
SELECT DISTINCT value.city, value.country FROM people ORDER BY 2, 1
```

### Joins

`JOIN` adds to each row the record of another table whose key is the result of
an expression:

```sql
SELECT o.key, o.value.total, p.value.name
  FROM orders AS o
  JOIN people AS p ON p.key = o.value.user_id
  WHERE o.value.total > 100
```

- `AS` gives a table a short name for this query. With joins the word itself is
  optional: `orders o`.
- Every field needs the name of its table before: `o.key`, `p.value.name`. With
  special characters, it all goes in double quotes: `"p.value.first name"`.
- `JOIN` leaves out the rows without a match. `LEFT JOIN` keeps them, with
  nulls, so `WHERE p.key IS NULL` finds the orders of people who do not exist.
- `*` shows the key and the value of all the tables, and `p.*` those of one.
- There can be several, one after another, and a table can be joined to itself
  with two names.

`ON` needs the **key** of the new table, compared by `=` with something of the
tables before it: a field, or an expression such as `'u:' || o.value.user_id`.
More conditions can be added with `AND`. Joining by any other field is not
possible, because LMDB would have to read the whole table for each row.

The key is searched as it is written in the chosen format, so a number finds
the text `12`, but not `012`. If a key is repeated, in a *dupsort* table, there
is a row for each of its values.

The first table is the one that is scanned, so conditions on its key are the
ones that [make it fast](#fast-and-slow-queries). Put first the one with fewer
records to read. `DELETE`, `UPDATE` and `INSERT` work on a single table.

### Comments

`--` starts a comment that ends with the line. `/* */` encloses one that can
span several lines; it cannot be nested. Inside quotes they are plain text.

```sql
-- Customers with recent orders
SELECT key, value.name       -- only two fields
  FROM customers
  WHERE key PREFIX 'c:' /* AND value.active = true */
```

### Examples

```sql
SELECT COUNT(*) FROM people WHERE value.age >= 18
```

```sql
SELECT key, value.name, value.address.city FROM people
  WHERE value.address.city IN ('Lugo', 'Vigo') AND NOT value.age < 18
  ORDER BY value.age DESC LIMIT 20 OFFSET 40
```

```sql
SELECT key, size FROM images WHERE size > 100000 ORDER BY size DESC
```

```sql
SELECT * FROM events WHERE key BETWEEN '2026-01-01' AND '2026-02-01'
```

```sql
SELECT key FROM sessions WHERE value MATCHES '^(tmp|old)-[0-9]+'
```

### Results

Under the query you will see how many rows there are, how many records had to
be read and how long it took. Without `LIMIT`, at most 1000 rows are shown and
a message says if there are more.

If a query uses fields such as `value.name` and none of the values read from a
table is a JSON document, another message says so, because they are all missing.
It usually means that the [format](#formats) of the table is not the right one:
choose another in the *Data* tab. `DELETE` and `UPDATE` also say it before asking
for confirmation.

*View…* (or a double click) shows the fields of the selected row, complete and
one below another. It is always read-only: to modify a record, use the *Data*
tab. The context menu of each field, with the right button, also has:

- *Format*, to show a key or a value in any of the formats that fit it, and
  other fields that are JSON documents as `json` or, indented, as `json
  formatted`;
- *Copy WHERE condition*, which copies the condition that finds that value, with
  the name of the column, ready to paste in a query: `"name" = 'Ana'`. The
  results of functions such as `COUNT` do not have it, because they go in
  `HAVING`.

*Export…* saves the result shown. As CSV, the values are written as you see
them; as JSON, numbers, lists and documents keep their type, and columns with
a repeated name get a number: `key`, `key_2`.

### Characters that are not seen

Some programs separate or end their texts with characters that are not drawn,
such as the byte `00`. The tables show a symbol in their place: `notes␀`. It is
only a mark: on copying the cell, the original character is copied, and it may
be lost on pasting it, so that a condition with the copied text finds nothing.

*Copy WHERE condition*, in the context menu of the fields of *View…* and of the
form of the *Data* tab, takes them into account. It compares the bytes of the
value:

```sql
SELECT * FROM files WHERE value = X'6e6f74657300'
```

If the exact value is not needed, `LIKE` is enough. `_` is any character, also
one that is not seen: `value LIKE 'notes_'`. In `MATCHES` they are written with
their number: `value MATCHES '^notes\x00'`. Both need the table to be in `utf-8`
in the *Data* tab, because with `auto` these texts are bytes.

### Deleting with a query

`DELETE` first counts the matching records and asks for confirmation. The
condition is applied again when you confirm, to the data as it is then.

```sql
DELETE FROM sessions WHERE value.expired = true
```

**Without `WHERE` it deletes every record in the table.** The confirmation
says so explicitly. The table and its options are kept.

There is no undo. Everything is deleted in one transaction, so either all of
it is deleted or nothing is.

### Changing records with a query

`UPDATE` replaces the value, or only some fields of a JSON value:

```sql
UPDATE people SET value.age = value.age + 1, value.address.city = 'Lugo'
  WHERE key PREFIX 'p:' AND value.age IS NOT NULL
```

It first shows how many records would change, with the first one before and
after, and asks for confirmation. Those that would stay the same do not count.
If the type of the data changes in any of them, it warns and tells which fields,
from what type to what type and in how many records.
There is no undo.

- The expressions see the record as it was before the change.
- A field that does not exist is added, with the documents it needs. In a list,
  a number replaces that element, and the next one after the last is added.
- `null` can be written in a JSON field, but only on purpose. If an expression
  has no result, because a field is missing or is not a number, the query
  stops with an error. Skip those records with `WHERE`, or use `COALESCE`.
- The document is written in the style it had: compact, with spaces or
  indented. With an unusual style the spaces may change. Repeated names in a
  document are lost, and numbers with more than about 16 significant decimal
  digits are rounded.
- The key cannot be changed: use the record form.

### Adding records with a query

```sql
INSERT INTO people (key, value) VALUES
  ('p:100', '{"name": "Uxía", "age": 30}'),
  ('p:101', '{"name": "Xoán", "age": 41}')
```

```sql
INSERT INTO people (key, value.name, value.added)
  VALUES ('p:102', 'Iria', NOW())
```

The second form builds the JSON document. If a key already exists, nothing is
added; in a *dupsort* table it gets another value.

In both queries values are written in the format chosen for the table in the
*Data* tab, for example as integers of 4 bytes. With `auto` they are texts,
or native integers if the table declares them. `X'00ff'` always writes those
bytes. Either everything is written or nothing is.

### Fast and slow queries

LMDB has a single index: the key. A query is fast if its conditions on `key`
allow going straight to a range of keys. Otherwise it reads the whole table,
and the result says *not narrowed by key*.

These conditions narrow the scan, alone or joined with `AND`:

- `key` with `=`, `<`, `<=`, `>`, `>=` or `BETWEEN`
- `key PREFIX 'text'`
- `key LIKE 'text%'`, up to the first `%` or `_`
- `key IN ('a', 'b')`, or several `key =` joined with `OR`, which go straight
  to each key

The other side has to be a literal, not a calculation.

These do not: anything else joined with `OR`, `NOT`, `!=`, `CONTAINS`,
`ILIKE`, `MATCHES`, or conditions on `value` or `size`. In a *reverse_key*
table nothing does. With integer keys, numbers narrow the scan if the order of
the bytes matches that of the numbers: native integers in an *integerkey*
table, or a big-endian format in a normal one. So do dates, written as they are
shown or only their beginning, and whole UUIDs in lowercase. Negative numbers,
and dates before 1970, go after the others in the table: a range that includes
both reads everything, as conditions on floating point keys do.

If an `AND` has one fast condition, the rest are only checked within that
range, so adding a condition on `key` speeds up any query.

`SELECT COUNT(*) FROM table`, without `WHERE`, is immediate, because LMDB keeps
the count. In `@main` it reads the records, to leave out the tables.

`ORDER BY key LIMIT n` stops as soon as it has enough records, and so does
`ORDER BY key DESC LIMIT n`, which gives the last ones. If the keys are texts,
the latter first has to go through them, but not through the values, to check
that there are none of other kinds. If some are bytes or JSON, in *reverse_key*
tables, and with `DESC` in *dupsort* ones, all the records are read.

### Knowing it beforehand

`EXPLAIN` before a query tells how it would be run, without running it:

```sql
EXPLAIN SELECT key, value.name FROM people
  WHERE key PREFIX 'p:' AND value.age > 40 ORDER BY value.age
```

| Step | Meaning |
| --- | --- |
| Access | Straight to some keys, a range of keys or the whole table, and why |
| Prefix, From, To | The range, with the ends included |
| Records | How many are read at most, out of those in the table |
| Join | For each joined table, the condition to find its records |
| Order | Whether it follows the table or has to sort in memory |
| Stops | When it can end without reading the rest |

It also works with `DELETE`, `UPDATE` and `INSERT`, which change nothing then,
so it can be used in read-only mode.

The records of a range have to be counted, so it stops at 200,000 or after half
a second, and then says *More than*.

## Backups

### Making a backup

*Backup…* asks for a folder and creates in it a copy named after the database
plus the date and time. It is a consistent snapshot, made while the other
applications keep reading and writing. The copy is compacted, so it is usually
smaller than the original, and it is a normal LMDB database that can be opened
directly.

It is written under a temporary name ending in `.partial` and opened to check
it before getting its final name. A backup without that ending is complete.

If it takes more than a second, the status bar shows a *Cancel* button, as with
dumps and with *Check*. Cancelling removes what had been written; when dumping
over an existing file, that file is kept.

Do not copy `data.mdb` with the file manager while it is in use: the copy may
mix data from different moments.

### Text dumps

*Dump to text…* writes the whole database, in the *Maintenance* tab, or one
table, in the *Actions* menu. The format is that of the `mdb_dump` and
`mdb_load` tools. It takes more space than a backup, but it does not depend on
the architecture of the machine, so it is the way to move data between systems
with different byte order or word size. Native integers are the exception:
they are dumped as they are, byte by byte.

### Restoring

*Restore…* accepts a backup folder, an LMDB file or a text dump, and offers
two destinations.

**Into the open database.** The contents are rewritten in a single
transaction. The other applications keep working and see the previous data
until it finishes; if anything fails, nothing changes. There are three modes:

| Mode | Tables in the backup | Other tables |
| --- | --- | --- |
| Replace | Replaced | Kept |
| Mirror | Replaced | Dropped |
| Merge | Records added or updated | Kept |

Replacing also recreates a table if its options differ from the backup. In
merge mode, and always for `@main`, the options must match.

*Make a backup first* is ticked by default; it asks where to leave it.

**To a new path.** It creates a new database and offers to open it. If a dump
does not fit in the maximum size it declares, the new database gets a larger
one.

### Comparing with a backup

*Database > Compare with a backup…* shows what has changed in the database
since a backup, for example before restoring it. It accepts the same as
*Restore…*, also in read-only mode, and changes nothing.

The upper list has the tables, with the number of records of each kind, and the
lower one the differences of the selected table:

| Change | Meaning |
| --- | --- |
| Added | It is in the database but not in the backup |
| Removed | It is in the backup but not in the database |
| Changed | The key is in both, with another value |

In a *dupsort* table each value counts on its own, so a different value is one
removed and one added. Up to 1000 differences of each table are shown, in the
format chosen for it, or fewer if they take more than 64 MiB; all of them are
counted. A double click shows one whole, and Ctrl+C copies the selected ones.

A table missing from one of the sides is compared as if it were empty there. If
the options of a table are different, its records are not compared. Neither can
a dump whose records are not in the order of the table, as when it comes from a
machine with another byte order: restore it to a new path and compare with that.

The whole database is read in a single transaction, which can be cancelled.
Meanwhile the other applications can write, but
[the file may grow](#readers-and-the-growing-file).

## Maintenance tab

### Statistics

| Line | Meaning |
| --- | --- |
| Path | Where the database is |
| File | Size of the data file |
| Map | Space used, out of the maximum size |
| Reusable | Approximate space in free pages, which LMDB will reuse |
| Last transaction | Number of the last committed write |
| Reader slots | Highest number of slots used so far, and the maximum |
| Longest key | Limit for keys, in bytes |

The table below shows the records, size, levels of the tree and options of
each table.

### Check

It reads every record of every table and verifies that there are as many as
LMDB believes. It detects damaged structures. It cannot detect an altered
value, because LMDB 0.9 does not store checksums.

### Readers

It shows the processes that have the database open, and releases the slots of
those that died without closing. The list is updated every two seconds.

| Column | Meaning |
| --- | --- |
| Process, Program, User, Started, Command | Which process it is |
| Access | Whether it opened the data file to read or also to write |
| Slots | Places it takes in the table of readers, even if it is not reading |
| Reading | Read transactions in progress |
| For at least | Time since this window first saw the oldest of them |
| Behind | Transactions committed since the version it is reading |

Under the list it says which one reads the oldest version, the one that makes
the file grow; see
[Readers and the growing file](#readers-and-the-growing-file). LMDB does not
keep when a read started, so leave the window open to tell a long one from
many short ones.

It also warns of processes with *old file*: the data file was replaced while
they had it open, and what they write is lost.

The processes of other users only appear if they have a slot, and without their
access, unless Lostrego is run as an administrator. Those in a container may
have an unknown number or be mistaken for another. Except on Linux, only the
process, the slots and what they read are known. The threads are in the
operation log.

### Sync

It forces everything pending to disk. It only matters if some application
writes without syncing (`MDB_NOSYNC` or `MDB_NOMETASYNC`); Lostrego always
syncs.

### Resize

It changes the maximum size. It cannot be smaller than the space in use. The
other applications must support the change; see
[The memory map](#the-memory-map). If a write does not fit, Lostrego offers to
double the size and repeat it.

### Compact

It rewrites the database without its free pages, which returns the space to
the system. It needs exclusive use: if another application has it open,
nothing is touched; [*Readers*](#readers) shows which one it is. The original is kept next to it with the extension `.old`;
delete it when you no longer need it.

It is only available on Linux and macOS. If you cannot close the other
applications, make a backup instead, which is already compacted.

Compacting often makes little sense: the free pages are going to be reused. It
is worth it after deleting a large part of the data.

## Settings

### History size

*Settings > Settings…* sets how many recent databases are remembered: 15 by
default, up to 100. With 0 there is no history. Reducing it forgets the oldest
ones.

### Clearing the last queries

*Clear the last queries on exit*, also in *Settings > Settings…*, empties the
*Last queries* list every time you quit, and the query tabs are not remembered
either. It is off by default. The saved queries are never cleared.

### Opening read-only

*Open databases read-only by default*, in the same window, decides whether
*Open read-only* is ticked when the program starts. It is on by default.
Changing it also changes the box in the toolbar, but not the open database.

### Opening the last database

*Open the last database at startup*, in the same window, opens the database
that was open when you quit. It is off by default. If you closed it with
*File > Close* before quitting, or it could not be opened, none is opened the
next time. `--db-path` takes precedence. The database is opened read-only or
not according to the previous setting, not to how it was open.

### Choosing the plugins

*Plugins that add formats*, in the same window, has the [plugins](#plugins)
there are. Tick those you want to use, which are run on accepting and each time
the program starts. Those that come with Lostrego start with `included/`.

The list shows the formats of each one and, if it fails, the error. After
changing the file of a plugin, or putting a new one in the folder, open this
window again and accept: all of them are read again.

If a plugin keeps the program from working, for instance because it never ends,
take its file out of the folder and start the program again.

### Keyboard shortcuts

*Settings > Keyboard shortcuts…* sets a main and an alternative shortcut for
each action. The same shortcut cannot be used twice. *Restore Defaults* fills
in the original ones:

| Shortcut | Action |
| --- | --- |
| Ctrl+O | Open folder |
| Ctrl+N | New database |
| Ctrl+Q | Quit |
| F5 | Refresh |
| F9, Ctrl+Enter | Run query |
| Ctrl+S | Save query |
| Ctrl+T, Ctrl+W | New and close query tab |
| Ctrl+PgUp, Ctrl+PgDown | Previous and next query tab |
| Ctrl+G | Go to key |
| Ctrl+Space | Suggest names |
| F1 | This manual |

They can vary with the desktop. The shortcuts of the *Data* and *Query*
buttons only work while their tab is visible.

### Where they are stored

On Linux, in `~/.config/iserantes/lostrego/Lostrego.conf`: the history, the
last queries, the saved ones, the query tabs, what you choose in *Settings*,
the shortcuts you have changed, the formats of the tables, the last folders
used, the size of the window and its panels and, if it has to be opened again,
the last database.
Your [plugins](#plugins) are in `~/.local/share/iserantes/lostrego/plugins`.
Nothing is stored in your databases.

Versions up to 0.2.0 used `~/.config/lostrego/Lostrego.conf`. To keep those
settings, move the file to the new folder.

## Troubleshooting

| Symptom | Cause and solution |
| --- | --- |
| *If another application is writing, this has to wait* | Another process holds the write lock. It ends when that process commits or dies. |
| *Database full* (`MDB_MAP_FULL`) | The maximum size has been reached. Accept the offer to grow it, or use *Resize…*. |
| `MDB_DBS_FULL` | More tables than `--max-dbs`. Start with a larger value. |
| `MDB_READERS_FULL` | No reader slots left. Use *Readers* to release those of dead processes. |
| `MDB_BAD_VALSIZE` | A key longer than 511 bytes, a value longer than that in a *dupsort* table, or a wrong size in one of integers. |
| *Table … no longer exists* | Another application has dropped it. The list is refreshed. |
| *… no longer exists*, about the data file | Another program has deleted or moved it. If it comes back, press *Refresh*. |
| *Another application has the database open*, when compacting | Close the others, or make a backup, which is compacted. |
| *Format … not available* | The table uses a format of a [plugin](#plugins) that is missing or not chosen. Choose it in *Settings*, or another format in the *Data* tab. |
| The file is huge but there is little data | Free pages. Look at *Reusable*, and see [Readers and the growing file](#readers-and-the-growing-file). |
| The file does not shrink after deleting | It is normal in LMDB. Use *Compact…*. |

## Precautions

- **Do not use LMDB on network drives.** Neither the memory map nor the locks
  are reliable there.
- **Beware of applications that open without locking** (`MDB_NOLOCK`,
  `lock=False` in Python). Neither LMDB nor Lostrego can see them. Do not
  write or compact while there are any.
- **Never delete the lock file while the database is in use.** A process that
  opens it afterwards would create another one and would not see the locks of
  the previous ones.
- **Do not overwrite the data file while the database is in use**, with `cp`
  for example. Use *Restore…*. If it has to be replaced, close the
  applications first and move the new file into place.
- **Backups, dumps, checks and long queries hold a snapshot.** While they run,
  the file can grow if others are writing.

# LMDB internals

LMDB (Lightning Memory-Mapped Database) was written by Howard Chu for
OpenLDAP. It is a library, not a server: each application opens the file
directly, and they coordinate through the lock file. This part describes
version 0.9, the one Lostrego uses. The figures are those of a 64-bit system
with 4 KiB pages.

## Overview

Four ideas explain almost everything:

1. **It is an ordered map** from keys to values, both of them plain bytes.
2. **The file is mapped in memory.** Reading a record means following
   pointers; there is no cache of its own nor copies.
3. **Pages in use are never overwritten.** A write copies the pages it
   modifies and finally changes which one is the root.
4. **One writer and many readers**, which do not block each other.

The consequence is an engine without a write-ahead log, without background
threads and without recovery after a crash: the file is always in a valid
state.

## The memory map

On opening, LMDB reserves a range of virtual addresses as large as the
*maximum size* (`mapsize`) and maps the file there. This is why the size has
to be decided beforehand. It is not reserved in RAM nor, on Linux, on disk:
the file grows as pages are used.

The operating system decides which parts are in RAM. Memory monitors usually
attribute those pages to the process, although the system can discard them at
any time.

The map is read-only, unless `MDB_WRITEMAP` is used. An error in an
application therefore causes a segmentation fault instead of damaging the
data. Writes are done with ordinary system calls.

**Changing the size.** The size is stored in the database with the next
commit. When another process has the database open with a smaller size and
finds pages beyond its map, its next transaction fails with
`MDB_MAP_RESIZED`. It has to adopt the new size, calling
`mdb_env_set_mapsize` with 0, or reopen. Lostrego does it on its own; not
every application does.

## The file

The data file is a sequence of pages of the same size, that of a page of the
operating system when it was created. They are numbered from 0:

```
+--------+--------+--------+--------+--------+--------+---
| meta 0 | meta 1 | page 2 | page 3 | page 4 | page 5 | ...
+--------+--------+--------+--------+--------+--------+---
```

A new database takes 8 KiB: the two meta pages.

There is no fixed place for anything else. Each remaining page is of one of
these types:

| Type | Contents |
| --- | --- |
| Branch | Keys that separate ranges, and the page where each one continues |
| Leaf | Keys and their values |
| Overflow | A value too large for a leaf, in consecutive pages |
| Free | Nothing in use; available for later writes |

The file uses the byte order and word size of the machine. It cannot be moved
between machines where they differ; use a [text dump](#text-dumps).

### Meta pages

They are the entry point. Each one contains:

| Data | Use |
| --- | --- |
| Magic number `0xBEEFC0DE` and version | Recognize the file |
| Map size | The maximum size |
| Free page table | Its descriptor, with its root |
| Main table | Its descriptor, with its root |
| Last page | Last page in use in the file |
| Transaction number | Which one wrote this meta page |

There are two because they take turns: transaction *n* writes in meta page
*n* mod 2. On opening, the one with the higher transaction number is used. The
other one describes the previous state, which is still complete.

### Branches and leaves

Each page starts with a 16-byte header: its number, its type and the limits of
its free space. Then comes a list of 2-byte offsets, sorted by key, which
grows towards the end. The nodes are placed from the end towards the
beginning:

```
+--------+-----------------+--------------+------+------+------+
| header | offsets 0 1 2 → |  free space  | ← n2 | n0   | n1   |
+--------+-----------------+--------------+------+------+------+
```

Inserting only moves the offsets, not the data. A key is found by binary
search in the list. Each node has an 8-byte header with its sizes, followed by
the key and, in leaves, the value.

### Large values

A node must fit twice in a page. With 4 KiB pages that leaves about 2 KB for
header, key and value together. A larger value goes to overflow pages: as many
as necessary, consecutive, with the leaf keeping only the number of the first.

- A value of 2100 bytes takes a whole 4 KiB page. Many values slightly over
  the limit waste a lot of space.
- Very large values need that many consecutive free pages. If there are only
  scattered ones, the file grows although there is free space.

## The B+ tree

Each table is a B+ tree. The branches guide the search and all the records are
in the leaves:

```
                  [ -  | m ]                 root (branch)
                 /          \
        [ - | f ]            [ m | t ]       branches
        /      \             /       \
   [a b c]   [f g k]    [m n p]   [t x z]    leaves
```

The number of levels is what the *Maintenance* tab calls *Levels*. As each
branch leads to many pages, it grows very slowly: with short keys, three or
four levels are enough for millions of records. Finding a key costs reading
one page per level.

When a page fills up it splits in two, and the separating key goes up to the
branch. If the root splits, the tree gains a level. When a page is left almost
empty it is merged with a neighbour.

The leaves are not linked to each other, unlike in other B+ trees: with
copy-on-write, changing one would force changing its neighbours. Cursors
remember the path from the root and go up and down it to advance.

### Order of the keys

Keys are compared byte by byte, as `memcmp` does, and a shorter one goes
before the longer ones that begin with it. Some practical consequences:

- `'10'` goes before `'9'`. Pad with zeros: `'0009'`, `'0010'`.
- Upper case goes before lower case, and accented letters after `z`.
- Binary integers sort as numbers only if they are big-endian, except in
  *integerkey* tables.
- Dates such as `2026-01-31` sort correctly.

As related keys are next to each other, a common design is to use prefixes
such as `user:0042:orders`, which allow reading a group with a single search.

Keys can have up to 511 bytes. It is a limit fixed when the library is
compiled.

## Tables and the main table

A database contains, at the lowest level, two trees with their root in the
meta page: the free page table and the main table.

The named tables are records of the main table. The key is the name, and the
value is a 48-byte descriptor, marked as such:

| Data | Bytes |
| --- | --- |
| Auxiliary value, such as the size of *dupfixed* values | 4 |
| Options | 2 |
| Levels | 2 |
| Number of branch, leaf and overflow pages | 3 × 8 |
| Number of records | 8 |
| Page number of the root | 8 |

So changing a record in a named table also rewrites its descriptor in the main
one, and the main table changes with every commit.

An application can also store its own records in the main table. Lostrego
shows them in `@main` and hides the descriptors, which it recognizes by asking
LMDB. If an application only uses the main table, `@main` is all you will see.

The number of tables open at the same time is limited by `maxdbs`, which each
process chooses on opening. It is not stored in the file.

### Several values per key

In a *dupsort* table, the values of a key are kept sorted. While there are
few, they are stored within the node itself, as a small page. When they no
longer fit, they become a separate tree in which the values act as keys. This
is why they share their 511-byte limit.

With *dupfixed*, those pages store the values one after another without headers
or offsets, which saves space.

## Transactions

### Copy-on-write

Suppose that a transaction modifies the record `n`:

```
 before                         after the commit

 meta 0 (txn 6) → root A        meta 0 (txn 6) → root A   previous
                  /    \        meta 1 (txn 7) → root A'  current
                 B      C                        /    \
                                                B      C'
```

1. The leaf `C` is copied to a new page, `C'`, and changed there.
2. The branch that pointed to `C` has to point to `C'`, so it is copied too,
   and so on up to the root.
3. On committing, the new pages are written and synced to disk.
4. Finally the meta page whose turn it is gets written, and synced.

The last step is what makes the change real. If the power fails before it, the
current meta page is still the previous one and nothing it points to has been
touched. There is nothing to repair.

It follows that:

- **Changing one byte writes several pages**: one per level of the table, plus
  those of the main and free page tables.
- **Each commit waits for the disk.** Grouping many changes in a transaction
  is much faster than making one for each.
- Unmodified pages, such as `B`, are shared by both versions.

### Isolation

A read transaction notes the number of the last transaction and uses its root
until it ends. It sees the database exactly as it was at that moment, whatever
happens afterwards. It takes no locks: it does not wait for the writer nor
make it wait.

Write transactions are serialized with a lock shared by all processes. There
cannot be two at once, so there are no conflicts between them, nor deadlocks
within a database.

LMDB does not protect against something more subtle: reading a record,
deciding, and writing it later in *another* transaction. Someone may have
changed it in between. This is why Lostrego compares the record again before
saving it.

### Reusing pages

After a commit, the previous versions of the pages (`A` and `C` in the
example) are no longer needed by the current state, but some reader may be
using them. LMDB records them in the free page table: the key is the number of
the transaction that freed them and the value, the list of pages.

A writer that needs pages looks there first, and takes those freed before the
oldest reader started. Only if there are none does the file grow.

The free pages are not returned to the system: **the file never shrinks**.
Copying it leaving out the free pages is the only way, and that is what
*Compact…* and the backups do.

## The lock file

It contains no data. It is a small area of shared memory with:

- the lock for writing and the one for registering readers;
- the number of the last transaction;
- the reader table: one slot of 64 bytes for each, with its process, its
  thread and the transaction it is reading.

With 126 readers it takes 8 KiB. It is rebuilt when the first process opens
the database, so it does not have to be included in backups.

If a process dies while writing, its transaction simply never happened. On
Linux the next writer recovers the lock automatically.

### Readers and the growing file

A reader prevents reusing any page freed after it started. If it stays open
for hours, everything written in those hours takes up new space.

The effect is large. In a test with 200 small writes on the same record, the
file stayed at 57 KB; repeating them with a reader open, it grew to 3 MB. When
the reader ends, the space becomes reusable, but the file keeps its size.

There are two typical causes:

- **An application that keeps a read transaction open**, by mistake or because
  it takes long. *Maintenance > Readers* tells which process it is.
- **A process that died while reading.** Its slot is left occupied. The
  *Readers* button also releases those.

For this reason Lostrego closes its transaction after reading each page and
does not keep any open while you look at the data.

## Durability

By default each commit ends when the data is on disk. Some applications give
that up in exchange for speed:

| Flag | What is risked if the system crashes |
| --- | --- |
| none | Nothing |
| `MDB_NOMETASYNC` | The last transaction may be lost; the database stays valid |
| `MDB_NOSYNC` | The last ones may be lost, and the database can be corrupted if the system reorders the writes |
| `MDB_WRITEMAP` with `MDB_MAPASYNC` | As with `MDB_NOSYNC` |

This concerns crashes of the operating system or power cuts. If only the
application dies, the system still writes what it had received. Lostrego uses
none of these flags.

LMDB trusts the disk: without checksums, it does not notice if the hardware
returns altered data. Backups remain necessary.

## Limits

| Limit | Value |
| --- | --- |
| Size of a key | 1 to 511 bytes |
| Size of a value | About 4 GiB; 511 bytes with *dupsort* |
| Simultaneous writers | 1 |
| Simultaneous readers | 126 by default, set by whoever creates the lock file |
| Open tables | The `maxdbs` of each process |
| Size of the database | The maximum size, which can be raised |

## When to use LMDB

It is a good fit for data that is read much more than it is written, by one or
several processes on the same machine: caches, indexes, directories,
configuration, or training data.

It is a poor fit for many concurrent writers, for access over a network, or
for data that needs searches by several fields, since it has no secondary
indexes. An application can maintain one by hand, as another table whose key
is the field and whose value is the main key; written in the same transaction,
both are always consistent.

## Glossary

| Term | Meaning |
| --- | --- |
| Environment | What this manual calls a database: a data file and its lock file |
| Database, sub-database, DBI | In the LMDB documentation, what this manual calls a table |
| Commit | Make the changes of a transaction permanent |
| Cursor | A position in a table, to read it in order |
| Page | Unit of storage, usually 4 KiB |
| Snapshot | The state of the database seen by a reader |
| Txnid | Number of a transaction; it increases with each commit |
