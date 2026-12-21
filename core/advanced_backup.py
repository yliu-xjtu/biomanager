"""Portable JSON backups and access to the optional tabs from pre-library versions."""
import json
from contextlib import ExitStack, contextmanager
from copy import deepcopy
from datetime import datetime
from pathlib import Path
from stat import S_ISREG
from tempfile import TemporaryDirectory
from uuid import uuid4

from PySide6.QtCore import QLockFile

from core import settings
from core.directions import parse_directions
from core.favorites import parse_favorites
from core.i18n import tr
from core.ideas import parse_ideas

_FORMAT = "BioManager/advanced/1"
# Never discover files in the settings folder, or take filenames from the backup.
_FILES = {
    "favorites.json": {},
    "research_directions.json": {"directions": []},
    "research_ideas.json": {"ideas": []},
}


def _unique(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError
    return result


def _read(path):
    if not S_ISREG(path.lstat().st_mode):
        raise ValueError(tr(f"请选择普通文件。\n{path}", f"Expected a regular file.\n{path}"))
    try:
        with path.open(encoding="utf-8-sig") as stream:
            return json.load(stream, object_pairs_hook=_unique)
    except (ValueError, RecursionError) as exc:
        raise ValueError(tr(f"无法读取 JSON 文件。\n{path}", f"Could not read JSON file.\n{path}")) from exc


def _validate(data, *, origins=None):
    if (not isinstance(data, dict) or set(data) != {"format", *_FILES}
            or data["format"] != _FORMAT):
        raise ValueError(tr("请选择完整的高级功能备份。", "Choose a complete advanced features backup."))
    try:
        favorites = data["favorites.json"]
        if not isinstance(favorites, dict) or favorites.keys() - {"folders", "files"}:
            raise ValueError
        for kind in ("folders", "files"):
            parse_favorites(favorites, kind, origins=origins)
        parse_directions(data["research_directions.json"])
        parse_ideas(data["research_ideas.json"])
        # JSON can contain lone surrogates which the UTF-8 stores cannot write.
        json.dumps(data, ensure_ascii=False).encode()
    except (ValueError, TypeError, RecursionError) as exc:
        raise ValueError(tr("常用项、研究方向或研究想法数据无效。请检查文件。",
                            "Invalid favorites, research groups or ideas. Check the file.")) from exc
    return data


@contextmanager
def _locked():
    root = settings.config_dir()
    root.mkdir(mode=0o700, parents=True, exist_ok=True)
    with ExitStack() as stack:
        for name in _FILES:
            lock = QLockFile(str(root / name) + ".lock")
            if not lock.tryLock(100):
                raise ValueError(tr("正在保存或目录不可写，请稍后重试。",
                                    "The folder is busy or read-only. Try again later."))
            stack.callback(lock.unlock)
        yield root


def _current(root):
    data = {"format": _FORMAT}
    for name, empty in _FILES.items():
        try:
            data[name] = _read(root / name)
        except FileNotFoundError:
            data[name] = deepcopy(empty)
    return _validate(data)


def has_records(data):
    """A research group without students also counts, even when its tab is hidden."""
    favorites = data["favorites.json"]
    return bool(favorites.get("folders") or favorites.get("files")
                or data["research_directions.json"]["directions"] or data["research_ideas.json"]["ideas"])


def snapshot():
    """Only read the original machine-local data during explicit migration or legacy use."""
    with _locked() as root:
        return _current(root)


def read_backup(path):
    return _validate(_read(Path(path)))


def export_backup(path, *, store=None):
    path = Path(path)
    if path.suffix.lower() != ".json" or path.parent.resolve().is_relative_to(settings.config_dir().resolve()):
        raise ValueError(tr("请在配置目录外另存为 .json 文件。", "Choose a .json file outside the settings folder."))
    # Never fall back to another source if reading the active library fails.
    data = _validate(store.snapshot()) if store is not None else snapshot()
    try:
        settings._write_file(path, data, migrate=True)
    except FileExistsError as exc:
        raise ValueError(tr("文件已存在，请换一个文件名。", "The file already exists. Choose a new name.")) from exc
    return data


def restore_backup(data, *, expected):
    """Restore exactly the previewed values. Return a separate, restorable undo snapshot."""
    _validate(data)
    with _locked() as root:
        current = _current(root)
        if current != expected:
            raise ValueError(tr("预览后本机数据已变更，请重新选择备份。", "Local data changed. Preview the backup again."))
        folder = root / "backups"
        if folder.is_symlink():
            raise ValueError(tr("备份目录不能是符号链接。", "The backup folder cannot be a symbolic link."))
        undo = folder / f"advanced-{datetime.now():%Y%m%d-%H%M%S}-{uuid4().hex[:8]}.json"
        settings._write_file(undo, current, migrate=True)
        # Stage both sides before replacing any live file. Rollback needs no
        # additional writes, even if the volume fills up during installation.
        with TemporaryDirectory(dir=root) as temp:
            stage = Path(temp)
            changed = [name for name in _FILES if current[name] != data[name]]
            for name in changed:
                settings._write_file(stage / name, data[name])
                if (root / name).exists():
                    (stage / ("old-" + name)).hardlink_to(root / name)
            installed = []
            try:
                for name in changed:
                    (stage / name).replace(root / name)
                    installed.append(name)
            except OSError as exc:
                for name in reversed(installed):
                    original = stage / ("old-" + name)
                    try:
                        if original.exists():
                            original.replace(root / name)
                        else:
                            (root / name).unlink()
                    except OSError as rollback_error:
                        raise OSError(tr(f"回滚未完成。请从此备份恢复：\n{undo}",
                                         f"Rollback incomplete. Restore this backup:\n{undo}")) from rollback_error
                raise OSError(tr(f"恢复失败，已保留原数据。恢复前备份：\n{undo}",
                                 f"Restore failed. Original data preserved. Safety copy:\n{undo}")) from exc
        return undo
