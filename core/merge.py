"""历史论文的逐对核对。检测、预览均不写库，只有确认后的 apply_merge 会修改记录。"""
from dataclasses import dataclass
from pathlib import Path

from core.doi import normalize_doi
from core.duplicates import DuplicatePair, pair_for_ids
from core.i18n import tr
from core.names import same_authors
from db.funding import FundingRecord, funding_conflict, merge_funding, paper_funding
from db.maintenance import (
    LibraryFile,
    library_file,
    maintenance_transaction,
    read_snapshot,
    safety_backup,
)

# 主记录的主键、创建时间、排序、来源与置信度保持不变。
FIELDS = {
    "title": "标题", "authors": "作者", "year": "年份", "venue": "期刊或会议",
    "doi": "DOI", "bibtex_key": "BibTeX 键", "volume": "卷", "issue": "期", "pages": "页码",
    "url": "链接", "entry_type": "条目类型", "publication_type": "出版类型",
    "impact_factor": "影响因子", "abstract": "摘要",
}


@dataclass(frozen=True)
class PaperLinks:
    funding: FundingRecord
    tags: tuple[tuple[int, str], ...]         # (id, name)
    files: tuple[tuple[int, str, str], ...]  # (id, path, sha256)


@dataclass(frozen=True)
class Comparison:
    library: LibraryFile
    pair: DuplicatePair
    left_links: PaperLinks
    right_links: PaperLinks
    canonical_doi: str | None

    @property
    def conflicts(self):
        a, b = self.pair.left, self.pair.right
        return tuple(key for key in FIELDS if key != "doi"
                     and _present(a[key]) and _present(b[key]) and a[key] != b[key]
                     and not (key == "authors" and same_authors(a[key], b[key])))

    @property
    def funding_conflict(self):
        return funding_conflict(self.left_links.funding, self.right_links.funding)

    @property
    def tags(self):
        return tuple(dict.fromkeys(self.left_links.tags + self.right_links.tags))

    @property
    def files(self):
        return tuple(dict.fromkeys(self.left_links.files + self.right_links.files))


def _present(value):
    return value is not None and (not isinstance(value, str) or bool(value.strip()))


def _links(conn, paper_id):
    tags = tuple(map(tuple, conn.execute("""
        SELECT pt.tag_id, t.name FROM paper_tags pt LEFT JOIN tags t ON t.id = pt.tag_id
        WHERE pt.paper_id = ? ORDER BY pt.tag_id
    """, (paper_id,))))
    files = tuple(map(tuple, conn.execute("""
        SELECT pf.pdf_file_id, f.path, f.sha256 FROM paper_files pf
        LEFT JOIN pdf_files f ON f.id = pf.pdf_file_id
        WHERE pf.paper_id = ? ORDER BY pf.pdf_file_id
    """, (paper_id,))))
    if any(name is None for _, name in tags) or any(path is None for _, path, _ in files):
        raise ValueError(tr("记录含有指向不存在数据的关联，请先检查数据库。", "This record contains broken links. Check the database first."))
    return PaperLinks(paper_funding(conn, paper_id), tags, files)


def _compare(conn, library, pair):
    a, b = pair.left["id"], pair.right["id"]
    if a == b:
        raise ValueError(tr("不能将一条记录与自身合并。", "Choose two different records to merge."))
    current = pair_for_ids(conn, a, b)
    if current is None or current != pair:
        raise ValueError(tr("论文已变更或不再匹配，请重新检查。", "The papers changed or no longer match. Check again."))
    # 去掉旧 DOI 的空白和前缀，让之后的导入能命中这条记录。第三条占用该键时保留原写法。
    doi = normalize_doi(current.left["doi"]) or normalize_doi(current.right["doi"])
    if doi and conn.execute("SELECT 1 FROM papers WHERE doi = ? AND id NOT IN (?, ?)",
                            (doi, a, b)).fetchone():
        doi = None
    return Comparison(library, current, _links(conn, a), _links(conn, b), doi)


def compare_papers(db, pair: DuplicatePair) -> Comparison:
    library = library_file(db)
    with read_snapshot(db) as conn:
        return _compare(conn, library, pair)


def merged_fields(comparison: Comparison, keep_id: int, choices: dict[str, int]) -> dict:
    """两侧非空且冲突时采用用户选定的值。缺项自动补齐，保留两篇的笔记。"""
    pair = comparison.pair
    papers = {p["id"]: p for p in (pair.left, pair.right)}
    if pair.doi_conflict:
        raise ValueError(tr("两条 DOI 不同，请先核实并更正 DOI。", "The DOIs differ. Verify and correct them first."))
    if keep_id not in papers or not set(choices).issubset(comparison.conflicts):
        raise ValueError(tr("主记录或字段选择无效。", "Invalid record or field selection."))
    if any(value not in papers for value in choices.values()):
        raise ValueError(tr("字段来源无效。", "Invalid field source."))
    keep = papers[keep_id]
    other = pair.right if keep_id == pair.left["id"] else pair.left
    values = {}
    for key in FIELDS:
        value = papers[choices.get(key, keep_id)][key]
        if not _present(value) or (key == "doi" and not normalize_doi(value)):
            value = other[key]
        values[key] = value
    if comparison.canonical_doi:
        values["doi"] = comparison.canonical_doi
    elif not normalize_doi(values["doi"]):
        values["doi"] = None
    notes, extra = keep["notes"], other["notes"]
    if not _present(notes):
        notes = extra
    elif _present(extra) and extra != notes:
        notes = f"{notes}\n\n—— 合并自记录 #{other['id']} ——\n{extra}"
    values["notes"] = notes
    values["starred"] = int(bool(keep.get("starred") or other.get("starred")))
    # 影响因子的年份和来源跟随所选数值，不能沿用主记录中另一期刊的来源。
    from core.names import normalize_venue
    from core.paper_kind import paper_entry, publication_type
    owner = papers[choices.get("impact_factor", keep_id)]
    if owner.get("impact_factor") is None:
        owner = other
    if (publication_type(paper_entry(values)) == "conference"
            or normalize_venue(values.get("venue") or "").casefold()
            != normalize_venue(owner.get("venue") or "").casefold()):
        values["impact_factor"] = None
    for field in ("impact_factor_source", "impact_factor_year"):
        values[field] = owner.get(field) if values["impact_factor"] is not None else None
    return values


def apply_merge(db, comparison: Comparison, keep_id: int, choices: dict[str, int]) -> Path:
    """一次只合并用户核对过的两条。保留所有附件、全文索引和标签。"""
    with maintenance_transaction(db) as conn:
        current = _compare(conn, library_file(db), comparison.pair)
        if current != comparison:
            raise ValueError(tr("数据库、标签或附件已变更，请重新检查。", "The database, tags or attachments changed. Check again."))
        if current.funding_conflict:
            raise ValueError(tr("两篇论文登记的资助号或顺序不同。请先在“编辑资助号”中核实并统一。",
                                "Grant numbers or order differ. Reconcile both records in Edit funding first."))
        values = merged_fields(current, keep_id, choices)
        a, b = current.pair.left["id"], current.pair.right["id"]
        remove_id = b if keep_id == a else a
        funding = {a: current.left_links.funding, b: current.right_links.funding}
        backup = safety_backup(db, "merge")
        merge_funding(conn, funding[keep_id], funding[remove_id])
        for table, key in (("paper_tags", "tag_id"), ("paper_files", "pdf_file_id")):
            conn.execute(f"""
                INSERT OR IGNORE INTO {table} (paper_id, {key})
                SELECT ?, {key} FROM {table} WHERE paper_id = ?
            """, (keep_id, remove_id))
            conn.execute(f"DELETE FROM {table} WHERE paper_id = ?", (remove_id,))
        # 先释放另一条记录占用的唯一 DOI，整个事务失败时一起回滚。
        conn.execute("DELETE FROM papers WHERE id = ?", (remove_id,))
        assignments = ", ".join(f"{key} = ?" for key in values)
        conn.execute(f"UPDATE OR ABORT papers SET {assignments}, updated_at = strftime('%s','now') WHERE id = ?",
                     (*values.values(), keep_id))
        links = _links(conn, keep_id)
        if set(links.files) != set(current.files) or set(links.tags) != set(current.tags):
            raise ValueError(tr("合并后的关联校验未通过，操作已回滚。", "Link verification failed. The merge was rolled back."))
    return backup
