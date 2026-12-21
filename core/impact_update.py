"""按明确刊名匹配单个年度的 JIF，写入前备份。"""
import csv
import io
import re
import sqlite3
from contextlib import closing
from dataclasses import dataclass, replace
from datetime import date
from itertools import islice
from pathlib import Path
from xml.etree import ElementTree as ET
from zipfile import BadZipFile, ZipFile
from zlib import error as CompressionError

from core import settings
from core.i18n import tr
from core.journal_if_database import build_factor_index, get_impact_factor_from_db, normalize_journal_name
from core.names import normalize_venue
from core.paper_kind import paper_entry
from db.maintenance import library_file, maintenance_transaction, safety_backup

ANNUAL = "本机导入年度表"
HISTORICAL = "内置历史参考（年度未核实）"
JCR = "Clarivate Journals API"
REFERENCE = "impact_factor（第三方参考）"
PACKAGE = "impact_factor（PyPI）"
_CACHES = {ANNUAL: "journal_impact_catalog.json", JCR: "journal_impact_jcr.json",
           PACKAGE: "journal_impact_package.json",
           REFERENCE: "journal_impact_reference.json"}
_LIMIT = 16 * 1024 * 1024


class YearRequired(ValueError):
    """表中没有标明指标年度，必须由用户确认。"""


def _csv(data):
    if data.startswith((b"\xff\xfe", b"\xfe\xff")):
        text = data.decode("utf-16")
    else:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = data.decode("gb18030")
    # JCR 导出可能在表头上方带有逗号分隔的筛选说明。
    sample = "\n".join(text.splitlines()[:15])
    delimiter = max((",", "\t", ";"), key=sample.count)
    yield from csv.reader(io.StringIO(text), delimiter=delimiter, strict=True)


def _xml(book, path):
    # 只读表格内容，不解包到磁盘，不处理 DTD 或外部链接。
    if book.getinfo(path).file_size > _LIMIT * 2:
        raise ValueError(tr("工作表过大，请导出 CSV。", "This sheet is too large. Export a CSV file."))
    data = book.read(path)
    if b"\x00" in data or b"<!DOCTYPE" in data or b"<!ENTITY" in data:
        raise ValueError(tr("工作表编码或格式不兼容，请导出 CSV。", "Unsupported sheet format or encoding. Export a CSV file."))
    return ET.fromstring(data)


def _xlsx(data):
    """只读取首个工作表。兼容共享字符串和内嵌字符串，跳过公式单元格。"""
    def string(cell):
        return "".join(t.text or "" for t in cell.iterfind(".//{*}t"))

    with ZipFile(io.BytesIO(data)) as book:
        sheet = _xml(book, "xl/workbook.xml").find("./{*}sheets/{*}sheet")
        if sheet is None:
            raise ValueError(tr("工作簿中没有工作表。", "The workbook has no sheets."))
        rel_id = sheet.get("{http://schemas.openxmlformats.org/officeDocument/2006/relationships}id")
        rels = _xml(book, "xl/_rels/workbook.xml.rels")
        target = next((r.get("Target", "") for r in rels if rel_id and r.get("Id") == rel_id), "")
        if not re.fullmatch(r"(?:/xl/)?worksheets/sheet[0-9]+\.xml", target):
            raise ValueError(tr("无法读取首个工作表，请导出 CSV。", "Cannot read the first sheet. Export a CSV file."))
        strings = []
        if "xl/sharedStrings.xml" in book.namelist():
            strings = [string(c) for c in _xml(book, "xl/sharedStrings.xml")]
        for row in _xml(book, "xl/worksheets/" + target.split("/")[-1]).iterfind("./{*}sheetData/{*}row"):
            values = []
            for cell in row.findall("{*}c"):
                ref = re.fullmatch(r"([A-Z]{1,3})[0-9]+", cell.get("r", ""))
                if not ref or cell.find("{*}f") is not None:
                    continue
                column = 0
                for ch in ref[1]:
                    column = column * 26 + ord(ch) - 64
                if column > 256:
                    continue
                kind = cell.get("t", "n")
                value = cell.findtext("{*}v", default="") or ""
                if kind == "s" and value.isdecimal():
                    value = strings[int(value)]
                elif kind == "inlineStr":
                    value = string(cell)
                elif kind not in ("str", "n"):
                    value = ""
                values.extend([""] * (column - len(values)))
                values[column - 1] = value
            yield values


def _year(value):
    if not re.fullmatch(r"[12][0-9]{3}", str(value)) or not 1900 <= int(value) <= date.today().year:
        raise ValueError(tr("请核实 JIF 指标年度。", "Check the JIF year."))
    return int(value)


def _headers(row):
    cells = [re.sub(r"[\s_()（）™®]", "", v.casefold()) for v in row]
    names = [i for i, v in enumerate(cells)
             if v in ("journalname", "journal", "journaltitle", "期刊", "刊名", "期刊名称", "期刊名")]
    factors = [(i, m[1] or m[2]) for i, v in enumerate(cells)
               if (m := re.fullmatch(r"(?:(\d{4})年?)?(?:jif|if|journalimpactfactor|影响因子)(\d{4})?", v))
               and not (m[1] and m[2])]
    years = [i for i, v in enumerate(cells)
             if v in ("year", "jcryear", "jifyear", "年度", "年份", "指标年度", "影响因子年度", "jif年度")]
    if names and factors:
        if len(names) != 1 or len(factors) != 1 or len(years) > 1:
            raise ValueError(tr("请只保留一组刊名、影响因子和年度列。", "Keep just one set of journal name, JIF and year columns."))
        return names[0], *factors[0], years[0] if years else None


@dataclass(frozen=True)
class Catalog:
    year: int
    factors: dict[str, float]
    source: str = ANNUAL
    wheel_hash: str = ""
    checked_at: int = 0

    def __post_init__(self):
        if self.source == PACKAGE and (
                not isinstance(self.wheel_hash, str) or not re.fullmatch(r"[0-9a-f]{64}", self.wheel_hash)
                or type(self.checked_at) is not int):
            raise ValueError(tr("影响因子缓存无效。", "Invalid impact factor cache."))
        if _year(self.year) != self.year or not isinstance(self.factors, dict) or not self.factors:
            raise ValueError(tr("本机年度表无效，请重新导入。", "Invalid local table. Import it again."))
        if self.source not in _CACHES or not all(
                isinstance(k, str) and 0 < len(k) <= 500 and type(v) in (int, float) and 0 <= v < 1000
                for k, v in self.factors.items()):
            raise ValueError(tr("本机年度表无效，请重新导入。", "Invalid local table. Import it again."))

    def save(self):
        data = {"year": self.year, "factors": self.factors}
        if self.source == PACKAGE:
            data.update(wheel_hash=self.wheel_hash, checked_at=self.checked_at)
        settings._write_file(settings.config_dir() / _CACHES[self.source], data)

    @classmethod
    def load(cls, source=ANNUAL):
        try:
            data = settings._read_file(settings.config_dir() / _CACHES[source])
        except FileNotFoundError:
            return None
        cached = cls(data.get("year"), data.get("factors"), source,
                     data.get("wheel_hash", ""), data.get("checked_at", 0))
        # The package can be unchanged when a new app version recognizes more aliases.
        # Reindex locally and reject conflicting values just as on a fresh import.
        factors = build_factor_index(cached.factors.items())
        return cached if factors == cached.factors else replace(cached, factors=factors)


def source_label(source):
    return {ANNUAL: tr(ANNUAL, "Imported annual table"),
            HISTORICAL: tr(HISTORICAL, "Built-in reference (year unverified)"),
            PACKAGE: tr("impact_factor（PyPI 第三方数据）", "impact_factor (third-party, PyPI)"),
            REFERENCE: tr(REFERENCE, "impact_factor (third-party reference)")}.get(source, source)


def _reference_rows(path):
    """Read a local suqingdong/impact_factor database without executing package code."""
    try:
        with closing(sqlite3.connect(path.resolve().as_uri() + "?mode=ro&immutable=1", uri=True)) as conn:
            conn.execute("PRAGMA trusted_schema=OFF")
            conn.execute("PRAGMA query_only=ON")
            # Accept a plain table only. Ignore SQL views, virtual tables and generated fields.
            tables = conn.execute("PRAGMA main.table_list('factor')").fetchall()
            if not tables or tables[0][2] != "table":
                raise sqlite3.DatabaseError
            fields = {row[1] for row in conn.execute("PRAGMA main.table_xinfo('factor')") if row[6] == 0}
            if not {"journal", "factor", "issn", "jcr"} <= fields:
                raise sqlite3.DatabaseError
            yield ["journal", "jif"]
            for name, value in conn.execute("SELECT journal, factor FROM main.factor"):
                if isinstance(name, str) and type(value) in (int, float) and value > 0:
                    yield [name, str(value)]
    except sqlite3.Error as exc:
        raise ValueError(tr("请选择 impact_factor 的期刊数据库文件。",
                            "Choose a journal database from the impact_factor package.")) from exc


def read_catalog(path, year=None):
    path = Path(path)
    if not path.is_file() or path.stat().st_size > _LIMIT:
        raise ValueError(tr("请使用不超过 16 MiB 的本地 CSV、XLSX 或 SQLite 文件。", "Choose a local CSV, XLSX or SQLite file up to 16 MiB."))
    reference = path.suffix.lower() == ".sqlite3"
    if reference:
        rows = _reference_rows(path)
    else:
        data = path.read_bytes()
        rows = _xlsx(data) if path.suffix.lower() == ".xlsx" else _csv(data)
    try:
        headers = next((h for row in islice(rows, 16) if (h := _headers(row))), None)
        if not headers:
            raise ValueError(tr("请提供「期刊名称」和「影响因子」列，或 Journal name 和 JIF 列。", "The table needs Journal name and JIF columns."))
        name, factor, header_year, year_column = headers
        years = {_year(y) for y in (year, header_year) if y is not None}
        values, conflicts = {}, set()
        for row in rows:
            if len(row) <= max(name, factor) or not re.fullmatch(r"\d{1,3}(?:\.\d+)?", row[factor].strip()):
                continue
            key = normalize_journal_name(row[name])
            if not key or len(key) > 500:
                continue
            if year_column is not None:
                years.add(_year(row[year_column].strip() if len(row) > year_column else ""))
            value = float(row[factor])
            if values.setdefault(key, value) != value:
                conflicts.add(key)
    except (BadZipFile, CompressionError, ET.ParseError, UnicodeError, csv.Error, RuntimeError,
            LookupError, OverflowError) as exc:
        raise ValueError(tr("无法读取此表，请改为 UTF-8 CSV 后重试。", "Cannot read the table. Try a UTF-8 CSV file.")) from exc
    for key in conflicts:
        del values[key]
    if not values:
        raise ValueError(tr("没有有效的数值，或同一期刊的影响因子存在冲突。", "No valid values, or conflicting JIFs for the same journals."))
    if len(years) > 1:
        raise ValueError(tr("表中包含多个年度，请先筛选至一个 JIF 年度。", "Filter the table to a single JIF year."))
    if not years:
        raise YearRequired(tr("表中未标明 JIF 年度。", "The table does not specify a JIF year."))
    return Catalog(years.pop(), values, REFERENCE if reference else ANNUAL)


def proposed(paper, catalog, replace_existing=False):
    """返回 (数值, 年度, 来源)。内置表只补空，旧年度不可覆盖更新的数据。"""
    if paper_entry(paper) != "article":
        return None
    venue = paper.get("venue")
    if not venue:
        return None
    current = paper.get("impact_factor")
    if not catalog:
        value = get_impact_factor_from_db(venue)
        return (value, None, HISTORICAL) if current is None and value is not None else None
    value = catalog.factors.get(normalize_journal_name(venue))
    if value is None:
        return None
    if current is not None:
        if catalog.source == REFERENCE:
            return None
        old_year = paper.get("impact_factor_year")
        if old_year and (type(old_year) is not int or old_year > catalog.year):
            return None
        # A verified JIF can replace an unverified attribution even if the number agrees.
        verify_source = replace_existing and catalog.source == JCR and paper.get("impact_factor_source") != JCR
        if old_year == catalog.year and current == value and not verify_source:
            return None
        previous = paper.get("impact_factor_source")
        # Old built-in values are explicitly marked. Unmarked legacy values may be manual.
        refresh_package = catalog.source == PACKAGE and previous in (HISTORICAL, PACKAGE)
        if not replace_existing and not refresh_package and not (
                old_year and old_year < catalog.year and previous in _CACHES):
            return None
    return value, catalog.year, catalog.source


def apply_updates(db, batch, catalog, replace_existing=False):
    updates = [(row, values) for row in batch.papers if (values := proposed(row, catalog, replace_existing))]
    if not updates:
        raise ValueError(tr("没有需要更新的影响因子。", "No impact factors to update."))
    with maintenance_transaction(db) as conn:
        if library_file(db) != batch.library:
            raise ValueError(tr("文献库已切换，请重新核对。", "The library changed. Review the preview again."))
        for row, _ in updates:
            saved = conn.execute("SELECT * FROM papers WHERE id = ?", (row["id"],)).fetchone()
            if not saved or dict(saved) != row:
                raise ValueError(tr("论文已变更，请刷新后重新核对。", "A paper changed. Refresh and review the preview again."))
        backup = safety_backup(db, "impact")
        conn.executemany("""UPDATE OR ABORT papers
            SET impact_factor=?, impact_factor_year=?, impact_factor_source=?, updated_at=strftime('%s','now')
            WHERE id=?""", [(*values, row["id"]) for row, values in updates])
    return backup


def journal_statistics(papers):
    """每种期刊保留各年度、来源及不同值，不在不同口径间取平均或最大值。"""
    groups = {}
    for paper in papers:
        title = normalize_venue(paper.get("venue"))
        if not title or paper_entry(paper) != "article":
            continue
        group = groups.setdefault(title.casefold(), {"title": title, "count": 0, "metrics": {}})
        group["count"] += 1
        value = paper.get("impact_factor")
        if value is None:
            key = ("—", "—", "—")
        else:
            year = str(paper.get("impact_factor_year") or tr("待核实", "unverified"))
            source = source_label(paper.get("impact_factor_source")) or tr("手动填写或旧库记录", "manual or legacy")
            key = (year, source, str(value))
        metrics = group["metrics"]
        metrics[key] = metrics.get(key, 0) + 1
    for group in groups.values():
        group["metrics"] = sorted(group["metrics"].items(),
                                  key=lambda item: item[0][0] if item[0][0].isdecimal() else "",
                                  reverse=True)
        group["summary"] = [
            tr(f"{value}（{year} · {source}，{count} 篇）", f"{value} ({year} · {source}, {count})")
            if value != "—" else tr(f"未填（{count} 篇）", f"Missing ({count})")
            for (year, source, value), count in group["metrics"]]
    return sorted(groups.values(), key=lambda group: (-group["count"], group["title"].casefold()))
