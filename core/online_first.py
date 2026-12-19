"""提取中文期刊网络首发封面，只有题名相符时才采纳下一页的出版信息。"""

import re
from datetime import date
from unicodedata import normalize

from core.chinese_front import _compact, _names
from core.chinese_imprint import _article_doi, extract_chinese_imprint

_COVER = re.compile(r"^《([^《》\n]{2,70})》\s*网络首发论文\s*$", re.MULTILINE)
_LABEL = re.compile(
    r"^(题目|题名|标题|作者|网络首发(?:时间|日期|地址)|引用格式|DOI|收稿日期|录用日期|"
    r"基金项目|作者单位|通讯作者|通信作者|网络首发|出版确认)\s*[:：]\s*", re.IGNORECASE | re.MULTILINE)
_CITE = re.compile(
    r"^(?P<authors>[^.．。]{2,200})[.．。](?P<title>.+?)\[J(?:/OL)?\][.．。]\s*(?P<venue>.+)", re.IGNORECASE)
_URL = re.compile(r"https://link\.cnki\.net/urlid/[\w.-]+\.\d{8}\.\d{4}\.\d{3}(?![\w/-])",
                  re.ASCII | re.IGNORECASE)


def _key(value):
    return "".join(c for c in normalize("NFKC", value).casefold() if c.isalnum())


def _pub_year(table):
    for key in ("网络首发日期", "网络首发时间"):
        match = re.match(r"(\d{4})[-./年](\d{1,2})[-./月](\d{1,2})(?!\d)", normalize("NFKC", table.get(key, "")))
        if match:
            try:
                year = date(*map(int, match.groups())).year
            except ValueError:
                continue
            if 1800 <= year <= date.today().year + 1:
                return year
    return None


def extract_online_first(doc, text=None) -> dict:
    if not len(doc):
        return {}
    if text is None:
        text = doc[0].get_text("text")
    if "网络首发" not in re.sub(r"\s+", "", text):
        return {}
    # 封面常先排版左侧标签列再排右侧值列，按坐标还原每行再读取折行的单元格。
    rows = [_compact(row.strip()) for row in doc[0].get_text("text", sort=True).splitlines() if row.strip()]
    cover = "\n".join(rows)
    heading = _COVER.search(cover)
    if not heading:
        return {}
    fields = {"venue": heading[1]}
    parts = _LABEL.split(cover[heading.end():])
    table = {}
    sources = []
    for label, raw in zip(parts[1::2], parts[2::2]):
        if label in ("网络首发", "出版确认"):
            break
        value = _compact(" ".join(raw.splitlines()).strip())
        if label.upper() == "DOI":
            sources.append((0, "DOI:" + normalize("NFKC", value)))
        else:
            table[label] = value

    title = table.get("题目") or table.get("题名") or table.get("标题")
    authors = table.get("作者", "")
    citation = table.get("引用格式", "")
    cited = _CITE.match(citation)
    if cited and _key(cited["venue"]).startswith(_key(fields["venue"])):
        title = title or cited["title"]
        if _key(title) == _key(cited["title"]) and not cited["authors"].endswith("等"):
            authors = authors or cited["authors"]
    if not title or "网络首发论文" in title or len(_key(title)) < 4 or len(title) > 260:
        return fields
    fields["title"] = title
    names = _names(authors)
    if names:
        fields["authors"] = "; ".join(names)
    if year := _pub_year(table):
        fields["year"] = year

    # 只读取标注给本文的链接和 DOI。首发平台的 URLID 和文章编号均不是 DOI。
    if citation and _key(title) in _key(citation):
        sources.append((0, "引用格式:" + normalize("NFKC", citation)))
    else:
        citation = ""
    fields.update(_article_doi(sources))
    urls = set(_URL.findall(table.get("网络首发地址", "") + " " + citation))
    if len(urls) == 1:
        fields["url"] = urls.pop()

    if len(doc) > 1 and _key(title) in _key(doc[1].get_text("text")[:1500]):
        # 不把首发说明页算入文章的篇幅。实际刊期优先于提前在线的年份。
        imprint = extract_chinese_imprint(doc[1:])
        if (imprint.get("doi_uncertain") or fields.get("doi_uncertain")
                or (fields.get("doi") and imprint.get("doi") and fields["doi"] != imprint["doi"])):
            fields.pop("doi", None)
            imprint.pop("doi", None)
            fields["doi_uncertain"] = True
        fields.update(imprint)
    return fields
