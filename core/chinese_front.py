"""按首页版式恢复中文期刊题录。只使用 PDF 中的文本层，不读取文件名。"""

import re
from collections import Counter
from dataclasses import dataclass
from statistics import median
from unicodedata import normalize

_HAN = re.compile(r"[\u3400-\u9fff]")
_NAME = re.compile(r"[\u3400-\u9fff]{2,4}")
_LABEL = re.compile(
    r"^(?:摘\s*要|关键词|中图分类|收稿|作者简介|通信作者|通讯作者|文献标识|文章编号|"
    r"基金项目|资助项目|引言|参考文献|版权|DOI\b|ISSN\b|Abstract\b|Keywords\b)", re.IGNORECASE)
_BODY = re.compile(r"^(?:摘\s*要|关\s*键\s*词|引言$|参考文献|Abstract\b|Keywords\b|References\b)", re.IGNORECASE)
_JOURNAL = re.compile(r"(?:学报|杂志|学刊|期刊|周刊|月刊|季刊|年刊|评论)(?:（[^）]{1,10}）)?$")
_ISSUE = re.compile(r"(?:19|20)\d{2}年|第\d+[卷期]")
_ORG_END = re.compile(r"(?:大学|院|公司|中心|研究所|医院|实验室|协会|集团|委员会|出版社)$")
_BULLET = re.compile(r"^[★☆●◆■]")
_DIGITS = str.maketrans("０１２３４５６７８９", "0123456789")


@dataclass(frozen=True)
class _Line:
    top: float
    left: float
    size: float
    text: str


def _lines(page):
    # 字体大小可能因同一行中的标点、上标而变化。忽略不含汉字的片段计算主字号。
    for block in page.get_text("dict", flags=0)["blocks"]:
        for line in block.get("lines", []):
            if line.get("dir", (1, 0))[0] < 0.9:
                continue
            spans = line["spans"]
            text = "".join(s["text"] for s in spans).strip()
            if not text:
                continue
            sizes = [s["size"] for s in spans if _HAN.search(s["text"])]
            left, top = line["bbox"][:2]
            yield _Line(top, left, median(sizes or [s["size"] for s in spans]), text)


def _compact(text):
    # 保留汉语题名中的全角标点，同时合并汉字间的排版空格。
    text = text.translate(_DIGITS)
    text = re.sub(r"(?<=[\u3400-\u9fff])\s+|\s+(?=[\u3400-\u9fff])", "", text)
    return re.sub(r"(?<=[\u3400-\u9fff]):(?=[\u3400-\u9fff])", "：", text)


def _venue(lines, title_top, height):
    headings = [(line, _compact(line.text)) for line in lines if line.top < title_top]
    issue_rows = [line.top for line, text in headings if _ISSUE.search(text)]
    for line, text in headings:
        if _LABEL.match(text):
            continue
        header = _ISSUE.split(text)[0].rstrip("，,·")
        if not re.fullmatch(r"[\u3400-\u9fff：·（）]{4,26}", header):
            continue
        # 有的版头将刊名和卷期拆成多个独立文本框。
        if _JOURNAL.search(header) or any(abs(top - line.top) < line.size * 0.55 for top in issue_rows):
            return header
    for line in lines:
        if line.top > height * 0.9:
            match = re.fullmatch(r"(?:\d+·)?([\u3400-\u9fff]{4,18})·.{0,26}(?:专刊|特刊|增刊)", _compact(line.text))
            if match:
                return match[1]
    return None


def _names(text):
    text = normalize("NFKC", text)
    text = re.sub(r"^作者\s*:\s*", "", text)
    names = []
    for part in re.split(r"[,、;*†‡\d\ue000-\uf8ff]+", text):
        words = part.split()
        if any(len(w) == 1 for w in words):
            words = ["".join(words)]
        names.extend(words)
    if any(not _NAME.fullmatch(n) or _LABEL.match(n) or _ORG_END.search(n) for n in names):
        return []
    return names


def _marked_names(rows):
    # 部分杂志每行写成「★姓名 单位」。OCR 文字层常吞掉间隔，只在若干行的
    # 机构前缀相互印证且分界唯一时拆分；不凭姓氏或固定姓名长度截取。
    candidates, votes = [], Counter()
    for row in rows:
        text = _BULLET.sub("", row.text).strip()
        if not _ORG_END.search(text):
            candidates.append((text, {}))
            continue
        split = re.split(r"[，、,]", text)[-1]
        cuts = {}
        for pos in range(2, 5):
            tail = split[pos:]
            if len(tail) >= 4 and _NAME.fullmatch(split[:pos]):
                cuts[tail[:2]] = len(text) - len(tail)
        votes.update(cuts.keys())
        candidates.append((text, cuts))
    names = []
    for text, cuts in candidates:
        if cuts:
            top = max(votes[k] for k in cuts)
            options = [i for k, i in cuts.items() if votes[k] == top and top > 1]
            if len(options) != 1:
                return []
            text = text[:options[0]]
        authors = _names(re.split(r"\s+(?=\S+(?:大学|公司|中心|院)$)", text)[0])
        if not authors:
            return []
        names.extend(authors)
    return names


def _byline(lines, title, height):
    below = []
    for line in lines:
        if line.top - title.top > height * 0.19 or _LABEL.match(line.text):
            break
        if _HAN.search(line.text):
            below.append(line)
    if not below:
        return []
    if _BULLET.match(below[0].text):
        return _marked_names([line for line in below if _BULLET.match(line.text)])
    names = []
    while below:
        first = below[0]
        if first.size < title.size * 0.4 or first.size > title.size * 0.96:
            break
        # 单位上标可能使右侧作者的文字框比左侧更高，视觉上同一行仍按横坐标排序。
        row = []
        while below and below[0].top - first.top <= first.size * 0.4:
            row.append(below.pop(0))
        text = " ".join(line.text for line in sorted(row, key=lambda item: item.left))
        authors = _names(text)
        if not authors:
            break
        names.extend(authors)
        if below and below[0].top - first.top > first.size * 2.1:
            break
    return names


def extract_chinese_front(page) -> dict:
    """首页有明显中文大标题时返回可辨认的题名、署名和刊名。"""
    lines = sorted(_lines(page), key=lambda line: (line.top, line.left))
    height = page.rect.height
    body_sizes = [line.size for line in lines if len(_HAN.findall(line.text)) >= 10]
    if not body_sizes:
        return {}
    minimum = median(body_sizes) * 1.25
    candidates = []
    for i, line in enumerate(lines):
        if line.top > 0.45 * height or _BODY.match(line.text):
            break
        if (line.size >= minimum and len(_HAN.findall(line.text)) >= 4
                and not _LABEL.match(line.text) and not _JOURNAL.search(_compact(line.text))
                and not _ISSUE.search(_compact(line.text))):
            candidates.append(i)
    if not candidates:
        return {}
    peak = max(lines[i].size for i in candidates)
    first = next(i for i in candidates if lines[i].size >= 0.92 * peak)
    last = first
    while last + 1 < len(lines):
        line = lines[last + 1]
        if (not _HAN.search(line.text) or _LABEL.match(line.text)
                or not 0.90 * peak <= line.size <= 1.1 * peak
                or line.top - lines[last].top > peak * 2):
            break
        last += 1
    title = _compact("".join(line.text for line in lines[first:last + 1])).rstrip("*＊†‡")
    if not 6 <= len(title) <= 180 or "。" in title:
        return {}
    venue = _venue(lines, lines[first].top, height)
    names = _byline(lines[last + 1:], lines[last], height)
    if not names and not venue:
        return {}
    result = {"title": title}
    if names:
        result["authors"] = "; ".join(names)
    if venue:
        result["venue"] = venue
    return result
