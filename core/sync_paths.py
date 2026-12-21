"""Store paths relative to the library directory, without probing the filesystem.

The marker is a JSON string prefix, not a URL. Its suffix uses literal names
separated by '/'. In particular, never URL-decode a path or resolve symlinks.
"""
import os
import re
from copy import deepcopy
from pathlib import PurePosixPath, PureWindowsPath

from core.i18n import tr

PREFIX = "biomanager-sync:/"
_DRIVE = re.compile(r"[a-zA-Z]:[\\/]")
# Reject ambiguous encoded delimiters, including nested escapes, without unquoting.
_UNSAFE = re.compile(r"[\\:\x00-\x1f]|%(?:25)*(?:00|2e|2f|3a|5c)", re.IGNORECASE)


def _root(folder):
    name = os.fspath(folder) if isinstance(folder, os.PathLike) else folder
    if isinstance(name, str) and "\0" not in name and not name.startswith(("//", "/\\")):
        root = PureWindowsPath(name) if _DRIVE.match(name) else PurePosixPath(name)
        if root.is_absolute() and ".." not in root.parts:
            return root
    raise ValueError(tr("请选择本机文献库的绝对目录。", "Choose an absolute local library directory."))


def _safe(parts, root):
    for part in parts:
        if not part.rstrip(" .") or _UNSAFE.search(part):
            return False
        if isinstance(root, PureWindowsPath) and (
            part.endswith((" ", ".")) or re.search(r'[<>|?*]', part) or PureWindowsPath(part).is_reserved()
        ):
            return False
    return True


def _convert(value, root, encode):
    if not isinstance(value, str):
        raise TypeError
    if value.startswith(PREFIX[:-1]):
        suffix = value[len(PREFIX):]
        parts = suffix.split("/") if suffix else []
        if not value.startswith(PREFIX) or not _safe(parts, root):
            raise ValueError(tr("文献库相对路径无效，请检查原始记录。",
                                "Invalid library-relative path. Check the original record."))
        return value if encode else str(root.joinpath(*parts))
    if not encode or not value or value.startswith(("//", "\\\\", "/\\", "\\/")):
        return value
    candidate = type(root)(value)
    if not candidate.is_relative_to(root):
        return value
    parts = candidate.parts[len(root.parts):]
    # Keep non-portable literal names and ambiguous '..' paths intact. They
    # cannot safely be reinterpreted as relative paths on another platform.
    if not _safe(parts, root):
        return value
    return PREFIX + "/".join(parts)


def _map(data, folder, *, encode):
    root = _root(folder)
    result = deepcopy(data)
    # Accept either the combined snapshot or the individual table payloads.
    # Never rewrite arbitrary strings in titles, notes, tags, task text, etc.
    try:
        favorites = result.get("favorites.json", result)
        for kind in ("folders", "files"):
            for entry in favorites.get(kind, []):
                entry["path"] = _convert(entry["path"], root, encode)
        for idea in result.get("research_ideas.json", result).get("ideas", []):
            sources = idea["sources"]
            if not isinstance(sources, (list, tuple)):
                raise TypeError
            idea["sources"] = type(sources)(_convert(s, root, encode) for s in sources)
        for project in result.get("projects", []):
            project["folder"] = _convert(project["folder"], root, encode)
            if "extra_folders" in project:
                folders = project["extra_folders"]
                if not isinstance(folders, (list, tuple)):
                    raise TypeError
                project["extra_folders"] = type(folders)(_convert(p, root, encode) for p in folders)
    except (AttributeError, KeyError, TypeError) as exc:
        raise ValueError(tr("路径记录格式有误。", "Invalid path record.")) from exc
    return result


def encode_paths(data, folder):
    """Copy data, marking only absolute paths inside this library directory."""
    return _map(data, folder, encode=True)


def decode_paths(data, folder):
    """Copy data and bind validated relative markers to this device's directory."""
    return _map(data, folder, encode=False)
