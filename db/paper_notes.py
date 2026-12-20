"""只写入用户在论文详情中改过的摘要或笔记。"""
import sqlite3

from db.maintenance import library_file


def save_paper_notes(db, library, original, changes):
    if not changes or set(changes) - {"abstract", "notes"}:
        raise ValueError("请检查要保存的摘要或笔记。")
    if library_file(db) != library:
        raise ValueError("文献库已切换，请重新打开论文详情。")
    with db.connection() as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("BEGIN IMMEDIATE")
        current = conn.execute("SELECT * FROM papers WHERE id = ?", (original["id"],)).fetchone()
        identity = {"created_at", "title", "doi"} & original.keys()
        if not current or any(current[key] != original[key] for key in identity):
            raise ValueError("论文已变更或删除，请重新打开论文详情。")
        for key in changes:
            if (current[key] or "") != (original.get(key) or ""):
                raise ValueError("正在编辑的内容已在其他窗口修改，请重新打开论文详情。")
        db.update_paper(original["id"], connection=conn, **changes)
        if library_file(db) != library:
            raise ValueError("文献库已切换，请重新打开论文详情。")
