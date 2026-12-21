"""先在临时数据库中准备、校验，再用 SQLite 的备份事务替换当前库。"""
from contextlib import closing
from datetime import datetime
from pathlib import Path
import os
import sqlite3
import tempfile

from db.database import Database


_SQL_HEADER = "-- BioManager SQL backup v1"
_LEGACY_TABLES = {"papers", "pdf_files", "paper_files", "patents", "softwares", "tags", "paper_tags"}


def _same_database(db, path):
    live = Path(db.db_path)
    return path.resolve() == live.resolve() or (path.exists() and path.samefile(live))


def save_backup(db: Database, destination) -> None:
    """.db 是包含 WAL 已提交数据的快照。SQL 备份也使用同一读事务。"""
    target = Path(destination)
    if _same_database(db, target):
        raise ValueError("备份不能覆盖正在使用的数据库")
    if target.suffix.lower() not in {".db", ".sql"}:
        raise ValueError("请使用 .db 或 .sql 扩展名")
    # 先写到目标目录的临时文件，避免磁盘不足等故障损坏已有备份。
    with tempfile.TemporaryDirectory(dir=target.parent) as directory:
        temp = Path(directory) / "backup"
        with db.connection() as source:
            if target.suffix.lower() == ".sql":
                source.execute("BEGIN")
                # sqlite3.iterdump 会在文本中的 NUL 处截断，遇到这种内容请使用原生备份。
                for (name,) in source.execute("SELECT name FROM sqlite_master WHERE type='table'"):
                    table = name.replace('"', '""')
                    columns = [r[1].replace('"', '""') for r in source.execute(f'PRAGMA table_info("{table}")')]
                    has_nul = " OR ".join(
                        f"""(typeof("{c}")='text' AND instr("{c}", char(0)) > 0)""" for c in columns
                    )
                    if source.execute(f'SELECT 1 FROM "{table}" WHERE {has_nul} LIMIT 1').fetchone():
                        raise ValueError("文本包含空字符，请使用 .db 备份以完整保留内容")
                with temp.open("w", encoding="utf-8", newline="\n") as stream:
                    print(_SQL_HEADER, file=stream)
                    for statement in source.iterdump():
                        print(statement, file=stream)
            else:
                with closing(sqlite3.connect(temp)) as snapshot:
                    source.backup(snapshot)
                    _check_integrity(snapshot)
        if any(Path(str(target) + suffix).exists() for suffix in ("-wal", "-shm", "-journal")):
            raise ValueError("目标文件可能正在使用，请选择新的备份文件名")
        os.replace(temp, target)


def _check_integrity(conn):
    result = conn.execute("PRAGMA quick_check").fetchone()
    if result != ("ok",):
        raise ValueError(f"数据库完整性检查失败：{result}")


def _authorize_dump(action, obj, column, database, trigger):
    # 仅接受建表、索引、写入数据及 iterdump 管理自增序列需要的操作。
    if action in {sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_CREATE_INDEX, sqlite3.SQLITE_INSERT,
                  sqlite3.SQLITE_READ, sqlite3.SQLITE_TRANSACTION, sqlite3.SQLITE_REINDEX}:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_FUNCTION and column == "strftime":
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_UPDATE and obj == "sqlite_master":
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_DELETE and obj == "sqlite_sequence":
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def _load_sql(path, staged):
    # 文本模式的自动换行转换也会改写 SQL 字符串内的笔记和全文。
    with path.open(encoding="utf-8-sig", newline="") as stream:
        first_line = stream.readline()
        text = stream.read()
    signature = first_line.rstrip("\r\n")
    legacy = signature == "-- 数据库备份"
    if signature == _SQL_HEADER:
        if not text.rstrip().endswith("COMMIT;"):
            raise ValueError("SQL 备份不完整，缺少结束标记")
    elif legacy:
        # 旧版按系统换行写入。仅撤销导出时对 LF 的替换，保留字段原有的 CR。
        newline = first_line[len(signature):]
        if newline and newline != "\n":
            text = text.replace(newline, "\n")
        # 旧版只导出七张表的定义，却会写入所有表的数据。使用自带的完整表结构。
        header, marker, data = text.partition("\n-- 数据: ")
        if (not marker or "\nINSERT INTO " not in data or not data.rstrip().endswith(";")
                or not all(f"-- 表: {name}\n" in header for name in _LEGACY_TABLES)):
            raise ValueError("旧版备份不完整或没有数据")
        Database(str(staged))
        text = "-- 数据: " + data
    else:
        raise ValueError("无法识别的 BioManager SQL 备份")
    with closing(sqlite3.connect(staged)) as conn:
        conn.execute("PRAGMA foreign_keys = OFF")  # 导出顺序不要求父表先于子表。
        conn.set_authorizer(_authorize_dump)
        conn.executescript(text)
        if conn.in_transaction:
            raise ValueError("备份中的事务未完成")
        if legacy:
            # 旧版在插入自增行后又导出了 sqlite_sequence，合并重复计数并保留最高值。
            conn.set_authorizer(None)
            sequences = list(conn.execute("SELECT name, MAX(seq) FROM sqlite_sequence GROUP BY name"))
            conn.execute("DELETE FROM sqlite_sequence")
            conn.executemany("INSERT INTO sqlite_sequence(name, seq) VALUES (?, ?)", sequences)
            conn.commit()


def _validate(staged, confirm_cleanup, *, folder):
    with closing(sqlite3.connect(staged)) as conn:
        _check_integrity(conn)
        tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if not _LEGACY_TABLES.issubset(tables):
            raise ValueError("备份缺少文献库必需的数据表")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE type IN ('trigger', 'view')").fetchone():
            raise ValueError("备份包含非标准的触发器或视图")
        if conn.execute("SELECT 1 FROM sqlite_master WHERE lower(name) = 'advanced_data'").fetchone():
            from db.advanced import validate_staged
            validate_staged(conn, folder)
    # 仅在临时文件上运行已有的版本迁移，按本版本的表结构校验。
    candidate = Database(str(staged))
    with candidate.connection() as conn:
        invalid = list(conn.execute("PRAGMA foreign_key_check"))
        if not invalid:
            return
        # 旧版本未开启外键，删除成果后可能遗留关联。只允许在临时副本内清理。
        links = {"paper_files", "paper_tags", "patent_tags", "software_tags",
                 "patent_files_link", "software_files_link", "pdf_fulltext"}
        if any(table not in links or row is None for table, row, *_ in invalid):
            raise ValueError("备份中存在无法自动处理的失效关联，当前库未修改")
        rows = {(table, row) for table, row, *_ in invalid}
        if not confirm_cleanup or not confirm_cleanup(len(rows)):
            raise ValueError("备份中存在失效关联，已停止恢复，当前库未修改")
        for table, row in rows:
            conn.execute(f"DELETE FROM {table} WHERE rowid = ?", (row,))
        if conn.execute("PRAGMA foreign_key_check").fetchone():
            raise ValueError("备份关联校验失败，当前库未修改")


def _apply(db, staged, operation):
    live = Path(db.db_path)
    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S_%f")
    previous = live.with_name(f"{live.stem}_before_{operation}_{timestamp}.db")
    save_backup(db, previous)
    with closing(sqlite3.connect(staged)) as source, db.connection() as destination:
        source.backup(destination)
        # 原地恢复可能与首次启用可选表一样只增加一个 schema_version。
        db._restore_count = getattr(db, "_restore_count", 0) + 1
    return previous


def restore_backup(db: Database, source, *, confirm_cleanup=None) -> Path:
    path = Path(source)
    if _same_database(db, path):
        raise ValueError("请选择其他备份文件")
    with tempfile.TemporaryDirectory() as directory:
        staged = Path(directory) / "restore.db"
        if path.suffix.lower() == ".sql":
            _load_sql(path, staged)
        else:
            uri = path.resolve().as_uri() + "?mode=ro"
            with closing(sqlite3.connect(uri, uri=True)) as src, closing(sqlite3.connect(staged)) as dest:
                src.backup(dest)
        _validate(staged, confirm_cleanup, folder=Path(db.db_path).absolute().parent)
        return _apply(db, staged, "restore")


def reset_database(db: Database) -> Path:
    """重建前先初始化新库并保存原库，任意步骤失败都不先删除原文件。"""
    with tempfile.TemporaryDirectory() as directory:
        staged = Path(directory) / "new.db"
        Database(str(staged))
        return _apply(db, staged, "rebuild")
