"""中文期刊的出版信息。只采信刊头、规范文章编号、本文引用格式和连续页码。"""
import re
from collections import defaultdict
from datetime import date
from unicodedata import normalize

from core.doi import valid_doi

# ISSN (出版年) 期号 - 起始页 - 篇幅。部分旧版 PDF 用私用区字符排印连字符。
_ARTICLE = re.compile(
    r"文章编号:?\d{4}[-\ue000-\uf8ff]\d{3}[0-9Xx]\((\d{4})\)(\d{1,3})"
    r"[-\ue000-\uf8ff](\d{4,6})[-\ue000-\uf8ff](\d{2,3})(?!\d)"
)
_IMPRINT = re.compile(
    r"(?:(?<!\d)(\d{4})年)?第(\d{1,4})卷[,·]?第(\d{1,3})期"
    r"(?::(\d{1,6})[-~至](\d{1,6})(?!\d))?"
)
_CITE = re.compile(r"^(?:(?:本文|推荐)?引用格式|引用本文|本文引用)\s*:")
_REFERENCE = re.compile(r"^(?:参\s*考\s*文\s*献|references\b|\[\s*\d+\s*\])", re.IGNORECASE)
_BODY = re.compile(r"^(?:摘\s*要|关键词|abstract\b|引言|前言|[0-9]+[.、]?\s*引言)", re.IGNORECASE)
_DOI = re.compile(r"(?:\bdoi\s*:|https?://(?:dx\.)?doi\.org/)\s*([^\s,;。；、]*)", re.IGNORECASE)
_DASHES = str.maketrans("–—−‐‑", "-----")


def _lines(page):
    # 坐标排序处理 PDF 内部将页眉放在正文之后的情况。禁用图像解码。
    height = page.rect.height
    blocks = sorted(page.get_text("blocks", flags=0), key=lambda b: (b[1], b[0]))
    for block in blocks:
        for raw in block[4].splitlines():
            line = normalize("NFKC", raw).strip()
            if line:
                yield block[1] / height, line


def _numbers(lines):
    for top, line in lines:
        if top <= 0.1 or top >= 0.9:
            match = re.fullmatch(r"(\d{1,6})(?:\s*[·•]\s*[^0-9]+)?", line)
            if match and int(match[1]):
                yield int(match[1])


def _page_range(doc, lines):
    """无显式范围时，只用首、次、末三页的实际页码相互印证。"""
    starts = set(_numbers(lines))
    if not starts or len(doc) < 3:
        return None
    for index in (1, len(doc) - 1):
        starts.intersection_update(n - index for n in _numbers(_lines(doc[index])))
    if len(starts) == 1:
        first = starts.pop()
        return f"{first}-{first + len(doc) - 1}"


def _article_doi(lines):
    # 只取上部独立 DOI 标记或期刊明确标出的首页本文引用说明。
    # 两种语言各列一次相同 DOI 视为一项；互相矛盾或残缺时交给用户核对。
    sources = []
    in_body = False
    for i, (top, line) in enumerate(lines):
        if _REFERENCE.match(line):
            break
        if _BODY.match(line):
            in_body = True
        if _CITE.match(line):
            citation = [line]
            for _, more in lines[i + 1:i + 5]:
                if _REFERENCE.match(more):
                    break
                citation.append(more)
            sources.append("\n".join(citation))
        elif not in_body and top < 0.22 and re.search(r"10\.\d{4,9}/", line):
            if not _DOI.match(line):
                return {"doi_uncertain": True}
            sources.append(line)
    values = set()
    for source in sources:
        # 仅重接可确定是 DOI 注册机构编号的跨行断点，不猜测后缀。
        source = re.sub(r"10\.\n(?=\d{4,9}/)", "10.", source)
        matches = list(_DOI.finditer(source))
        if len(matches) != len(re.findall(r"10\.\d{4,9}/", source)):
            return {"doi_uncertain": True}
        for match in matches:
            token = match[1].rstrip(".,")
            if (not valid_doi(token) or not re.fullmatch(r"[a-zA-Z0-9./_()\-:]+", token)
                    or token.endswith(("-", "/")) or token.count("(") != token.count(")")
                    or len(re.findall(r"10\.\d{4,9}/", token)) != 1):
                return {"doi_uncertain": True}
            values.add(token.lower())
    if len(values) > 1:
        return {"doi_uncertain": True}
    return {"doi": values.pop()} if values else {}


def extract_chinese_imprint(doc):
    if not len(doc):
        return {}
    lines = list(_lines(doc[0]))
    if not any(re.search(r"[\u4e00-\u9fff]{2}", line) for _, line in lines):
        return {}
    values = defaultdict(set)
    header = []
    for top, line in lines:
        if _REFERENCE.match(line):
            break
        compact = re.sub(r"\s+", "", line).translate(_DASHES)
        if top < 0.14 and not re.search(r"收稿|接受|修回|摘要|基金|作者|关键词", compact):
            header.append(compact)
        if top < 0.6 and re.match(r"^(?:文章编号|中图分类号|文献标[识志]码|DOI\s*:)", line, re.IGNORECASE):
            article = _ARTICLE.search(compact)
            if article:
                year, issue, first, count = map(int, article.groups())
                values["year"].add(year)
                if issue:
                    values["issue"].add(str(issue))
                if first and count == len(doc):
                    values["pages"].add(f"{first}-{first + count - 1}" if count > 1 else str(first))

    for year, volume, issue, first, last in _IMPRINT.findall("".join(header)):
        if year:
            values["year"].add(int(year))
        if int(volume) and int(issue):
            values["volume"].add(str(int(volume)))
            values["issue"].add(str(int(issue)))
        if first and 0 < int(first) <= int(last):
            values["pages"].add(f"{int(first)}-{int(last)}")
    if "volume" in values:
        for line in header:
            published = re.fullmatch(r"(\d{4})年(?:\d{1,2}月(?:\d{1,2}日)?)?", line)
            if published:
                values["year"].add(int(published[1]))
    if "pages" not in values:
        pages = _page_range(doc, lines)
        if pages:
            values["pages"].add(pages)
    fields = {k: next(iter(v)) for k, v in values.items() if len(v) == 1}
    if "year" in fields and not 1800 <= fields["year"] <= date.today().year + 1:
        del fields["year"]
    fields.update(_article_doi(lines))
    return fields
