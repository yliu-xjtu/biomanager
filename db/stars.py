"""对已显示的成果设置星标。与普通标签、成果顺序和题录更新时间相互独立。"""
from db.maintenance import maintenance_transaction

_TABLES = ("papers", "patents", "softwares")


def set_starred(db, tab, records, enabled):
    if tab not in range(len(_TABLES)) or not records:
        raise ValueError("请选择同一类别的成果。")
    table = _TABLES[tab]
    with maintenance_transaction(db) as conn:
        changed = []
        for record in records:
            row = conn.execute(f"SELECT * FROM {table} WHERE id=?", (record["id"],)).fetchone()
            if row is None or not dict(row).items() <= record.items():
                raise ValueError("所选成果已有变动，请刷新后重新选择。")
            if bool(row["starred"]) != enabled:
                changed.append((int(enabled), row["id"]))
        conn.executemany(f"UPDATE {table} SET starred=? WHERE id=?", changed)
    return len(changed)
