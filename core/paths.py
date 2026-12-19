"""文献库内的附件路径解析。"""
import os
import sys
from pathlib import Path, PureWindowsPath
from unicodedata import normalize


def attachment_path(root_dir, path) -> Path | None:
    """解析附件，其他系统的绝对路径需要手动重定位，不能拼到当前库目录下。"""
    text = os.fspath(path)
    if os.name == "nt":
        if text.startswith("/") and not text.startswith("//"):
            return None
    elif PureWindowsPath(text).is_absolute():
        return None

    root = Path(root_dir)
    native = root / text
    if os.sep != "\\" and "\\" in text and not PureWindowsPath(text).anchor:
        # POSIX 允许文件名包含真正的反斜杠，原名存在时优先。
        if native.is_file():
            return native
        text = text.replace("\\", "/")
        native = root / text
    # Mac 上的分解形式可能随目录一起复制到只按原始字符匹配的文件系统。
    if not text.isascii() and not native.exists():
        for form in ("NFC", "NFD"):
            variant = normalize(form, text)
            if variant != text and (root / variant).is_file():
                return root / variant
    return native


def path_key(text: str) -> str:
    """仅用于找候选，不修改数据库里的原路径或磁盘文件名。"""
    key = normalize("NFC", text.replace("\\", "/"))
    return key.casefold() if sys.platform in ("darwin", "win32") else key


class RegisteredPaths(set):
    """同一批导入共享候选索引，避免逐个文件遍历整个库。"""

    def __init__(self, paths):
        super().__init__(paths)
        self._aliases = {}
        self._dir_entries = {}
        for name in self:
            self._aliases.setdefault(path_key(name), []).append(name)

    def add(self, name):
        if name not in self:
            super().add(name)
            self._aliases.setdefault(path_key(name), []).append(name)

    def _distinct_entries(self, saved, target):
        # 同一个文件的两种拼写可能只是系统显示差异，也可能是两个目录项（例如硬链接）。
        for a, b, parent in zip(saved.parts[::-1], target.parts[::-1], target.parents):
            if a == b:
                continue
            if parent not in self._dir_entries:
                self._dir_entries[parent] = set(os.listdir(parent))
            if {a, b} <= self._dir_entries[parent]:
                return True
        return False

    def match(self, root_dir, relative):
        if relative in self:
            return relative
        candidates = self._aliases.get(path_key(relative))
        if not candidates:
            return relative
        target = Path(root_dir) / relative
        matches = []
        for name in candidates:
            saved = attachment_path(root_dir, name)
            if saved is None:
                continue
            if str(saved) == str(target) or (not target.exists() and not saved.exists()):
                matches.append(name)
                continue
            # 归一化后相同也可能是两个独立文件，尤其在区分大小写的磁盘上。
            if len(saved.parts) != len(target.parts) or not saved.is_file() or not target.is_file():
                continue
            if saved.samefile(target) and not self._distinct_entries(saved, target):
                matches.append(name)
        if len(matches) > 1:
            raise ValueError("多个旧附件路径对应同一文件，请先在文献库检查中核对。")
        return matches[0] if matches else relative
