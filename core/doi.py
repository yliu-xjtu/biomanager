"""统一 PDF、在线检索与手动录入的 DOI 表示。"""
import re

_PREFIX = re.compile(r"^(?:(?:https?://)?(?:dx\.)?doi\.org/|doi\s*[:：]\s*)", re.I)
_DOI = re.compile(r"10\.[0-9]{4,9}/[^\s\x00-\x1f\x7f]+")
_WIDTH = str.maketrans({c: c - 0xFEE0 for c in range(0xFF01, 0xFF5F)})


def normalize_doi(doi: str | None) -> str | None:
    if not isinstance(doi, str):
        return None
    value = _PREFIX.sub("", doi.strip()).strip()
    # 中文刊头有时整行使用全角 ASCII。只修复原本不合格式的标识符，
    # 不改动已有合法 DOI 的非 ASCII 后缀，也不拼接含空格的残缺片段。
    if not _DOI.fullmatch(value) and re.search(r"[\uff01-\uff5e]", value):
        converted = _PREFIX.sub("", value.translate(_WIDTH)).strip()
        if _DOI.fullmatch(converted):
            return converted
    return value or None


def valid_doi(raw: str | None) -> str | None:
    """检查完整标识符的格式，保留后缀中的标点。"""
    doi = normalize_doi(raw)
    if doi and _DOI.fullmatch(doi) and any(c.isalnum() for c in doi.partition("/")[2]):
        return doi
    return None
