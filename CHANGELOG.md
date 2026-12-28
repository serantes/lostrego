# Changelog

## Unreleased

- The settings are stored in `~/.config/iserantes/lostrego/`. To keep the
  existing ones, move `~/.config/lostrego/Lostrego.conf` there.
- `install.sh` installs the program in `~/.local/opt/lostrego`, in its own
  virtual environment, and removes the copy in `~/.local/share/lostrego`.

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
