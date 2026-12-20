"""仅为当前标签页保留一份列表。筛选不重新读取摘要、附件和完整题录。"""

import os
import re
from unicodedata import normalize

from core.achievement_export import year_value
from core.doi import valid_doi
from core.names import author_key, search_author_aliases

_FIELDS = (
    ("year", ("title", "authors", "doi", "venue", "bibtex_key", "year")),
    ("grant_date", ("title", "patent_type", "patent_number", "inventors", "patentee",
                    "grant_number", "application_date", "grant_date")),
    ("development_date", ("software_name", "title", "registration_number", "copyright_holder",
                          "version", "rights_scope", "development_date")),
)
_PUNCTUATION = str.maketrans("‐‑‒–—−“”‘’", "------\"\"''")
_QUOTED_OR_WORD = re.compile(r'"([^"]*)"?|([^"\s]+)')
_NUMBER_SEP = re.compile(r"[ .。-]")
_PATENT_ID = re.compile(r"\b(?:(?:zl[ .。-]*)?(?:[0-9][ .。-]*){12}[0-9x]|cn(?:[ .。-]*[0-9]){7,9}[ .。-]*[a-z])\b")


def _year(value):
    year = year_value(value)
    return str(year) if year else None


def _fold(text):
    return " ".join(normalize("NFKC", text).casefold().translate(_PUNCTUATION).split())


def _terms(text, tab):
    query = _fold(text)
    if tab == 0:
        query = re.sub(r"(?<!\S)doi\s*:\s*(?=10\.)", "", query)
    elif tab == 1:
        # 先合并完整编号，防止带空格的专利号被拆成年份和独立数字。
        query = _PATENT_ID.sub(lambda m: _NUMBER_SEP.sub("", m[0]), query)
    terms = []
    for phrase, word in _QUOTED_OR_WORD.findall(query):
        term = (phrase or word).strip()
        if not term:
            continue
        if tab == 0:
            term = valid_doi(term) or term
            if word and re.fullmatch(r"[a-z'-]+,", word):
                term = word[:-1]
        terms.append(term)
    # 只输入引号时不能意外选中整个文献库。
    return terms or ([query] if query else [])


def _search_text(item, fields, tags):
    values = [str(item.get(field) or "") for field in fields]
    values.extend(tags)
    if item.get("file_names"):
        values.extend(item["file_names"])
    elif item.get("file_path"):
        values.append(str(item["file_path"]).replace("\\", "/").rsplit("/", 1)[-1])
    # 切换显示方式不影响检索，不在每次输入时重新拆分作者。
    if item.get("authors"):
        values.extend(search_author_aliases(item["authors"]))
    elif item.get("inventors"):
        for name in re.split(r"[;；、]", str(item["inventors"])):
            if re.search(r"[,，]|[\u3400-\u9fff]\s+[\u3400-\u9fff]", name):
                values.append(author_key(name))
    for key in ("patent_number", "grant_number"):
        if item.get(key):
            values.append(_NUMBER_SEP.sub("", _fold(str(item[key]))))
    return _fold("\0".join(values))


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
        if tab == 0:
            from core.authorship import authorship_map
            self.authorship = authorship_map(db.db_path, self.items)
        self.tags = db.tag_members(("paper", "patent", "software")[tab])
        self.tag_names = {item["id"]: [] for item in self.items}
        for name in sorted(self.tags):
            for member in self.tags[name]:
                if member in self.tag_names:
                    self.tag_names[member].append(name)
        year_field, self.fields = _FIELDS[tab]
        self.years = [_year(item.get(year_field)) for item in self.items]
        self._text = None
        self._review = None
        self.reviewed = set()

    def review_reasons(self):
        if self._review is None:
            from core.smart_review import issues, patent_issues
            if self.tab == 0:
                from db.paper_review import reviewed_ids
                self.reviewed = reviewed_ids(self.db, self.items)
            check = issues if self.tab == 0 else patent_issues
            self._review = {row["id"]: why for row in self.items
                            if row["id"] not in self.reviewed and (why := check(row))}
        return self._review

    def is_current(self, db, tab):
        return db is self.db and tab == self.tab and self.version == _version(db)

    def matching(self, text, tag, year):
        terms = _terms(text, self.tab)
        if not (terms or tag or year):
            return self.items
        if terms and self._text is None:
            # 复用标签成员快照。短语不能跨字段或跨文件名，多个关键词可以。
            self._text = [_search_text(item, self.fields, self.tag_names[item["id"]]) for item in self.items]
        ids = self.tags.get(tag, set()) if tag else None
        return [
            item for i, item in enumerate(self.items)
            if (not year or year == self.years[i])
            and (ids is None or item["id"] in ids)
            and (not terms or all(term in self._text[i] for term in terms))
        ]
