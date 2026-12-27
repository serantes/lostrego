# Changelog

## Unreleased

- The *Data* tab can also be filtered by a text contained in the value.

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
