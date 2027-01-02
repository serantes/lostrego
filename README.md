# Lóstrego

*Lóstrego* is Galician for "lightning", the L in LMDB.

Graphical manager for LMDB databases, designed for databases that other
applications are using at the same time. It browses and edits records, runs
queries in a small SQL-like language, makes and restores backups, and does
maintenance. Written in Python with PySide6.

## Running it

Python 3.12 or later is required. From a copy of this repository:

```
python3 -m venv .venv
.venv/bin/pip install -e .
.venv/bin/lostrego --db-path /path/to/database
```

Options: `--db-path`, `--readonly`, `--no-readonly`, `--page-size`, `--max-dbs`,
`--refresh-seconds`, `--version`.

The [manual](src/lostrego/docs/manual.md) describes everything the program
does and how LMDB works inside. It is also in *Help > Manual* (F1).

### Application menu (Linux)

`install.sh` installs it for the current user, with its icon and menu entry. The
program is in `~/.local/opt/lostrego`, in its own virtual environment, and the
command in `~/.local/bin/lostrego`. It uses the `PySide6` and `lmdb` packages
of the distribution; `pip` downloads the ones that are missing.

```
./install.sh
```

To update, run it again. `--uninstall` removes it and `--prefix` changes
`~/.local` for another folder.

## Limitations

- LMDB allows a single writer system-wide. While another application holds a
  write transaction, the manager's writes wait, and so does anything queued
  behind them, including reads, because it uses a single worker thread.
- Do not use LMDB on network drives.
- Applications that open the database without locking (`lock=False`) are
  invisible to LMDB and to this manager. Do not compact if there are any.
- Growing the maximum size requires other applications to handle
  `MDB_MAP_RESIZED` or to reopen the database.
- In-place compaction only works on Linux/macOS and needs exclusive use.
- Backups, dumps, checks and long queries keep a read transaction open:
  while they run, the file may grow if others are writing.
- Only conditions on `key` joined with `AND`, or a choice of keys with `IN` or
  `OR`, avoid scanning the whole table.

## Development

```
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest -n 4
.venv/bin/ruff check .
```

The tests run without a display and use concurrent processes.

In Visual Studio Code, run the *Create environment* task, select the `.venv`
interpreter and press F5. There are configurations for the application, for
the application with a given database, and for the open test file.

| Path | Contents |
| --- | --- |
| `src/lostrego/core.py` | Qt-free core: tables, records, backups and maintenance |
| `src/lostrego/processes.py` | Processes that use the database |
| `src/lostrego/query_page.py` | Tab with a query and its result |
| `src/lostrego/query.py`, `expressions.py` | Query language |
| `src/lostrego/joining.py` | Joins by key |
| `src/lostrego/changes.py` | `UPDATE` and `INSERT` queries |
| `src/lostrego/formats.py` | Formats: numbers, dates, UUID, MessagePack, compression |
| `src/lostrego/plugins.py` | Plugins that add formats |
| `src/lostrego/included/` | Plugins that come with the program: index of Baloo |
| `src/lostrego/explaining.py` | `EXPLAIN` |
| `src/lostrego/highlighting.py` | Colors of the queries |
| `src/lostrego/importing.py` | Import of CSV and JSON files |
| `src/lostrego/comparing.py` | Comparison with a backup |
| `src/lostrego/completion.py`, `editor.py` | Suggestions while typing a query |
| `src/lostrego/worker.py` | Thread that runs every LMDB operation |
| `src/lostrego/widgets.py`, `dialogs.py`, `main_window.py` | Interface |
| `src/lostrego/help.py`, `src/lostrego/docs/` | Manual window and its text |
| `src/lostrego/app.py` | Command line and startup |
| `data/lostrego.desktop` | Menu entry |
| `tests/` | Tests |

## License

GPL-3.0-or-later. See [LICENSE](LICENSE).
