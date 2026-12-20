"""为成果清单和参考文献检查保存位置，按界面给出的顺序安全导出。"""
import re
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote

from PySide6.QtCore import QMimeData, QUrl
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from core import bibtex, export
from core.citation_aliases import library_keys
from core.doi import valid_doi
from core.i18n import label as field_label
from core.i18n import tr
from core.paths import attachment_path, path_key
from db.maintenance import read_snapshot

_NAMES = ("论文", "专利", "软著")
_FORMATS = {
    "bibtex": (0, "BibTeX", "references.bib", bibtex.export_bibtex),
    "ris": (0, "RIS", "references.ris", export.export_ris),
    "patents_csv": (1, "专利 CSV", "patents.csv", export.export_patents_csv),
    "softwares_csv": (2, "软著 CSV", "softwares.csv", export.export_softwares_csv),
}
_GBT = (bibtex.export_gbt7714, export.export_patents_gbt7714, export.export_softwares_gbt7714)
_PAPER_COPY = {"bibtex_copy", "cite_copy", "doi_copy", "pdf_copy", "ieee_copy"}


class _UnsafeTarget(ValueError):
    """只包含可直接向用户展示的路径检查结果。"""


def safe_target(db, path, suffix) -> Path:
    """不允许导出覆盖库、已登记的附件（含暂时丢失的附件）或链接。"""
    target = Path(path)
    if suffix not in {".bib", ".ris", ".txt", ".csv", ".xlsx", ".ics"} or not target.name or target.name.endswith("."):
        raise _UnsafeTarget(tr("请选择有效的导出文件名。", "Choose a valid export filename."))
    if not target.suffix:
        target = target.with_suffix(suffix)
        if target.exists():
            raise _UnsafeTarget(
                tr(
                    "补齐扩展名后文件已存在，请选择完整文件名或另存。",
                    "A file with that extension already exists. Enter the full filename or use another name.",
                )
            )
    if target.suffix.lower() != suffix:
        raise _UnsafeTarget(tr(f"请使用 {suffix} 扩展名。", f"Use the {suffix} extension."))
    if target.is_symlink() or (target.exists() and (not target.is_file() or target.stat().st_nlink > 1)):
        raise _UnsafeTarget(tr("请选择普通文件，不能覆盖链接或目录。", "Choose a regular file. Links and folders cannot be overwritten."))
    library = Path(db.db_path).absolute()
    resolved = path_key(str(target.resolve()))
    if resolved == path_key(str(library.resolve())):
        raise _UnsafeTarget(tr("不能覆盖当前文献库。", "Cannot overwrite the current library."))
    if target.exists():
        with target.open("rb") as stream:
            if stream.read(16).startswith((b"SQLite format 3", b"%PDF-")):
                raise _UnsafeTarget(tr("目标是数据库或 PDF，请选择其他文件名。", "The destination is a database or PDF. Choose another filename."))
    # 只检查扩展名匹配的记录，避免为常规导出逐一访问所有 PDF。
    with read_snapshot(db) as conn:
        for (stored,) in conn.execute("""
            SELECT path FROM pdf_files UNION ALL SELECT file_path FROM patents
            UNION ALL SELECT file_path FROM softwares UNION ALL SELECT path FROM patent_files
            UNION ALL SELECT path FROM software_files
        """):
            if stored and stored.lower().endswith(suffix):
                item = attachment_path(library.parent, stored)
                if item and path_key(str(item.resolve())) == resolved:
                    raise _UnsafeTarget(
                        tr(
                            "不能占用已登记的附件路径，请更换文件名。",
                            "This path is already linked to an attachment. Choose another filename.",
                        )
                    )
    return target


def _save(target, content):
    before = target.stat() if target.exists() else None
    encoding = "utf-8-sig" if target.suffix.lower() == ".csv" else "utf-8"
    with TemporaryDirectory(dir=target.parent) as folder:
        temp = Path(folder) / "export"
        temp.write_text(content, encoding=encoding, newline="")
        current = target.stat() if target.exists() else None
        if target.is_symlink() or before != current or (before and before.st_mtime_ns != current.st_mtime_ns):
            raise OSError(tr("文件已变更。", "The file changed."))
        temp.replace(target)


def _bibtex_content(db, mode, records):
    # 即使只复制一条也按全库分配键，避免重名时和先前导出的 .bib 不一致。
    with read_snapshot(db) as conn:
        library = [dict(row) for row in conn.execute("SELECT id, created_at, bibtex_key FROM papers")]
    originals = {row["id"]: row["bibtex_key"] for row in library}
    if any("id" in r and (r["id"] not in originals or r.get("bibtex_key") != originals[r["id"]]) for r in records):
        raise _UnsafeTarget(tr("引用键已经变化，请刷新论文列表后重试。", "Citation keys changed. Refresh the paper list and try again."))
    try:
        resolved = library_keys(db.db_path, library)
    except (ValueError, OSError, RecursionError) as exc:
        raise _UnsafeTarget(
            tr(
                "无法读取或保存引用键后缀，请检查本机配置目录中的 citation-aliases 文件。",
                "Could not read or save citation key suffixes. Check citation-aliases in the settings folder.",
            )
        ) from exc
    keys = [resolved[r["id"]] if "id" in r else bibtex._bibtex_key(r) for r in records]
    if mode == "cite_copy":
        if any(re.search(r'[\s\\{},"%#]', key) for key in keys):
            raise _UnsafeTarget(
                tr(
                    "引用键包含空格或特殊字符，请先在论文详情中修正。",
                    "Remove spaces or special characters from citation keys in paper details.",
                )
            )
        return "\\cite{" + ",".join(keys) + "}"
    return bibtex.export_bibtex(dict(row, bibtex_key=key) for row, key in zip(records, keys))


def _copy_links(window, records, *, pdf):
    items = {}
    root = Path(window.db.db_path).absolute().parent
    for record in records:
        if pdf:
            raw = record.get("file_path")
            if not raw or raw.startswith(("//", "\\\\")) or "://" in raw or not raw.lower().endswith(".pdf"):
                continue
            try:
                path = attachment_path(root, raw)
                if path and path.is_file():
                    items.setdefault(path_key(str(path)), QUrl.fromLocalFile(str(path)))
            except (OSError, ValueError):
                continue
        elif doi := valid_doi(record.get("doi")):
            items.setdefault(doi.casefold(), "https://doi.org/" + quote(doi, safe="/:()"))
    label = tr("PDF 文件", "PDF files") if pdf else tr("DOI 链接", "DOI links")
    if not items:
        window.statusBar().showMessage(tr(f"没有可用的 {label}，剪贴板未更改", f"No available {label}. Clipboard unchanged."))
        return
    if pdf:
        mime = QMimeData()
        mime.setUrls(list(items.values()))
        QApplication.clipboard().setMimeData(mime)
    else:
        QApplication.clipboard().setText("\n".join(items.values()))
    message = tr(f"已复制 {len(items)} 个 {label}", f"Copied {label} · {len(items)}")
    if len(items) < len(records):
        message += tr(
            f"（已跳过 {len(records) - len(items)} 项缺失、无效或重复的记录）",
            f" (Skipped {len(records) - len(items)} missing, invalid or duplicate records)",
        )
    window.statusBar().showMessage(message)


def export_references(window, mode, tab, records):
    """records 已由主窗口按可见行顺序选好，始终保留这个顺序。"""
    if tab not in (0, 1, 2) or (mode not in _FORMATS and mode not in _PAPER_COPY and mode not in ("gbt", "gbt_copy")):
        QMessageBox.warning(window, tr("未导出", "Export Failed"), tr("请选择支持的类别和格式。", "Select a supported category and format."))
        return
    if mode in ("gbt", "gbt_copy"):
        label, filename, render = "GB/T 7714", "references.txt", _GBT[tab]
    elif mode in _PAPER_COPY:
        if tab != 0:
            QMessageBox.information(window, tr("提示", "Notice"), tr("请切换到论文列表后复制。", "Switch to Papers before copying."))
            return
    else:
        required, label, filename, render = _FORMATS[mode]
        if required:
            label = f"{field_label(_NAMES[required])} CSV"
        if tab != required:
            QMessageBox.information(
                window,
                tr("提示", "Notice"),
                tr(
                    f"请切换到“{_NAMES[required]}”标签页后导出",
                    f"Switch to {field_label(_NAMES[required])} before exporting.",
                ),
            )
            return
    if not records:
        QMessageBox.information(
            window,
            tr("提示", "Notice"),
            tr(f"没有可导出的{_NAMES[tab]}", f"Nothing to export from {field_label(_NAMES[tab])}."),
        )
        return
    try:
        if mode in ("pdf_copy", "doi_copy"):
            _copy_links(window, records, pdf=mode == "pdf_copy")
            return
        if mode in ("bibtex", "bibtex_copy", "cite_copy"):
            content = _bibtex_content(window.db, mode, records)
        elif mode == "ieee_copy":
            content = bibtex.export_ieee(records)
        else:
            content = render(records)
        if mode.endswith("_copy"):
            QApplication.clipboard().setText(content)
            window.statusBar().showMessage(tr(f"已复制 {len(records)} 条引用到剪贴板", f"Citations copied · {len(records)}"))
            return
        suffix = Path(filename).suffix
        path, _ = QFileDialog.getSaveFileName(window, tr("保存 ", "Save ") + label, filename, f"{label} (*{suffix})")
        if not path:
            return
        _save(safe_target(window.db, path, suffix), content)
    except _UnsafeTarget as exc:
        QMessageBox.warning(window, tr("未导出", "Export Failed"), str(exc))
        return
    except (OSError, sqlite3.Error, TypeError, AttributeError, ValueError, RuntimeError):
        QMessageBox.warning(
            window,
            tr("未导出", "Export Failed"),
            tr(
                "无法完成导出，请核对记录、目标文件和目录写入权限。",
                "Cannot export. Check the records, destination and folder permissions.",
            ),
        )
        return
    window.statusBar().showMessage(
        tr(
            f"已导出 {len(records)} 项{_NAMES[tab]} · {label}",
            f"{field_label(_NAMES[tab])} exported · {len(records)} · {label}",
        )
    )
