"""按 DOI 核对 Crossref 登记的资助号。索引次序不能证明论文中的资助位次。"""
import re
import unicodedata
from urllib.parse import quote

import config
from core import resolver
from core.doi import valid_doi
from core.funding_extract import GrantHit
from core.i18n import tr

_DASHES = str.maketrans("‐‑‒–—−", "------")


def _number(raw):
    if not isinstance(raw, str) or len(raw) > 192:
        return None
    value = unicodedata.normalize("NFKC", raw).translate(_DASHES).strip(" ")
    # 不拆分含分隔符的混合字段，拒绝网址、DOI、公式及控制字符。
    if (re.fullmatch(r"[^\W_][\w ./()-]{0,95}", value)
            and any(c.isdecimal() for c in value) and not valid_doi(value)
            and "//" not in value and ".." not in value
            and not re.match(r"www\.|(?:[a-z0-9-]+\.)+[a-z]{2,}/", value, re.IGNORECASE)):
        return value
    return None


def lookup_grants(doi: str, title: str) -> list[GrantHit]:
    """仅发送 DOI。成功但没有登记编号时返回空列表，失败或题录不符时抛出 ValueError。"""
    doi = valid_doi(doi)
    if not doi or len(doi) > 2048 or not doi.isprintable():
        raise ValueError(tr("请先核对论文 DOI。", "Check the paper DOI first."))
    prefix, suffix = doi.split("/", 1)
    url = f"{config.CROSSREF_API_URL}/{prefix}/{quote(suffix, safe='')}"
    result = resolver.make_request(url, timeout=10, retries=1)
    work = result.get("message") if isinstance(result, dict) and result.get("status", "ok") == "ok" else None
    if not isinstance(work, dict) or (valid_doi(work.get("DOI")) or "").lower() != doi.lower():
        raise ValueError(tr("未取得 DOI 一致的 Crossref 记录。", "No matching DOI record from Crossref."))
    titles = resolver._alternatives(work.get("title"), work.get("original-title"))
    local = resolver.normalize_title(title)
    if local and not any(
        resolver.normalize_title(t) == local or
        (resolver._useful_title(title) and resolver._useful_title(t) and not resolver.titles_conflict(title, t))
        for t in titles
    ):
        raise ValueError(tr("Crossref 题名无法与原文核实。", "Could not verify the Crossref title."))

    hits = {}
    funders = work.get("funder", [])
    invalid = tr("Crossref 资助字段格式异常。", "Invalid Crossref funding data.")
    if not isinstance(funders, list) or not all(
        isinstance(f, dict) and isinstance(f.get("award", []), list) for f in funders
    ):
        raise ValueError(invalid)
    for funder in funders:
        name = resolver._text(funder.get("name"))[:240]
        if not name.isprintable() or "<" in name or ">" in name:
            name = ""
        for raw in funder.get("award", []):
            if number := _number(raw):
                hits.setdefault(number.casefold(), GrantHit(number, 0, name))
    if not hits and any(f.get("award") for f in funders):
        raise ValueError(invalid)
    return list(hits.values())
