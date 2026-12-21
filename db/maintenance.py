"""文献库维护共用的写事务与操作前快照。"""
import os
import sqlite3
from contextlib import closing, contextmanager
from datetime import datetime
from pathlib import Path
from tempfile import mkstemp
from typing import NamedTuple

from db.backup import save_backup


class LibraryFile(NamedTuple):
    path: Path
    device: int
    inode: int


def library_file(db):
    path = Path(db.db_path).absolute()
    info = path.stat()
    return LibraryFile(path, info.st_dev, info.st_ino)


@contextmanager
def read_snapshot(db):
    # 只读模式避免用户在检查期间移走数据库时创建一个同名空库。
    uri = Path(db.db_path).absolute().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN")
        yield conn


def _check_schema(conn, extra_tables):
    # 旧库可缺少级联约束，但额外的列或关联可能携带无法迁移的用户数据。
    affected = {"patents", "softwares", "papers", "pdf_files", "paper_files", "paper_tags", "pdf_fulltext"}
    affected.update(("output_funding", "funding_numbers", "funding_evidence"))
    affected.update(extra_tables)
    if conn.execute("SELECT 1 FROM sqlite_master WHERE type IN ('trigger', 'view')").fetchone():
        raise ValueError("当前库包含自定义触发器或视图，无法保证可从备份恢复。")

    def columns(db, table):
        return {r[0] for r in db.execute("SELECT name FROM pragma_table_info(?)", (table,))}

    def references(db, table):
        return {tuple(r) for r in db.execute(
            'SELECT "table", "from", "to", on_update, on_delete FROM pragma_foreign_key_list(?)',
            (table,)) if r[0].lower() in affected}

    with closing(sqlite3.connect(":memory:")) as standard:
        standard.executescript(Path(__file__).with_name("schema.sql").read_text(encoding="utf-8"))
        for (table,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'"):
            if table in affected and columns(conn, table) != columns(standard, table):
                raise ValueError(f"{table} 表存在非标准字段，无法安全迁移。")
            if references(conn, table) - references(standard, table):
                raise ValueError(f"{table} 表包含自定义关联，操作可能导致数据丢失。")


@contextmanager
def maintenance_transaction(db, *, extra_tables=(), connection=None):
    """先取得写锁，再复核用户看过的数据，防止另一进程在备份与写入之间修改库。"""
    original = library_file(db)
    with db.connection(connection) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        _check_schema(conn, extra_tables)
        yield conn
        if library_file(db) != original:
            raise ValueError('操作期间文献库已切换，请重新检查。')


def safety_backup(db, operation: str) -> Path:
    """在事务内首次写入前，用独立的只读快照保存已提交的数据。"""
    live = Path(db.db_path)
    prefix = f"{live.stem}_before_{operation}_{datetime.now():%Y%m%d_%H%M%S}_"
    fd, name = mkstemp(dir=live.parent, prefix=prefix, suffix=".db")
    os.close(fd)
    path = Path(name)
    try:
        save_backup(db, path)
    except Exception:
        path.unlink(missing_ok=True)
        raise
    return path
