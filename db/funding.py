"""按成果保存有效的资助号和独立的核对依据。项目台账仅用于辅助查找。"""
import json
import re
from collections import defaultdict
from dataclasses import asdict, dataclass
from hashlib import sha256
from itertools import groupby
from unicodedata import normalize

from core.achievement_export import year_value
from core.funding_extract import GrantHit
from core.i18n import tr
from db.maintenance import LibraryFile, library_file, read_snapshot


@dataclass(frozen=True)
class Evidence:
    source: str
    fingerprint: str
    hits: tuple[GrantHit, ...]
    pending: bool
    filename: str = ""


@dataclass(frozen=True)
class FundingRecord:
    kind: str
    id: int
    title: str
    numbers: tuple[str, ...] = ()
    mode: str = ""
    evidence: tuple[Evidence, ...] = ()
    year: str = ""
    application_year: str = ""
    identifier: str = ""
    library: LibraryFile | None = None
    generation: int = 0

    @property
    def pending(self):
        return any(e.pending for e in self.evidence)

    def position(self, query):
        key = number_key(query)
        return next((i for i, number in enumerate(self.numbers, 1) if number_key(number) == key), 0)


def number_key(number):
    return normalize("NFKC", number).strip().translate(str.maketrans("‐‑‒–—−", "------")).casefold()


def parse_numbers(text: str) -> tuple[str, ...]:
    numbers = {}
    for part in re.split(r"[,;、\r\n]", normalize("NFKC", text)):
        value = part.strip()
        if value:
            if len(value) > 96 or not value.isprintable() or not any(c.isalnum() for c in value):
                raise ValueError(tr("请检查资助号，每个编号最多 96 个字符。", "Check grant numbers. Use up to 96 characters each."))
            numbers.setdefault(number_key(value), value)
    return tuple(numbers.values())


def _read(conn, library, generation=0, *, kind=None, record_id=None):
    evidence = defaultdict(list)
    if kind != "patent":
        sql = """SELECT e.paper_id, e.source, e.fingerprint, e.hits, e.pending,
                  (SELECT f.filename FROM paper_files pf JOIN pdf_files f ON f.id=pf.pdf_file_id
                   WHERE pf.paper_id=e.paper_id AND f.sha256=e.fingerprint ORDER BY f.id DESC LIMIT 1)
                  FROM funding_evidence e"""
        if record_id is not None:
            sql += " WHERE paper_id=?"
        for pid, source, fingerprint, hits, pending, filename in conn.execute(
                sql + " ORDER BY id DESC", () if record_id is None else (record_id,)):
            parsed = tuple(GrantHit(**h) for h in json.loads(hits))
            evidence[pid].append(Evidence(source, fingerprint, parsed, bool(pending), filename or ""))
    for item, fields in (("paper", "a.year, NULL, a.doi"),
                         ("patent", "a.grant_date, a.application_date, a.patent_number")):
        if kind and item != kind:
            continue
        sql = f"""SELECT a.id, a.title, {fields}, f.mode, n.number FROM {item}s a
                  LEFT JOIN output_funding f ON f.{item}_id=a.id
                  LEFT JOIN funding_numbers n ON n.funding_id=f.id"""
        if record_id is not None:
            sql += " WHERE a.id=?"
        rows = conn.execute(sql + " ORDER BY a.id, n.position", () if record_id is None else (record_id,))
        for rid, group in groupby(rows, key=lambda row: row[0]):
            values = list(group)
            _, title, year, applied, identifier, mode, _ = values[0]
            numbers = tuple(r[-1] for r in values if r[-1])
            yield FundingRecord(item, rid, title or "", numbers, mode or "",
                                tuple(evidence[rid]) if item == "paper" else (),
                                str(year_value(year) or ""), str(year_value(applied) or ""),
                                identifier or "", library, generation)


def funding_records(db) -> list[FundingRecord]:
    library = library_file(db)
    with read_snapshot(db) as conn:
        return list(_read(conn, library, getattr(db, "_restore_count", 0)))


def _store(conn, kind, rid, numbers, mode):
    if mode == "single" and len(numbers) > 1:
        raise ValueError(tr("每件专利只能登记一个项目。历史专利可选择多项目。",
                            "Register one grant per patent, or select historical mode for older patents."))
    conn.execute(f"DELETE FROM output_funding WHERE {kind}_id=?", (rid,))
    if not numbers and kind == "patent":
        return
    key = conn.execute(f"INSERT INTO output_funding ({kind}_id,mode) VALUES (?,?)", (rid, mode)).lastrowid
    conn.executemany("INSERT INTO funding_numbers (funding_id,position,number) VALUES (?,?,?)",
                     ((key, i, n) for i, n in enumerate(numbers, 1)))


def _changed():
    return ValueError(tr("文献库或资助信息已变更，请刷新后重试。", "Library or funding details changed. Refresh and try again."))


def save_funding(db, records, numbers, *, legacy=False):
    """显式保存是一次人工决定。旧证据保留，同一内容再次导入时不重复提醒。"""
    if not records or len({(r.kind, r.id) for r in records}) != len(records):
        raise _changed()
    kind = records[0].kind
    if kind not in ("paper", "patent") or any(r.kind != kind for r in records) or (kind == "paper" and len(records) > 1):
        raise _changed()
    numbers = parse_numbers(numbers if isinstance(numbers, str) else ";".join(numbers))
    if len(records) > 1 and (not numbers or any(r.numbers for r in records)):
        raise ValueError(tr("批量登记只处理尚未登记的专利。", "Batch registration only accepts unregistered patents."))
    mode = "manual" if kind == "paper" else ("legacy" if legacy else "single")
    if records[0].library != library_file(db):
        raise _changed()
    with db.connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        library = library_file(db)
        for r in records:
            if next(_read(conn, library, getattr(db, "_restore_count", 0), kind=kind, record_id=r.id), None) != r:
                raise _changed()
            _store(conn, kind, r.id, numbers, mode)
            if kind == "paper":
                conn.execute("UPDATE funding_evidence SET pending=0 WHERE paper_id=?", (r.id,))
        if library != library_file(db):
            raise _changed()


def retire_replaced_evidence(conn, paper_id):
    """保留历史原文，现有附件已印证登记时不再提示已移除版本的差异。"""
    current = paper_funding(conn, paper_id)
    if not current.mode or not current.pending:
        return
    linked = {r[0] for r in conn.execute("""SELECT f.sha256 FROM paper_files pf
              JOIN pdf_files f ON f.id=pf.pdf_file_id WHERE pf.paper_id=?""", (paper_id,))}
    known = tuple(map(number_key, current.numbers))
    if any(e.source == "pdf" and e.fingerprint in linked
           and tuple(number_key(h.number) for h in e.hits) == known for e in current.evidence):
        conn.executemany("""UPDATE funding_evidence SET pending=0
                            WHERE paper_id=? AND source='pdf' AND fingerprint=?""",
                         ((paper_id, e.fingerprint) for e in current.evidence
                          if e.pending and e.source == "pdf" and e.fingerprint not in linked))


def record_evidence(conn, paper_id, source, fingerprint, hits, *, trusted=True):
    """已登记的编号或顺序发生变化时只挂起差异。索引没有可靠的原文位次。"""
    if conn.execute("SELECT 1 FROM funding_evidence WHERE paper_id=? AND source=? AND fingerprint=?",
                    (paper_id, source, fingerprint)).fetchone():
        if source == "pdf" and trusted:
            retire_replaced_evidence(conn, paper_id)
        return False
    current = next(_read(conn, None, kind="paper", record_id=paper_id))
    numbers = parse_numbers(";".join(hit.number for hit in hits))
    found = tuple(map(number_key, numbers))
    known = tuple(map(number_key, current.numbers))
    if source == "pdf":
        if numbers and not current.mode and trusted:
            _store(conn, "paper", paper_id, numbers, "pdf")
            pending = False
            for evidence in current.evidence:
                if (evidence.source == "crossref" and evidence.pending
                        and all(number_key(h.number) in found for h in evidence.hits)):
                    conn.execute("UPDATE funding_evidence SET pending=0 WHERE paper_id=? AND source='crossref'",
                                 (paper_id,))
        else:
            pending = found != known
    else:
        # 出版方漏交项目不会删掉原文或人工登记的编号。
        pending = bool(set(found) - set(known))
        conn.execute("UPDATE funding_evidence SET pending=0 WHERE paper_id=? AND source='crossref'", (paper_id,))
    data = json.dumps([asdict(h) for h in hits], ensure_ascii=False)
    conn.execute("""INSERT INTO funding_evidence(paper_id,source,fingerprint,hits,pending)
                    VALUES (?,?,?,?,?)""", (paper_id, source, fingerprint, data, int(pending)))
    if source == "pdf" and trusted and not pending and current.pending:
        retire_replaced_evidence(conn, paper_id)
    return pending


def check_index(db, record, hits):
    """只在 DOI 和题名仍与发起查询时一致时记录返回值。"""
    if not hits:
        return False
    keys = sorted({number_key(h.number) for h in hits})
    fingerprint = sha256(json.dumps([record.identifier.casefold(), keys]).encode()).hexdigest()
    with db.connection() as conn:
        conn.execute("BEGIN IMMEDIATE")
        if (record.kind != "paper" or record.library != library_file(db)
                or record.generation != getattr(db, "_restore_count", 0)
                or conn.execute("SELECT title,doi FROM papers WHERE id=?", (record.id,)).fetchone()
                != (record.title, record.identifier)):
            raise _changed()
        return record_evidence(conn, record.id, "crossref", fingerprint, hits)


def paper_funding(conn, paper_id):
    return next(_read(conn, None, kind="paper", record_id=paper_id))


def merge_funding(conn, keep, other):
    """两篇已登记信息不同时要求先统一，避免把两版的顺序拼成不存在的清单。"""
    if keep.mode and other.mode and tuple(map(number_key, keep.numbers)) != tuple(map(number_key, other.numbers)):
        raise ValueError(tr("两篇论文登记的资助号或顺序不同。请先在“资助号”中核实并统一。",
                            "Grant numbers or order differ. Reconcile both records in Funding first."))
    if other.mode and (not keep.mode or other.mode == "manual"):
        _store(conn, "paper", keep.id, other.numbers, other.mode)
    conn.execute("""INSERT INTO funding_evidence(paper_id,source,fingerprint,hits,pending)
                    SELECT ?,source,fingerprint,hits,pending FROM funding_evidence WHERE paper_id=?
                    ON CONFLICT(paper_id,source,fingerprint) DO UPDATE SET pending=min(pending, excluded.pending)""",
                 (keep.id, other.id))
