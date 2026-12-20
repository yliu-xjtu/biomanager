"""按原有 DOI 检查卷期、页码及出版年，另查本机首页的提前出版标记。"""
import re
from dataclasses import dataclass, replace
from urllib.parse import quote

from core import resolver
from core.doi import valid_doi
from core.metadata import BATCH_FIELDS, Suggestion, clean_fields, empty


@dataclass(frozen=True)
class Publication(Suggestion):
    status: str
    reliable: bool = False
    pdf_update: bool = False

    @property
    def defaults(self):
        return super().defaults if self.reliable else set()


def publisher_link(paper):
    """始终走 DOI 解析器，不执行来自 PDF 或远端响应的 URL。"""
    doi = valid_doi(paper.get("doi"))
    return "https://doi.org/" + quote(doi, safe="/") if doi else None


_EARLY_HEADER = re.compile(
    r"(?im)^(?:\s*(?:author(?:'s|’s)?\s+)?accepted manuscript\b|"
    r"\s*(?:journal pre-proof|uncorrected proof|article in press)\b|"
    r"\s*IEEE [^\n]{0,150}\bearly access\b|"
    r"\s*this (?:article|paper) has been accepted for publication\b|"
    r"\s*(?:《[^》\n]{1,70}》)?网络首发论文\s*$)"
)


def compare_front(result, batch):
    """卷页信息本身不能证明 PDF 过期。只对有明确首页标记的文件提示获取新版。"""
    if not result.reliable or result.status not in ("已有卷期", "已有卷页") or not batch.displayed:
        return result
    path, sha = batch.displayed.get(result.paper["id"], (None, None))
    if not path:
        return result
    from core.front_page import first_page
    text, problem = first_page(batch.library.path, {"file_path": path, "sha256": sha})
    if problem:
        return replace(result, note=f"{result.note} · {problem}，未核对本地版本")
    header = re.sub(r"[ \t]+", " ", text[:1600])
    if not _EARLY_HEADER.search(header):
        return result
    return replace(result, status="可查新版 PDF", pdf_update=True,
                   note="本地首页有首发或录用稿标记，出版社已分配卷页。可打开出版社页面核对新版 PDF。\n" + result.note)


def _citation(candidate):
    fields = clean_fields(candidate, BATCH_FIELDS["publication"])
    # IEEE 的 Early Access 占位符并非真实卷期；文章编号也可用作定位符。
    if (fields.get("volume") or "").casefold() in ("pp", "early access", "in press", "0", "00"):
        fields.pop("volume", None)
        fields.pop("issue", None)
    for key in ("volume", "issue", "pages"):
        if key not in fields:
            continue
        text = fields[key]
        if (len(text) > 64 or not re.fullmatch(r"[\w .:/()\-‐‑–—]+", text)
                or text.lower() in {"n/a", "none", "null", "unknown", "tbd", "0", "00", "early access"}
                or (key == "pages" and re.fullmatch(r"1\s*[-‐‑–—]+\s*1", text))):
            fields.pop(key)
    return fields


def suggest_publication(paper):
    doi = valid_doi(paper.get("doi"))
    if not doi:
        return Publication(paper, {}, "请先查找或更正 DOI。", "缺 DOI")
    title = resolver.normalize_title(paper.get("title"))
    if not title:
        return Publication(paper, {}, "请先补全标题再核对。", "缺标题")
    source, remote = resolver.lookup_doi(paper, doi)
    if not remote or (valid_doi(remote.get("doi")) or "").casefold() != doi.casefold():
        return Publication(paper, {}, "未获得同一 DOI 的记录，请核对 DOI 或稍后重试。", "未查到")
    other = resolver.normalize_title(remote.get("title"))
    exact = title == other
    if (not other or resolver.titles_conflict(title, other)
            or (not exact and resolver.title_similarity(title, other) < 90)):
        return Publication(paper, {}, f"{source} 标题不符或缺失，已跳过。{remote.get('title') or ''}", "请核对 DOI")
    if remote.get("type", "article") not in ("article", "journal-article", "proceedings-article"):
        return Publication(paper, {}, "该 DOI 未指向期刊或会议论文，请核实正式出版 DOI。", "待核实")
    fields = _citation(remote)
    online, printed = remote.get("year_online"), remote.get("year_print")
    assigned = bool(fields.get("volume") and (fields.get("issue") or fields.get("pages")))
    dates = []
    if online:
        dates.append(f"在线发表 {online} 年")
        if not printed and not empty(paper.get("year")):
            # 远端只提供网络年份，不能提议把已有的正式出版年回退到首发年。
            fields.pop("year", None)
    if printed:
        dates.append(f"印刷出版 {printed} 年")
    if assigned:
        status = "已有卷期" if fields.get("issue") else "已有卷页"
    elif printed:
        status = "已有出版年"
    elif online:
        status = "仅见在线日期"
        dates.append("尚无完整卷期或印刷信息，不能据此判断本地 PDF 版本")
    else:
        status = "信息不全"
    changes = {k: v for k, v in fields.items() if str(paper.get(k)) != str(v)}
    # 网络首发年和正式年份不同属正常情形，允许补其他空项；已有年份始终保留待选。
    conflict = any(not empty(paper.get(k)) and not (
        k == "year" and online and str(paper[k]) == str(online)
    ) for k in changes)
    if not exact:
        dates.append(f"题名近似，请核实《{remote.get('title')}》")
    if conflict:
        dates.append("与已有题录存在分歧，请核对后选择")
    if not changes:
        dates.append("没有可更新的字段")
    reliable = bool(exact and not conflict and (assigned or printed))
    note = " · ".join([f"{source} {doi}", status, *dates])
    return Publication(paper, changes, note, status, reliable)
