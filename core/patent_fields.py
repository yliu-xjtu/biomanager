"""从中国专利证书的具名字段读取信息，避免吸收法律说明和申请日历史资料。"""
import logging
import re
from datetime import date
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
    "申请日时设计人": None, "申请人": None, "证书号": None,
}
_LABELS = "|".join(sorted(_FIELDS, key=len, reverse=True))
_MARK = re.compile(rf"({_LABELS})(?:[:,;]+|(?=(?:ZL|CN)?[0-9]{{4}}))", re.IGNORECASE)
_LEGAL = re.compile(r"国家知识产权局(?:依照|根据)|专利权自授权|专利证书记载|专利权有效性|专利权的转移|申请日时本专利")
_NUMBER = re.compile(r"ZL((?:19|20)\d{2}[1-9]\d{7})[.。]?([X0-9])(?![0-9])", re.IGNORECASE)
_GRANT = re.compile(r"CN(\d{7,9})([BUSYCD])(?![A-Za-z0-9])", re.IGNORECASE)
_DATE = re.compile(r"(\d{4})[年/.-](\d{1,2})[月/.-](\d{1,2})(?!\d)日?")
_TYPE = re.compile(r"(实用新型|外观设计|发明)(?:专利证书|名称)")


def _front(text):
    text = normalize("NFKC", text or "").replace("\u200b", "")
    # 证书表格在换行处可能省略分号。要求姓名两端和上下文中已有明确的列表分隔。
    def byline(match):
        return re.sub(r"(?<=[;、])([\u3400-\u9fff]{2,4})[ \t]*\r?\n[ \t]*"
                      r"([\u3400-\u9fff]{2,4})(?=[;、])", r"\1;\2", match[0])

    text = re.sub(r"(?:发\s*明\s*人|设\s*计\s*人)\s*:[^:]{1,900}", byline, text)
    # 单独一行的标签有时没有冒号。只在明确的行首补分隔符，避免切断题名中的词语。
    text = re.sub(rf"(?m)^[ \t]*({_LABELS})(?:[ \t]*\r?\n|[ \t]+(?=[^: \t]))", r"\1:", text)
    text = _LEGAL.split(re.sub(r"\s+", "", text), maxsplit=1)[0]
    text = re.sub(r"发[“”\"'·]+明人", "发明人", text)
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


def _ocr_numbers(text):
    # 保留点号与末位。数字之后可能紧接申请日标签或表格中的下一列。
    front = _front(text).upper()
    candidates = re.findall(r"ZL[0-9OI|L]{12}[.。·,]?[\dXOI|L](?!\d)", front)
    replacements = str.maketrans("OI|L。·,", "0111...")
    return {checked_number("ZL" + raw[2:].translate(replacements)) for raw in candidates}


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


def parse(text):
    front = _front(text)
    marks = list(_MARK.finditer(front))
    result = {k: None for k in _FIELDS.values() if k}
    result["patent_type"] = _one(_TYPE.findall(front)) or "发明"
    # 两种编号分别保留前缀和校验位，避免把证书编号、条码或公告日期当成专利号。
    result["patent_number"] = _one(f"ZL{a}.{b.upper()}" for a, b in _NUMBER.findall(front))
    result["grant_number"] = _one(f"CN{a}{b.upper()}" for a, b in _GRANT.findall(front))
    values = {}
    for i, mark in enumerate(marks):
        key = _FIELDS[mark[1]]
        end = marks[i + 1].start() if i + 1 < len(marks) else len(front)
        value = _value(key, front[mark.end():end])
        if value:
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


def verified_scan(fields, first, second, warnings, path):
    """校验证书的 OCR 读数。保留两次读数冲突，不用第三次的结果强行覆盖。"""
    result = fields.copy()
    conflicts = set(warnings)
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

    # 姓名只在表格中读到一次时，换分辨率核对。即使字数相同，汉字也可能识别错。
    if result.get("inventors") and second and not parse(first).get("inventors"):
        check = _read_region(path, (.12, .278, .87, .49), 300, "chi_sim")
        names = parse(check).get("inventors")
        if names and names != result["inventors"]:
            result["inventors"] = None
            conflicts.add("inventors")
    return result, tuple(sorted(conflicts))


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
