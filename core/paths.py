"""文献库内的附件路径解析。"""
import os
from pathlib import Path, PureWindowsPath


def attachment_path(root_dir, path) -> Path:
    """兼容 Windows 旧库中的相对路径，优先保留本机确实存在的同名文件。"""
    native = Path(root_dir) / path
    if os.sep != "\\" and "\\" in str(path) and not PureWindowsPath(path).anchor:
        if not os.path.isfile(native):
            return Path(root_dir) / str(path).replace("\\", "/")
    return native
