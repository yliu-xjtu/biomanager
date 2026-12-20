"""主动联网核对已有题录。查询和建议不修改数据库或附件。"""
from collections import defaultdict
from dataclasses import dataclass
import re
from urllib.parse import quote

import config
from core import resolver
from core.doi import valid_doi
from core.metadata import CITATION, Suggestion, clean_fields, differences, doi_record, empty, preferred_doi_fields
from core.names import author_keys


@dataclass(frozen=True)
class OnlineSuggestion(Suggestion):
    manual: bool
    corroborated: frozenset = frozenset()
    disputed: frozenset = frozenset()
    doi_preferred: frozenset = frozenset()

    @property
    def defaults(self):
        return set() if self.manual else super().defaults | set(self.doi_preferred)


def _identity(paper, title):
    """题名截断时，只在候选可逐字印证误落入作者栏的后半句时允许人工选择。"""
    local = resolver.normalize_title(paper.get("title"))
    remote = resolver.normalize_title(title)
    if not remote:
        return None
    if local == remote:
        return "题名一致"
    fragment = resolver.normalize_title(paper.get("authors"))
    if (len(fragment) >= 6 and remote == resolver.normalize_title(local + " " + fragment)
            and len(remote) >= 25):
        return "作者栏疑似题名续行"
    if (resolver._VERSIONS.findall(local) == resolver._VERSIONS.findall(remote)
            and resolver.title_similarity(local, remote) >= 95):
        return "题名相近"
    return None


def _query(paper, doi):
    if doi:
        # 指定 DOI 后不按题名寻找替代品，且仅接受回传同一 DOI 的记录。
        return [("Crossref", resolver.query_crossref_by_doi(doi)),
                ("OpenAlex", resolver.query_openalex_by_doi(doi))]
    # 旧库中首作者和年经常不正确。只发送题名，在本地比较其余证据。
    title = paper["title"].strip()
    return [("Crossref", row) for row in resolver.query_crossref(title)] + [
        ("OpenAlex", row) for row in resolver.query_openalex(title)]


def _names(value):
    return author_keys(value)


def _combine(rows, *, omit_conflicts=False):
    """只在同一 DOI 内补齐缺项。优先采用 Crossref 的正式出版日期。"""
    candidate = {}
    warnings = []
    conflicts = set()
    for _, row in rows:
        if resolver.titles_conflict(candidate.get("title"), row.get("title")):
            return {}, ["同一 DOI 对应多个不符的题名，请核实原文。"], set(CITATION)
        before, extra = _names(candidate.get("authors")), _names(row.get("authors"))
        if before and extra and before != extra:
            if extra[:len(before)] == before:
                candidate["authors"] = row["authors"]
            elif before[:len(extra)] != extra:
                warnings.append("不同来源的作者或顺序不一致。")
                conflicts.add("authors")
        if (candidate.get("year") and row.get("year")
                and row["year"] not in (candidate["year"], candidate.get("year_online"))):
            warnings.append("不同来源的出版年不一致。")
            conflicts.add("year")
        if (candidate.get("venue") and row.get("venue")
                and resolver.normalize_title(candidate["venue"]) != resolver.normalize_title(row["venue"])):
            warnings.append("不同来源的期刊或会议名称不一致。")
            conflicts.add("venue")
        for key in ("volume", "issue", "pages"):
            if candidate.get(key) and row.get(key) and candidate[key] != row[key]:
                warnings.append("不同来源的卷期或页码不一致。")
                conflicts.add(key)
        for key in (*CITATION, "doi", "year_online", "year_print", "type"):
            if not candidate.get(key) and row.get(key):
                candidate[key] = row[key]
    if omit_conflicts:
        for key in conflicts:
            candidate.pop(key, None)
    return candidate, list(dict.fromkeys(warnings)), conflicts


def _corroborated(rows, values):
    """同一 DOI 下，两个独立索引均给出相同字段。重复的单源命中只算一次。"""
    matched = defaultdict(set)
    for source, row in rows:
        for key, value in clean_fields(row, ("authors", "year", "venue", "title")).items():
            if key not in values:
                continue
            if key == "authors":
                same = _names(value) == _names(values[key])
            else:
                same = str(value).casefold() == str(values[key]).casefold()
            if same:
                matched[key].add(source)
    return frozenset(key for key, sources in matched.items() if len(sources) > 1)


def suggest_online(db, paper, *, include_matches=False):
    """为批量或单篇预览提供建议，明确冲突时不开放 DOI 写入。"""
    doi = valid_doi(paper.get("doi"))
    if not doi:
        if not empty(paper.get("doi")):
            return Suggestion(paper, {}, "DOI 格式有误，请先核实。")
        title = resolver._useful_title(paper.get("title"))
        if (not title or title.endswith("网络首发论文") or title.startswith("journal homepage")
                or re.search(r"\b\d+ \d{4} \d+ \d+$", title)
                or re.match(r"^(?:[A-Za-z]:[\\/]|/|\\\\|https?://)", paper["title"].strip(), re.I)):
            return Suggestion(paper, {}, "缺少可检索的题名。请先核对标题或从 PDF 重新提取。")

    groups = defaultdict(list)
    matched = {}
    for source, row in _query(paper, doi):
        identifier = valid_doi(row.get("doi")) if row else None
        if not identifier:
            continue
        key = identifier.casefold()
        if doi and key != doi.casefold():
            continue
        row = resolver.local_record(paper, row)
        reason = _identity(paper, row.get("title"))
        groups[key].append((source, row))
        if doi or reason:
            matched.setdefault(key, reason or "DOI 一致")
    if not matched:
        note = "未查到可验证的题录，请核对 DOI、题名或网络连接。"
        return Suggestion(paper, {}, note + ("可打开出版社页面核对。" if doi else ""))
    if len(matched) != 1:
        return Suggestion(paper, {}, "多个 DOI 的题名相近，请先核对原文。\n" + "、".join(list(matched)[:3]))

    identifier, reason = next(iter(matched.items()))
    rows = groups[identifier]
    if resolver.has_han(paper.get("title")) and any(
            _identity(paper, row.get("title")) == "题名一致" for _, row in rows):
        # 只采纳可直接印证中文原题的来源，不让同一 DOI 的英文译名否决原文。
        rows = [(s, r) for s, r in rows if resolver.has_han(r.get("title"))]
        reason = "题名一致"
    candidate, warnings, conflicts = _combine(rows, omit_conflicts=include_matches)
    if not candidate:
        return Suggestion(paper, {}, warnings[0])
    warning = ""
    if doi:
        candidate, warning = doi_record(paper, candidate)
        if not candidate:
            return Suggestion(paper, {}, warning)
        if warning:
            if include_matches:
                return Suggestion(paper, {}, warning)
            warnings.append(warning)
    elif resolver.titles_conflict(paper.get("title"), candidate.get("title")):
        return Suggestion(paper, {}, "DOI 对应的题名明显不符，已跳过。请核对原文。")
    sources = "、".join(dict.fromkeys(source for source, _ in rows))
    notes = [f"{sources} · {identifier} · {reason}", *warnings]
    year, online = candidate.get("year"), candidate.get("year_online")
    if year and online and year != online:
        notes.append(f"正式出版 {year} 年，在线发表 {online} 年。")

    manual = bool(warnings) or (bool(paper.get("title")) and reason != "题名一致")
    if not doi and resolver.calculate_confidence(paper, candidate) < config.DOI_MATCH_THRESHOLD:
        manual = True
    preferred = frozenset()
    if doi:
        if not manual:
            preferred = preferred_doi_fields(paper, candidate)
        candidate.pop("doi", None)
    else:
        owner = db.get_paper_by_doi(identifier) if db is not None else None
        if owner and owner["id"] != paper.get("id"):
            return Suggestion(paper, {}, f"DOI {identifier} 已归属论文 #{owner['id']}。"
                              "请先核对是否为会议、期刊等不同版本，已跳过本条。")

    # 不采纳搜索结果中的任意外链，不覆盖现有全文链接。
    candidate.pop("url", None)
    if doi and not warning and empty(paper.get("url")):
        candidate["url"] = f"https://doi.org/{quote(doi)}"
    values = clean_fields(candidate, ("doi", *CITATION))
    if not include_matches:
        values = differences(paper, values)
    if not values:
        notes.append("没有可更新的字段。")
    elif manual:
        notes.append("请核实候选后逐项勾选。")
    corroborated = _corroborated(rows, values) if include_matches else frozenset()
    return OnlineSuggestion(paper, values, "\n".join(notes), manual, corroborated, frozenset(conflicts),
                            frozenset(preferred & values.keys()))
