"""Named folder locations travel with the library. Profile selection stays on the device."""
import json
from dataclasses import dataclass
from uuid import uuid4

from core.favorites import stored_path
from core.i18n import tr
from db.maintenance import maintenance_transaction, read_snapshot

_SCHEMA = """CREATE TABLE folder_profiles (
    id TEXT PRIMARY KEY NOT NULL,
    name TEXT NOT NULL UNIQUE,
    pairs TEXT NOT NULL
)"""


@dataclass(frozen=True)
class FolderProfile:
    id: str
    name: str
    pairs: tuple[tuple[str, str], ...] = ()


def _name(value):
    if not isinstance(value, str) or not value.strip() or not value.isprintable():
        raise ValueError(tr("请输入有效的目录配置名称。", "Enter a valid folder profile name."))
    return value.strip()


def _pairs(values):
    if not isinstance(values, (list, tuple)) or not all(
        isinstance(pair, (list, tuple)) and len(pair) == 2 for pair in values
    ):
        raise ValueError(tr("每条记录应包含两个目录。", "Each mapping needs two paths."))
    result = []
    for pair in values:
        for raw in pair:
            path = stored_path(raw)
            if not path or len(path.parts) < 2 or ".." in path.parts or not raw.isprintable():
                raise ValueError(tr("请提供有效的绝对路径，不能使用磁盘根目录。",
                                    "Choose a valid absolute path below the drive root."))
        # Keep the original spelling and separators, even on another operating system.
        result.append(tuple(pair))
    return tuple(result)


def _read(conn):
    table = conn.execute("SELECT sql FROM sqlite_master WHERE lower(name)='folder_profiles'").fetchall()
    if not table:
        return None
    if len(table) != 1 or table[0][0] != _SCHEMA:
        raise ValueError(tr("目录配置表结构不兼容。", "Incompatible folder profile table."))
    result = []
    for key, name, raw in conn.execute("SELECT id, name, pairs FROM folder_profiles ORDER BY rowid"):
        try:
            if not isinstance(key, str) or not key or _name(name) != name or not isinstance(raw, str):
                raise ValueError
            result.append(FolderProfile(key, name, _pairs(json.loads(raw))))
        except (ValueError, RecursionError) as exc:
            raise ValueError(tr("目录配置记录无效，已保留原数据。",
                                "Invalid folder profile. Existing data was kept.")) from exc
    return tuple(result)


def profiles(db) -> tuple[FolderProfile, ...]:
    with read_snapshot(db) as conn:
        return _read(conn) or ()


def _check_original(conn, current, original):
    if not current or original not in current:
        raise ValueError(tr("目录配置已变更或删除，请重新打开设置。",
                            "This profile has changed or was removed. Reopen settings."))
    # The shared transaction guard rejects triggers. Also block custom cascades.
    if conn.execute("""SELECT 1 FROM sqlite_master m, pragma_foreign_key_list(m.name) f
            WHERE m.type='table' AND lower(f."table")='folder_profiles' LIMIT 1""").fetchone():
        raise ValueError(tr("目录配置存在自定义关联，无法安全修改或删除。",
                            "Custom references prevent safe changes to this folder profile."))


def save_profile(db, name, pairs, *, original=None) -> FolderProfile:
    name, pairs = _name(name), _pairs(pairs)
    if name.casefold() in {"原始路径", "original paths"}:
        raise ValueError(tr("该名称已用于原始路径，请换一个配置名称。", "That name is reserved for original paths. Choose another."))
    with maintenance_transaction(db) as conn:
        current = _read(conn)
        if original is not None:
            _check_original(conn, current, original)
        if any(p != original and p.name.casefold() == name.casefold() for p in current or ()):
            raise ValueError(tr("已有同名目录配置。", "A folder profile with this name already exists."))
        if current is None:
            conn.execute(_SCHEMA)
        profile = FolderProfile(original.id if original else uuid4().hex, name, pairs)
        values = (name, json.dumps(pairs, ensure_ascii=False), profile.id)
        if original is None:
            conn.execute("INSERT INTO folder_profiles (name, pairs, id) VALUES (?, ?, ?)", values)
        elif original != profile:
            conn.execute("UPDATE folder_profiles SET name=?, pairs=? WHERE id=?", values)
    return profile


def delete_profile(db, original) -> None:
    with maintenance_transaction(db) as conn:
        _check_original(conn, _read(conn), original)
        conn.execute("DELETE FROM folder_profiles WHERE id=?", (original.id,))
