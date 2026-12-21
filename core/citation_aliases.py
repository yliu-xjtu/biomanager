"""记住重复引用键分配到的数字后缀，避免删掉另一篇论文后旧的 LaTeX 引用失效。"""
import hashlib
import json
from pathlib import Path

from PySide6.QtCore import QLockFile

from core import bibtex, settings


def _digest(value):
    return hashlib.sha256(json.dumps(value).encode()).hexdigest()


def library_keys(db_path, rows):
    """仅在有重名时写本机配置。缓存不含题名、附件路径或原始引用键。"""
    path = settings.config_dir() / f"citation-aliases-{_digest(str(Path(db_path).absolute()))}.json"
    base = [bibtex._bibtex_key(row) for row in rows]
    if not path.exists() and len({key.casefold() for key in base}) == len(rows):
        return {row["id"]: key for row, key in zip(rows, base)}
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = QLockFile(str(path) + ".lock")
    if not lock.tryLock(150):
        raise ValueError("引用键配置正在使用或不可写。")
    try:
        if path.is_symlink():
            raise ValueError("引用键配置不能是符号链接。")
        try:
            stored = settings._read_file(path)
        except FileNotFoundError:
            stored = {}
        if any(type(n) is not int or n < 2 for n in stored.values()):
            raise ValueError("引用键配置损坏。")
        tokens = [_digest([row["id"], row["created_at"], key]) for row, key in zip(rows, base)]
        pinned = {row["id"]: stored[t] for row, t in zip(rows, tokens) if t in stored}
        keys = bibtex.citation_keys(rows, assigned=pinned)
        extra = {token: int(key.rsplit("_", 1)[1]) for token, key, original in zip(tokens, keys, base)
                 if key != original and token not in stored}
        if extra:
            settings._write_file(path, {**stored, **extra})
        return {row["id"]: key for row, key in zip(rows, keys)}
    finally:
        lock.unlock()
