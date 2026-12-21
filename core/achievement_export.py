"""按当前列表顺序导出科研成果。仅使用列白名单，不导出库路径、笔记或摘要。"""
import math
import re
from collections import Counter
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from unicodedata import east_asian_width
from zipfile import BadZipFile, ZipFile

from xlsxwriter import Workbook
from xlsxwriter.exceptions import XlsxFileError

_KINDS = ("paper", "patent", "software")
_NAMES = ("论文", "专利", "软著")
_DATES = ("year", "grant_date", "development_date")
_BASIS = ("论文按发表年份", "专利按授权日期", "软著按开发完成日期")
_FIELDS = (
    (("论文题名", "title", 46), ("作者", "authors", 33), ("发表年份", "year", 13),
     ("期刊或会议", "venue", 30), ("类型", "publication_type", 12), ("卷", "volume", 9),
     ("期", "issue", 9), ("页码或文章号", "pages", 17), ("数字对象标识符（DOI）", "doi", 29),
     ("引用键", "bibtex_key", 18), ("影响因子", "impact_factor", 13)),
    (("专利名称", "title", 43), ("专利类型", "patent_type", 14), ("专利号", "patent_number", 22),
     ("授权公告号", "grant_number", 19), ("发明人", "inventors", 32), ("专利权人", "patentee", 26),
     ("申请日期", "application_date", 19), ("授权日期", "grant_date", 19)),
    (("软件名称", "software_name", 43), ("登记号", "registration_number", 23),
     ("版本号", "version", 15), ("著作权人", "copyright_holder", 33),
     ("开发完成日期", "development_date", 20), ("权利范围", "rights_scope", 22)),
)
_TYPES = {"journal": "期刊论文", "conference": "会议论文", "book": "图书", "other": "其他"}
_YEAR = re.compile(r"(?<!\d)([1-9]\d{3})(?!\d)")


def _value(item, key):
    value = item.get(key)
    if key == "software_name":
        value = value or item.get("title")
    elif key == "tag_names":
        value = "；".join(value or ())
    elif key == "publication_type":
        value = _TYPES.get(value, value)
    elif key == "year" and _YEAR.fullmatch(str(value)):
        return int(value)
    elif key == "impact_factor" and isinstance(value, (float, int)) and math.isfinite(value):
        return value
    return "" if value is None else str(value)


def _height(text, width):
    # Excel 不会为合并单元格和部分自动换行文本调整高度。中日韩字符按双宽计算。
    lines = 0
    for line in str(text).split("\n"):
        length = sum(2 if east_asian_width(ch) in ("W", "F") else 1 for ch in line)
        lines += max(1, (length + width - 3) // (width - 2))
    return min(408, 17 * lines + 10)


def _formats(book):
    def style(bg, fg="#213432", bold=False, size=10, align="center"):
        return book.add_format({"font_name": "Microsoft YaHei", "font_size": size, "bold": bold,
                                "bg_color": bg, "font_color": fg, "align": align,
                                "valign": "vcenter", "text_wrap": True})
    return {
        "title": style("#1F5149", "#FFFFFF", True, 14, "left"),
        "note": style("#E5F1EC", "#284A42", False, 10, "left"),
        "header": style("#347466", "#FFFFFF", True),
        "total": style("#D5E9E0", bold=True),
        "body": [[style(bg, align=align) for align in ("left", "center")] for bg in ("#FFFFFF", "#F2F6F5")],
    }


def _sheet(book, fmt, name, columns, title, note, summary=False):
    sheet = book.add_worksheet(name)
    sheet.hide_gridlines(2)
    sheet.set_tab_color("#347466")
    sheet.set_paper(8 if len(columns) > 10 else 9)  # 论文宽表使用 A3，其他为 A4。
    if not summary:
        sheet.set_landscape()
    sheet.fit_to_pages(1, 0)
    sheet.set_margins(.25, .25, .45, .55)
    sheet.set_footer("&L&A&R第 &P 页，共 &N 页")
    sheet.repeat_rows(0, 2)
    sheet.freeze_panes(3, 1 if summary else 2)
    sheet.set_row(0, 33)
    sheet.merge_range(0, 0, 0, len(columns) - 1, "  " + title, fmt["title"])
    sheet.set_row(1, 28)
    sheet.merge_range(1, 0, 1, len(columns) - 1, "  " + note, fmt["note"])
    sheet.set_row(2, 26)
    for col, (label, width) in enumerate(columns):
        sheet.set_column(col, col, width)
        sheet.write_string(2, col, label, fmt["header"])
    return sheet


def _details(book, fmt, kind, items, basis):
    name = _NAMES[kind]
    extra = (("标签", "tag_names", 20),)
    if items and "funding_numbers" in items[0]:
        extra = (("查询项目号", "query_number", 20), ("项目名称", "project_name", 30),
                 ("资助号（登记顺序）", "funding_numbers", 32), ("资助位次", "funding_position", 13),
                 ("来源", "funding_source", 16), ("待核对", "needs_review", 12))
    fields = (("序号", "", 9), *_FIELDS[kind], *extra)
    sheet = _sheet(book, fmt, name, [(label, width) for label, _, width in fields],
                   f"{name}成果清单", f"共 {len(items)} 项    ·    {basis[kind]}统计")
    if items:
        sheet.autofilter(2, 0, len(items) + 2, len(fields) - 1)
    for number, item in enumerate(items, 1):
        row = number + 2
        height = 28
        for col, (label, key, width) in enumerate(fields):
            value = _value(item, key) if key else number
            cell = fmt["body"][(number - 1) % 2][int(width <= 15)]
            if value == "":
                sheet.write_blank(row, col, None, cell)
                continue
            if isinstance(value, str):
                # 避免把 DOI、登记号、卷期等识别为公式、日期、链接或浮点数。
                if sheet.write_string(row, col, value, cell) != 0:
                    raise ValueError(f"{name}第 {number} 项的“{label}”超出 Excel 单元格长度限制。")
            else:
                sheet.write_number(row, col, value, cell)
            height = max(height, _height(value, width))
        sheet.set_row(row, height)


def year_value(value) -> int:
    """列表和统计共用年份口径，兼容带分隔符或紧凑日期。"""
    text = str(value or "").strip()
    if re.fullmatch(r"[1-9]\d{5}(?:\d{2})?", text):
        try:
            return date(int(text[:4]), int(text[4:6]), int(text[6:] or 1)).year
        except ValueError:
            return 0
    match = _YEAR.search(text)
    return int(match[1]) if match else 0


def report_year(tab, item) -> int:
    """论文取发表年，专利取授权年，软著取开发完成年。缺失日期不猜测。"""
    return year_value(item.get(_DATES[tab]))


def annual_counts(groups, *, by_application=False) -> list[tuple]:
    """按传入类别顺序返回年份、各类数量、合计。年份降序，未知年份排在最后。"""
    counts = [Counter(year_value(item.get("application_date")) if by_application and tab == 1
                      else report_year(tab, item) for item in items) for tab, items in groups.items()]
    rows = []
    for year in sorted(set().union(*counts), reverse=True):
        values = [count[year] for count in counts]
        rows.append((year, *values, sum(values)))
    return rows


def _summary(book, fmt, groups, basis, by_application):
    total = sum(len(items) for items in groups.values())
    columns = [("年份", 17), *((_NAMES[k], 16) for k in groups), ("合计", 16)]
    sheet = _sheet(book, fmt, "年度汇总", columns, f"科研成果年度汇总    ·    共 {total} 项",
                   "，".join(basis[k] for k in groups) + "。", summary=True)
    years = annual_counts(groups, by_application=by_application)
    for i, (year, *values) in enumerate(years):
        sheet.set_row(i + 3, 25)
        sheet.write_row(i + 3, 0, [year or "年份未注明", *values], fmt["body"][i % 2][1])
    sheet.set_row(len(years) + 3, 28)
    sheet.write_row(len(years) + 3, 0, ["合计", *(len(items) for items in groups.values()), total], fmt["total"])


def _stamp(path):
    try:
        info = path.stat()
    except FileNotFoundError:
        return None
    return info.st_dev, info.st_ino, info.st_mtime_ns, info.st_size


def write_achievements(path, groups, *, by_application=False) -> None:
    """为选中的类别生成静态工作簿。全部写入成功后才替换目标文件。"""
    target = Path(path)
    if not groups or groups.keys() - {0, 1, 2} or not any(groups.values()):
        raise ValueError("请选择要导出的成果。")
    if any(len(items) > 1_048_573 for items in groups.values()):
        raise ValueError("成果数量超出 Excel 工作表行数限制，请分批导出。")
    if target.suffix.lower() != ".xlsx" or target.is_symlink() or (target.exists() and not target.is_file()):
        raise ValueError("请选择扩展名为 .xlsx 的普通文件。")
    original = _stamp(target)
    if original and original[-1]:
        try:
            with ZipFile(target) as old:
                old.getinfo("xl/workbook.xml")
        except (BadZipFile, KeyError) as exc:
            raise ValueError("同名文件不是 Excel 工作簿，请更换文件名。") from exc

    # 所有中间文件都放在目标目录下的私有目录中。失败时清理临时内容，原文件保持不变。
    with TemporaryDirectory(dir=target.parent) as folder:
        options = {"strings_to_urls": False, "strings_to_formulas": False,
                   "constant_memory": True, "tmpdir": folder}
        temporary = Path(folder) / "export.xlsx"
        try:
            with Workbook(temporary, options) as book:
                basis = (_BASIS[0], "专利按申请日期", _BASIS[2]) if by_application else _BASIS
                fmt = _formats(book)
                if len(groups) > 1:
                    _summary(book, fmt, groups, basis, by_application)
                for kind, items in groups.items():
                    _details(book, fmt, kind, items, basis)
        except XlsxFileError as exc:
            raise OSError("无法生成 Excel 文件，请检查目录权限及可用空间。") from exc
        if target.is_symlink() or _stamp(target) != original:
            raise OSError("目标文件在导出期间已变化，请重新选择位置。")
        temporary.replace(target)


def project_counts(db) -> dict[str, tuple[int, int, int]]:
    """按标签返回论文、专利、软著数量。分开聚合，避免一对多关联导致重复计数。"""
    from db.maintenance import read_snapshot

    with read_snapshot(db) as conn:
        counts = {name: [0, 0, 0] for (name,) in conn.execute("SELECT name FROM tags ORDER BY name")}
        for tab, kind in enumerate(_KINDS):
            for name, total in conn.execute(f"""
                    SELECT t.name, COUNT(DISTINCT r.id) FROM {kind}_tags link
                    JOIN {kind}s r ON r.id=link.{kind}_id
                    JOIN tags t ON t.id=link.tag_id GROUP BY t.name"""):
                counts[name][tab] = total
    return {name: tuple(values) for name, values in counts.items()}


def report_snapshot(db, *, tag=None, project_id=None, project_name=None):
    """在同一只读事务中读取三类成果。项目清单只读取对应记录，不带出其他标签。"""
    from db.maintenance import read_snapshot

    groups = {}
    with read_snapshot(db) as conn:
        # 其他窗口可能已改名或把原标签转给另一个项目。校验与取数必须使用同一快照。
        if project_id is not None and not conn.execute(
            "SELECT 1 FROM research_projects WHERE id=? AND name=? AND tag=?",
            (project_id, project_name, tag),
        ).fetchone():
            raise ValueError("项目或成果标签已变更，请刷新项目台账后重试。")
        for tab, kind in enumerate(_KINDS):
            columns = {"id", "title"} | {key for _, key, _ in _FIELDS[tab]}
            sql = f"SELECT {', '.join(sorted(columns))} FROM {kind}s "
            params = ()
            if tag is not None:
                sql += (f"WHERE id IN (SELECT link.{kind}_id FROM {kind}_tags link "
                        "JOIN tags t ON t.id=link.tag_id WHERE t.name=? COLLATE BINARY) ")
                params = (tag,)
            rows = {row["id"]: dict(row, tag_names=[] if tag is None else [tag])
                    for row in conn.execute(sql + "ORDER BY sort_order, updated_at DESC, id", params)}
            if tag is None:
                for record, name in conn.execute(f"""
                    SELECT link.{kind}_id, t.name FROM {kind}_tags link
                    JOIN tags t ON t.id=link.tag_id ORDER BY t.name"""):
                    if record in rows:
                        rows[record]["tag_names"].append(name)
            groups[tab] = rows
    return groups
