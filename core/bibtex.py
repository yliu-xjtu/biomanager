"""论文引用。列表显示顺序决定输出顺序，库内稳定 ID 决定重名键归属。"""
import re

from core.doi import normalize_doi
from core.names import byline, is_organization


def _text(value):
    return " ".join(str(value or "").split())


def _entry_type(paper):
    kind = (paper.get("entry_type") or "article").lower()
    if kind == "conference" or (kind == "article" and paper.get("publication_type") == "conference"):
        return "inproceedings"
    return kind


def _pages(paper, separator):
    return re.sub(r"(?<=\d)\s*(?:--?|[–—])\s*(?=\d)", separator, _text(paper.get("pages")))


def _bibtex_key(paper):
    key = (paper.get("bibtex_key") or "").strip()
    return key or (f"paper{paper['id']}" if paper.get("id") is not None else "unknown0000")


def citation_keys(papers, library=(), *, assigned=None):
    """基于全库快照为选区分配引用键。优先保留已有键，不改写数据库。"""
    rows = list(papers)
    count = len(rows)
    selected = {p.get("id") for p in rows}
    rows.extend(p for p in library if p.get("id") not in selected)

    def priority(i):
        row = rows[i]
        # 老库中同名的键按 ID 排序，无库 ID 的独立记录则按文献身份排序。
        return (not (row.get("bibtex_key") or "").strip(), row.get("id") is None, row.get("id"),
                _bibtex_key(row), _text(row.get("doi")), _text(row.get("title")), _text(row.get("authors")))

    keys = [_bibtex_key(p) for p in rows]
    reserved = {key.casefold() for key in keys}
    used = set()
    fixed = set()
    if assigned:
        for i, row in enumerate(rows):
            suffix = assigned.get(row.get("id"))
            if suffix:
                keys[i] += f"_{suffix}"
                if keys[i].casefold() in used:
                    raise ValueError("引用键分配存在冲突。")
                used.add(keys[i].casefold())
                fixed.add(i)
    counts = {}
    for i in sorted(range(len(rows)), key=priority):
        if i in fixed:
            continue
        base = keys[i].casefold()
        if base in used:
            number = counts.get(base, 1) + 1
            while f"{base}_{number}" in reserved or f"{base}_{number}" in used:
                number += 1
            keys[i] += f"_{number}"
            counts[base] = number
        used.add(keys[i].casefold())
    return keys[:count]


def _name_parts(name):
    """保留机构名和中文姓名，兼容姓在前、名在前和首字母缩写。"""
    if is_organization(name) or re.search(r"[\u3400-\u9fff]", name):
        return name.strip("{}"), ""
    if "," in name:
        family, _, given = name.partition(",")
        return family.strip(), given.strip()
    parts = name.split()
    if len(parts) < 2:
        return name, ""
    surname_first = (parts[0].isalpha() and parts[0].isupper()) or all(
        re.fullmatch(r"[A-Z]\.?", p) for p in parts[1:])
    if len(parts[0].rstrip(".")) > 1 and surname_first:
        return parts[0], " ".join(parts[1:])
    last = len(parts) - 1
    while last > 1 and parts[last - 1].casefold() in {"van", "von", "der", "de", "da", "del", "la", "di"}:
        last -= 1
    return " ".join(parts[last:]), " ".join(parts[:last])


def _initials(given, dot=""):
    return " ".join(word[0].upper() + dot for word in re.findall(r"[^\W\d_]+", given))


def _bibtex_name(name):
    if is_organization(name):
        return "{" + name.strip("{}") + "}"
    family, given = _name_parts(name)
    return f"{family}, {given}" if given else family


def generate_bibtex_entry(paper):
    entry_type = _entry_type(paper)
    fields = []
    if paper.get("title"):
        fields.append(f"  title = {{{paper['title']}}}")
    if authors := byline(paper):
        fields.append("  author = {" + " and ".join(map(_bibtex_name, authors)) + "}")
    if paper.get("year"):
        fields.append(f"  year = {{{paper['year']}}}")
    if paper.get("venue"):
        field = "booktitle" if entry_type == "inproceedings" else "journal"
        fields.append(f"  {field} = {{{paper['venue']}}}")
    for key, field in (("doi", "doi"), ("url", "url"), ("volume", "volume"), ("issue", "number")):
        if paper.get(key):
            fields.append(f"  {field} = {{{paper[key]}}}")
    if paper.get("pages"):
        fields.append(f"  pages = {{{_pages(paper, '--')}}}")
    return f"@{entry_type}{{{_bibtex_key(paper)},\n" + ",\n".join(fields) + ("\n}" if fields else "}")


def export_bibtex(papers, *, library=()):
    papers = list(papers)
    keys = citation_keys(papers, library)
    return "\n\n".join(generate_bibtex_entry(dict(p, bibtex_key=key)) for p, key in zip(papers, keys))


def format_author_gbt7714(author):
    family, given = _name_parts(author)
    if is_organization(author):
        return family
    return f"{family.upper()} {_initials(given)}".strip()


_GBT_TYPES = {"article": "J", "inproceedings": "C", "proceedings": "C", "book": "M", "inbook": "M",
              "incollection": "M", "phdthesis": "D", "mastersthesis": "D", "techreport": "R", "patent": "P"}


def render_gbt7714(paper, style_root=None):
    """使用库中已有的题录字段，不推测缺失的会议地点、出版者等信息。"""
    kind = _entry_type(paper)
    names = byline(paper)
    title = _text(paper.get("title")).rstrip(".。")
    venue = _text(paper.get("venue"))
    authors = [format_author_gbt7714(name) for name in names[:3]]
    if len(names) > 3:
        chinese = re.search(r"[\u3400-\u9fff]", title or names[0])
        authors.append("等" if chinese else "et al")
    parts = []
    if authors:
        parts.append(", ".join(authors))
    if title:
        title += f"[{_GBT_TYPES.get(kind, 'Z')}]"
    source = ", ".join(filter(None, (venue, _text(paper.get("year")))))
    volume = _text(paper.get("volume"))
    if issue := _text(paper.get("issue")):
        volume += f"({issue})"
    source = ", ".join(filter(None, (source, volume)))
    if pages := _pages(paper, "-"):
        source = f"{source}: {pages}" if source else pages
    if kind in ("inproceedings", "incollection", "inbook") and title and venue:
        parts.append(f"{title}//{source}")
    else:
        parts.extend(filter(None, (title, source)))
    if doi := normalize_doi(paper.get("doi")):
        parts.append(f"DOI: {doi}")
    return ". ".join(parts).rstrip(".") + "." if parts else ""


def export_gbt7714(papers, csl_path=None):
    return "\n\n".join(render_gbt7714(p) for p in papers)


def _ieee_authors(paper):
    names = byline(paper)
    authors = []
    for name in names[:6]:
        family, given = _name_parts(name)
        authors.append(f"{_initials(given, '.')} {family}".strip())
    if len(names) > 6:
        return authors[0] + " et al."
    if len(authors) == 2:
        return " and ".join(authors)
    if len(authors) > 2:
        return ", ".join(authors[:-1]) + ", and " + authors[-1]
    return "".join(authors)


def render_ieee(paper):
    conference = _entry_type(paper) == "inproceedings"
    title, venue, year = (_text(paper.get(k)) for k in ("title", "venue", "year"))
    parts = []
    if venue:
        parts.append(("in " if conference else "") + venue)
    if conference and year:
        parts.append(year)
    for key, prefix in (("volume", "vol."), ("issue", "no.")):
        if value := _text(paper.get(key)):
            parts.append(f"{prefix} {value}")
    if pages := _pages(paper, "–"):
        parts.append(("pp. " if "–" in pages else "p. ") + pages)
    if not conference and year:
        parts.append(year)
    if doi := normalize_doi(paper.get("doi")):
        parts.append(f"doi: {doi}")
    text = ", ".join(parts)
    if title:
        text = f"“{title.rstrip('.,')},” {text}" if text else f"“{title.rstrip('.,')}.”"
    if authors := _ieee_authors(paper):
        text = f"{authors}, {text}" if text else authors
    return text + "." if text and not text.endswith((".", ".”")) else text


def export_ieee(papers):
    return "\n\n".join(f"[{i}] {render_ieee(p)}" for i, p in enumerate(papers, 1))
