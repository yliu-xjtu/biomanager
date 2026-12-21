"""Store the optional tabs together in the selected library, without copying linked files."""
import json
import sqlite3
from contextlib import contextmanager
from copy import deepcopy
from pathlib import Path

from core.i18n import tr
from core.sync_paths import decode_paths, encode_paths
from db.maintenance import (
    library_file,
    maintenance_transaction,
    read_snapshot,
    safety_backup,
)

_SCHEMA = """CREATE TABLE advanced_data (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    payload TEXT NOT NULL
)"""


class _Conflict(ValueError):
    pass


@contextmanager
def _errors():
    try:
        yield
    except _Conflict:
        raise
    except (OSError, sqlite3.Error) as exc:
        raise OSError(tr("无法读写高级功能数据，请检查文献库权限、可用空间及占用情况。",
                         "Cannot access advanced features. Check library permissions, free space and locks.")) from exc
    except (ValueError, TypeError, KeyError, RecursionError) as exc:
        raise ValueError(tr("高级功能数据或文献库结构无效，已保留原数据。请检查文献库或备份。",
                            "Invalid advanced data or library structure. Check the library or backup. "
                            "Your original data was preserved.")) from exc


def _generation(conn):
    # Restoring in place increments schema_version even when the file ID is unchanged.
    # First use of optional tables is expected and must not invalidate another open tab.
    version = conn.execute("PRAGMA schema_version").fetchone()[0]
    optional = conn.execute("""SELECT count(*) FROM sqlite_master WHERE type = 'table'
        AND name IN ('advanced_data', 'research_projects', 'project_tasks', 'project_short_names')""").fetchone()[0]
    return version - optional


def _read(conn, folder):
    from core.advanced_backup import _FILES, _FORMAT, _unique, _validate

    schema = conn.execute("SELECT sql FROM sqlite_master WHERE lower(name) = 'advanced_data'").fetchall()
    if not schema:
        return None, {"format": _FORMAT, **deepcopy(_FILES)}
    if len(schema) != 1 or schema[0][0] != _SCHEMA:
        raise ValueError
    rows = conn.execute("SELECT id, payload FROM advanced_data LIMIT 2").fetchall()
    if len(rows) != 1 or rows[0][0] != 1 or not isinstance(rows[0][1], str):
        raise ValueError
    stored = json.loads(rows[0][1], object_pairs_hook=_unique)
    return stored, _validate(decode_paths(stored, folder))


def validate_staged(conn, folder):
    """The staging directory is temporary. Check links as they would appear after restore."""
    with _errors():
        _read(conn, folder)


class AdvancedStore:
    def __init__(self, db):
        self.db = db
        with _errors():
            self.library = library_file(db)
            self._restores = getattr(db, "_restore_count", 0)
            with read_snapshot(db) as conn:
                self._version = _generation(conn)
                self._check_library(conn)

    def _check_library(self, conn):
        if (library_file(self.db) != self.library or _generation(conn) != self._version
                or getattr(self.db, "_restore_count", 0) != self._restores):
            raise _Conflict(tr("文献库已切换或恢复，请重新打开文献库再试。",
                               "The library changed or was restored. Reopen it and try again."))

    def _snapshot(self):
        with _errors(), read_snapshot(self.db) as conn:
            self._check_library(conn)
            result = _read(conn, self.library.path.parent)
            self._check_library(conn)
            return result

    def initialized(self) -> bool:
        """Clearing all records does not make a migrated library look new."""
        return self._snapshot()[0] is not None

    def snapshot(self) -> dict:
        return self._snapshot()[1]

    def save(self, name, data, *, expected):
        """Compare just the edited section, preserving the latest values of all other tabs."""
        from core.advanced_backup import _FILES

        if not isinstance(name, str) or name not in _FILES:
            raise ValueError(tr("未知的高级功能。", "Unknown advanced feature."))
        self._write(name, data, expected)

    def replace(self, data, *, expected) -> Path:
        """Migrate or restore a complete decoded snapshot after backing up the whole database."""
        return self._write(None, data, expected)

    def _write(self, name, data, expected):
        from core.advanced_backup import _validate

        with _errors(), maintenance_transaction(self.db) as conn:
            self._check_library(conn)
            original, current = _read(conn, self.library.path.parent)
            previous = current if name is None else current[name]
            if previous != expected:
                raise _Conflict(tr("高级功能数据已在其他窗口更改，请刷新后重试。",
                                   "Another window changed the advanced data. Refresh and try again."))
            if name is not None and previous == data:
                return None
            if conn.execute("""SELECT 1 FROM sqlite_master m, pragma_foreign_key_list(m.name) f
                WHERE m.type = 'table' AND lower(f."table") = 'advanced_data' LIMIT 1""").fetchone():
                raise ValueError
            updated = data if name is None else {**current, name: data}
            stored = encode_paths(_validate(updated), self.library.path.parent)
            if original is not None and name is not None:
                # An absolute link from another device might now happen to sit inside
                # this library folder. Do not rebase untouched tabs during a local edit.
                stored = {**original, name: stored[name]}
            payload = json.dumps(stored, ensure_ascii=False, allow_nan=False)
            backup = safety_backup(self.db, "advanced") if name is None else None
            self._check_library(conn)
            if original is not None:
                conn.execute("UPDATE advanced_data SET payload = ? WHERE id = 1", (payload,))
            else:
                conn.execute(_SCHEMA)
                conn.execute("INSERT INTO advanced_data (id, payload) VALUES (1, ?)", (payload,))
            return backup
