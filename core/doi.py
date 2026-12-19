"""统一 PDF、在线检索与手动录入的 DOI 表示。"""
import re

_PREFIX = re.compile(r"^(?:(?:https?://)?(?:dx\.)?doi\.org/|doi\s*[:：]\s*)", re.I)
_DOI = re.compile(r"10\.[0-9]{4,9}/[^\s\x00-\x1f\x7f]+")


def normalize_doi(doi: str | None) -> str | None:
    if not isinstance(doi, str):
        return None
    return _PREFIX.sub("", doi.strip()).strip() or None


def valid_doi(raw: str | None) -> str | None:
    """检查完整标识符的格式。只去掉常用前缀及首尾空白，保留后缀中的标点。"""
    doi = normalize_doi(raw)
    if doi and _DOI.fullmatch(doi) and any(c.isalnum() for c in doi.partition("/")[2]):
        return doi
    return None
