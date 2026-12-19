"""离线解析 IEEE 论文的出版信息、首页题名与署名。"""
import re
from datetime import date
from html import unescape
from unicodedata import normalize

from core.names import author_key, is_organization, normalize_authors

# IEEE Xplore 写入的 Subject 依次为刊会、出版年、卷、期、DOI。会议的卷期常为空格。
_SUBJECT = re.compile(
    r"([^;]{4,250});\s*((?:19|20)\d{2})\s*;\s*(\d{0,4})\s*;\s*(\d{0,4})\s*;\s*(10\.1109/.*)", re.IGNORECASE)
_JOURNAL = re.compile(
    r"(IEEE.{3,160}?),\s*VOL\.\s*(\d+),\s*(?:NO\.\s*(\d+),\s*)?(?:[A-Z.]+\s+)?((?:19|20)\d{2})",
    re.IGNORECASE)
_VENUE = (r"IEEE(?:/ACM)?\s+(?:(?:Transactions on|Journal of)\s+[A-Za-z][A-Za-z &/-]{2,110}?"
          r"|[A-Za-z][A-Za-z &/-]{2,95}\s+(?:Journal|Letters|Magazine)|Access)")
_SIMPLE = re.compile(rf"(?:\d+\s+)?({_VENUE})(?:,\s*Early Access)?(?:\s+\d+)?", re.IGNORECASE)
_ACCEPTED = re.compile(rf"accepted for publication in\s+({_VENUE})[.,]", re.IGNORECASE)
_CITATION = re.compile(r"Citation information:\s*DOI\s*:?\s*(10\.1109/[^\s,]+)", re.IGNORECASE)
_PUBLISHED = re.compile(r"\bDate of publication\s+[^;.\n]{0,30}?\b((?:19|20)\d{2})\b", re.IGNORECASE)
_STOP = re.compile(r"^(?:(?:[IVX]+|\d+)\.?\s+)?(?:Abstract|Index Terms|Introduction|References|Bibliography)\b",
                   re.IGNORECASE)
_STRIP = re.compile(
    r"((?:19|20)\d{2}\s+.{3,200}?)\s*\|[^|]*\bIEEE\b[^|]*\|\s*DOI:\s*(.+)", re.IGNORECASE)
_IDENTIFIER = re.compile(r"Digital Object Identifier\s*:?\s*(10\.\S+)", re.IGNORECASE)
_FRONT_ID = re.compile(r"(?:DOI\s*[:=]?\s*|https?://(?:dx\.)?doi\.org/)(10\.\S+)", re.IGNORECASE)
_MEMBER = re.compile(
    r"(?:,\s*|\s*\(\s*)(?:(?:graduate student|student|senior|life senior|life|associate|young)\s+)?"
    r"(?:member|fellow)\s*,\s*IEEE\b\)?", re.IGNORECASE)


def _title(raw):
    text = unescape(raw)
    text = re.sub(r"<sup>\s*[*†‡]+\s*</sup>\s*$", "", text, flags=re.IGNORECASE)
    return " ".join(text.split()).rstrip("*†‡ ")


def _key(text):
    return "".join(c for c in normalize("NFKC", text).casefold() if c.isalnum())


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
                main = max((s for s in spans if s["text"].strip()), key=lambda s: s["size"])
                # 会员标记和脚注会改变文本框的上沿，按同一行的主文字基线排序。
                lines.append((round(main["origin"][1]), x, main["size"], text))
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
        if (not 2 <= len(name.split()) <= 7 or is_organization(name) or "IEEE" in name
                or not re.fullmatch(r"[^\W\d_][^\d_@:/()<>]+", name)):
            return None
        names.append(name)
    return "; ".join(names) or None


def _heading(lines, height, metadata):
    # 出版社元数据中的标题可能含脚注，缺少元数据时按首页大字号连续行合并跨行题名。
    top = []
    for row in lines:
        if row[0] > height * 0.48 or _STOP.match(row[-1]):
            break
        if row[0] <= height * 0.09 and (_JOURNAL.fullmatch(row[-1]) or _SIMPLE.fullmatch(row[-1])):
            continue
        top.append(row)
    size = max((s for _, _, s, _ in top), default=0)
    positions = [i for i, row in enumerate(top) if size >= 13 and row[2] >= size - 0.7]
    title = _title(metadata.get("title") or "")
    if re.match(r"untitled\b|microsoft (?:word|powerpoint)\b|document\d*$|https?://", title, re.IGNORECASE):
        title = ""
    if positions:
        printed = _title(" ".join(top[i][-1] for i in positions))
        # 属性只含印刷题名首行时补齐续行，保留与印刷题名不相符的独立属性值。
        key = _key(title)
        if sum(c.isalpha() for c in printed) >= 8 and (
                not title or (len(key) >= 8 and _key(printed).startswith(key) and _key(printed) != key)):
            title = printed
    fields = {"title": title} if title else {}
    author = _MEMBER.sub("", (metadata.get("author") or "").strip())
    if (author.lower() not in {"", "unknown", "author", "administrator", "microsoft office user"}
            and not (_key(author) and _key(author) in _key(title))):
        fields["authors"] = normalize_authors(author)
    if positions:
        names = _byline(top[positions[-1] + 1:], size)
        saved = fields.get("authors", "")
        if names and (not saved or (";" not in saved and ";" in names and author_key(saved) == author_key(names))):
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


def _manuscript(lines, height, fields, identifiers):
    """录用稿可没有卷期。仅使用页首出版社声明和独立刊头，不从 DOI 编号或版权年份猜年份。"""
    header = []
    for y, _, size, line in lines:
        if y > 0.12 * height or _STOP.match(line):
            break
        if size <= 12:
            header.append(line)
        if y <= 0.09 * height and (simple := _SIMPLE.fullmatch(line)):
            fields.setdefault("venue", simple[1])
    text = " ".join(header)
    if not re.search(r"\baccepted for publication\b", text, re.IGNORECASE):
        return
    accepted = _ACCEPTED.search(text)
    if accepted:
        fields.setdefault("venue", accepted[1])
    for citation in _CITATION.finditer(text):
        identifiers.append(citation[1])
        # 旧版声明在 DOI 后写刊名，刊名可能在下一行。
        suffix = text[citation.end():].lstrip("., ")
        if venue := re.match(rf"({_VENUE})(?=$|[.,]|\s+\d+$)", suffix, re.IGNORECASE):
            fields.setdefault("venue", venue[1])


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
                if value:
                    fields.setdefault(key, int(value) if key == "year" else value)
    _manuscript(lines, height, fields, identifiers)
    heading = _heading(lines, height, metadata)
    if not fields and not identifiers:
        # 无刊头的作者稿只有明确出现 IEEE 会员署名时才采纳版面，避免把题名续行当作作者。
        byline = []
        for y, _, _, line in lines:
            if y > 0.48 * height or _STOP.match(line):
                break
            byline.append(line)
        if not heading.get("authors") or not heading.get("title") or not _MEMBER.search(" ".join(byline)):
            return {}
    fields.update(heading)
    if not fields:
        return {}
    pages = _page_numbers(doc, lines, height)
    if pages:
        fields["pages"] = pages

    # 期刊首页脚注中的独立标记即使在文档文字流的正文之后也可用。
    front = True
    years = set()
    for y, _, _, line in lines:
        if re.match(r"^(?:(?:[IVX]+|\d+)\.?\s*)?(?:references|bibliography)\b", line, re.IGNORECASE):
            break
        if (y < height * 0.1 or y > height * 0.55) and (published := _PUBLISHED.search(line)):
            years.add(int(published[1]))
        if re.match(r"^(?:Abstract|Index Terms|Introduction)\b|^\[\d+\]", line, re.IGNORECASE):
            front = False
        marker = _IDENTIFIER.fullmatch(line) if front or y > height * 0.55 else None
        if front and y < height * 0.35 and not marker:
            marker = _FRONT_ID.fullmatch(line)
        if marker:
            identifiers.append(marker[1])
    if len(years) == 1:
        fields.setdefault("year", years.pop())
    if fields.get("year", 0) > date.today().year + 1:
        fields.pop("year")
    if identifiers:
        candidates = {raw.strip().rstrip(".").lower() for raw in identifiers}
        candidate = candidates.pop() if len(candidates) == 1 else ""
        if (re.fullmatch(r"10\.1109/[a-z0-9][a-z0-9._/-]*[a-z0-9]", candidate)
                and not re.search(r"10\.\d{4,9}/", candidate[8:])):
            fields["doi"] = candidate
        else:
            fields["doi_uncertain"] = True
    return fields
