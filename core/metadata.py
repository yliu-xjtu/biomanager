"""文献题录核对。检索和预览不写库，批量确认只提交所选字段。"""
import re
from dataclasses import dataclass
from math import isfinite
from pathlib import Path
from urllib.parse import quote

from core.doi import valid_doi
from core.names import author_keys, normalize_authors, normalize_venue, same_authors
from db.maintenance import (
    LibraryFile,
    library_file,
    maintenance_transaction,
    read_snapshot,
    safety_backup,
)

LABELS = {
    "doi": "DOI", "title": "标题", "authors": "作者", "year": "年份", "venue": "期刊或会议",
    "volume": "卷", "issue": "期", "pages": "页码", "url": "链接",
    "impact_factor": "影响因子", "bibtex_key": "BibTeX 键",
}
CITATION = ("title", "authors", "year", "venue", "volume", "issue", "pages", "url")
BATCH_FIELDS = {
    "doi": CITATION, "format": ("authors", "venue"),
    "impact": ("impact_factor",), "bibkey": ("bibtex_key",),
    "pdf": ("title", "authors", "year", "venue", "volume", "issue", "pages", "doi"),
    "online": ("doi", *CITATION),
    "publication": ("year", "volume", "issue", "pages"),
    "model": ("title", "authors", "year", "venue"),
    "smart": ("title", "authors", "year", "venue", "volume", "issue", "pages", "doi"),
}


def empty(value):
    return value is None or (isinstance(value, str) and not value.strip())


@dataclass(frozen=True)
class Suggestion:
    paper: dict
    values: dict
    note: str

    @property
    def defaults(self):
        return {key for key in self.values if empty(self.paper.get(key))}


@dataclass(frozen=True)
class DOISuggestion(Suggestion):
    doi_preferred: frozenset
    manual: bool = False

    @property
    def defaults(self):
        return set() if self.manual else super().defaults | set(self.doi_preferred)


def doi_record(paper, candidate):
    """预览已核对 DOI 的记录，保留本机中文题名、署名和刊名。"""
    from core import resolver

    result = dict(candidate)
    local, remote = paper.get("title"), result.get("title")
    if resolver.has_han(local) and remote and not resolver.has_han(remote):
        # 不靠语种不同来推断两篇文章相同。需要其他可核对的书目信息，
        # 译名场景只给出数值字段供复核，不能作自动套用的证据。
        same = {k for k in ("year", "volume", "pages", "venue")
                if not empty(paper.get(k)) and str(paper[k]).strip() == str(result.get(k))}
        if result.get("year_online") and str(paper.get("year")) == str(result["year_online"]):
            same.add("year")
        byline = same_authors(paper.get("authors"), result.get("authors"))
        if ((("year" in same or "pages" in same) and (byline or "venue" in same))
                or {"volume", "pages"} <= same):
            values = {k: result.get(k) for k in ("year", "volume", "issue", "pages")}
            return values, f"只查到外文题名《{remote}》，请核实是否为同一篇。仅列出出版信息供选择。"
        return {}, "只查到外文题名，缺少独立证据，已保留原题录。可打开出版社页面核对。"
    if resolver.titles_conflict(local, remote):
        return {}, f"DOI 对应的标题明显不符，已跳过。请核实 DOI。\n{remote}"
    return resolver.preserve_chinese(paper, result), ""


def preferred_doi_fields(paper, candidate):
    """只预选精确 DOI、题名及署名顺序相符的改动，仍需在预览中确认。"""
    from core import resolver

    doi = valid_doi(paper.get("doi"))
    title = resolver._useful_title(paper.get("title"))
    if (not doi or doi.lower() != (valid_doi(candidate.get("doi")) or "").lower()
            or not title or title != resolver._useful_title(candidate.get("title"))
            or candidate.get("type", "article") not in ("journal-article", "proceedings-article", "article")):
        return frozenset()
    before, after = (author_keys(row.get("authors")) for row in (paper, candidate))
    if before and after and (not all(before) or after[:len(before)] != before):
        return frozenset()
    preferred = set()
    if (after and all(after) and len(set(after)) == len(after) and len(after) > len(before)
            and not re.search(r"@|…|等$|\bet al\b", candidate["authors"], re.I)):
        preferred.add("authors")
    venue = str(paper.get("venue") or "").strip()
    if candidate.get("venue") and (not venue or venue.casefold().startswith(("journal homepage", "http"))
                                   or normalize_venue(venue) == normalize_venue(candidate["venue"])):
        preferred.add("venue")
    if candidate.get("year") and (empty(paper.get("year")) or (
            candidate.get("year_print") == candidate["year"]
            and str(paper["year"]) == str(candidate.get("year_online")))):
        preferred.add("year")
    return frozenset(preferred)


def clean_fields(candidate, keys):
    """不把服务返回的空值、错误类型、异常年份或截断文本写入表单。"""
    values = {}
    for key in keys:
        value = candidate.get(key)
        if empty(value) or isinstance(value, bool):
            continue
        if key == "doi":
            value = valid_doi(value)
        elif key == "year":
            text = str(value).strip()
            if not re.fullmatch(r"[12][0-9]{3}", text):
                continue
            value = int(text)
        elif key == "impact_factor":
            if not isinstance(value, (float, int)) or not isfinite(value) or value <= 0:
                continue
        else:
            if not isinstance(value, (int, str)):
                continue
            value = str(value).strip()
            if "\x00" in value or len(value) > 32767:
                continue
            if key == "authors":
                value = normalize_authors(value)
            elif key == "venue":
                value = normalize_venue(value)
        if not empty(value):
            values[key] = value
    return values


def differences(paper, values, *, formatting=False):
    return {k: v for k, v in values.items() if str(paper.get(k)) != str(v)
            and (formatting or k != "authors" or not same_authors(paper.get(k), v))}


def _differences(paper, candidate, keys, note, *, formatting=False):
    values = differences(paper, clean_fields(candidate, keys), formatting=formatting)
    return Suggestion(paper, values, note if values else "没有可补充或修改的字段。")


def suggest(paper, mode):
    """find 仅用于单篇查找。批量 DOI 查询不会用题名猜测缺失的 DOI。"""
    from core import resolver

    if mode == "publication":
        from core.publication_update import suggest_publication
        return suggest_publication(paper)
    if mode == "format":
        return _differences(paper, paper, BATCH_FIELDS[mode], "本地规范化，保留作者顺序。", formatting=True)
    if mode == "bibkey":
        from core.extractor import generate_bibtex_key
        key = generate_bibtex_key(paper)
        return _differences(paper, {"bibtex_key": key}, BATCH_FIELDS[mode], "按当前 BibTeX 键规则生成。")
    if mode == "impact":
        from core.journal_impact import query_impact_factor
        venue = normalize_venue(paper.get("venue"))
        if not venue:
            return Suggestion(paper, {}, "未填写期刊名称。")
        factor = query_impact_factor(venue)
        if not factor:
            return Suggestion(paper, {}, "没有找到准确匹配的期刊影响因子。")
        return _differences(paper, {"impact_factor": factor}, BATCH_FIELDS[mode],
                            f"{venue} · 请核实影响因子所属年度。")
    if mode not in ("find", "doi"):
        raise ValueError("未知的题录核对方式。")

    doi = valid_doi(paper.get("doi"))
    if doi:
        source, candidate = resolver.lookup_doi(paper, doi)
        note = f"{source} · {doi}"
        keys = CITATION
    elif not empty(paper.get("doi")):
        return Suggestion(paper, {}, "DOI 格式有误，请先核实。")
    elif mode == "doi":
        return Suggestion(paper, {}, "没有 DOI。可在论文详情中使用“查找 DOI”。")
    else:
        if empty(paper.get("title")):
            return Suggestion(paper, {}, "请先填写标题。")
        fields = clean_fields(paper, ("title", "authors", "year", "venue"))
        doi, confidence, source, candidate = resolver.resolve_doi(fields)
        doi = valid_doi(doi)
        if source != "auto" or not doi:
            if candidate:
                return Suggestion(paper, {}, "匹配证据不足或存在歧义，请手动核实候选。\n"
                                  f"{candidate.get('title') or ''}  {candidate.get('doi') or ''}")
            return Suggestion(paper, {}, "未找到匹配的 DOI，请核对题录或网络连接。")
        keys = ("doi", *CITATION)
        note = f"题录匹配 · {doi} · 匹配分 {confidence:.0f}/100"

    if not candidate:
        return Suggestion(paper, {}, "Crossref 和 OpenAlex 未返回可验证的题录。可打开出版社页面核对 DOI。")
    if (valid_doi(candidate.get("doi")) or "").lower() != doi.lower():
        return Suggestion(paper, {}, "返回的 DOI 缺失或与查询不符，已跳过。")
    if candidate.get("url"):
        # 只采用当前 DOI 的规范链接，保留用户自行维护的全文地址。
        candidate = dict(candidate, url=f"https://doi.org/{quote(doi)}" if empty(paper.get("url")) else "")
    if valid_doi(paper.get("doi")):
        candidate, warning = doi_record(paper, candidate)
        values = differences(paper, clean_fields(candidate, keys))
        preferred = preferred_doi_fields(paper, candidate) & values.keys()
        if warning:
            note += "\n" + warning
        elif not values:
            note += " · 没有可补充或修改的字段。"
        return DOISuggestion(paper, values, note, frozenset(preferred), bool(warning))
    if resolver.titles_conflict(paper.get("title"), candidate.get("title")):
        return Suggestion(paper, {}, "标题明显不符，已跳过。请核实 DOI。")
    return _differences(paper, candidate, keys, note)


@dataclass(frozen=True)
class Batch:
    library: LibraryFile
    papers: tuple[dict, ...]
    displayed: dict | None = None


def prepare_batch(db, ids, *, pdf_rows=None) -> Batch:
    """查库后即释放读事务，不在联网期间占用数据库。"""
    library = library_file(db)
    ids = list(dict.fromkeys(ids))
    papers = {}
    with read_snapshot(db) as conn:
        for i in range(0, len(ids), 500):
            group = ids[i:i + 500]
            marks = ",".join("?" for _ in group)
            for row in conn.execute(f"SELECT * FROM papers WHERE id IN ({marks})", group):
                papers[row["id"]] = dict(row)
    if len(papers) != len(ids) or library_file(db) != library:
        raise ValueError("所选论文或文献库已变更，请刷新后重新选择。")
    displayed = None
    if pdf_rows is not None:
        displayed = {p["id"]: (p.get("file_path"), p.get("sha256")) for p in pdf_rows}
    return Batch(library, tuple(papers[pid] for pid in ids), displayed)


def apply_batch(db, batch: Batch, mode: str, updates: dict[int, dict], *, reviewed=()) -> Path:
    """写锁内重新核对所选论文，整批共用一个备份和一个事务。"""
    allowed = BATCH_FIELDS.get(mode)
    if not allowed or not updates:
        raise ValueError("未选择有效的更新。")
    originals = {p["id"]: p for p in batch.papers}
    if mode in ("pdf", "model", "online", "smart", "publication"):
        from core.local_review import check_files, check_links
        if mode in ("online", "publication"):
            snapshots = []
            by_id = {r.paper["id"]: r for r in reviewed}
            for pid, fields in updates.items():
                source = by_id.get(pid)
                if (not source or source.paper != originals.get(pid)
                        or not fields.items() <= source.values.items()):
                    raise ValueError("所选字段不在本次联网核对结果中。")
        else:
            snapshots = check_files(batch, updates, reviewed)
    with maintenance_transaction(db) as conn:
        if library_file(db) != batch.library:
            raise ValueError("文献库已切换，请重新核对。")
        for pid, fields in updates.items():
            if pid not in originals or not fields or clean_fields(fields, allowed) != fields:
                raise ValueError("字段或记录不属于本次核对。")
            row = conn.execute("SELECT * FROM papers WHERE id = ?", (pid,)).fetchone()
            if not row or dict(row) != originals[pid]:
                raise ValueError(f"论文 #{pid} 在预览后已变更，请重新核对。")
        if mode in ("pdf", "model", "online", "smart"):
            check_links(conn, db, snapshots, updates)
        backup = safety_backup(db, "metadata")
        if mode in ("pdf", "model", "smart"):
            # 备份期间用户可能移动文件，提交前再检查状态。
            check_links(conn, db, snapshots, updates)
        for pid, fields in updates.items():
            assignments = ", ".join(f"{key} = ?" for key in fields)
            conn.execute(f"UPDATE OR ABORT papers SET {assignments}, updated_at = strftime('%s','now') "
                         "WHERE id = ?", (*fields.values(), pid))
            if mode == "impact" and originals[pid].get("venue"):
                # 不改写期刊表中用户单独维护的数值。
                conn.execute("INSERT OR IGNORE INTO journal_impact_factors (journal_name, impact_factor) "
                             "VALUES (?, ?)", (originals[pid]["venue"], fields["impact_factor"]))
    return backup
