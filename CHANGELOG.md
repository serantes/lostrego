# Changelog

## 0.4.0

- Plugins add formats for the data of other applications. They are Python files
  in `~/.local/share/iserantes/lostrego/plugins`, and only those chosen in
  *Settings* are run. A table keeps its format if the plugin is missing.
- A plugin for the index of Baloo, the file search of KDE, comes with the
  program, and has to be chosen in *Settings*: `baloo` shows the type, the tags,
  the rating and the words of a file, `idfilename` its folder and its name,
  `mtime/ctime` its dates, and `idtree` how many files a folder has, and which.
  They are only for reading.
- Editing a record warns before changing the type of the key, of the value or of
  a field inside a document, such as a number that would be saved as text. So
  do `UPDATE` and *Import…*, telling in how many records, and overwriting a
  record.
- If a column named with `AS` is a JSON value, its fields can be reached from
  that name: `home.city`. The query editor suggests them.
- A query that uses fields of the values, such as `value.name`, warns if none of
  the values read is a document, usually because the table has another format.
- *View…*, in the results of a query, shows the keys and the values in any
  format, chosen in the context menu of each field.
- *Copy WHERE condition*, in the context menu of the fields of *View…* and of
  the form of a record, copies the condition that finds that value in a query.
- The characters that are not seen, such as a final `00`, are shown in the
  tables with a symbol, `␀`.
- The Tab key writes two spaces in the queries, not a tab.
- Fixed: with a large font, the texts of the settings window were cut.
- Fixed: the program could crash on quitting, and so could the tests when the
  package is built.

## 0.3.0

- The tests pass without fonts installed, as when the package is built. The
  application does not change.
- `ORDER BY` accepts several criteria, each with `ASC` or `DESC`, and `NULLS
  FIRST` or `NULLS LAST`.
- `AS` names the columns, with spaces if in double quotes.
- Queries can use `DISTINCT`, `GROUP BY`, `HAVING`, `COUNT`, `SUM`, `AVG`,
  `MIN`, `MAX`, `GROUP_CONCAT`, calculations, `CASE`, `CAST` and functions for
  texts, numbers and dates, `SPLIT` among them. Conditions can compare two fields.
- Queries can be saved with a name, edited, renamed and deleted (Ctrl+S).
- *Last queries* has a button to remove them all, and a setting, off by
  default, to clear them on exit.
- Databases are opened read-only by default. It can be changed in *Settings >
  Settings*, in the toolbar or with `--no-readonly`.
- A setting, off by default, opens at startup the database that was open on
  exit.
- In read-only mode the *Actions* of a table allow querying and dumping it, and
  `DELETE` is rejected before asking for confirmation.
- In read-only mode the *Edit…* button of the *Data* tab is *View…* and shows
  the record without letting you change it.
- The query editor suggests tables, keywords and the fields inside the JSON
  values, following the path (Ctrl+Space).
- The settings are stored in `~/.config/iserantes/lostrego/`. To keep the
  existing ones, move `~/.config/lostrego/Lostrego.conf` there.
- `install.sh` installs the program in `~/.local/opt/lostrego`, in its own
  virtual environment, and removes the copy in `~/.local/share/lostrego`.
- Queries and filters on JSON or text values are several times faster.
- `key IN (...)`, or several `key =` joined with `OR`, go straight to those
  keys, and `COUNT(*)` without `WHERE` reads no records.
- `ORDER BY key` with `LIMIT` only reads the records it needs, and queries do
  not copy the large values they do not use.
- Several queries can be open in tabs, each with its own result. The tabs are
  remembered on quitting.
- The queries of the lists are put in the editor with a double click, not with
  a single one, and it asks before replacing another query.
- *Readers* shows the program, the user, the access and the command of every
  process that has the database open, how long it has been reading and which
  one keeps the oldest version.
- `JOIN` and `LEFT JOIN` add the records of other tables, searched by key.
- `EXPLAIN`, before any query, tells which keys it would read and whether it
  would have to sort, without running it.
- The queries are shown with colors for keywords, functions, fields, texts,
  numbers and comments.
- *Compare with a backup…*, in the *Database* menu, shows the records added,
  removed and changed since a backup or a dump.
- The key filter works with every format, numbers and dates included: a copied
  key can be pasted in it.
- The automatic refresh does not read the whole `@main` every time, which was
  slow with many records in it.
- *Go to key…* (Ctrl+G) and buttons for the first and last page in the *Data*
  tab.
- New formats for keys and values: integers with sign, floating point numbers,
  Unix dates, UUID, MessagePack, and text or JSON compressed with zlib, gzip or
  Zstandard.
- *Import…*, in the *Actions* of a table, adds the records of a CSV or JSON
  file.
- `UPDATE` changes values, or fields inside JSON ones, after showing how many
  records change and the first of them. `INSERT` adds records.
- The formats chosen for each table are remembered, for the recent databases.
- Fixed: on creating, renaming or duplicating a table, the *Data* tab kept the
  formats of the previous one, unlike the queries.
- The size of the window and of its panels is remembered.
- The records and the results of queries have a context menu to copy keys,
  values and rows, also as JSON. Ctrl+C with several rows copies them all.
- Backups, dumps, checks and slow filters can be cancelled, with a button in
  the status bar.
- The window stays responsive while a page with large values, or the result of
  a query, is prepared.
- Fixed: the record form changed non-breaking spaces and the U+2028 and U+2029
  separators, even if the value was not touched.
- Fixed: editing a text with `\r\n` line endings changed them all to `\n`.
- Fixed: a failed export destroyed the existing file, and exporting to JSON
  lost the columns with a repeated name, which now get a number.
- Fixed: a JSON value nested too deeply left the window disabled.
- Fixed: if another program replaced the data file, the old one was still
  shown, and changes were written to it and lost.
- Fixed: Ctrl+C copied the text of a cell cut to 300 characters.
- Fixed: on opening a database with another one open, `@main` was shown instead
  of the first table.
- Fixed: the list of tables scrolled back on every automatic refresh.
- Fixed: tooltips showed as formatted text the values that look like HTML.
- Fixed: conditions confused integers above 2^53 stored as text.
- Backups and compacted files are flushed to disk before they take their final
  name.
- Fixed: the key prefix filter missed records in *reverse_key* tables.
- Fixed: restoring to a new path a dump that did not fit in its declared
  maximum size offered to grow the open database.

## 0.2.0

- The *Data* tab can also be filtered by a text contained in the value.
- The record form can show the value as indented JSON, read-only, with the
  `json formatted` format.
- *View…*, or a double click, shows the fields of a row in a query result,
  read-only.
- The *Query* tab lists the last queries run, to use them again or remove them.

## 0.1.0

- First version as a Python package, based on the prototype.
- The Open button lists the recently opened databases. How many are remembered
  is set in *Settings > Settings* (15 by default).
- F9 runs the query, as well as Ctrl+Enter. Shortcuts can be changed in
  *Settings > Keyboard shortcuts*.
- Queries accept SQL comments: `--` and `/* */`.
- `DELETE FROM table` without `WHERE` empties the table, after confirming.
- Menus: *File*, *Database*, *Settings* and *Help*.
- *Help* menu with the manual (F1), the query syntax and *About*.
- The window title shows the version.
