"""从论文文字层提取资助声明，保留编号首次出现的页码和可核对的原文。"""
import re
from dataclasses import dataclass
from unicodedata import normalize

import fitz

from core.i18n import tr


@dataclass(frozen=True)
class GrantHit:
    number: str
    page: int
    excerpt: str


_DASHES = str.maketrans("‐‑‒–—−", "------")
_HEADING = re.compile(
    r"^(?:(?:[IVX]+|\d+)[.)、]?\s+)?"
    r"(?:(?P<refs>references|bibliography|参\s*考\s*文\s*献)[.:]?(?=$|\s*\[)|"
    r"(?:funding|acknowledge?ments?|致\s*谢|基金项目)(?=$|[\s.:\[]))",
    re.IGNORECASE)
_BREAK = re.compile(
    r"(?<!\bNo)(?<!\bNos)\.(?=\s|$)|[。!?]|"
    r"\b(?:doi|digital object identifier|issn|orcid|article (?:id|number)|abstract|index terms|keywords|corresponding author|"
    r"received|revised|accepted|author contributions|conflict of interest|data availability)\b|"
    r"摘要|关键词|作者简介|通信作者|通讯作者|收稿|修回|文章编号|中图分类号", re.IGNORECASE)
_CUE = re.compile(
    r"\b(?:grants?(?!-)|awards?|funding|funded by|supported (?:in part )?by|financial support|"
    r"acknowledge?ments?|nsfc|nsf|national (?:natural )?science foundation|"
    r"national key (?:r&d|research and development) program(?:me)?)\b|"
    r"基\s*金|资\s*助|重点研发计划|科技计划|项目编?号|批准号|致\s*谢|"
    r"(?:项目|课题)(?=.{0,80}资助)", re.IGNORECASE)
_LEAD = re.compile(
    r"(?:\b(?:grants?|awards?|numbers?|nos?|nsfc|nsf|projects?|funding|under|"
    r"(?:foundation|program(?:me)?) of china)\.?|基金|项目号?|课题|资助|编号|批准号|计划|[(:#\[])\s*$", re.IGNORECASE)
_TOKEN = re.compile(
    r"(?<![A-Za-z0-9_/@+-])(?<!\d\.)[A-Za-z0-9][A-Za-z0-9_/-]{2,38}[A-Za-z0-9](?![A-Za-z0-9_/@-]|\.\d)")
_NOT_ID = re.compile(
    r"\d{4}|(?:19|20)\d\d[-/](?:\d{1,2}(?:[-/]\d{1,2})?|(?:19|20)\d\d)|"
    r"\d{4}-\d{4}-\d{4}-\d{3}[0-9X]|H2020", re.IGNORECASE)
_JOIN = re.compile(r"[\s,;、&]*(?:(?:and|和|及|与)\s*)?", re.IGNORECASE)


def _numbers(clause):
    """只接受资助语境下明确引出的编号，后续并列编号沿用同一标记。"""
    cue = _CUE.search(clause)
    if not cue:
        return
    previous = None
    for token in _TOKEN.finditer(clause, cue.end()):
        number = token.group()
        if sum(c.isdigit() for c in number) < 3 or _NOT_ID.fullmatch(number):
            continue
        start, end = token.span()
        lead = clause[max(0, start - 48):start]
        if not _LEAD.search(lead) and not (previous and _JOIN.fullmatch(clause[previous:start])):
            continue
        previous = end
        left = max(0, min(start - 150, len(clause) - 240))
        yield number, clause[left:left + 240].strip()


def extract_funding(path: str) -> list[GrantHit]:
    """按原文顺序返回每个资助号的首次出现。无可读文字时不能断定没有资助。"""
    hits = {}
    in_refs = readable = False
    try:
        with fitz.open(path) as doc:
            for page in doc:
                text = normalize("NFKC", page.get_text("text")).translate(_DASHES)
                text = text.replace("\u200b", "").replace("\u00ad\n", "").replace("\u00ad", "")
                lines = []
                for raw in text.splitlines():
                    line = raw.strip()
                    if not line:
                        continue
                    readable = readable or any(c.isalpha() for c in line)
                    heading = _HEADING.match(line)
                    if heading:
                        in_refs = bool(heading["refs"])
                    if not in_refs:
                        lines.append(line)
                # 保留有意义的连字符，例如跨行的 2024-YFB-123456。
                body = re.sub(r"(?<=-)\n", "", "\n".join(lines)).replace("\n", " ")
                for clause in _BREAK.split(body):
                    for number, snippet in _numbers(clause):
                        hits.setdefault(number.casefold(), GrantHit(number, page.number + 1, snippet))
    except (RuntimeError, OSError) as exc:
        raise ValueError(tr("无法读取 PDF。", "Cannot read PDF.")) from exc
    if not readable:
        raise ValueError(tr("PDF 没有可读取的文字。", "PDF contains no readable text."))
    return list(hits.values())
