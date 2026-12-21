import re
import logging
from typing import Dict, Tuple, Optional, List
import fitz

from core.byline import find_byline, plain_header, split_byline
from core.names import author_key, known_journal, normalize_authors

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

DOI_REGEX = r"(?<![A-Za-z0-9])10\.[0-9]{4,9}/[^\s，。！？、；：“”‘’]+"
YEAR_REGEX = r"(?<!\d)(?:18|19|20)\d{2}(?!\d)"
_REFERENCE = re.compile(
    r"^(?:(?:[IVX]+|\d+)[.、)]?\s*)?(?:references|bibliography|works cited|literature cited|参\s*考\s*文\s*献)"
    r"(?:$|[\s.:：\[])", re.I)
_CITATION = re.compile(r"^(?:\[\s*\d+\s*\]|\d+[.)]\s+|［\d+］)|\bet al\.", re.I)
_BODY = re.compile(
    r"^(?:(?:[IVX]+|\d+)[.、)]?\s+)?(?:abstract\b|keywords?\b|index terms\b|摘\s*要|关键词|"
    r"introduction\s*$|引言\s*$|related work\s*$)", re.I)
_DOI_LABEL = re.compile(r"^(?:doi\b|digital object identifier\b|https?://(?:dx\.)?doi\.org/)", re.I)
_DOI_PREFIX = re.compile(
    r"(?:(?:doi|digital object identifier)\s*[:：=]?\s*)?(?:(?:https?://)?(?:dx\.)?doi\.org/)?", re.I)
_VENUE = re.compile(
    r"^(?:IEEE (?:Transactions|Trans|Journal|Access|Letters)|ACM (?:Transactions|Computing)|"
    r"Proceedings of|Journal of|(?:19|20)\d\d (?:IEEE|ACM)|Applied Energy|Knowledge-Based Systems)\b|"
    r"\b(?:Vol\.?\s*\d+|Journal|International Conference|Symposium|Workshop)\b|学报|第\s*\d+\s*卷", re.I)


def correct_ocr_text(text: str) -> str:
    # 不对整页做姓名或机构名替换，避免把 China、Ting 等原本正确的文本改坏。
    return text.replace("\u200b", "").replace("\u00ad", "")


def _article_lines(text: str):
    """只读首页，移除 OCR Markdown 标记并在中英文参考文献标题处停止。"""
    for raw in text.partition("\f")[0].splitlines():
        line = re.sub(r"^#+\s*", "", raw.strip()).replace("**", "").strip()
        if _REFERENCE.match(line):
            break
        if line:
            yield line


def _front_lines(text: str):
    for line in _article_lines(text):
        if _BODY.match(line) or _CITATION.search(line):
            break
        yield line


def extract_text_from_pdf(pdf_path: str, max_pages: int = 5) -> Tuple[str, int]:
    text = ""
    total_pages = 0
    try:
        doc = fitz.open(pdf_path)
        total_pages = len(doc)
        for i in range(min(max_pages, total_pages)):
            page = doc[i]
            text += page.get_text("text") + "\n"
        doc.close()
    except Exception as e:
        logger.error(f"Failed to extract text from {pdf_path}: {e}")
    return text, total_pages


def _author_value(value, title):
    value = (value or "").strip()
    if (value == title or value.casefold() in {"cnki", "vip", "cqvip", "wanfang", "unknown", "author",
                                               "administrator", "microsoft office user"}
            or re.match(r"https?://", value, re.I)
            or re.fullmatch(r"(?:[\w-]+\.)+(?:com|org|cn|net|edu|gov)(?:/\S*)?", value, re.I)):
        return ""
    return value


def _filename_hints(result, path, meta):
    """只有题名、刊名或年份可交叉核对时，才用规范文件名补缺，不从文件名提取 DOI。"""
    from datetime import date
    from pathlib import Path
    from unicodedata import normalize

    def key(text):
        return "".join(c for c in normalize("NFKC", text or "").casefold() if c.isalnum())

    match = re.fullmatch(r"((?:19|20)\d\d)-([\u3400-\u9fff（）()：:·]{3,32})-(.+)", Path(path).stem)
    title = key(result["title"])
    if not match or len(title) < 8 or not key(match[3]).startswith(title):
        return ()
    year, venue = int(match[1]), match[2]
    if year > date.today().year + 1:
        return ()
    if not result.get("venue") and result.get("year") == year:
        result["venue"] = venue
        return ("venue",)
    if (not result.get("year") and key(result.get("venue")) == key(venue)
            and (meta.get("creationDate") or "").startswith(f"D:{year}")):
        result["year"] = year
        return ("year",)
    return ()


def _page_fields(doc, text):
    from core.chinese_front import extract_chinese_front
    from core.chinese_imprint import extract_chinese_imprint
    from core.ieee_front import extract_ieee_front
    from core.online_first import extract_online_first
    from core.publisher_front import extract_publisher_front

    if is_chinese_text(text):
        cover = extract_online_first(doc, text)
        if cover:
            return cover, "zh"
        front = extract_chinese_front(doc[0])
        if front:
            return {**front, **extract_chinese_imprint(doc)}, "zh"
    fields = extract_publisher_front(doc, text)
    if fields:
        return fields, "publisher"
    fields = extract_ieee_front(doc, text)
    return fields, "ieee" if fields else None


def extract_metadata_from_pdf(pdf_path: str) -> Dict[str, any]:
    """仅在本机读取。优先使用可验证的版面和出版字段，文字层缺失时才用本地 OCR。"""
    from core.local_ocr import scan_text, volume_from_header

    result = dict.fromkeys(("title", "authors", "year", "venue", "doi", "url", "volume", "issue", "pages"))
    result.update(text="", page_count=0, char_count=0, filename_hints=(), ocr_fields=())
    try:
        with fitz.open(pdf_path) as doc:
            meta = doc.metadata or {}
            result["page_count"] = len(doc)
            page = doc[0]
            text = page.get_text("text")
            # 缺少模型或个别 PDF 的字体/图像异常时，仍须保留原有题录。
            try:
                recognized = scan_text(page, text)
            except Exception as exc:
                logger.warning("本地 OCR 不可用：%s", type(exc).__name__)
                recognized = ""
            fields, layout = {}, None
            if recognized:
                text = recognized
            else:
                try:
                    fields, layout = _page_fields(doc, text)
                except Exception as exc:
                    logger.warning("首页版式未能识别：%s", type(exc).__name__)
            result.update(text=text, char_count=len(text.strip()), layout=layout)
            title = (meta.get("title") or "").strip()
            if not _usable_title(title):
                title = ""
            author = _author_value(meta.get("author"), title)
            parse_title = extract_title_from_ocr if recognized else extract_title_from_text
            parse_authors = extract_authors_from_ocr if recognized else extract_authors_from_text
            result["title"] = fields.get("title") or title or parse_title(text)
            byline = _author_value(fields.get("authors"), result["title"]) or author
            # 出版社 PDF 的 Author 属性常只存首位。仅在原署名顺序逐字对应时扩展。
            saved = normalize_authors(byline).split("; ") if byline else []
            byline_from_page = not saved and not layout
            if byline_from_page or len(saved) == 1:
                candidate = parse_authors(text)
                names = normalize_authors(candidate).split("; ")
                if byline_from_page or (len(names) > 1 and author_key(names[0])
                                        and author_key(names[0]) == author_key(saved[0])):
                    byline = candidate
                    byline_from_page = True
            result["authors"] = byline or None
            result["venue"] = fields.get("venue") or (extract_venue_from_text(text) if not layout else None)
            result["year"] = fields.get("year") or (extract_year_from_text(text) if not layout else None)
            for key in ("volume", "issue", "pages", "url"):
                result[key] = fields.get(key)
            # 两个来源给出不同 DOI 时，不允许据任意一个自动关联论文。
            ids = {doi.lower() for doi in (extract_doi_from_text(text), fields.get("doi")) if doi}
            if len(ids) == 1 and not fields.get("doi_uncertain"):
                result["doi"] = ids.pop()
            result["doi_uncertain"] = bool(fields.get("doi_uncertain") or len(ids) > 1 or
                                           (not result["doi"] and re.search(r"\b10\.\d{3,}/", text)))
            if recognized:
                result["local_ocr"] = True
                result["ocr_fields"] = tuple(k for k in ("title", "authors", "venue", "year", "doi")
                                             if result[k] and not ((k == "title" and title) or
                                                                   (k == "authors" and author and not byline_from_page)))
            if layout == "zh":
                result["filename_hints"] = _filename_hints(result, pdf_path, meta)
                if not result["volume"] and fields.get("year") and fields.get("issue"):
                    try:
                        volume = volume_from_header(page, fields["year"])
                    except Exception as exc:
                        logger.warning("图片刊头识别失败：%s", type(exc).__name__)
                    else:
                        if volume:
                            result.update(volume=volume, ocr_fields=("volume",))
    except Exception as exc:
        logger.error("Failed to extract metadata from %s: %s", pdf_path, exc)
        result["error"] = str(exc)
    return result


def _doi_token(raw: str) -> Optional[str]:
    from core.doi import valid_doi

    # DOI 本身可以含括号、分号和多层斜杠。仅剥离句末标点和不配对的外层括号。
    token = raw.rstrip(".,;!?\"'*`")
    for left, right in (("(", ")"), ("[", "]"), ("<", ">")):
        if token.endswith(right) and token.count(right) > token.count(left):
            token = token[:-1]
        if token.count(left) != token.count(right):
            return None
    # 行尾断开的 DOI 不可用其前半段关联文献。
    if token.endswith(("-", "/")):
        return None
    return valid_doi(token.rstrip(".,;"))


def extract_doi_from_text(text: str) -> Optional[str]:
    """只接受可归属本文的单一 DOI。参考文献和正文中引用的数据集不参与匹配。"""
    candidates = set()
    identified = False
    body = False
    for line in _article_lines(text):
        if _CITATION.search(line):
            break
        body = body or bool(_BODY.match(line))
        # 首页页脚常单列 Digital Object Identifier，正文中提到的 DOI 则不采信。
        if body and not line.lower().startswith("digital object identifier"):
            continue
        line = line.replace("](", " ")
        matches = list(re.finditer(DOI_REGEX, line))
        if not matches:
            continue
        if _DOI_PREFIX.fullmatch(line[:matches[0].start()].strip(" [<(")):
            identified = True
        for match in matches:
            if len(re.findall(r"10\.[0-9]{4,9}/", match.group())) > 1:
                return None
            doi = _doi_token(match.group())
            if not doi:
                return None
            candidates.add(doi.lower())
    return next(iter(candidates)) if identified and len(candidates) == 1 else None


def extract_year_from_text(text: str) -> Optional[int]:
    """优先采用出版日期，避免把 DOI 数字、收稿日期或高频引文年份作为发表年。"""
    from datetime import date

    published, copyright_years, headers = set(), set(), set()
    body = False
    for line in _article_lines(text):
        body = body or bool(_BODY.match(line))
        if _CITATION.search(line):
            break
        line = re.sub(DOI_REGEX, "", line)
        for marker, years in (
            (r"(?:^|[.;]\s*)published\b|\b(?:date of publication|available online|publication date)\b|"
             r"出版日期|网络首发|出版时间", published),
            (r"©|\(c\)|copyright", copyright_years),
        ):
            match = re.search(rf"(?:{marker})[^;；]{{0,45}}?({YEAR_REGEX})", line, re.I)
            if match:
                years.add(int(match.group(1)))
        if not body and (_VENUE.search(line) or known_journal(line) or re.fullmatch(r"\(?\d{4}\)?年?", line)):
            headers.update(map(int, re.findall(YEAR_REGEX, line)))
    for years in (published, copyright_years, headers):
        plausible = {year for year in years if year <= date.today().year + 1}
        if plausible:
            return next(iter(plausible)) if len(plausible) == 1 else None
    return None


def is_chinese_text(text: str) -> bool:
    return bool(re.search(r'[\u4e00-\u9fff]', text))


def _usable_title(title: str) -> bool:
    return bool(title and not re.search(
        r"^(?:《[^》]+》\s*)?网络首发论文\s*$|^Contents lists available at |^journal homepage\s*:"
        r"|^(?:untitled\b|microsoft (?:word|powerpoint)\b|document\d*$|无标题|未命名|https?://|doi\s*[:：])"
        r"|\.(?:pdf|docx?|tex|dvi)$", title, re.I))


def _title_and_end(lines: List[str]) -> Tuple[Optional[str], int]:
    """返回题名和最后一行的位置，避免把跨行题名的后半段当作作者。"""
    for index, line in enumerate(lines[:12]):
        if not _usable_title(line) or _DOI_LABEL.match(line) or re.search(DOI_REGEX, line):
            continue
        if re.search(r"@|©|\bcopyright\b|^(?:authors?|received|accepted|published|available online)\b|"
                     r"^(?:作者|收稿日期|出版日期|基金项目)|\b(?:university|institute of)\b", line, re.I):
            continue
        if _VENUE.search(line) or known_journal(line):
            continue
        title = re.sub(r"^(?:title|题目|标题)\s*[:：]\s*", "", line, flags=re.I)
        if len(lines) == index + 1 and re.search(r"[,，;；、]", title) and len(split_byline(title)) > 1:
            # 有些识别片段只有一行完整署名，不能将其误作题名。
            return None, index - 1
        if sum(c.isalpha() for c in title) < 3:
            continue
        minimum = 4 if is_chinese_text(title) else 12
        if index + 1 < len(lines):
            authors, position = find_byline(lines, index)
            if authors and position == index + 1 and len(normalize_authors(authors).split("; ")) > 1:
                minimum = min(minimum, 7)
            if authors and index + 1 < position <= index + 4:
                # 连续题名行有时不以介词结尾，以下一行独立署名作为边界。
                tail = lines[index + 1:position]
                if all(len(t) < 150 and not _VENUE.search(t)
                       and not re.search(r"@|©|doi\b|https?://|[，;；]|^\d|大学|学院", t, re.I) for t in tail):
                    for part in tail:
                        title += ("" if is_chinese_text(title) or title.endswith("-") else " ") + part
                    index = position - 1
            elif not authors and re.search(
                    r"(?::|：|\b(?:of|for|in|to|and|using|on|with|the|by|from|a|an|via))$", title, re.I):
                continuation = lines[index + 1]
                if not re.search(r"@|©|^(?:authors?\b|作者)|\bdoi\b|https?://", continuation, re.I):
                    title += " " + continuation
                    index += 1
        if sum(c.isalpha() for c in title) >= minimum and len(title) <= 350:
            return title, index
    return None, len(lines)


def extract_title_from_text(text: str) -> Optional[str]:
    return _title_and_end(list(_front_lines(text)))[0]


def _ocr_front(text: str) -> str:
    """去掉扫描件上跨行的会议名、会期以及位于卷期之前的刊头。"""
    lines = list(_article_lines(plain_header(correct_ocr_text(text))))
    for i, line in enumerate(lines[:12]):
        if re.match(r"^journal homepage\s*:", line, re.I):
            lines = lines[i + 1:]
            break
        if re.search(r"第\s*\d+\s*卷\s*第\s*\d+\s*期", "".join(lines[max(0, i - 3):i + 1])):
            lines = lines[i + 1:]
            break
        if i < 4 and re.match(r"^(?:19|20)\d\d\s+.*\b(?:IEEE|ACM|Conference)\b", line, re.I):
            for j in range(i + 1, min(i + 4, len(lines))):
                if (re.search(r"\b(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z.]*\s+\d", lines[j], re.I)
                        and re.search(YEAR_REGEX, lines[j])):
                    lines = lines[j + 1:]
                    break
            break
    for i, line in enumerate(lines[:12]):
        if re.match(r"^SCIENTIA SINICA", line, re.I):
            for j in range(i + 1, min(i + 4, len(lines))):
                if re.match(r"^SCIENCE CHINA PRESS", lines[j], re.I):
                    lines = lines[j + 1:]
                    break
            break
    # 页边水印和脚注常被切成独立的标点、字母或数字，不能把它们接到跨行题名后面。
    clean = []
    for line in lines:
        if sum(c.isalpha() for c in line) < 2 or re.search(
                r"杂志社|^(?:SCIENTIA SINICA|SCIENCE CHINA PRESS|.{0,3}CrossMark)\b", line, re.I):
            continue
        if re.fullmatch(r"Check for(?: updates)?|updates?|\([A-Za-z]{2,8}", line, re.I):
            continue
        if clean and clean[-1].endswith(("和", "与", "及", "的", "基于")):
            if re.fullmatch(r"[a-z]{1,2}\.", line):
                continue
            if re.fullmatch(r"[\u3400-\u9fff]{3,30}[*†‡]?", line) and not _BODY.match(line):
                clean[-1] += line
                continue
        clean.append(line)
    return "\n".join(clean)


def extract_title_from_ocr(text: str) -> Optional[str]:
    title = extract_title_from_text(_ocr_front(text))
    return re.sub(r"(?<=[\u3400-\u9fff]):\s*(?=[\u3400-\u9fff])", "：", title.rstrip("*†‡")) if title else None


def extract_authors_from_text(text: str) -> Optional[str]:
    lines = list(_front_lines(text))[:65]
    title, title_end = _title_and_end(lines)
    authors, _ = find_byline(lines, title_end)
    if title and is_chinese_text(title) and authors and not is_chinese_text(authors):
        return None
    return authors


def extract_authors_from_ocr(text: str) -> Optional[str]:
    return extract_authors_from_text(_ocr_front(text))


def extract_emails_from_ocr(text: str) -> List[str]:
    emails = re.findall(r'([a-zA-Z0-9._-]+@[\w.-]+\.\w+)', text)
    return list(dict.fromkeys(e.lower() for e in emails))


def extract_venue_from_text(text: str) -> Optional[str]:
    for line in list(_front_lines(text))[:12]:
        if re.match(r"journal homepage\b", line, re.I):
            continue
        if journal := known_journal(line):
            return journal
        if _VENUE.search(line) and 5 < len(line) < 150 and not re.search(DOI_REGEX, line):
            return line
    return None


def needs_ocr(text: str) -> bool:
    return len(text.strip()) < 200


def format_author_name(author: str) -> str:
    if not author:
        return ''
    if ',' in author:  # Crossref 已经按「姓, 名」提供作者
        return author.strip()
    parts = author.strip().split()
    if len(parts) >= 2:
        last_name = parts[-1]
        first_name = ' '.join(parts[:-1])
        return f"{last_name}, {first_name}"
    return author

def format_authors_for_bibtex(authors_text: str) -> str:
    if not authors_text:
        return ''
    authors = [a.strip() for a in re.split('[;；]', authors_text) if a.strip()]
    formatted = [format_author_name(a) for a in authors]
    return ' and '.join(formatted)


# BibKey 生成模式
BIBKEY_MODE_SHORT = 'short'      # author2024
BIBKEY_MODE_MEDIUM = 'medium'    # author2024keyword
BIBKEY_MODE_LONG = 'long'        # author2024keywordtitle (3 words)

# 默认模式
_bibkey_mode = BIBKEY_MODE_MEDIUM

def set_bibkey_mode(mode: str):
    """设置BibKey生成模式"""
    global _bibkey_mode
    if mode in [BIBKEY_MODE_SHORT, BIBKEY_MODE_MEDIUM, BIBKEY_MODE_LONG]:
        _bibkey_mode = mode

def get_bibkey_mode() -> str:
    """获取当前BibKey生成模式"""
    return _bibkey_mode

def generate_bibtex_key(paper: Dict, mode: str = None) -> str:
    """
    生成BibTeX Key
    
    模式:
    - short: author2024 (仅作者+年份)
    - medium: author2024keyword (作者+年份+标题首个关键词)
    - long: author2024keywordtitle (作者+年份+标题前3个词)
    
    Args:
        paper: 论文信息字典
        mode: 生成模式，None则使用全局设置
    """
    use_mode = mode or _bibkey_mode
    
    # 统一作者分隔符，兼容 Crossref 的“姓, 名”表示法。
    from core.names import normalize_authors
    authors = normalize_authors(paper.get('authors'))
    first_author = 'unknown'
    if authors:
        first_author_full = authors.split(';')[0].strip()
        # 处理中文名和英文名
        if re.search(r'[\u4e00-\u9fff]', first_author_full):
            # 中文名：取第一个字（姓）
            first_author = first_author_full[0] if first_author_full else 'unknown'
        elif "," in first_author_full:
            first_author = first_author_full.partition(",")[0]
        else:
            # 未倒置的英文姓名使用最后一个词。
            parts = first_author_full.split()
            first_author = parts[-1].lower() if parts else 'unknown'
    
    # 清理作者名中的特殊字符
    first_author = re.sub(r'[^a-zA-Z\u4e00-\u9fff]', '', first_author).lower()
    if not first_author:
        first_author = 'unknown'
    
    # 年份
    year = paper.get('year', '0000') or '0000'
    
    # 根据模式生成key
    if use_mode == BIBKEY_MODE_SHORT:
        return f"{first_author}{year}"
    
    # 提取标题关键词
    title = paper.get('title') or ''
    # 移除常见的停用词
    stopwords = {'a', 'an', 'the', 'of', 'for', 'and', 'or', 'in', 'on', 'to', 'with', 'by', 'from', 'as', 'is', 'are', 'was', 'were', 'be', 'been', 'being', 'at', 'into', 'through', 'during', 'before', 'after', 'above', 'below', 'between', 'under', 'over'}
    
    # 提取标题中的单词
    title_words = re.findall(r'\b[a-zA-Z]+\b', title.lower())
    # 过滤停用词和太短的词
    keywords = [w for w in title_words if w not in stopwords and len(w) > 2]
    
    if use_mode == BIBKEY_MODE_MEDIUM:
        # 取第一个关键词
        keyword = keywords[0] if keywords else ''
        return f"{first_author}{year}{keyword}"
    
    # BIBKEY_MODE_LONG: 取前3个关键词
    short_title = ''.join(keywords[:3]) if keywords else ''
    return f"{first_author}{year}{short_title}"


def extract_patent_info_from_text(text: str) -> Dict[str, any]:
    """手动粘贴、OCR 结果和 PDF 文字层共用一套证书字段解析。"""
    from core.patent_fields import parse
    return parse(text)


# 软著正则 - 支持空格分隔的字段名
# 软 件 名 称： 或 软件名称：
SOFTWARE_NAME_REGEX = r'软\s*件\s*名\s*称[：:\s]*([^\n]+?)(?=\n|简称|V\d|著)'
SOFTWARE_NAME_REGEX2 = r'软件名称[：:\s]*([^\n;；]+)'
VERSION_REGEX = r'[Vv][\d.]+(?:\.\d+)?(?:版)?'
# 登\n记\n号： 或 登记号：
REGISTRATION_NUMBER_REGEX = r'登\s*记\s*号[：:\s]*(\d{4}SR\d+)'
REGISTRATION_NUMBER_REGEX2 = r'(\d{4}SR\d+)'
# 著 作 权 人： 或 著作权人：
COPYRIGHT_HOLDER_REGEX = r'著\s*作\s*权\s*人[：:\s]*([^\n]+?)(?=\n|开发|首次)'
COPYRIGHT_HOLDER_REGEX2 = r'著作权人[：:\s]*([^\n;；]+)'
# 开发完成日期
DEV_COMPLETE_DATE_REGEX = r'开\s*发\s*完\s*成\s*日\s*期[：:\s]*(\d{4}[年\-\/.]\s*\d{1,2}[月\-\/.]\s*\d{1,2}\s*日?)'
DEV_COMPLETE_DATE_REGEX2 = r'开发完成日期[：:\s]*(\d{4}[年\-\/.]\d{1,2}[月\-\/.]\d{1,2}日?)'


def extract_software_info_from_text(text: str) -> Dict[str, any]:
    result = {
        'software_name': None,
        'version': None,
        'registration_number': None,
        'copyright_holder': None,
        'development_date': None
    }
    try:
        # 软件名称
        for regex in [SOFTWARE_NAME_REGEX, SOFTWARE_NAME_REGEX2]:
            match = re.search(regex, text, re.DOTALL)
            if match:
                name = match.group(1).strip()
                name = re.sub(r'\s+', '', name)  # 移除所有空白
                
                # 提取版本号
                version_match = re.search(VERSION_REGEX, text)
                if version_match:
                    version = version_match.group(0)
                    result['version'] = version if version.lower().endswith('版') else version
                    # 从名称中移除版本号
                    name = re.sub(r'[Vv][\d.]+(?:\.\d+)?(?:版)?', '', name).strip()
                
                result['software_name'] = name
                break
        
        # 登记号
        for regex in [REGISTRATION_NUMBER_REGEX, REGISTRATION_NUMBER_REGEX2]:
            match = re.search(regex, text)
            if match:
                result['registration_number'] = match.group(1)
                break
        
        # 著作权人
        for regex in [COPYRIGHT_HOLDER_REGEX, COPYRIGHT_HOLDER_REGEX2]:
            match = re.search(regex, text, re.DOTALL)
            if match:
                holder = match.group(1).strip()
                holder = re.sub(r'\s+', '', holder)
                result['copyright_holder'] = holder
                break
        
        # 开发完成日期
        for regex in [DEV_COMPLETE_DATE_REGEX, DEV_COMPLETE_DATE_REGEX2]:
            match = re.search(regex, text)
            if match:
                date_str = match.group(1)
                date_str = re.sub(r'\s+', '', date_str)
                result['development_date'] = date_str
                break

    except Exception as e:
        logger.error(f"Failed to extract software copyright info: {e}")

    return result


def is_patent_info_complete(patent_info: Dict[str, any]) -> bool:
    """
    检查专利信息是否完整
    关键字段：专利号、发明名称、发明人、专利权人
    """
    critical_fields = ['patent_number', 'title', 'inventors', 'patentee']
    missing_fields = []
    
    for field in critical_fields:
        if not patent_info.get(field):
            missing_fields.append(field)
    
    if missing_fields:
        logger.warning(f"Patent info incomplete, missing: {missing_fields}")
        return False
    
    return True


def is_software_info_complete(software_info: Dict[str, any]) -> bool:
    """
    检查软著信息是否完整
    关键字段：软件名称、登记号、著作权人、开发完成日期
    """
    critical_fields = ['software_name', 'registration_number', 'copyright_holder', 'development_date']
    missing_fields = []
    
    for field in critical_fields:
        if not software_info.get(field):
            missing_fields.append(field)
    
    if missing_fields:
        logger.warning(f"Software info incomplete, missing: {missing_fields}")
        return False
    
    return True


def is_patent_certificate(text: str) -> bool:
    from core.patent_fields import is_certificate
    return is_certificate(text)


def validate_patent_number(patent_number: str) -> tuple[bool, str]:
    """
    验证专利号格式
    返回: (是否有效, 错误信息)
    标准格式: ZL + 4位年 + 1位类型 + 7位序号 + . + 1位校验位
    例如: ZL202211551727.X
    """
    if not patent_number or not patent_number.strip():
        return False, "专利号不能为空"
    
    pn = patent_number.strip().upper()
    
    if not pn.startswith('ZL'):
        return False, "专利号必须以'ZL'开头"
    
    pn = pn.replace(' ', '')
    
    if len(pn) != 16:
        return False, f"专利号必须为16位，当前: {len(pn)}位"
    
    if not re.match(r'^ZL\d{4}[1-9]\d{6,7}[.][X\d]$', pn):
        return False, "专利号格式不正确，请检查: ZL202211551727.X"
    
    return True, ""


def is_software_certificate(text: str) -> bool:
    software_keywords = ['软件名称', '登记号', '著作权人', '开发完成日期', 'SR', '软著']
    matches = sum(1 for kw in software_keywords if kw in text)
    return matches >= 3


def extract_certificate_info(certificate_path: str, use_ocr: bool = False) -> Dict[str, any]:
    """
    提取证书信息
    1. 优先使用PDF直接文本提取
    2. 如果关键字段缺失较多，自动尝试OCR补救
    3. use_ocr=True时强制使用OCR
    
    Args:
        certificate_path: 证书文件路径
        use_ocr: 是否强制使用OCR
    """
    # 基础提取只在本机运行。经授权的导入补识在查重后单独进行。
    from core.local_ocr import local_ocr_page as ocr_pdf_page
    from core.patent_fields import inventor_candidates, read_form, reconcile, uncertain_names, verified_scan
    certificate_path = str(certificate_path)
    result = {
        'type': None,
        'data': {},
        'extraction_method': None,
        'review_fields': ()
    }

    try:
        text = ""
        ocr_text = None
        
        if certificate_path.lower().endswith(('.png', '.jpg', '.jpeg', '.bmp', '.tif', '.tiff')):
            # 图片文件必须使用OCR
            try:
                text = ocr_pdf_page(certificate_path, 0)
                result['extraction_method'] = 'ocr'
            except Exception as e:
                logger.warning(f"OCR failed for image: {e}")
                return result
        elif certificate_path.lower().endswith('.pdf'):
            # PDF文件先尝试直接提取文本
            text, _ = extract_text_from_pdf(certificate_path, max_pages=2)
            result['extraction_method'] = 'pdf_text'
            logger.info(f"PDF direct extraction: {len(text)} chars")
            
            # 如果文本太少，尝试OCR
            if use_ocr or (len(text.strip()) < 100 and not is_patent_certificate(text)):
                try:
                    recognized = ocr_pdf_page(certificate_path, 0)
                    if recognized and not recognized.startswith("[OCR "):
                        text = recognized
                        result['extraction_method'] = 'ocr'
                except Exception as e:
                    logger.warning(f"OCR failed: {e}")
        else:
            # 其他文件直接读取
            with open(certificate_path, 'r', encoding='utf-8') as f:
                text = f.read()
            result['extraction_method'] = 'text_file'

        scanned = result["extraction_method"] == "ocr"
        # 全页 OCR 偶尔把证书上的中文标签读成英文。此时表格复读也能确定证书类型。
        form = ""
        if scanned and not text.startswith("[OCR ") and (is_patent_certificate(text)
                or re.search(r"专利|ZL\s*2|授权公告", text, re.I)):
            form = read_form(certificate_path)
            if not is_patent_certificate(text) and is_patent_certificate(form):
                # 即使全页字段不足以判定证书类型，也可能保留了可供核对的发明人。
                text, form = form, text

        if is_patent_certificate(text):
            result['type'] = 'patent'
            fields = extract_patent_info_from_text(text)
            has_text_number = bool(fields.get("patent_number"))
            trusted_names = not scanned and bool(fields.get("inventors"))
            alternate = ""
            if scanned:
                alternate = form
            elif result["extraction_method"] == "pdf_text" and not all(fields.values()):
                alternate = ocr_pdf_page(certificate_path, 0)
            if alternate and is_patent_certificate(alternate):
                other = extract_patent_info_from_text(alternate)
                if result["extraction_method"] == "ocr":
                    fields, result["review_fields"] = reconcile(fields, other)
                else:
                    # 文字层优先，OCR 仅在编号相符时补空，不能抹掉清晰的原文。
                    merged, _ = reconcile(fields, other)
                    if any(not fields[key] and merged[key] for key in fields):
                        fields = {key: value or merged[key] for key, value in fields.items()}
                        result["extraction_method"] = "pdf+ocr"
            if scanned or (result["extraction_method"] == "pdf+ocr" and not has_text_number):
                fields, result["review_fields"], result["inventor_candidates"] = verified_scan(
                    fields, text, alternate, result["review_fields"], certificate_path, trusted_names=trusted_names
                )
            else:
                result["inventor_candidates"] = inventor_candidates(text, alternate)
            names = fields.get("inventors")
            if uncertain_names(names) or (result["inventor_candidates"] and not names):
                result["review_fields"] = tuple(sorted(set(result["review_fields"]) | {"inventors"}))
                fields["inventors"] = None
            result["data"] = fields

        elif is_software_certificate(text):
            result['type'] = 'software'
            result['data'] = extract_software_info_from_text(text)
            result['data']['software_name'] = result['data'].get('software_name') or result['data'].get('title')
            
            # 检查关键字段缺失情况，如果缺失>=4个则尝试OCR补救
            missing_count = sum(1 for k in ['software_name', 'registration_number', 'copyright_holder', 'development_date', 'version'] 
                               if not result['data'].get(k))
            
            if missing_count >= 4 and result['extraction_method'] == 'pdf_text':
                try:
                    logger.info(f"Software info incomplete (missing {missing_count} fields), trying OCR...")
                    ocr_text = ocr_pdf_page(certificate_path, 0)
                    ocr_result = extract_software_info_from_text(ocr_text)
                    ocr_result['software_name'] = ocr_result.get('software_name') or ocr_result.get('title')
                    
                    # 用OCR结果补充缺失字段
                    for key in result['data']:
                        if not result['data'].get(key) and ocr_result.get(key):
                            result['data'][key] = ocr_result[key]
                            logger.info(f"Filled {key} from OCR")
                    
                    result['extraction_method'] = 'pdf+ocr'
                except Exception as e:
                    logger.warning(f"OCR remedy failed: {e}")
            
            logger.info("已提取软著信息")
        else:
            logger.info("未检测到证书")

        result['raw_text'] = text

    except Exception as e:
        logger.error(f"Failed to extract certificate info: {e}")
        result['error'] = str(e)

    return result
