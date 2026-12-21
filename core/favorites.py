"""常用文件夹和文件。所有操作仅修改快捷项，不移动或删除原件。"""
import ntpath
import os
import sys
from dataclasses import asdict, dataclass, replace
from pathlib import Path, PurePosixPath, PureWindowsPath
from unicodedata import normalize
from uuid import uuid4

from PySide6.QtCore import QLockFile

from core import settings

_NAME = "favorites.json"


@dataclass(frozen=True)
class Entry:
    id: str
    name: str
    path: str
    group: str


def _label(value, *, empty=False):
    if not isinstance(value, str) or (not empty and not value.strip()) or any(c in value for c in "\0\r\n"):
        raise ValueError("请填写有效的名称或分组，不能包含换行。")
    return value.strip()


def stored_path(value):
    """Parse saved paths lexically, never resolving them against this machine."""
    if not isinstance(value, str) or "\0" in value or value.startswith(("//", "/\\")):
        return None
    if value.startswith("/"):
        return PurePosixPath(value)
    # Only drive-qualified Windows paths. UNC, device and drive-relative paths are not local.
    if len(value) >= 3 and value[0].isascii() and value[0].isalpha() and value[1] == ":" and value[2] in "\\/":
        return PureWindowsPath(value)
    return None


def local_path(value):
    return isinstance(stored_path(value), PureWindowsPath if os.name == "nt" else PurePosixPath)


def _key(path):
    # 不调用 resolve 或 realpath。软链接本身是用户选定的快捷项。
    parsed = stored_path(os.fspath(path))
    if parsed is None:
        raise ValueError("请选择有效的绝对路径。")
    if isinstance(parsed, PureWindowsPath):
        return ntpath.normcase(str(parsed))
    value = str(parsed)
    return normalize("NFC", value).casefold() if sys.platform == "darwin" else value


def _absolute(value):
    if isinstance(value, os.PathLike):
        value = os.fspath(value)
    if not local_path(value):
        raise ValueError("请选择有效的绝对路径。")
    return str(Path(value))


def _many(values):
    return (values,) if isinstance(values, (str, os.PathLike)) else values


def parse_favorites(data, kind, *, origins=None):
    rows = data.get(kind, [])
    if not isinstance(rows, list):
        raise TypeError
    entries = [Entry(**row) for row in rows]
    ids, paths = set(), {}
    for item in entries:
        _label(item.id)
        _label(item.name)
        _label(item.group, empty=True)
        key = _key(item.path)
        # Previously distinct absolute and library-relative links can coincide
        # after a move. Only an existing pair with both proven origins is valid.
        origin = origins.get((kind, item.id, item.path)) if origins else None
        if item.id in ids:
            raise ValueError
        if key in paths and (origin is None or None in paths[key] or origin in paths[key]):
            raise ValueError
        ids.add(item.id)
        paths.setdefault(key, set()).add(origin)
    return entries


class Favorites:
    def __init__(self, kind, db=None):
        if kind not in ("folders", "files"):
            raise ValueError("未知的常用项类型。")
        self.kind = kind
        self.db = db
        self._store = None
        if db is not None:
            from db.advanced import AdvancedStore
            self._store = AdvancedStore(db)
        else:
            self._path = settings.config_dir() / _NAME
        self.reload()

    @property
    def entries(self):
        return list(self._entries)

    def matching_ids(self, paths):
        """用与添加时相同的路径规则，定位已经保存的快捷项。"""
        from core.folder_mapping import folder_map
        mapper = folder_map(self.db)
        keys = {_key(p) for p in paths if isinstance(p, (str, os.PathLike)) and local_path(os.fspath(p))}
        return {entry.id for entry in self._entries if _key(mapper.local(entry.path)) in keys}

    def _read(self):
        if self._store is not None:
            data = self._store.snapshot()[_NAME]
            # AdvancedStore has already validated the entries against their stored paths.
            return data, [Entry(**row) for row in data.get(self.kind, [])]
        if self._path.is_symlink():
            raise ValueError("常用项配置文件是符号链接，请检查配置目录。")
        try:
            data = settings._read_file(self._path)
            return data, parse_favorites(data, self.kind)
        except FileNotFoundError:
            return {}, []
        except (ValueError, TypeError, RecursionError) as exc:
            raise ValueError("常用项配置损坏，请先检查配置目录中的 favorites.json。原文件已保留。") from exc
        except OSError as exc:
            raise OSError("无法读取常用项，请检查配置目录的访问权限。") from exc

    def reload(self):
        self._entries = self._read()[1]

    def _save(self, entries):
        if entries == self._entries:
            return
        if self._store is not None:
            self._commit(entries)
            return
        try:
            self._path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            lock = QLockFile(str(self._path) + ".lock")
            if not lock.tryLock(100):
                raise ValueError("常用项正在保存或目录不可写，请稍后重试。")
            try:
                self._commit(entries)
            finally:
                lock.unlock()
        except OSError as exc:
            raise OSError("无法保存常用项，请检查配置目录的权限和可用空间。") from exc

    def _commit(self, entries):
        # 保留另一类快捷项。若读取后又发生变化，由数据库在事务中二次核对。
        expected, current = self._read()
        if current != self._entries:
            raise ValueError("常用项已在其他窗口修改，请刷新后重试。")
        data = {**expected, self.kind: [asdict(entry) for entry in entries]}
        if self._store is not None:
            self._store.save(_NAME, data, expected=expected)
        else:
            settings._write_file(self._path, data)
        self._entries = entries

    def _check(self, path):
        target = Path(path)
        if self.kind == "folders":
            if not target.is_dir():
                raise ValueError("请选择现有的文件夹。")
        elif not target.is_file():
            raise ValueError("请选择现有的文件。")

    def add(self, paths, group=""):
        from core.folder_mapping import folder_map
        mapper = folder_map(self.db)
        group = _label(group, empty=True)
        added, duplicates, invalid = [], 0, 0
        known = {_key(mapper.local(e.path)) for e in self._entries}
        saved = {_key(e.path) for e in self._entries}
        for value in _many(paths):
            try:
                path = _absolute(value)
                self._check(path)
                name = _label(Path(path).name or path)
            except (ValueError, OSError, TypeError):
                invalid += 1
                continue
            shared = mapper.shared(path)
            key = _key(mapper.local(shared))
            if key in known or _key(shared) in saved:
                duplicates += 1
                continue
            known.add(key)
            saved.add(_key(shared))
            added.append(Entry(uuid4().hex, name, shared, group))
        self._save(self._entries + added)
        return added, duplicates, invalid

    def _indices(self, ids):
        wanted = set(_many(ids))
        indices = [i for i, e in enumerate(self._entries) if e.id in wanted]
        if len(wanted) != len(indices):
            raise ValueError("常用项已不存在，请刷新后重新选择。")
        return indices

    def edit(self, id, *, name, path, group):
        from core.folder_mapping import folder_map
        index, = self._indices([id])
        entries = self.entries
        mapper = folder_map(self.db)
        if path == entries[index].path or path == mapper.local(entries[index].path):
            path = entries[index].path
        else:
            path = _absolute(path)
            self._check(path)
            path = mapper.shared(path)
            if any(e.id != id and (_key(e.path) == _key(path) or
                    _key(mapper.local(e.path)) == _key(mapper.local(path))) for e in entries):
                raise ValueError("该路径已在常用项中。")
        entries[index] = Entry(id, _label(name), path, _label(group, empty=True))
        self._save(entries)

    def remove(self, ids):
        indices = set(self._indices(ids))
        self._save([e for i, e in enumerate(self._entries) if i not in indices])

    def move(self, id, offset):
        if type(offset) is not int or offset not in (-1, 1):
            raise ValueError("每次只能上移或下移一项。")
        index, = self._indices([id])
        target = index + offset
        entries = self.entries
        if 0 <= target < len(entries):
            entries[index], entries[target] = entries[target], entries[index]
            self._save(entries)

    def regroup(self, ids, group):
        group = _label(group, empty=True)
        entries = self.entries
        for i in self._indices(ids):
            entries[i] = replace(entries[i], group=group)
        self._save(entries)
