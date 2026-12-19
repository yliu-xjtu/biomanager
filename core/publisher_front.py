"""从 ScienceDirect 刊头、独立会议页眉和版权页脚读取本篇题录。"""
import re
from dataclasses import dataclass
from datetime import date

from core.byline import split_byline
from core.names import is_organization

_IMPRINT = re.compile(
    r"(.{3,150}?)\s*,?\s+([1-9]\d{0,3})(?:\s*\((\d{1,3})\))?\s*"
    r"\(((?:19|20)\d{2})\)\s+([eE]?\d{1,8}(?:\s*[-–—]\s*\d{1,8})?)")
_EVENT = re.compile(
    r"((?:19|20)\d{2})\s+.{0,110}\b(?:conference|symposium|workshop|congress)\b.{0,150}", re.IGNORECASE)
_DOI = re.compile(r"(?:doi\s*:?\s*|https?://(?:dx\.)?doi\.org/)(10\.\d{4,9}/\S+)", re.IGNORECASE)
_REFS = re.compile(r"^(?:(?:[IVX]+|\d+)\.?\s+)?(?:references|bibliography)\b", re.IGNORECASE)
_BODY = re.compile(r"^(?:abstract\b|introduction\b|keywords\b|A\s*R\s*T\s*I\s*C\s*L\s*E\s+I\s*N\s*F\s*O)", re.IGNORECASE)


@dataclass(frozen=True)
class _Line:
    y: int
    x: float
    size: float
    text: str


def _lines(page):
    rows = []
    for block in page.get_text("dict", flags=0)["blocks"]:
        for line in block.get("lines", []):
            if line["dir"][0] < 0.95:
                continue
            spans = line["spans"]
            # 空格的字体有时比正文还大。按正文基线排列，同一行内忽略单位上标。
            main = max((s for s in spans if s["text"].strip()), key=lambda s: s["size"], default=None)
            if not main:
                continue
            text = "".join(s["text"] for s in spans if not (
                main["size"] < 12 and s["flags"] & 1 and re.fullmatch(r"[a-z\d, *†‡∗]+", s["text"])))
            if text.strip():
                rows.append(_Line(round(main["origin"][1]), line["bbox"][0], main["size"], " ".join(text.split())))
    return sorted(rows, key=lambda row: (row.y, row.x))


def _heading(rows, height, start, columns):
    front = []
    for row in rows:
        if row.y <= start:
            continue
        if row.y > height * 0.5 or _BODY.match(row.text):
            break
        front.append(row)
    title_size = max((line.size for line in front), default=0)
    if title_size < 12:
        return {}
    title_lines = [line for line in front if line.size >= title_size - 0.35]
    title = " ".join(line.text for line in title_lines).rstrip(" *†‡∗")
    if sum(c.isalpha() for c in title) < 8:
        return {}
    result = {"title": title}
    after = [line for line in front if line.y > title_lines[-1].y]
    if not after or after[0].size < 8:
        return result
    size = after[0].size
    byline = []
    for line in after:
        if abs(line.size - size) > 0.3:
            if not columns:
                break
            continue
        if columns and ("@" in line.text or is_organization(line.text)):
            continue
        byline.append(line.text.rstrip("*†‡∗"))
    # 会议分栏按行从左至右，期刊的逗号和下一位作者可能在另一个文本块。
    raw = ("; " if columns else " ").join(byline)
    # 部分 PDF 把单位标记压平到同一字号，无法靠 span 的上标位剔除。
    if names := split_byline(raw):
        result["authors"] = "; ".join(names)
        return result
    authors = []
    for part in re.split(r"[,;]|\s+and\s+", raw):
        name = re.sub(r"^and\s+", "", part.strip()).rstrip(" *†‡∗")
        if not name:
            continue
        if (not 2 <= len(name.split()) <= 7 or is_organization(name)
                or not re.fullmatch(r"[^\W\d_](?:[^\W\d_]|[ .’'‐-])+", name)):
            # 多个姓名可能连同带脚注的附属信息混入，避免只截取其中一位。
            return result
        authors.append(name)
    if authors:
        result["authors"] = "; ".join(authors)
    return result


def _identifiers(fields, candidates, prefix):
    if not candidates:
        return
    values = {s.casefold().rstrip(".,;") for s in candidates}
    doi = values.pop() if len(values) == 1 else ""
    if doi.startswith(prefix) and re.fullmatch(r"[a-z0-9][a-z0-9._-]*[a-z0-9]", doi[len(prefix):]):
        fields["doi"] = doi
    else:
        fields["doi_uncertain"] = True


def _journal(rows, height, subject):
    marker = next((line for line in rows if line.y < height * 0.25 and
                   re.match(r"journal homepage\s*:", line.text, re.IGNORECASE)), None)
    if not marker:
        return {}
    # 期刊可能采用文章号而非传统页码。按出版社引文保留原标识，不能把 PDF 页数当页码。
    header = [line for line in rows if line.y < marker.y]
    imprints = [m for line in header if (m := _IMPRINT.fullmatch(line.text))]
    parts = re.split(r"\.\s+doi\s*:\s*", subject.strip(), maxsplit=1, flags=re.IGNORECASE)
    meta = _IMPRINT.fullmatch(parts[0]) if len(parts) == 2 else None
    if meta:
        imprints.append(meta)
    if not imprints:
        return {}
    venue, volume, issue, year, pages = imprints[0].groups()
    fields = _heading(rows, height, marker.y, False)
    if not fields:
        return {}
    fields.update(venue=venue, volume=volume, year=int(year), pages=re.sub(r"\s*[-–—]\s*", "-", pages))
    if issue:
        fields["issue"] = issue
    # 页眉和属性指向不同的出版记录时，不将旧属性中的 DOI 用作自动归并键。
    if any(m.groups() != imprints[0].groups() for m in imprints[1:]):
        fields["doi_uncertain"] = True
        return fields
    ids = [parts[1]] if meta else []
    for line in rows:
        if _REFS.match(line.text):
            break
        if line.y >= height * 0.76 and (match := _DOI.fullmatch(line.text)):
            ids.append(match[1])
    _identifiers(fields, ids, "10.1016/")
    return fields


def _conference(doc, rows, height):
    event = next((line for line in rows if line.y < height * 0.09 and _EVENT.fullmatch(line.text)), None)
    if not event:
        return {}
    footer = []
    for line in rows:
        if _REFS.match(line.text):
            break
        if line.y > height * 0.89:
            footer.append(line.text)
    if not any(re.search(r"\b(?:IEEE|ACM)\b", line) for line in footer):
        return {}
    ids = [m[1] for t in footer if (m := _DOI.fullmatch(t))]
    if not ids:
        return {}
    fields = _heading(rows, height, event.y, True)
    if not fields:
        return {}
    fields.update(venue=event.text, year=int(event.text[:4]))
    _identifiers(fields, ids, "10.1109/" if any("IEEE" in line for line in footer) else "10.1145/")
    first = [int(t) for t in footer if re.fullmatch(r"[1-9]\d{0,5}", t)]
    if len(first) == 1 and len(doc) > 1:
        tail = doc[-1]
        last = first[0] + len(doc) - 1
        if any(line.y > tail.rect.height * 0.89 and line.text == str(last) for line in _lines(tail)):
            fields["pages"] = f"{first[0]}-{last}"
    return fields


def extract_publisher_front(doc, text=None):
    """提取有明确出版标记的页面，不以 PDF 的单个 Author 属性替代完整署名。"""
    if not len(doc):
        return {}
    page = doc[0]
    text = page.get_text() if text is None else text
    journal = "sciencedirect" in text.lower() or "elsevier.com/locate/" in text.lower()
    if not journal and not re.search(r"10\.(?:1109|1145)/", text):
        return {}
    rows = _lines(page)
    height = page.rect.height
    fields = (_journal(rows, height, (doc.metadata or {}).get("subject") or "") if journal
              else _conference(doc, rows, height))
    if fields.get("year", 0) > date.today().year + 1:
        fields.pop("year")
    return fields
