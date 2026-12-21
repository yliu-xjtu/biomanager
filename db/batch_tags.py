"""在同一事务中增减选中记录的标签关联，不重建现有标签集。"""
from dataclasses import dataclass

from db.maintenance import (
    LibraryFile,
    library_file,
    maintenance_transaction,
    read_snapshot,
    safety_backup,
)

_KINDS = ("paper", "patent", "software")
_COLORS = ("#3498db", "#e74c3c", "#f39c12")


@dataclass(frozen=True)
class TagSelection:
    library: LibraryFile
    schema_version: int
    tab: int
    records: dict
    tags: dict
    members: dict

    def targets(self, name, remove):
        present = self.members.get(name, set())
        return present if remove else self.records.keys() - present

    def affected(self, names, remove):
        ids = set()
        for name in names:
            ids.update(self.targets(name, remove))
        return ids


def _read(conn, tab, expected):
    kind = _KINDS[tab]
    tags = {row["name"]: row["id"] for row in conn.execute("SELECT id, name FROM tags ORDER BY name")}
    records, members = {}, {}
    ids = list(expected)
    # 限制参数数量。只校验本次选中的记录，保留用户的选择顺序。
    for start in range(0, len(ids), 500):
        batch = ids[start:start + 500]
        marks = ",".join("?" for _ in batch)
        for row in conn.execute(f"SELECT * FROM {kind}s WHERE id IN ({marks})", batch):
            records[row["id"]] = dict(row)
        for name, rid in conn.execute(f"""
            SELECT t.name, a.{kind}_id FROM {kind}_tags a JOIN tags t ON t.id = a.tag_id
            WHERE a.{kind}_id IN ({marks})
        """, batch):
            members.setdefault(name, set()).add(rid)
    if len(records) != len(ids) or any(not row.items() <= expected[rid].items() for rid, row in records.items()):
        raise ValueError("所选记录已变更或删除，请刷新后重新选择。")
    return tags, members


def prepare_tags(db, tab, rows):
    records = {r["id"]: dict(r) for r in rows}
    if tab not in range(len(_KINDS)) or not records or len(rows) != len(records):
        raise ValueError("请在同一分类中重新选择记录。")
    library = library_file(db)
    with read_snapshot(db) as conn:
        version = conn.execute("PRAGMA schema_version").fetchone()[0]
        tags, members = _read(conn, tab, records)
    if library != library_file(db):
        raise ValueError("文献库已切换，请重新选择。")
    return TagSelection(library, version, tab, records, tags, members)


def apply_tags(db, selection, names, *, remove=False, project=None):
    names = set(names)
    if not remove and any(not name or name != name.strip() or not name.isprintable() or ";" in name for name in names):
        raise ValueError("标签名称不能为空或包含分号、换行等特殊字符。")
    changed = selection.affected(names, remove)
    if not changed:
        return set(), None
    if library_file(db) != selection.library:
        raise ValueError("文献库已切换，请重新选择。")
    kind = _KINDS[selection.tab]
    with maintenance_transaction(db, extra_tables=("tags", f"{kind}_tags")) as conn:
        if (library_file(db) != selection.library
                or conn.execute("PRAGMA schema_version").fetchone()[0] != selection.schema_version):
            raise ValueError("文献库已切换或更新，请重新选择。")
        if project is not None and (
            remove or names != {project.tag} or not conn.execute(
                "SELECT 1 FROM research_projects WHERE id=? AND name=? AND tag=? AND archived=0",
                (project.id, project.name, project.tag),
            ).fetchone()
        ):
            raise ValueError("项目或成果标签已变更，请刷新台账后重新关联。")
        tags, members = _read(conn, selection.tab, selection.records)
        if members != selection.members or any(tags.get(k) != selection.tags.get(k) for k in names):
            raise ValueError("标签已变更，请重新打开批量标签窗口。")
        backup = safety_backup(db, "batch_tags") if len(changed) > 1 else None
        for name in sorted(names):
            ids = selection.targets(name, remove)
            if not ids:
                continue
            tag_id = tags.get(name)
            if tag_id is None:
                tag_id = conn.execute("INSERT INTO tags (name, color, category) VALUES (?, ?, ?)",
                                      (name, _COLORS[selection.tab], kind)).lastrowid
            if remove:
                statement = f"DELETE FROM {kind}_tags WHERE {kind}_id = ? AND tag_id = ?"
            else:
                statement = f"INSERT INTO {kind}_tags ({kind}_id, tag_id) VALUES (?, ?)"
            if conn.executemany(statement, ((rid, tag_id) for rid in ids)).rowcount != len(ids):
                raise ValueError("标签关联已变化，整批操作已撤销。")
    return changed, backup
