"""统一 PDF、在线检索与手动录入的 DOI 表示。"""
import re

_PREFIX = re.compile(r"^(?:https?://(?:dx\.)?doi\.org/|doi\s*:\s*)", re.I)


def normalize_doi(doi: str | None) -> str | None:
    return _PREFIX.sub("", (doi or "").strip()).strip() or None
