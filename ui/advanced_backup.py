"""Explain where optional tab data lives and offer a separate, local backup."""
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
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from core.advanced_backup import export_backup, read_backup, restore_backup, snapshot
from core.i18n import tr
from core.settings import config_dir


def _counts(data):
    favorites = data["favorites.json"]
    folders, files = (len(favorites.get(kind, [])) for kind in ("folders", "files"))
    groups = data["research_directions.json"]["directions"]
    students = sum(len(g["students"]) for g in groups)
    ideas = len(data["research_ideas.json"]["ideas"])
    return tr(f"常用文件夹 {folders} · 常用文件 {files} · 研究方向 {len(groups)} · 学生 {students} · 研究想法 {ideas}",
              f"Folders {folders} · Files {files} · Groups {len(groups)} · Students {students} · Ideas {ideas}")


def show_advanced_backup(window):
    if window.directions_page:
        window.directions_page.finish_edit()
    if window.ideas_page and not window.ideas_page.finish_edit():
        QMessageBox.warning(window, tr("保存与备份", "Saving and backup"),
                            tr("有研究想法未保存，请先处理该页的提示。",
                               "An idea could not be saved. Check the message on the Ideas tab first."))
        return
    try:
        data = snapshot()
    except (OSError, ValueError) as exc:
        QMessageBox.warning(window, tr("无法读取高级功能数据", "Could not read advanced features data"), str(exc))
        return
    dialog = AdvancedBackupDialog(window, data)
    dialog.exec()
    dialog.deleteLater()


class AdvancedBackupDialog(QDialog):
    def __init__(self, window, data):
        super().__init__(window)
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

        label(tr("本机自动保存，备份需手动导出", "Saved locally. Export a backup when needed."), bold=True)
        self.counts = label(_counts(data))
        label(tr("常用项和研究方向在确认修改后保存，研究想法在暂停输入后保存。隐藏页签或切换文献库都会保留这些记录。",
                 "Favorites and research groups are saved when you finish editing. Ideas are saved as you pause typing. "
                 "These records stay on this computer even when you hide a tab or switch libraries."))
        label(tr("本机保存位置", "Local folder"), bold=True)
        path = QLineEdit(str(config_dir()))
        path.setReadOnly(True)
        path.setCursorPosition(0)
        layout.addWidget(path)
        label(tr("导出的 JSON 明文含学生信息、想法、分析和素材链接，请妥善保管。只记录路径，换机后可能需要重新关联。"
                 "服务密钥、偏好设置和原件不包含在内。",
                 "Keep the plain-text JSON private. It contains student details, ideas, analyses and links. "
                 "Paths may need updating on another computer. Service keys, preferences and original files are excluded."))
        layout.addSpacing(4)
        label(tr("项目台账随文献库单独备份", "Back up projects with the library"), bold=True)
        label(tr("项目和任务保存在当前文献库。请用“文件 → 文献库维护 → 备份数据库”，另行备份 PDF 和项目文件。",
                 "Projects and tasks are in the current library. Use File → Library Maintenance → Back Up Database. "
                 "Copy PDFs and project files separately."))
        layout.addStretch()
        buttons = QDialogButtonBox(Qt.Horizontal)
        self.export_button = buttons.addButton(tr("导出备份…", "Export Backup…"), QDialogButtonBox.ActionRole)
        self.restore_button = buttons.addButton(tr("恢复备份…", "Restore Backup…"), QDialogButtonBox.ActionRole)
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
            data = export_backup(path)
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
            data = read_backup(source)
            current = snapshot()
            self.counts.setText(_counts(current))
            if data == current:
                QMessageBox.information(self, self.windowTitle(), tr("与本机数据一致，无需恢复。",
                                                                     "Local data already matches this backup."))
                return
            text = tr(f"本机\n{_counts(current)}\n\n备份\n{_counts(data)}\n\n"
                      "恢复会替换以上全部本机记录，含隐藏页签。会先自动备份当前记录。是否继续？",
                      f"On this computer\n{_counts(current)}\n\nBackup\n{_counts(data)}\n\n"
                      "Replace all these records, including hidden tabs? A safety copy will be saved first.")
            if QMessageBox.question(self, tr("恢复备份", "Restore Backup"), text,
                                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return
            undo = restore_backup(data, expected=current)
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, tr("无法恢复备份", "Could not restore backup"), str(exc))
            return
        window = self.parentWidget()
        for page in (*window._favorite_pages.values(), window.directions_page, window.ideas_page):
            if page:
                page.reload()
        self.counts.setText(_counts(data))
        QMessageBox.information(self, tr("已恢复", "Backup restored"),
                                tr(f"如需撤销，请用“恢复备份”打开以下文件。\n{undo}",
                                   f"To undo, use Restore Backup to open this file.\n{undo}"))
