"""The shared library holds named folder profiles. Each device selects its own."""
import hashlib
import logging
import os
import sqlite3
import sys
from dataclasses import dataclass
from pathlib import Path, PurePath

from core import settings
from core.favorites import stored_path
from core.i18n import tr
from core.sync_paths import _safe
from db.folder_profiles import FolderProfile, profiles, save_profile


def _root(value):
    path = stored_path(value)
    if path is None or len(path.parts) < 2 or not _safe(path.parts[1:], path):
        raise ValueError(tr("请选择完整的目录路径，不能使用整个磁盘或相对路径。",
                            "Choose an absolute folder, not a drive root or relative path."))
    return path


@dataclass(frozen=True)
class FolderMap:
    library_dir: PurePath | None = None
    pairs: tuple[tuple[PurePath, PurePath], ...] = ()
    profile: FolderProfile | None = None

    @classmethod
    def build(cls, library_dir, pairs, profile=None):
        root = stored_path(os.fspath(library_dir))
        rules = []
        for pair in pairs:
            if not isinstance(pair, (list, tuple)) or len(pair) != 2:
                raise ValueError
            source, target = map(_root, pair)
            if any(source == a or target == b for a, b in rules):
                raise ValueError(tr("该目录已有对应关系，请修改原有设置。", "This folder is already mapped. Edit the existing mapping."))
            rules.append((source, target))
        # A child may stay in its original location while the parent moves elsewhere.
        mapped = [(a, b) for a, b in rules if a != b]
        if any(a.is_relative_to(b) or b.is_relative_to(a) for a, _ in mapped for _, b in mapped):
            raise ValueError(tr("原目录与目标目录不能互相包含。", "Original and destination folders must not overlap."))
        return cls(root, tuple(rules), profile)

    def _translate(self, value, reverse):
        path = stored_path(value)
        if not self.pairs or path is None:
            return value
        # Match whole components, including the drive. A more specific rule wins.
        key = int(reverse)
        rule = max((p for p in self.pairs if path.is_relative_to(p[key])),
                   key=lambda p: len(p[key].parts), default=None)
        if not rule:
            return value
        start, end = rule[key], rule[1 - key]
        suffix = path.parts[len(start.parts):]
        if not _safe(suffix, start) or not _safe(suffix, end):
            return value
        return str(end.joinpath(*suffix))

    def local(self, value):
        """Resolve for display and explicit user actions, without probing the disk."""
        return self._translate(value, False)

    def shared(self, value):
        """Only translate new links when they round-trip to the selected local path."""
        result = self._translate(value, True)
        if stored_path(self.local(result)) == stored_path(value):
            return result
        if stored_path(self.local(value)) == stored_path(value):
            return value
        raise ValueError(tr(
            "当前配置会把所选路径指向别处。请在「设置 → 目录配置」中为这个子目录单独指定原位置，或切换配置。",
            "This profile would open a different location. In Settings → Folder profiles, map this subfolder "
            "to its original location or switch profiles."))


def _config(db):
    path = os.path.normcase(os.path.abspath(db.db_path))
    digest = hashlib.sha256(os.fsencode(path)).hexdigest()
    return settings.config_dir() / f"folder-mappings-{digest}.json"


def read_mappings(db, choices=None):
    root = Path(db.db_path).absolute().parent
    try:
        data = settings._read_file(_config(db))
    except FileNotFoundError:
        return FolderMap(root)
    if set(data) != {"profile_id"} or not isinstance(data["profile_id"], str):
        raise ValueError
    if data["profile_id"]:
        for item in profiles(db) if choices is None else choices:
            if item.id == data["profile_id"]:
                return FolderMap.build(root, item.pairs, item)
    return FolderMap(root)


def select_profile(db, key):
    """Switch on this computer without writing to the shared .db."""
    root = Path(db.db_path).absolute().parent
    current = FolderMap(root)
    if key:
        item = next((p for p in profiles(db) if p.id == key), None)
        if not item:
            raise ValueError(tr("目录配置已删除，请重新选择。", "This profile was removed. Select another one."))
        current = FolderMap.build(root, item.pairs, item)
    settings._write_file(_config(db), {"profile_id": key})
    return current


def folder_map(db):
    if db is not None:
        try:
            return read_mappings(db)
        except (OSError, ValueError, RecursionError, sqlite3.Error):
            logging.getLogger(__name__).warning("Cannot load local folder mappings")
    return FolderMap()


def new_profile_name(db):
    base = "Mac" if sys.platform == "darwin" else ("Windows" if os.name == "nt" else "Linux")
    names = {p.name.casefold() for p in profiles(db)}
    name = base
    index = 1
    while name.casefold() in names:
        index += 1
        name = f"{base} {index}"
    return name


def save_mappings(db, pairs, *, expected=None):
    current = read_mappings(db)
    if expected is not None and current != expected:
        raise ValueError(tr("目录对应关系已变化，请重新打开设置。", "Mappings have changed. Reopen settings."))
    updated = FolderMap.build(current.library_dir, pairs)
    if updated.pairs == current.pairs:
        return current
    name = current.profile.name if current.profile else new_profile_name(db)
    values = tuple((str(a), str(b)) for a, b in updated.pairs)
    saved = save_profile(db, name, values, original=current.profile)
    if not current.profile:
        return select_profile(db, saved.id)
    return FolderMap(current.library_dir, updated.pairs, saved)
