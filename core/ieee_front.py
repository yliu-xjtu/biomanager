"""离线解析 IEEE 论文的出版信息、首页题名与署名。"""
import re
from datetime import date
from html import unescape

from core.names import is_organization, normalize_authors

# IEEE Xplore 写入的 Subject 依次为刊会、出版年、卷、期、DOI。会议的卷期常为空格。
_SUBJECT = re.compile(
    r"([^;]{4,250});\s*((?:19|20)\d{2})\s*;\s*(\d{0,4})\s*;\s*(\d{0,4})\s*;\s*(10\.1109/.*)", re.IGNORECASE)
_JOURNAL = re.compile(
    r"(IEEE.{3,160}?),\s*VOL\.\s*(\d+),\s*NO\.\s*(\d+),\s*(?:[A-Z.]+\s+)?((?:19|20)\d{2})", re.IGNORECASE)
_STRIP = re.compile(
    r"((?:19|20)\d{2}\s+.{3,200}?)\s*\|[^|]*\bIEEE\b[^|]*\|\s*DOI:\s*(.+)", re.IGNORECASE)
_IDENTIFIER = re.compile(r"Digital Object Identifier\s*:?\s*(10\.\S+)", re.IGNORECASE)
_FRONT_ID = re.compile(r"(?:DOI\s*[:=]?\s*|https?://(?:dx\.)?doi\.org/)(10\.\S+)", re.IGNORECASE)
_MEMBER = re.compile(
    r",\s*(?:(?:graduate student|student|senior|life senior|life|associate|young)\s+)?"
    r"(?:member|fellow)\s*,\s*IEEE\b", re.IGNORECASE)


def _title(raw):
    text = unescape(raw)
    text = re.sub(r"<sup>\s*[*†‡]+\s*</sup>\s*$", "", text, flags=re.IGNORECASE)
    return " ".join(text.split()).rstrip("*†‡ ")


def _lines(page, strips=None):
    lines = []
    for block in page.get_text("dict", flags=0)["blocks"]:
        for line in block.get("lines", []):
            spans = line["spans"]
            if not spans:
                continue
            text = "".join(s["text"] for s in spans).strip()
            x, y = line["bbox"][:2]
            if strips is not None and "|" in text and (
                    x < page.rect.width * 0.06 or x > page.rect.width * 0.94 or y > page.rect.height * 0.9):
                strip = _STRIP.fullmatch(text)
                if strip:
                    strips.append(strip)
            if text and line["dir"][0] >= 0.95:
                lines.append((round(y), x, max(s["size"] for s in spans), text))
    return sorted(lines)


def _byline(lines, size):
    # 仅在标题与摘要之间取字号最大的署名行。ORCID 图标会将作者与会员头衔断开。
    biggest = max((s for _, _, s, _ in lines), default=0)
    if not (7 <= biggest < size):
        return None
    pieces = [t for _, _, s, t in lines if s >= biggest - 0.4]
    raw = " ".join(pieces)
    if len(pieces) > 1 and not re.search(r"[,;]|\band\b", raw):
        # 分栏署名无逗号，顺序为先行后列。
        raw = "; ".join(pieces)
    raw = _MEMBER.sub("", raw)
    names = []
    for part in re.split(r"\s*,\s*|\s+and\s+|\s*;\s*", raw):
        name = re.sub(r"^and\s+", "", part.strip()).rstrip("0123456789*†‡ ")
        if not name:
            continue
        if (not 2 <= len(name.split()) <= 7 or is_organization(name)
                or not re.fullmatch(r"[^\W\d_][^\d_@:/()<>]+", name)):
            return None
        names.append(name)
    return "; ".join(names) or None


def _heading(lines, height, metadata):
    # 出版社元数据中的标题可能含脚注，缺少元数据时按首页大字号连续行合并跨行题名。
    top = []
    for row in lines:
        if row[0] > height * 0.48 or re.match(r"Abstract\b|Index Terms\b|Introduction\b", row[-1], re.IGNORECASE):
            break
        top.append(row)
    size = max((s for _, _, s, _ in top), default=0)
    positions = [i for i, row in enumerate(top) if size >= 13 and row[2] >= size - 0.7]
    title = _title(metadata.get("title") or "")
    if re.match(r"untitled\b|microsoft (?:word|powerpoint)\b|document\d*$|https?://", title, re.IGNORECASE):
        title = ""
    if positions and not title:
        printed = _title(" ".join(top[i][-1] for i in positions))
        if sum(c.isalpha() for c in printed) >= 8:
            title = printed
    fields = {"title": title} if title else {}
    author = (metadata.get("author") or "").strip()
    if author.lower() not in {"", "unknown", "author", "administrator", "microsoft office user"} and author != title:
        fields["authors"] = normalize_authors(author)
    elif positions:
        names = _byline(top[positions[-1] + 1:], size)
        if names:
            fields["authors"] = names
    return fields


def _page_numbers(doc, lines, height):
    """要求首尾页在同一侧印有页码，且页码差与 PDF 页数一致。"""
    if len(doc) < 2:
        return None
    first = [(y / height, int(t)) for y, _, _, t in lines
             if (y < 0.085 * height or y > 0.91 * height) and re.fullmatch(r"[1-9]\d{0,5}", t)]
    if not first:
        return None
    tail = doc[-1]
    last = [(y / tail.rect.height, int(t)) for y, _, _, t in _lines(tail)
            if re.fullmatch(r"[1-9]\d{0,5}", t)]
    ranges = {(a, b) for y1, a in first for y2, b in last
              if abs(y1 - y2) < 0.015 and b - a == len(doc) - 1}
    if len(ranges) == 1:
        a, b = ranges.pop()
        return f"{a}-{b}"
    return None


def extract_ieee_front(doc, text=None):
    """仅识别有 IEEE 出版标记的文档。不得从正文引用、下载时间或 DOI 编号推断题录。"""
    if not len(doc):
        return {}
    metadata = doc.metadata or {}
    subject = _SUBJECT.fullmatch((metadata.get("subject") or "").strip())
    page = doc[0]
    if text is None:
        text = page.get_text()
    if not subject and "IEEE" not in text.upper():
        return {}

    fields = {}
    identifiers = []
    if subject:
        venue, year, volume, issue, doi = subject.groups()
        fields.update(venue=venue.strip(), year=int(year))
        if volume:
            fields["volume"] = volume
        if issue:
            fields["issue"] = issue
        identifiers.append(doi)

    height = page.rect.height
    strips = []
    lines = _lines(page, strips)
    for strip in strips:
        fields.setdefault("venue", strip[1].strip())
        fields.setdefault("year", int(strip[1][:4]))
        identifiers.append(strip[2])
    for y, _, _, line in lines:
        if y > 0.09 * height:
            break
        header = _JOURNAL.fullmatch(line)
        if header:
            for key, value in zip(("venue", "volume", "issue", "year"), header.groups()):
                fields.setdefault(key, int(value) if key == "year" else value)
    if not fields:
        return {}
    if fields["year"] > date.today().year + 1:
        fields.pop("year")
    fields.update(_heading(lines, height, metadata))
    pages = _page_numbers(doc, lines, height)
    if pages:
        fields["pages"] = pages

    # 期刊首页脚注中的独立标记即使在文档文字流的正文之后也可用。
    front = True
    for y, _, _, line in lines:
        if re.match(r"^(?:(?:[IVX]+|\d+)\.?\s*)?(?:references|bibliography)\b", line, re.IGNORECASE):
            break
        if re.match(r"^(?:Abstract|Index Terms|Introduction)\b|^\[\d+\]", line, re.IGNORECASE):
            front = False
        marker = _IDENTIFIER.fullmatch(line) if front or y > height * 0.55 else None
        if front and y < height * 0.35 and not marker:
            marker = _FRONT_ID.fullmatch(line)
        if marker:
            identifiers.append(marker[1])
    if identifiers:
        candidates = {raw.strip().rstrip(".").lower() for raw in identifiers}
        candidate = candidates.pop() if len(candidates) == 1 else ""
        if (re.fullmatch(r"10\.1109/[a-z0-9][a-z0-9._/-]*[a-z0-9]", candidate)
                and not re.search(r"10\.\d{4,9}/", candidate[8:])):
            fields["doi"] = candidate
        else:
            fields["doi_uncertain"] = True
    return fields
