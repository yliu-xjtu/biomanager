"""直接用 PyMuPDF 的 Tesseract 接口，识别时不下载模型、不启动外部程序。"""
import logging
import math
import os
from pathlib import Path
import re
import sys
import unicodedata

import fitz

from core.settings import read_preferences

logger = logging.getLogger(__name__)


def find_tessdata(preferred=None):
    """显式指定的目录有误时提示修正，避免设置页的测试误用内置模型。"""
    if preferred is None:
        settings = read_preferences().get("ocr_engines")
        tesseract = settings.get("tesseract") if isinstance(settings, dict) else None
        preferred = tesseract.get("data_dir") if isinstance(tesseract, dict) else ""
    root = Path(getattr(sys, "_MEIPASS", Path(__file__).resolve().parents[1]))
    dirs = [root / "resources" / "tessdata", os.getenv("TESSDATA_PREFIX"),
            "/usr/share/tesseract-ocr/5/tessdata", "/opt/homebrew/share/tessdata", "/usr/local/share/tessdata"]
    if isinstance(preferred, str) and preferred.strip():
        dirs = [preferred.strip()]
    elif isinstance(preferred, Path):
        dirs = [preferred]
    for directory in dirs:
        if not directory:
            continue
        try:
            path = Path(directory).expanduser()
            if path.is_absolute() and all((path / f"{lang}.traineddata").is_file()
                                          for lang in ("chi_sim", "eng")):
                return path
        except (OSError, ValueError, RuntimeError):
            continue
    return None


def read_page(page, directory, *, clip=None, dpi=220):
    """只在内存中渲染，限制大幅扫描件的像素总量和最长边。"""
    rect = clip if clip is not None else page.rect
    if not (rect.width > 0 and rect.height > 0):
        return ""
    scale = min(dpi / 72, 4200 / max(rect.width, rect.height),
                math.sqrt(9_000_000 / (rect.width * rect.height)))
    pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=rect, alpha=False, annots=False)
    pix.set_dpi(max(1, round(72 * scale)), max(1, round(72 * scale)))
    data = pix.pdfocr_tobytes(language="chi_sim+eng", tessdata=str(directory))
    with fitz.open("pdf", data) as result:
        text = result[0].get_text("text")
    return re.sub(r"(?<=[\u3400-\u9fff])[ \t]+(?=[\u3400-\u9fff])", "", text).strip()


def test_engine(directory):
    """用内存中生成的虚拟页面核实打包后的模型可以实际识别文字。"""
    if not directory:
        return False
    try:
        with fitz.open() as sample:
            page = sample.new_page(width=350, height=80)
            page.insert_text((22, 49), "LOCAL TEST 2345", fontsize=26)
            text = read_page(page, directory, dpi=170)
            return "2345" in text and "TEST" in text.upper()
    except Exception as exc:
        logger.warning("本地 OCR 自检失败：%s", type(exc).__name__)
        return False


def local_ocr_page(path, page_num=0):
    directory = find_tessdata()
    if not directory:
        return "[OCR Error] 未找到中英文语言包，请到扫描设置检查本地 OCR。"
    try:
        with fitz.open(path) as doc:
            if not 0 <= page_num < len(doc):
                return f"[OCR Error] 页码超出范围 (共 {len(doc)} 页)"
            return read_page(doc[page_num], directory) or "[OCR Warning] 本地 OCR 未识别到文字。"
    except Exception as exc:
        logger.warning("本地 OCR 识别失败：%s", type(exc).__name__)
        return "[OCR Error] 无法识别此页，请检查文件和语言包。"


def scan_text(page, text):
    """扫描页或乱码页才尝试识别，避免空白页、简短题录反复进入 OCR。"""
    meaningful = sum(c.isalnum() for c in text)
    if meaningful >= 80 and text.count("\ufffd") < meaningful:
        return ""
    if meaningful < 80 and not any(
        fitz.Rect(im["bbox"]).get_area() >= page.rect.get_area() * 0.20
        for im in page.get_image_info()
    ) and text.count("\ufffd") < 40:
        return ""
    directory = find_tessdata()
    if not directory:
        return ""
    # 略去页边竖排的出版条码、授权文本和下方双栏正文。手动 OCR 仍可查看完整首页。
    clip = page.rect
    margin = clip.width * 0.055
    clip.x0 += margin
    clip.x1 -= margin
    clip.y1 = clip.y0 + clip.height * 0.35
    candidate = read_page(page, directory, clip=clip, dpi=235)
    return candidate if sum(c.isalnum() for c in candidate) > max(meaningful, 12) else ""


def volume_from_header(page, year):
    """少数旧刊把中英文刊头印成图片。要求年份和中、英文卷号同时吻合。"""
    clip = page.rect
    clip.y1 = clip.y0 + clip.height * 0.125
    if not any(clip.intersects(fitz.Rect(im["bbox"])) and fitz.Rect(im["bbox"]).height <= clip.height
               for im in page.get_image_info()):
        return None
    directory = find_tessdata()
    if not directory:
        return None
    text = unicodedata.normalize("NFKC", read_page(page, directory, clip=clip, dpi=250))
    cn = set(re.findall(r"第\s*([1-9]\d{0,3})\s*卷", text))
    en = set(re.findall(r"(?<![A-Za-z])Vol\.?\s*([1-9]\d{0,3})(?!\d)", text, re.I))
    if len(cn) == 1 and cn == en and re.search(rf"(?<!\d){year}(?!\d)", text):
        return cn.pop()
    return None
