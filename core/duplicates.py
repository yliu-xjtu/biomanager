"""只读取已存的论文和附件信息，返回有直接证据的重复候选。"""

import re
import sqlite3
import unicodedata
from collections import defaultdict
from dataclasses import dataclass
from itertools import combinations

from core.doi import normalize_doi
from db.maintenance import read_snapshot


@dataclass(frozen=True, slots=True)
class DuplicatePair:
    left: dict
    right: dict
    reasons: tuple[str, ...]
    doi_conflict: bool


# 顺序也用于候选排序，标识符优先于题录信息。
_REASONS = {
    "doi": "DOI 相同",
    "file": "关联同一 PDF",
    "sha256": "PDF 指纹相同",
    "year": "标题和年份相同",
    "author": "标题和第一作者相同",
}
_MAX_GROUP = 32
_DOI = re.compile(r"10\.[0-9]{4,9}/\S+")
_SHA256 = re.compile(r"[a-fA-F0-9]{64}")
_HAN = r"[\u3400-\u9fff]"
_HAN_SPACES = re.compile(rf"(?<={_HAN})\s+|\s+(?={_HAN})")
_GENERIC_TITLES = {
    "untitled", "untitled document", "introduction", "editorial", "abstract",
    "preface", "summary", "book review", "table of contents", "correction",
    "corrigendum", "unknown title", "manuscript", "未命名文档", "参考文献", "编者的话",
    "前言", "内容摘要", "无标题论文", "标题未知",
}


def _text(value) -> str:
    return unicodedata.normalize("NFKC", value).casefold().strip() if isinstance(value, str) else ""


def _title(value) -> str:
    text = _text(value)
    if not text or text.endswith(".pdf"):
        return ""
    # 保留数字、小数点和 +、#、/ 等有语义的符号，避免混淆不同版本或术语。
    text = re.sub(r"""[\s:;,!?。、「」“”"'()\[\]{}—–‐‑-]+""", " ", text).strip(" .")
    text = _HAN_SPACES.sub("", text)
    # 短题名易重名，至少需要 8 个字母或数字，汉字按两个字符计。
    length = sum(char.isalnum() for char in text) + len(re.findall(_HAN, text))
    if length < 8 or text in _GENERIC_TITLES or not any(char.isalpha() for char in text):
        return ""
    return text


def _first_author(value) -> str:
    name = re.split(r";|、|\s+(?:and|&)\s+", _text(value), maxsplit=1)[0].strip()
    if name.count(",") == 1:
        family, given = name.split(",")
        name = f"{given} {family}"
    name = _HAN_SPACES.sub("", " ".join(name.replace(".", " ").split()))
    if name in {"unknown", "anonymous", "unknown author", "n/a", "none",
                "未知", "佚名", "匿名", "未知作者", "不详", "作者不详"}:
        return ""
    return name if sum(char.isalpha() for char in name) >= 2 else ""


def _paper_keys(row, doi: str) -> set[tuple]:
    keys = set()
    if _DOI.fullmatch(doi) and any(c.isalnum() for c in doi.partition("/")[2]):
        keys.add(("doi", doi))
    title = _title(row["title"])
    if title:
        year = str(row["year"]).strip()
        if re.fullmatch(r"[12][0-9]{3}", year):
            keys.add(("year", title, year))
        author = _first_author(row["authors"])
        if author:
            keys.add(("author", title, author))
    return keys


def _candidate_ids(keys_by_id: dict) -> set[tuple[int, int]]:
    # 论文按 id 读取。每项证据各自成组，不做传递闭包。
    groups = defaultdict(list)
    for paper_id, keys in keys_by_id.items():
        for key in keys:
            groups[key].append(paper_id)

    candidates = set()
    for ids in groups.values():
        if len(ids) > _MAX_GROUP:
            # 大组只列最小 ID 与其余成员，避免一个通用标题生成海量组合。
            candidates.update((ids[0], other) for other in ids[1:])
        elif len(ids) > 1:
            candidates.update(combinations(ids, 2))
    return candidates


def _pairs(conn: sqlite3.Connection, ids: tuple = ()) -> list[DuplicatePair]:
    # 只修改本游标的行工厂，避免影响调用方正在进行的事务。
    cursor = conn.cursor()
    cursor.row_factory = sqlite3.Row
    sql = "SELECT id, title, year, authors, doi FROM papers"
    if ids:
        sql += " WHERE id IN (?, ?)"
    keys_by_id, dois = {}, {}
    for row in cursor.execute(sql + " ORDER BY id", ids):
        # DOI 仅去常见前缀、首尾空白并转小写，不能按标题规则折叠不同标识符。
        raw = row["doi"] if isinstance(row["doi"], str) else None
        doi = (normalize_doi(raw) or "").lower()
        dois[row["id"]] = doi
        keys_by_id[row["id"]] = _paper_keys(row, doi)
    if len(keys_by_id) < 2:
        return []

    sql = """
        SELECT pf.paper_id, f.id, f.sha256 FROM paper_files pf
        JOIN pdf_files f ON f.id = pf.pdf_file_id
        WHERE f.id > 0 AND trim(f.path) <> ''
          AND f.parse_status IN ('success', 'needs_review', 'needs_ocr')
    """
    if ids:
        sql += " AND pf.paper_id IN (?, ?)"
    for row in cursor.execute(sql, ids):
        keys = keys_by_id.get(row["paper_id"])
        if keys is None:
            continue
        keys.add(("file", row["id"]))
        digest = row["sha256"]
        if isinstance(digest, str) and _SHA256.fullmatch(digest):
            keys.add(("sha256", digest.lower()))

    candidates = _candidate_ids(keys_by_id)
    # 大字段（摘要、笔记等）仅为候选加载一次，兼容 SQLite 较低的参数上限。
    needed = sorted({paper_id for pair in candidates for paper_id in pair})
    papers = {}
    for start in range(0, len(needed), 500):
        batch = needed[start:start + 500]
        placeholders = ",".join("?" for _ in batch)
        for row in cursor.execute(f"SELECT * FROM papers WHERE id IN ({placeholders})", batch):
            papers[row["id"]] = dict(row)

    result = []
    for left, right in candidates:
        shared = {key[0] for key in keys_by_id[left] & keys_by_id[right]}
        reasons = tuple(reason for key, reason in _REASONS.items() if key in shared)
        # 格式可疑的 DOI 不作匹配依据，但仍提示两侧非空值冲突。
        conflict = bool(dois[left] and dois[right] and dois[left] != dois[right])
        result.append(DuplicatePair(papers[left], papers[right], reasons, conflict))

    return sorted(result, key=lambda pair: (
        tuple(reason not in pair.reasons for reason in _REASONS.values()),
        pair.doi_conflict, pair.left["id"], pair.right["id"],
    ))


def find_duplicates(db) -> list[DuplicatePair]:
    """在同一只读快照上查找候选。单项证据超过 32 篇时只与组内最小 ID 配对。"""
    with read_snapshot(db) as conn:
        return _pairs(conn)


def pair_for_ids(conn: sqlite3.Connection, left_id: int, right_id: int) -> DuplicatePair | None:
    """在调用者的事务内复核任意两篇论文，不受整库展示时的大组数量限制。"""
    if left_id == right_id:
        return None
    pairs = _pairs(conn, (left_id, right_id))
    return pairs[0] if pairs else None
