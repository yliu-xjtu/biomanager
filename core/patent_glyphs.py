"""用证书原图核对一个有歧义的字。只检验已有候选，不从字典拼人名。"""
import re
from os import PathLike

import fitz

# 将竖版 A4 证书缩放到 300 dpi 坐标。只处理单行、等宽、带半角分隔符的旧版表格。
_WIDTH = 2480
_STEP = 48
_INK = bytes(int(i < 155) for i in range(256))


def _rows(pix):
    data = pix.samples.translate(_INK)
    return [data[i:i + pix.width] for i in range(0, len(data), pix.width)]


def _glyph(rows, left):
    """去掉格内空白并归一到 38×38，用空边隔开相邻行。"""
    crop = [row[left:left + _STEP] for row in rows]
    ys = [i for i, row in enumerate(crop) if any(row)]
    xs = [i for i, col in enumerate(zip(*crop)) if any(col)]
    if not xs or not ys:
        return 0
    xmap = [xs[0] + int((i + .5) * (xs[-1] - xs[0] + 1) / 38) for i in range(38)]
    bits = 0
    for j in range(38):
        row = crop[ys[0] + int((j + .5) * (ys[-1] - ys[0] + 1) / 38)]
        for i, x in enumerate(xmap):
            if row[x]:
                bits |= 1 << (j * 46 + i + 4)
    return bits


def _references(chars):
    with fitz.open() as doc:
        page = doc.new_page(width=_STEP * len(chars), height=64)
        page.insert_text((0, 49), chars, fontname="china-s", fontsize=_STEP)
        rows = _rows(page.get_pixmap(colorspace=fitz.csGRAY, annots=False))
        return {char: _glyph(rows, i * _STEP) for i, char in enumerate(chars)}


def _score(x, y):
    """双向比较笔画覆盖率。允许字体粗细和少量位置偏移。"""
    def coverage(ink, reference):
        total = 0
        for weight in (1, 2, 2, 1):
            total += weight * (ink & reference).bit_count()
            reference |= (reference << 1) | (reference >> 1) | (reference << 46) | (reference >> 46)
        return total / (6 * ink.bit_count())

    return .5 * (coverage(x, y) + coverage(y, x)) if x and y else 0


def _matches(row, names, disputed, ref):
    # 必须先核实左侧“发明人”三个字以及间距，再验证右侧完整一行。
    if any(_score(_glyph(row, x), ref[k]) < .78 for x, k in zip((350, 464, 578), "发明人")):
        return False
    x, anchors = 672, []
    for i, char in enumerate(names):
        if char == ";":
            width = sum(map(any, zip(*(line[x:x + 24] for line in row))))
            if not 3 <= width <= 12:
                return False
            x += 24
            continue
        ink = _glyph(row, x)
        score = _score(ink, ref[char])
        if i in disputed:
            if any(all(any(column) for column in zip(*(line[b - 1:b + 2] for line in row)))
                   for b in (x, x + _STEP)):
                return False
            if score < .82 or any(_score(ink, ref[k]) > score - .11 for k in disputed[i]):
                return False
        else:
            anchors.append(score)
        x += _STEP
    return (len(anchors) >= 6 and min(anchors) > .62 and sum(anchors) / len(anchors) > .82
            and not any(any(line[x:]) for line in row))


def confirms_one_character(path, names, candidates):
    """除个别本机读数有噪声外，完整云端名单须与至少一份本机结果只相差一个字。"""
    if (not isinstance(path, (str, PathLike)) or not path
            or not 1 <= len(candidates) <= 8 or not 8 <= len(names) <= 32):
        return False
    disputed = {}
    nearest = len(names)
    for local in candidates:
        if len(names) != len(local) or re.sub("[^;]", ".", names) != re.sub("[^;]", ".", local):
            return False
        diff = [i for i, ch in enumerate(local) if ch != names[i]]
        nearest = min(nearest, len(diff))
        for i in diff:
            disputed.setdefault(i, set()).add(local[i])
    # 只准一个位置引入此前未出现的字。其他位置仍要能核实原读数。
    if nearest > 1 or not 1 <= len(disputed) <= 2:
        return False
    try:
        with fitz.open(path) as doc:
            page = doc[0]
            rect = page.rect
            if not 1.40 < rect.height / max(1, rect.width) < 1.43:
                return False
            scale = _WIDTH / rect.width
            clip = fitz.Rect(0, rect.height * .26, rect.width * .90, rect.height * .44)
            rows = _rows(page.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=clip,
                                         colorspace=fitz.csGRAY, annots=False))
        ref = _references("".join(dict.fromkeys("发明人" + names + "".join(candidates))).replace(";", ""))
        mask = bytes(any(row[320:]) for row in rows)
        # 旧版表格各栏隔一行，紧跟续行或超出裁切范围时无法核实完整名单。
        return sum(_matches(rows[m.start():m.end()], names, disputed, ref)
                   for m in re.finditer(b"\x01+", mask)
                   if 40 <= len(m[0]) <= 48 and m.end() + 85 <= len(mask)
                   and not any(mask[m.end():m.end() + 85])) == 1
    except (OSError, RuntimeError, ValueError, IndexError, fitz.mupdf.FzErrorBase):
        return False
