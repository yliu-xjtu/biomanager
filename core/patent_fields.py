"""从中国专利证书的具名字段读取信息，避免吸收法律说明和申请日历史资料。"""
import logging
import re
from collections import Counter
from datetime import date
from html import unescape
from unicodedata import normalize

logger = logging.getLogger(__name__)


def number_key(value):
    """消除全半角、空格及校验点写法的差异，保留编号前缀和校验位。"""
    return "".join(normalize("NFKC", str(value or "")).upper().split()).replace(".", "").replace("。", "")


_FIELDS = {
    "发明名称": "title", "专利名称": "title", "实用新型名称": "title", "外观设计名称": "title",
    "发明人": "inventors", "设计人": "inventors", "专利权人": "patentee",
    "专利号": "patent_number", "授权公告号": "grant_number",
    "专利申请日": "application_date", "申请日": "application_date",
    "授权公告日": "grant_date", "授权日": "grant_date",
    "地址": None, "专利权人地址": None, "申请日时申请人": None, "申请日时发明人": None,
    "申请日时设计人": None, "申请时发明人": None, "申请时设计人": None, "申请人": None, "证书号": None,
}
_LABELS = "|".join(sorted(_FIELDS, key=len, reverse=True))
_SPACED_LABEL = re.compile(
    r"(?m)^[ \t]*(" + "|".join(r"\s*".join(k) for k in _LABELS.split("|")) + r")(?=\s|[:,;])"
)
_MARK = re.compile(rf"({_LABELS})(?:[:,;]+|(?=(?:ZL|CN)?[0-9]{{4}}))", re.IGNORECASE)
_LEGAL = re.compile(r"国家知识产权局(?:依照|根据)|专利权自授权|专利证书记载|专利权有效性|专利权的转移|申请日时本专利")
_NUMBER = re.compile(r"ZL((?:19|20)\d{2}[1-9]\d{7})[.。]?([X0-9])(?![0-9])", re.IGNORECASE)
_GRANT = re.compile(r"CN(\d{7,9})([BUSYCD])(?![A-Za-z0-9])", re.IGNORECASE)
_DATE = re.compile(r"(\d{4})[年/.-](\d{1,2})[月/.-](\d{1,2})(?!\d)日?")
_TYPE = re.compile(r"(实用新型|外观设计|发明)(?:专利证书|名称)")


def _layout_text(text):
    """保留表格单元格和换行边界，忽略 OCR 排版标记及图片链接。"""
    text = normalize("NFKC", unescape(text or "")).replace("\u200b", "")
    text = re.sub(r"!\[[^\]\n]*\]\([^\n)]*\)", "", text)
    text = re.sub(r"(?i)</?(?:td|th|tr|br|p|div|li|h[1-6])\b[^<>]*>", "\n", text)
    text = re.sub(r"</?[a-zA-Z][^<>]*>", "", text)
    text = re.sub(r"(?m)^[ \t]*#+[ \t]+|\*\*|__", "", text)
    text = re.sub(r"(?m)^[ \t|:]*---[ \t|:-]*$", "", text)
    # 只拆 Markdown 表格行，普通 OCR 的竖线可能是专利号中的数字 1。
    return "\n".join(line.replace("|", "\n") if line.strip().startswith("|") else line
                     for line in text.splitlines())


def _front(text):
    text = _layout_text(text)
    text = re.sub(r"发\s*[“”\"'·]+\s*明\s*人", "发明人", text)
    text = _SPACED_LABEL.sub(lambda m: "".join(m[1].split()), text)
    # 单独一行的标签有时没有冒号。只在明确的行首补分隔符，避免切断题名中的词语。
    text = re.sub(rf"(?m)^[ \t]*({_LABELS})(?:[ \t]*\r?\n|[ \t]+(?=[^: \t]))", r"\1:", text)
    # 只在明确的姓名区间补列或行分隔，避免把后一个字段的标签拼进名单。
    def byline(match):
        return match[1] + re.sub(
            r"(?<![\u3400-\u9fff])([\u3400-\u9fff]{2,4})(?:[ \t]*\n\s*|[ \t]{2,}|\t)"
            r"(?=[\u3400-\u9fff]{2,4}(?:\s|[;,、]|$))", r"\1;", match[2].strip())

    text = re.sub(rf"((?:发明人|设计人)\s*:+)([^:]{{1,900}}?)(?=(?:{_LABELS})\s*[:,;]|$)", byline, text)
    text = _LEGAL.split(re.sub(r"\s+", "", text), maxsplit=1)[0]
    text = re.sub(r"专[一-龥A-Za-z]{1,3}号[:;,]*(?=ZL\d{4})", "专利号:", text)
    return text


def uncertain_names(names):
    """长连续姓名可能漏了分隔符，没有文字边界时不要猜测切分位置。"""
    return any(re.fullmatch(r"[\u3400-\u9fff]{5,}", item)
               for item in (names or "").split(";"))


def is_certificate(text):
    front = _front(text)
    labels = {_FIELDS[m[1]] for m in _MARK.finditer(front)} - {None}
    if _NUMBER.search(front):
        labels.add("patent_number")
    if _GRANT.search(front):
        labels.add("grant_number")
    return len(labels) >= 3 or ("专利证书" in front and bool(labels))


def _one(values):
    unique = set(values)
    return unique.pop() if len(unique) == 1 else None


def checked_number(value):
    """核验现代中国专利号的 12 位申请号及原文校验位，不生成缺失的数字。"""
    match = _NUMBER.fullmatch("".join(normalize("NFKC", str(value or "")).upper().split()))
    if not match or not match[1].isascii():
        return None
    digits, check = match.groups()
    remainder = sum(int(digit) * (2 + i % 8) for i, digit in enumerate(digits)) % 11
    if check == "0123456789X"[remainder]:
        return f"ZL{digits}.{check}"
    return None


def _ocr_tokens(front):
    # 保留点号与末位。数字之后可能紧接申请日标签或表格中的下一列。
    candidates = re.findall(r"ZL[0-9OI|L]{12}[.。·,]?[\dXOI|L](?!\d)", front)
    replacements = str.maketrans("OI|L。·,", "0111...")
    return ("ZL" + raw[2:].translate(replacements) for raw in candidates)


def _ocr_numbers(text):
    return {checked_number(token) for token in _ocr_tokens(_front(text).upper())}


def ocr_number(text):
    """只在 ZL 开头的号码中容忍形近字符，校验失败或有歧义时拒绝填入。"""
    return _one(_ocr_numbers(text))


def _date(value):
    match = _DATE.match(value)
    if match:
        try:
            date(*map(int, match.groups()))
        except ValueError:
            return None
        return match[0]
    return None


def _value(key, value):
    if key in ("application_date", "grant_date"):
        return _date(value)
    if key not in ("title", "inventors", "patentee"):
        return None
    if not value or ":" in value or "�" in value or re.search(r"(?:ZL|CN)\d{5}|的姓名或名|专利登记簿", value):
        return None
    if key == "inventors":
        names = [x for x in re.split("[、;,]+", value) if x]
        if names and all(1 < len(n) <= 35 and not re.search(r"[\d。]", n) for n in names):
            return ";".join(names)
    elif 1 < len(value) <= 500:
        return value
    return None


def _labelled_values(front):
    marks = list(_MARK.finditer(front))
    for i, mark in enumerate(marks):
        key = _FIELDS[mark[1]]
        end = marks[i + 1].start() if i + 1 < len(marks) else len(front)
        value = _value(key, front[mark.end():end])
        if value:
            yield key, value


def _number_conflicts(readings):
    """同一组候选不能混入另一张证书。检查全文，包括法律说明之后的第二张证书。"""
    patents, grants = set(), set()
    for text in readings:
        full = re.sub(r"(?<!\s)\s+(?=(?:CN|ZL)\s*\d)", ";", _layout_text(text).upper())
        full = "".join(full.split())
        patents.update(number_key(token) for token in _ocr_tokens(full))
        grants.update(_GRANT.findall(full))
    return {key for key, values in (("patent_number", patents), ("grant_number", grants)) if len(values) > 1}


def has_conflicting_numbers(text):
    return bool(_number_conflicts((text,)))


def inventor_candidates(text, *other_reads):
    """仅供看图核对。对各次实读的完整名单去重排序，不拼接人名或投票改字。"""
    reads = (text, *other_reads)
    if _number_conflicts(reads):
        return ()
    counts = Counter()
    labelled = set()
    for reading in reads:
        front = _front(reading)
        names = dict.fromkeys(v for key, v in _labelled_values(front) if key == "inventors")
        labelled.update(names)
        # 中英文混合识别偶尔把“发明”读成英文字母。只保留题名与专利号之间、
        # 且有明确分隔的多人名单作人工候选，绝不据此自动填表。
        if not names:
            match = re.search(r"发明名称:[^:]{2,500}[a-zA-Z]{1,6}人:"
                              r"((?:[\u3400-\u9fff]{2,4}[;,、]){1,59}[\u3400-\u9fff]{2,4})专利号:", front)
            if match:
                names[_value("inventors", match[1])] = None
        counts.update(names.keys())

    def rank(names):
        return names in labelled, not uncertain_names(names), counts[names], names.count(";")

    return tuple(sorted(counts, key=rank, reverse=True))


def parse(text):
    front = _front(text)
    result = {k: None for k in _FIELDS.values() if k}
    result["patent_type"] = _one(_TYPE.findall(front)) or "发明"
    # 两种编号分别保留前缀和校验位，避免把证书编号、条码或公告日期当成专利号。
    result["patent_number"] = _one(f"ZL{a}.{b.upper()}" for a, b in _NUMBER.findall(front))
    result["grant_number"] = _one(f"CN{a}{b.upper()}" for a, b in _GRANT.findall(front))
    values = {}
    for key, value in _labelled_values(front):
        values.setdefault(key, []).append(value)
    result.update({key: _one(items) for key, items in values.items()})
    return result


def _read_region(path, bounds, dpi, language):
    """按纸面比例复读竖版证书，避免文件标称 DPI、页眉、印章干扰。"""
    import fitz

    from core.local_ocr import find_tessdata

    directory = find_tessdata()
    if not directory:
        return ""
    try:
        with fitz.open(path) as doc:
            page = doc[0]
            rect = page.rect
            w, h = rect.width, rect.height
            if not 1.25 * w < h < 1.65 * w:
                return ""
            left, top, right, bottom = bounds
            area = fitz.Rect(rect.x0 + left * w, rect.y0 + top * h, rect.x0 + right * w, rect.y0 + bottom * h)
            scale = (210 / 25.4 * dpi) / w
            pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=area, annots=False, alpha=False)
            pix.set_dpi(dpi, dpi)
            data = pix.pdfocr_tobytes(language=language, tessdata=str(directory))
        with fitz.open("pdf", data) as ocr:
            return ocr[0].get_text()
    except (OSError, RuntimeError, ValueError, IndexError, fitz.mupdf.FzErrorBase) as exc:
        logger.warning("证书表格复读失败：%s", type(exc).__name__)
        return ""


def read_form(path):
    return _read_region(path, (.11, .275, .89, .58), 240, "chi_sim")


def read_number(path):
    """用英文模型独立识别旧证书编号栏，只保留通过校验的 ZL 号。"""
    return ocr_number(_read_region(path, (.248, .365, .60, .435), 320, "eng"))


def verified_scan(fields, first, second, warnings, path, *, trusted_names=False):
    """校验证书的 OCR 读数。保留两次读数冲突，不用第三次的结果强行覆盖。"""
    result = fields.copy()
    conflicts = set(warnings) | _number_conflicts((first, second))
    if "grant_number" in conflicts:
        result["grant_number"] = None
    numbers = (_ocr_numbers(first) | _ocr_numbers(second)) - {None}
    current = result.get("patent_number")
    if len(numbers) > 1 or "patent_number" in conflicts:
        result["patent_number"] = None
        conflicts.add("patent_number")
    elif "grant_number" in conflicts:
        result["patent_number"] = checked_number(current)
    else:
        result["patent_number"] = numbers.pop() if numbers else read_number(path)
        if current and not result["patent_number"]:
            conflicts.add("patent_number")

    # 仅在读数不一致或只读到一次时换分辨率复读，复读的名单也留给用户对照原图。
    check = ""
    single_read = result.get("inventors") and second and not all(parse(t).get("inventors") for t in (first, second))
    if (not trusted_names and not conflicts.intersection(("patent_number", "grant_number"))
            and ("inventors" in conflicts or single_read)):
        check = _read_region(path, (.12, .278, .87, .49), 300, "chi_sim")
        if _number_conflicts((first, second, check)):
            check = ""
    candidates = inventor_candidates(first, second, check)
    if not trusted_names and len(candidates) > 1:
        result["inventors"] = None
        conflicts.add("inventors")
    return result, tuple(sorted(conflicts)), candidates


def reconcile(first, second):
    """编号不符时拒绝跨来源补充。其他冲突字段留空，交由用户核对原件。"""
    result = first.copy()
    if not second:
        return result, ()
    keys = ("patent_number", "grant_number")
    matches = {key for key in keys if first.get(key) and first[key] == second.get(key)}
    conflicts = {
        key for key in first if key != "patent_type" and first[key]
        and second.get(key) and first[key] != second[key]
    }
    if matches and not conflicts.intersection(keys):
        for key in first:
            if not result[key]:
                result[key] = second.get(key)
    for key in conflicts:
        result[key] = None
    return result, tuple(sorted(conflicts))
