"""仅为当前标签页保留一份列表。筛选不重新读取摘要、附件和完整题录。"""

import os
import re
from unicodedata import normalize

_FIELDS = (
    ("year", ("title", "authors", "doi", "venue", "bibtex_key")),
    ("grant_date", ("title", "patent_number", "inventors", "patentee", "grant_number")),
    ("development_date", ("software_name", "title", "registration_number", "copyright_holder")),
)
_YEAR = re.compile(r"\d{4}")


def _year(value):
    if isinstance(value, int) and 1000 <= value <= 9999:
        return str(value)
    match = _YEAR.search(str(value or ""))
    return match.group() if match else None


def _search_text(item, fields):
    values = [str(item.get(field) or "") for field in fields]
    values.extend(item.get("file_names", ()))
    # 逐个文件名分隔，兼容 Mac 和 Windows 文件名的 Unicode 拼写差异。
    return normalize("NFC", "\0".join(values).casefold())


def _version(db):
    # 另一窗口也可能修改同一个库。WAL 模式的提交未必立即改变主文件。
    def stamp(path):
        try:
            info = os.stat(path)
        except OSError:
            return None
        return info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns

    return stamp(db.db_path), stamp(os.fspath(db.db_path) + "-wal")


class ListFilter:
    def __init__(self, db, tab):
        self.db, self.tab = db, tab
        self.version = _version(db)
        self.items = (db.get_all_papers, db.get_all_patents, db.get_all_softwares)[tab]()
        self.tags = db.tag_members(("paper", "patent", "software")[tab])
        year_field, self.fields = _FIELDS[tab]
        self.years = [_year(item.get(year_field)) for item in self.items]
        self._text = None
        self._review = None

    def review_reasons(self):
        if self._review is None:
            from core.smart_review import issues, patent_issues
            check = issues if self.tab == 0 else patent_issues
            self._review = {row["id"]: why for row in self.items if (why := check(row))}
        return self._review

    def is_current(self, db, tab):
        return db is self.db and tab == self.tab and self.version == _version(db)

    def matching(self, text, tag, year):
        keyword = normalize("NFC", text.strip().casefold())
        if not (keyword or tag or year):
            return self.items
        if keyword and self._text is None:
            # 首次输入时才构造检索文本。分隔符防止关键词跨字段误匹配。
            self._text = [_search_text(item, self.fields) for item in self.items]
        ids = self.tags.get(tag, set()) if tag else None
        return [
            item for i, item in enumerate(self.items)
            if (not year or year == self.years[i])
            and (ids is None or item["id"] in ids)
            and (not keyword or keyword in self._text[i])
        ]
