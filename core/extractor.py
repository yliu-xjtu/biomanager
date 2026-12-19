import re
import logging
from typing import Dict, Tuple, Optional, List
import fitz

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

    if is_chinese_text(text):
        front = extract_chinese_front(doc[0])
        if front:
            return {**front, **extract_chinese_imprint(doc)}, "zh"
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
            result["authors"] = byline or (parse_authors(text) if not layout else None)
            result["venue"] = fields.get("venue") or (extract_venue_from_text(text) if not layout else None)
            result["year"] = fields.get("year") or (extract_year_from_text(text) if not layout else None)
            for key in ("volume", "issue", "pages"):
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
                                                                   (k == "authors" and author)))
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
        if not body and (_VENUE.search(line) or re.fullmatch(r"\(?\d{4}\)?年?", line)):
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
        r"^(?:untitled\b|microsoft (?:word|powerpoint)\b|document\d*$|无标题|未命名|https?://|doi\s*[:：])"
        r"|\.(?:pdf|docx?|tex|dvi)$", title, re.I))


def _title_and_end(lines: List[str]) -> Tuple[Optional[str], int]:
    """返回题名和最后一行的位置，避免把跨行题名的后半段当作作者。"""
    for index, line in enumerate(lines[:12]):
        if not _usable_title(line) or _DOI_LABEL.match(line) or re.search(DOI_REGEX, line):
            continue
        if re.search(r"@|©|\bcopyright\b|^(?:authors?|received|accepted|published|available online)\b|"
                     r"^(?:作者|收稿日期|出版日期|基金项目)|\b(?:university|institute of)\b", line, re.I):
            continue
        if _VENUE.search(line):
            continue
        title = re.sub(r"^(?:title|题目|标题)\s*[:：]\s*", "", line, flags=re.I)
        if index + 1 < len(lines) and re.search(
                r"(?::|：|\b(?:of|for|in|to|and|using|on|with|the|by|from|a|an|via))$", title, re.I):
            continuation = lines[index + 1]
            if not re.search(r"@|©|^(?:authors?\b|作者)|\bdoi\b|https?://", continuation, re.I):
                title += " " + continuation
                index += 1
        minimum = 4 if is_chinese_text(title) else 12
        if sum(c.isalpha() for c in title) >= minimum and len(title) <= 350:
            return title, index
    return None, len(lines)


def extract_title_from_text(text: str) -> Optional[str]:
    return _title_and_end(list(_front_lines(text)))[0]


def _ocr_front(text: str) -> str:
    """去掉扫描件上跨行的会议名、会期以及位于卷期之前的刊头。"""
    lines = list(_article_lines(text))
    for i, line in enumerate(lines[:12]):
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
    lines = list(_front_lines(text))[:15]
    _, title_end = _title_and_end(lines)
    for index, line in enumerate(lines):
        explicit = re.match(r"^(?:authors?|作者)\s*[:：]\s*(.+)", line, re.I)
        if index <= title_end and not explicit:
            continue
        name = explicit.group(1) if explicit else line
        if _VENUE.search(name) or re.search(
                r"@|https?://|\b(?:university|institute|department|laboratory|received|"
                r"accepted|published|copyright|doi)\b|大学|学院|研究所|实验室|收稿日期", name, re.I):
            continue
        if len(name) > 150 or re.search(YEAR_REGEX, name) or not re.fullmatch(r"[\w\s.,，、;；'’&·*-]+", name):
            continue
        if explicit or (is_chinese_text(name) and len(name) <= 30) or 2 <= len(name.split()) <= 10:
            return name
    return None


def extract_authors_from_ocr(text: str) -> Optional[str]:
    front = _ocr_front(text)
    authors = extract_authors_from_text(front)
    if authors and not re.search(r"^(?:作者|authors?)\s*[:：]", front, re.I | re.M):
        # 无署名标记时，排除卷期、题名续行和中英文混杂的脚注碎片。
        title = extract_title_from_text(front)
        if re.search(r"\d", authors) or not title:
            return None
        if is_chinese_text(authors) and not re.fullmatch(
                r"[\u3400-\u9fff]{2,4}(?:[、，,;；·\s]+[\u3400-\u9fff]{2,4})*", authors):
            return None
        if is_chinese_text(title) and not is_chinese_text(authors):
            return None
    return authors


def extract_emails_from_ocr(text: str) -> List[str]:
    emails = re.findall(r'([a-zA-Z0-9._-]+@[\w.-]+\.\w+)', text)
    return list(dict.fromkeys(e.lower() for e in emails))


def extract_venue_from_text(text: str) -> Optional[str]:
    for line in list(_front_lines(text))[:12]:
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


# 专利证书正则表达式 - 适配多种格式
# 标准专利号格式: ZL 2022 1 1551727.X 或 ZL202211551727X
# 注意：PDF直接提取可能有空格，如 "专 利 号：ZL 2022 1 1713574.4"
PATENT_NUMBER_REGEX = r'专\s*利\s*号[：:\s]*((?:ZL|zl)[\s\d\.X]+)'
PATENT_NUMBER_REGEX2 = r'(?:ZL|zl)\s*(\d{4})\s*(\d{1})\s*(\d{6,8})\s*[\.。]?\s*([X\d])'
PATENT_NUMBER_REGEX3 = r'专利号[:\s]*((?:ZL|zl)\d{9,15}[\.X\d]?)'
# OCR容错格式
PATENT_NUMBER_REGEX4 = r'专利号[：:\s]*((?:ZL|zl)\d{4,6}\d{5,8}[\.X\d]?)'
# 直接匹配ZL开头的专利号（无前缀）
PATENT_NUMBER_REGEX5 = r'(ZL\s*\d{4}\s*\d{1}\s*\d{6,8}\s*[\.。]?\s*[X\d])'

# 授权公告号格式: CN 116055099 B  或  授 权 公 告 号：
GRANT_NUMBER_REGEX = r'授\s*权\s*公\s*告\s*号[：:\s]*((?:CN|cn)[\s\d]+[A-Za-z]?)'
GRANT_NUMBER_REGEX2 = r'授权公告号[:\s]*([A-Z]{2}\d+[A-Z]?)'

# 申请日/授权日 - 支持空格分隔
APPLICATION_DATE_REGEX = r'(?:专\s*利\s*)?申\s*请\s*日[：:\s]*(\d{4}[年\-\/.]\s*\d{1,2}[月\-\/.]\s*\d{1,2}\s*日?)'
GRANT_DATE_REGEX = r'授\s*权\s*公?\s*告?\s*日[：:\s]*(\d{4}[年\-\/.]\s*\d{1,2}[月\-\/.]\s*\d{1,2}\s*日?)'

# 发明名称 - 支持空格分隔的字段名
INVENTION_TITLE_REGEX = r'(?:发\s*明\s*名\s*称|专\s*利\s*名\s*称)[：:\s]*([^\n]+?)(?=\n专|\n发|\n地|\n申)'

# 专利权人 - 支持空格分隔，匹配到地址或换行
PATENTEE_REGEX = r'专\s*利\s*权\s*人[：:\s]*([^\n]+?)(?=\n|地\s*址|$)'
PATENTEE_REGEX2 = r'申请日时申请人[：:\s]*([^\n]+?)(?=\n|申请日时发明人|$)'

# 发明人 - 关键改进：支持多行，匹配到下一个字段
# PDF格式可能是: 发\n明\n人：刘杨;... 或 发明人：\n刘杨;...
INVENTORS_REGEX = r'发\s*明\s*人[：:\s]*([^专地授国]+?)(?=专\s*利|地\s*址|授\s*权|国家知识|申请日时申请人|$)'
INVENTORS_REGEX2 = r'申请日时发明人[：:\s]*([^国专地]+?)(?=国家知识|专利权|地址|$)'
# 通用格式：匹配 "人：" 或 "人:" 后面跟着分号分隔的名字列表（适配编码问题的PDF）
# 格式如: ��\n��\n�ˣ�名字1;名字2;...  (其中 ��\n��\n�ˣ� 是乱码的 "发\n明\n人：")
INVENTORS_REGEX3 = r'[^\n]*\n[^\n]*\n[^\n]*[：:]\s*([^;；\n]+(?:[;；][^;；\n]+)+)\nר'


def extract_patent_info_from_text(text: str) -> Dict[str, any]:
    """从文本中提取专利信息"""
    result = {
        'patent_number': None,
        'grant_number': None,
        'title': None,
        'inventors': None,
        'patentee': None,
        'application_date': None,
        'grant_date': None,
        'patent_type': '发明'
    }
    
    try:
        text_clean = re.sub(r'\s+', ' ', text)
        
        # 专利号 - 尝试多种格式
        for regex in [PATENT_NUMBER_REGEX, PATENT_NUMBER_REGEX5, PATENT_NUMBER_REGEX3, PATENT_NUMBER_REGEX4]:
            match = re.search(regex, text, re.IGNORECASE)
            if match:
                pn = match.group(1).upper()
                # 清理所有空格和中文句号
                pn = re.sub(r'[\s。]+', '', pn)
                # 确保小数点格式正确
                if '.' not in pn and len(pn) >= 14:
                    # 在倒数第二位前插入小数点
                    pn = pn[:-1] + '.' + pn[-1]
                result['patent_number'] = pn
                break
        
        # 如果上面没匹配到，尝试分段匹配
        if not result['patent_number']:
            match = re.search(PATENT_NUMBER_REGEX2, text, re.IGNORECASE)
            if match:
                result['patent_number'] = f"ZL{match.group(1)}{match.group(2)}{match.group(3)}.{match.group(4)}"
        
        # 授权公告号
        for regex in [GRANT_NUMBER_REGEX, GRANT_NUMBER_REGEX2]:
            match = re.search(regex, text, re.IGNORECASE)
            if match:
                gn = match.group(1).upper()
                gn = re.sub(r'\s+', '', gn)
                result['grant_number'] = gn
                break
        
        # 发明名称
        match = re.search(INVENTION_TITLE_REGEX, text, re.DOTALL)
        if match:
            title = match.group(1).strip()
            title = re.sub(r'\s+', '', title)  # 移除所有空白
            result['title'] = title[:200]
        
        # 发明人 - 改进清理逻辑
        for regex in [INVENTORS_REGEX, INVENTORS_REGEX2, INVENTORS_REGEX3]:
            match = re.search(regex, text, re.DOTALL | re.IGNORECASE)
            if match:
                inventors = match.group(1).strip()
                # 清理：移除换行，合并空格
                inventors = re.sub(r'[\n\r]+', '', inventors)
                inventors = re.sub(r'\s+', '', inventors)
                # 标准化分隔符
                inventors = re.sub(r'[,，、]+', ';', inventors)
                # 移除末尾多余分号
                inventors = inventors.strip(';')
                if inventors and len(inventors) > 1:
                    result['inventors'] = inventors[:500]
                    break
        
        # 如果还没匹配到发明人，尝试从文本结构中提取
        # 格式: 发明名称后面紧跟着发明人列表（分号分隔）
        if not result['inventors']:
            # 查找分号分隔的名字列表
            # 匹配格式: 任意字符：名字1;名字2;名字3... 
            matches = re.findall(r'[：:]\s*([^;；\n]{1,15}(?:[;；][^;；\n]{1,15})+)', text)
            for m in matches:
                # 清理并验证
                inventors = m.strip()
                inventors = re.sub(r'[\n\r\s]+', '', inventors)
                # 检查是否看起来像名字列表（至少2个分号分隔的项）
                parts = re.split(r'[;；]', inventors)
                if len(parts) >= 2 and all(1 <= len(p) <= 15 for p in parts if p):
                    result['inventors'] = inventors[:500]
                    break
        
        # 专利权人
        for regex in [PATENTEE_REGEX, PATENTEE_REGEX2]:
            match = re.search(regex, text, re.DOTALL | re.IGNORECASE)
            if match:
                patentee = match.group(1).strip()
                patentee = re.sub(r'[\n\r\s]+', '', patentee)
                result['patentee'] = patentee[:200]
                break
        
        # 申请日
        match = re.search(APPLICATION_DATE_REGEX, text)
        if match:
            date_str = match.group(1)
            date_str = re.sub(r'\s+', '', date_str)
            result['application_date'] = date_str
        
        # 授权公告日
        match = re.search(GRANT_DATE_REGEX, text)
        if match:
            date_str = match.group(1)
            date_str = re.sub(r'\s+', '', date_str)
            result['grant_date'] = date_str
        
        # 判断专利类型
        if '实用新型' in text:
            result['patent_type'] = '实用新型'
        elif '外观设计' in text:
            result['patent_type'] = '外观设计'
        else:
            result['patent_type'] = '发明'
            
    except Exception as e:
        logger.error(f"Failed to extract patent info: {e}")
    
    return result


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
    patent_keywords = ['专利号', '发明名称', '发明人', '专利权人', '申请日', '授权公告日', 'ZL']
    text_lower = text.lower()
    matches = sum(1 for kw in patent_keywords if kw in text)
    return matches >= 3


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
    text_lower = text.lower()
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
    # 自动扫描证书仅在本机识别；上传页面须由用户从详情面板明确触发。
    from core.local_ocr import local_ocr_page as ocr_pdf_page
    result = {
        'type': None,
        'data': {},
        'extraction_method': None
    }

    try:
        text = ""
        ocr_text = None
        
        if certificate_path.lower().endswith(('.png', '.jpg', '.jpeg', '.bmp', '.tiff')):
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
            if len(text.strip()) < 100:
                try:
                    logger.info(f"PDF text too short, trying OCR...")
                    text = ocr_pdf_page(certificate_path, 0)
                    result['extraction_method'] = 'ocr'
                except Exception as e:
                    logger.warning(f"OCR failed: {e}")
        else:
            # 其他文件直接读取
            with open(certificate_path, 'r', encoding='utf-8') as f:
                text = f.read()
            result['extraction_method'] = 'text_file'

        # 尝试识别专利
        if is_patent_certificate(text):
            result['type'] = 'patent'
            result['data'] = extract_patent_info_from_text(text)
            
            # 检查关键字段缺失情况，如果缺失>=4个则尝试OCR补救
            missing_count = sum(1 for k in ['patent_number', 'title', 'inventors', 'patentee', 'grant_number', 'application_date', 'grant_date'] 
                               if not result['data'].get(k))
            
            if missing_count >= 4 and result['extraction_method'] == 'pdf_text':
                try:
                    logger.info(f"Patent info incomplete (missing {missing_count} fields), trying OCR...")
                    ocr_text = ocr_pdf_page(certificate_path, 0)
                    ocr_result = extract_patent_info_from_text(ocr_text)
                    
                    # 用OCR结果补充缺失字段
                    for key in result['data']:
                        if not result['data'].get(key) and ocr_result.get(key):
                            result['data'][key] = ocr_result[key]
                            logger.info(f"Filled {key} from OCR")
                    
                    result['extraction_method'] = 'pdf+ocr'
                except Exception as e:
                    logger.warning(f"OCR remedy failed: {e}")
            
            logger.info("已提取专利信息")
            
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
