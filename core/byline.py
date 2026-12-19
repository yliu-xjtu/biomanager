"""从首页题头找出成组的署名。只整理原文中的边界和单位上标。"""
import re
from html import unescape

from core.names import is_organization

_HAN = r"[\u3400-\u9fff]"
_EXPLICIT = re.compile(r"^(?:authors?|作\s*者)\s*[:：]\s*", re.IGNORECASE)
_AFFILIATION = re.compile(
    r"\b(?:IEEE|ACM|Abstract|Keywords?|Received|Published|Accepted|Corresponding|Copyright|"
    r"Journal|Conference|Symposium|Proceedings|Volume|Article|DOI|ORCID)\b|学院|通讯作者|收稿|出版|摘要|关键词", re.IGNORECASE)
_STOP = re.compile(
    r"\b(?:in|for|on|by|of|to|from|with|as|using|via|the|based|under|through|against|between)\b|"
    r"\b(?:Analysis|Network[s]?|Systems?|Methods?|Approach|Detection|Model[s]?|Algorithms?|Learning|"
    r"Estimation|Optimization|Prediction|Evaluation|Reconstruction)\b|(?:方法|研究|分析|系统|算法|模型|网络|技术)$", re.IGNORECASE)
_MARKS = "⁰¹²³⁴⁵⁶⁷⁸⁹ᵃᵇᶜᵈᵉᶠᵍʰⁱʲᵏˡᵐⁿᵒᵖ*†‡∗✉®"
_SEP = ",;，；、"
_PARTICLES = {"de", "da", "do", "dos", "van", "von", "der", "del", "la", "le", "den", "di", "al", "el"}
_MEMBER = re.compile(r"(?:,\s*|\s*\(\s*)(?:(?:graduate student|student|life senior|senior|life|associate|young)\s+)?"
                     r"(?:member|fellow)\s*,\s*IEEE\b\)?", re.IGNORECASE)


def plain_header(text):
    """PaddleOCR 可返回 HTML、Markdown 或 LaTeX 上标。保留段落分隔，不放入图像链接。"""
    text = unescape(text)
    text = re.sub(r"!\[[^]\n]*\]\([^\n)]*\)|<img\b[^>]*>", "", text, flags=re.IGNORECASE)
    text = re.sub(r"\[([^]\n]+)\]\(https?://[^\n)]*\)", r"\1", text)
    text = re.sub(r"</?(?:br|p|div|h[1-6]|tr)\b[^>]*>", "\n", text, flags=re.IGNORECASE)
    text = re.sub(r"<sup\b[^>]*>[\sa-z0-9,*†‡∗]+</sup>", "*", text, flags=re.IGNORECASE)
    return re.sub(r"</?(?:strong|b|em|i|span|a|table|td|th|center)\b[^>]*>", "", text, flags=re.IGNORECASE)


def _personal(name):
    if not 2 <= len(name) <= 90 or _AFFILIATION.search(name) or is_organization(name) or _STOP.search(name):
        return False
    if re.fullmatch(_HAN + r"{2,4}", name):
        return True
    tokens = name.split()
    return (2 <= len(tokens) <= 6 and re.fullmatch(r"[^\W\d_][^\d_@:/()<>]*", name)
            and all(re.fullmatch(r"(?:[^\W\d_]|['’‘.‐–-])+", word)
                    and (word[0].isupper() or word in _PARTICLES) for word in tokens))


def split_byline(raw):
    """无法验证完整的署名行时返回空，避免只保留第一个姓名或混入单位。"""
    if not raw or len(raw) > 1400:
        return []
    raw = _MEMBER.sub("", raw)
    raw = re.sub(r"(?:\$|\\\()?(?:\{\})?\^(?:\{[\da-z, *†‡∗\\]+\}|[a-z0-9])(?:\$|\\\))?", "*", raw)
    raw = re.sub(r",\s*and(?=$|[;；])", ",", raw)
    raw = re.sub(rf"[{_MARKS}]+(?={_HAN}|[A-Z])", ";", raw)
    raw = re.sub(rf"(?<={_HAN})[0-9]{{1,2}}\s*(?={_HAN})", ";", raw)
    # 一行两栏或中文姓名以空格分隔。单独的 a、b 等小写字母只作为单位上标。
    raw = re.sub(rf"(?<={_HAN})\s+(?={_HAN}{{2,4}}(?:\s|[{_SEP}{_MARKS}\d]|$))", ";", raw)
    raw = re.sub(r"(?<=[a-z])(?:\t+| {3,})(?=[A-Z])", ";", raw)
    # 分号明确界定每位作者，保留成组的“姓, 名”，不能把姓和名分别算作作者。
    entries = [part.strip() for part in re.split(r"[;；]", raw) if part.strip()]
    if (len(entries) > 1 and all(re.fullmatch(r"[^,，\s]+[,，]\s*[^,，\s]+", entry)
                                 and _personal(re.sub(r"[,，]\s*", " ", entry)) for entry in entries)):
        return entries
    names = []
    for part in re.split(rf"[{_SEP}]|\s+(?:and|&)\s+", raw):
        name = re.sub(r"^and\s+", "", part.strip())
        name = name.rstrip(_MARKS + ' "“”’')
        if not name or re.fullmatch("[a-z]|[0-9]{1,2}", name):
            continue
        name = re.sub(r"(?:\s+[a-z]|[0-9]{1,2})$", "", name).strip()
        if not _personal(name):
            return []
        names.append(name)
    return names


def _join_lines(lines):
    result = ""
    for line in lines:
        # 中文姓名从中间换行，行首只有一个字后紧跟分隔符时拼回上一行。
        if (result and result[-1] not in _SEP and line[0] not in _SEP
                and not re.match(rf"^{_HAN}[{_SEP}]", line)):
            result += ";"
        result += line
    return result


def _groups(lines, start):
    """合并连续署名行。分栏会议论文内须有单位、邮箱等结构证据才能跨段继续。"""
    groups = []
    index = start
    while index < len(lines):
        line = lines[index]
        if not split_byline(line):
            break
        groups.append(line)
        index += 1
        while index < len(lines) and not is_organization(lines[index]) and (
                lines[index][0] in _SEP or groups[-1][-1] in _SEP
                or re.match(rf"^{_HAN}[{_SEP}]", lines[index])):
            groups.append(lines[index])
            index += 1
        if index < len(lines) and is_organization(lines[index]):
            # 论文多列署名按“姓名 / 单位 / 地址 / 邮箱”循环排版。
            mail = next((i for i in range(index, min(index + 10, len(lines))) if "@" in lines[i]), None)
            if mail is None:
                break
            index = mail + 1
            while index < len(lines) and "@" in lines[index]:
                index += 1
            if not any(is_organization(s) for s in lines[index + 1:index + 8]):
                break
    if not groups:
        return None
    raw = _join_lines(groups)
    names = split_byline(raw)
    if not names:
        return None
    # 保留简单既有表示，写入时由 normalize_authors 统一格式。
    if raw in (" and ".join(names), "、".join(names)):
        return raw
    return "; ".join(names)


def find_byline(lines, title_index):
    """返回署名及其起始位置。无标记时要求署名靠近题名，不能从正文补作者。"""
    for index, line in enumerate(lines[:16]):
        if marker := _EXPLICIT.match(line):
            lines = lines.copy()
            lines[index] = line[marker.end():]
            return _groups(lines, index if lines[index] else index + 1), index
    for index in range(title_index + 1, min(title_index + 6, len(lines))):
        line = lines[index]
        if "@" in line or re.search(r"University|Institute|Department|College|大学|研究院", line, re.IGNORECASE):
            break
        names = split_byline(line)
        # 标题尾部为介词时，下一行可能是类似姓名的两个大写单词。
        if (len(names) == 1 and index + 1 < len(lines) and index == title_index + 1
                and re.search(r"\b(?:of|for|in|on|the|by|with|from|to)$", lines[title_index], re.IGNORECASE)
                and split_byline(lines[index + 1]) and not line.endswith(tuple(_SEP))
                and not re.search(r"[\d¹²³]", line)
                and not any("@" in s for s in lines[index + 1:])):
            continue
        if names:
            return _groups(lines, index), index
    return None, len(lines)
