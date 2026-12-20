"""Library backups, optional JSON exchange and explicit migration of pre-library records."""
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFrame,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from core.advanced_backup import (
    export_backup,
    has_records,
    read_backup,
    restore_backup,
    snapshot,
)
from core.i18n import tr
from core.settings import config_dir
from db.advanced import AdvancedStore


def _counts(data):
    favorites = data["favorites.json"]
    folders, files = (len(favorites.get(kind, [])) for kind in ("folders", "files"))
    groups = data["research_directions.json"]["directions"]
    students = sum(len(g["students"]) for g in groups)
    ideas = len(data["research_ideas.json"]["ideas"])
    return tr(f"常用文件夹 {folders} · 常用文件 {files} · 研究方向 {len(groups)} · 学生 {students} · 研究想法 {ideas}",
              f"Folders {folders} · Files {files} · Groups {len(groups)} · Students {students} · Ideas {ideas}")


def _finish_edits(window):
    if hasattr(window, "_library_busy") and window._library_busy():
        return False
    if hasattr(window, "_finish_advanced_edits"):
        return window._finish_advanced_edits()
    if getattr(window, "directions_page", None):
        window.directions_page.finish_edit()
    if getattr(window, "ideas_page", None) and not window.ideas_page.finish_edit():
        QMessageBox.warning(window, tr("保存与备份", "Saving and backup"),
                            tr("有研究想法未保存，请先处理该页的提示。",
                               "An idea could not be saved. Check the message on the Ideas tab first."))
        return False
    return True


def _reload(window):
    for page in (*getattr(window, "_favorite_pages", {}).values(),
                 getattr(window, "directions_page", None), getattr(window, "ideas_page", None)):
        if page:
            page.reload()
    if hasattr(window, "_refresh_legacy_notice"):
        window._refresh_legacy_notice()


def _same_library(window, store):
    if store is not None and store.db is not getattr(window, "db", None):
        raise ValueError(tr("已切换文献库，请重新打开保存与备份。",
                            "The library changed. Reopen Saving and backup."))


def _undo_help(path):
    return tr(f"操作前已备份整库。如需撤销，可在“文件 → 文献库维护 → 恢复数据库”中选择此文件。这会回退整个文献库。\n{path}",
              f"A safety copy was saved first. To undo, choose File → Library Maintenance → Restore Database "
              f"and select this file. This rolls back the entire library.\n{path}")


def import_legacy(window, *, store=None, parent=None):
    """Copy a confirmed local snapshot into an empty library, keeping the original JSON files."""
    owner = parent or window
    title = tr("导入旧版本机资料", "Import Previous Local Data")
    if not _finish_edits(window):
        return False
    try:
        if getattr(window, "db", None) is None:
            raise ValueError(tr("请先打开文献库。", "Open a library first."))
        if store is None:
            store = AdvancedStore(window.db)
        _same_library(window, store)
        current = store.snapshot()
        if has_records(current):
            QMessageBox.information(owner, title, tr(
                f"当前库已有以下资料。为避免覆盖，只能导入到这些页签都为空的库。\n{_counts(current)}",
                f"These tabs already contain data. Import requires empty tabs to avoid overwriting records.\n{_counts(current)}"
            ))
            return False
        legacy = snapshot()
        if not has_records(legacy):
            QMessageBox.information(owner, title, tr("本机没有可导入的旧版资料。", "No previous local records found."))
            return False
        target = Path(window.db.db_path).absolute()
        text = tr(
            f"旧版本机资料\n{config_dir()}\n{_counts(legacy)}\n\n导入到当前文献库？\n{target}\n\n"
            "会先备份整库。旧版 JSON 文件仍保留，附件只记录路径，不复制原件。同步此库也会同步学生信息和想法。",
            f"Previous local records\n{config_dir()}\n{_counts(legacy)}\n\nImport into the current library?\n{target}\n\n"
            "A library backup will be made first. The old JSON files will remain. Only paths are imported for linked "
            "files. Syncing this library will also sync student details and ideas."
        )
        if QMessageBox.question(owner, title, text, QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return False
        _same_library(window, store)
        if legacy != snapshot():
            raise ValueError(tr("本机资料已更改，请重新预览后导入。",
                                "Local records changed. Preview them again before importing."))
        undo = store.replace(legacy, expected=current)
    except (OSError, ValueError) as exc:
        QMessageBox.warning(owner, tr("无法导入旧版资料", "Could not import previous records"), str(exc))
        return False
    _reload(window)
    message = tr("旧版 JSON 已保留。此后请在文献库中编辑。", "The old JSON files are preserved. Edit in the library from now on.")
    QMessageBox.information(owner, tr("已导入", "Import complete"), message + "\n\n" + _undo_help(undo))
    return True


def show_advanced_backup(window):
    if not _finish_edits(window):
        return
    try:
        dialog = AdvancedBackupDialog(window)
    except (OSError, ValueError) as exc:
        QMessageBox.warning(window, tr("无法读取高级功能数据", "Could not read advanced features data"), str(exc))
        return
    dialog.exec()
    dialog.deleteLater()


class AdvancedBackupDialog(QDialog):
    def __init__(self, window, data=None):
        super().__init__(window)
        self.store = AdvancedStore(window.db) if getattr(window, "db", None) is not None else None
        if self.store is not None:
            data = self.store.snapshot()
        elif data is None:
            data = snapshot()
        self.setWindowTitle(tr("保存与备份", "Saving and backup"))
        outer = QVBoxLayout(self)
        scroll = QScrollArea()
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidgetResizable(True)
        content = QWidget()
        scroll.setWidget(content)
        content.setAutoFillBackground(False)
        outer.addWidget(scroll)
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(12)

        def label(text, *, bold=False):
            item = QLabel(text)
            item.setWordWrap(True)
            font = item.font()
            font.setBold(bold)
            item.setFont(font)
            layout.addWidget(item)
            return item

        if self.store is not None:
            label(tr("自动保存到当前文献库", "Saved automatically in this library"), bold=True)
            location = Path(window.db.db_path).absolute()
        else:
            label(tr("本机自动保存，备份需手动导出", "Saved locally. Export a backup when needed."), bold=True)
            location = config_dir()
        self.location = QLineEdit(str(location))
        self.location.setReadOnly(True)
        layout.addWidget(self.location)
        label(tr("常用项和研究方向在确认修改后保存，研究想法在暂停输入后保存。隐藏页签会保留记录。",
                 "Favorites and research groups are saved when you finish editing. Ideas are saved as you pause typing. "
                 "Hiding tabs keeps their records."))
        if self.store is not None:
            label(tr("用网盘在多台电脑间切换", "Switching computers with cloud sync"), bold=True)
            label(tr("先退出 BioManager，等两台电脑的网盘均同步完成，再在另一台电脑打开同一份 .db。请勿同时打开。"
                     "文件只记录路径，原件须另行同步。库目录外的路径换机后可能需要重新关联。",
                     "Quit BioManager, wait for cloud sync to finish on both computers, then open the same .db on "
                     "the other computer. Use one at a time. Sync original files separately. Paths outside the "
                     "library folder may need updating."))
            label(tr("整库备份", "Back up the entire library"), bold=True)
            label(tr("“文件 → 文献库维护 → 备份数据库”包含成果、项目、任务和下方所有记录。服务密钥和原件不存入数据库。",
                     "File → Library Maintenance → Back Up Database includes research outputs, projects, tasks and all "
                     "records below. Service keys and original files stay outside the database."))
        label(tr("仅备份以下资料（可选）", "Optional JSON backup of these records only"), bold=True)
        self.counts = label(_counts(data))
        label(tr("JSON 为明文，含学生信息、研究想法、分析和链接，请妥善保管。",
                 "Keep the plain-text JSON private. It includes student details, ideas, analyses and links."))
        if self.store is not None:
            self.legacy_button = QPushButton(tr("导入旧版本机资料…", "Import Previous Local Data…"))
            self.legacy_button.clicked.connect(self._import_legacy)
            layout.addWidget(self.legacy_button, 0, Qt.AlignLeft)
            label(tr("仅在上述资料为空时可导入。旧版 JSON 会保留，不复制原件。",
                     "Import into empty tabs only. Old JSON files are preserved. Original files are not copied."))
        layout.addStretch()
        buttons = QDialogButtonBox(Qt.Horizontal)
        self.export_button = buttons.addButton(tr("导出 JSON…", "Export JSON…"), QDialogButtonBox.ActionRole)
        self.restore_button = buttons.addButton(tr("恢复 JSON…", "Restore JSON…"), QDialogButtonBox.ActionRole)
        self.export_button.clicked.connect(self._export)
        self.restore_button.clicked.connect(self._restore)
        buttons.addButton(tr("关闭", "Close"), QDialogButtonBox.RejectRole)
        buttons.rejected.connect(self.reject)
        outer.addWidget(buttons)
        self.ensurePolished()
        area = self.screen().availableGeometry()
        width = min(640, area.width() - 32)
        height = layout.heightForWidth(width - 48) + buttons.sizeHint().height() + 50
        self.resize(width, min(height, area.height() - 64))

    def _import_legacy(self):
        if import_legacy(self.parentWidget(), store=self.store, parent=self):
            try:
                self.counts.setText(_counts(self.store.snapshot()))
            except (OSError, ValueError) as exc:
                QMessageBox.warning(self, self.windowTitle(), str(exc))

    def _export(self):
        name = f"BioManager-advanced-{datetime.now():%Y%m%d-%H%M%S}.json"
        target, _ = QFileDialog.getSaveFileName(
            self, tr("另存为新的备份文件", "Save a New Backup"), str(Path.home() / name), "JSON (*.json)",
            options=QFileDialog.DontConfirmOverwrite)
        if not target:
            return
        path = Path(target)
        if not path.suffix:
            path = path.with_suffix(".json")
        try:
            _same_library(self.parentWidget(), self.store)
            data = export_backup(path, store=self.store)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, tr("无法导出备份", "Could not export backup"), str(exc))
            return
        self.counts.setText(_counts(data))
        QMessageBox.information(self, tr("备份已导出", "Backup exported"), f"{_counts(data)}\n\n{path}")

    def _restore(self):
        source, _ = QFileDialog.getOpenFileName(self, tr("选择高级功能备份", "Open Advanced Features Backup"),
                                                str(Path.home()), "JSON (*.json)")
        if not source:
            return
        try:
            _same_library(self.parentWidget(), self.store)
            data = read_backup(source)
            current = self.store.snapshot() if self.store is not None else snapshot()
            self.counts.setText(_counts(current))
            if data == current:
                QMessageBox.information(self, self.windowTitle(), tr("数据一致，无需恢复。", "Already up to date."))
                return
            if self.store is not None and not has_records(data):
                raise ValueError(tr("备份中没有记录，已保留当前文献库数据。",
                                    "This backup has no records. The library is unchanged."))
            text = tr(f"当前记录\n{_counts(current)}\n\nJSON 备份\n{_counts(data)}\n\n"
                      "恢复将替换以上各项，含隐藏页签。其他数据不变。会先自动备份。是否继续？",
                      f"Current records\n{_counts(current)}\n\nJSON backup\n{_counts(data)}\n\n"
                      "Replace these records, including hidden tabs? Other data will stay unchanged. "
                      "A safety copy will be made first.")
            if QMessageBox.question(self, tr("恢复 JSON", "Restore JSON"), text,
                                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return
            _same_library(self.parentWidget(), self.store)
            if self.store is not None:
                undo = self.store.replace(data, expected=current)
                message = _undo_help(undo)
            else:
                undo = restore_backup(data, expected=current)
                message = tr(f"如需撤销，请用“恢复 JSON”打开以下文件。\n{undo}",
                             f"To undo, use Restore JSON to open this file.\n{undo}")
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, tr("无法恢复备份", "Could not restore backup"), str(exc))
            return
        _reload(self.parentWidget())
        self.counts.setText(_counts(data))
        QMessageBox.information(self, tr("已恢复", "Backup restored"), message)
