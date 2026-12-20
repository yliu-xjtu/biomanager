"""只读列表所示的 PDF 首页，用于本地署名和出版信息核对。"""
from pathlib import Path

import fitz

from core.paths import attachment_path
from core.scanner import compute_sha256


def first_page(db_path, row):
    raw = row.get("file_path")
    if not raw or str(raw).startswith(("//", "\\\\")) or "://" in str(raw):
        return "", "缺少本地附件"
    try:
        path = attachment_path(Path(db_path).parent, raw)
        if not path or not path.is_file() or path.suffix.lower() != ".pdf":
            return "", "未找到 PDF"
        before = path.stat()
        sha = row.get("sha256") or ""
        if len(sha) == 64 and compute_sha256(path) != sha.lower():
            return "", "附件已变化，请重新扫描"
        with fitz.open(path) as doc:
            text = doc[0].get_text()
        after = path.stat()
        if (before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns):
            return "", "读取时文件已变更"
    except (OSError, ValueError, RuntimeError, IndexError, TypeError, OverflowError):
        return "", "无法读取 PDF 首页"
    if not text.strip():
        return "", "首页无可读文字"
    return text, ""
