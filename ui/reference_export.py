"""为成果清单和参考文献检查保存位置，按界面给出的顺序安全导出。"""
import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory

from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from core import bibtex, export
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


class _UnsafeTarget(ValueError):
    """只包含可直接向用户展示的路径检查结果。"""


def safe_target(db, path, suffix) -> Path:
    """不允许导出覆盖库、已登记的附件（含暂时丢失的附件）或链接。"""
    target = Path(path)
    if suffix not in {".bib", ".ris", ".txt", ".csv", ".xlsx", ".ics"} or not target.name or target.name.endswith("."):
        raise _UnsafeTarget("请选择有效的导出文件名。")
    if not target.suffix:
        target = target.with_suffix(suffix)
        if target.exists():
            raise _UnsafeTarget("补齐扩展名后文件已存在，请选择完整文件名或另存。")
    if target.suffix.lower() != suffix:
        raise _UnsafeTarget(f"请使用 {suffix} 扩展名。")
    if target.is_symlink() or (target.exists() and (not target.is_file() or target.stat().st_nlink > 1)):
        raise _UnsafeTarget("请选择普通文件，不能覆盖链接或目录。")
    library = Path(db.db_path).absolute()
    resolved = path_key(str(target.resolve()))
    if resolved == path_key(str(library.resolve())):
        raise _UnsafeTarget("不能覆盖当前文献库。")
    if target.exists():
        with target.open("rb") as stream:
            if stream.read(16).startswith((b"SQLite format 3", b"%PDF-")):
                raise _UnsafeTarget("目标是数据库或 PDF，请选择其他文件名。")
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
                    raise _UnsafeTarget("不能占用已登记的附件路径，请更换文件名。")
    return target


def _save(target, content):
    before = target.stat() if target.exists() else None
    encoding = "utf-8-sig" if target.suffix.lower() == ".csv" else "utf-8"
    with TemporaryDirectory(dir=target.parent) as folder:
        temp = Path(folder) / "export"
        temp.write_text(content, encoding=encoding, newline="")
        current = target.stat() if target.exists() else None
        if target.is_symlink() or before != current or (before and before.st_mtime_ns != current.st_mtime_ns):
            raise OSError("文件已变更。")
        temp.replace(target)


def export_references(window, mode, tab, records):
    """records 已由主窗口按可见行顺序选好，始终保留这个顺序。"""
    if tab not in (0, 1, 2) or (mode not in _FORMATS and mode not in ("gbt", "gbt_copy")):
        QMessageBox.warning(window, "未导出", "请选择支持的类别和格式。")
        return
    if mode in ("gbt", "gbt_copy"):
        label, filename, render = "GB/T 7714", "references.txt", _GBT[tab]
    else:
        required, label, filename, render = _FORMATS[mode]
        if tab != required:
            QMessageBox.information(window, "提示", f"请切换到“{_NAMES[required]}”标签页后导出")
            return
    if not records:
        QMessageBox.information(window, "提示", f"没有可导出的{_NAMES[tab]}")
        return
    try:
        content = render(records)
        if mode == "gbt_copy":
            QApplication.clipboard().setText(content)
            window.statusBar().showMessage(f"已复制 {len(records)} 条引用到剪贴板")
            return
        suffix = Path(filename).suffix
        path, _ = QFileDialog.getSaveFileName(window, "保存 " + label, filename, f"{label} (*{suffix})")
        if not path:
            return
        _save(safe_target(window.db, path, suffix), content)
    except _UnsafeTarget as exc:
        QMessageBox.warning(window, "未导出", str(exc))
        return
    except (OSError, sqlite3.Error, TypeError, AttributeError, ValueError, RuntimeError):
        QMessageBox.warning(window, "未导出", "无法完成导出，请核对记录、目标文件和目录写入权限。")
        return
    window.statusBar().showMessage(f"已导出 {len(records)} 项{_NAMES[tab]} · {label}")
