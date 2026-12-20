"""查看一篇论文的全部 PDF。替换或解除只影响选中的关联。"""
import sqlite3
from pathlib import Path

from PySide6.QtCore import Qt, QThread
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from core.i18n import tr
from core.paper_files import (
    apply_binding,
    detach_files,
    list_paper_files,
    prepare_binding,
)
from core.paths import attachment_path
from ui.file_opener import open_local_path
from ui.list_filter import _fold, _terms


class _FileTask(QThread):
    """计算文件指纹和创建快照时，让主线程继续处理窗口事件。"""

    def __init__(self, action):
        super().__init__()
        self.action = action
        self.error = None

    def run(self):
        try:
            self.result = self.action()
        except Exception as exc:
            self.error = exc


class _Busy(QDialog):
    def reject(self):
        # 写入期间不能让用户回到主界面切库。
        if not self.worker.isRunning():
            super().reject()

    def run(self, text, action):
        self.setWindowTitle((self.parentWidget() and self.parentWidget().windowTitle()) or tr("正在处理", "Working"))
        self.setWindowFlag(Qt.WindowCloseButtonHint, False)
        layout = QVBoxLayout(self)
        layout.addWidget(QLabel(text))
        progress = QProgressBar()
        progress.setRange(0, 0)
        layout.addWidget(progress)
        self.worker = _FileTask(action)
        self.worker.finished.connect(self.accept)
        self.worker.start()
        try:
            self.exec()
        finally:
            self.worker.wait()
            self.deleteLater()
        if self.worker.error is not None:
            raise self.worker.error
        return self.worker.result


def bind_file(parent, db, snapshot, replace=None):
    """选择在原地保存的 PDF。取消或校验失败返回 None，成功返回新路径。"""
    verb = tr("替换", "Replace") if replace else tr("添加", "Add")
    path, _ = QFileDialog.getOpenFileName(
        parent, tr("为论文 #{0} {1} PDF", "{1} PDF · Paper #{0}").format(snapshot.paper_id, verb), str(Path(db.db_path).parent), "PDF (*.pdf)"
    )
    if not path:
        return None
    try:
        plan = _Busy(parent).run(tr("正在核对 PDF 内容和已有附件…", "Checking PDF contents and existing files…"), lambda: prepare_binding(
            db, snapshot, path, replace_id=replace.id if replace else None,
        ))
        if replace:
            message = (tr(
                "论文 #{0}  {1}\n\n原附件    {2}\n新附件    {3}\n\n只替换此论文的这一条关联。其他附件和磁盘文件会保留，操作前会备份数据库。原文件路径和内容未变时，扫描会跳过它。\n\n确认替换吗？",
                "Paper #{0}  {1}\n\nOriginal    {2}\nNew    {3}\n\nReplace just this link. Other files and links are kept. The database will be backed up first. Scanning skips the original as long as its path and contents stay unchanged.\n\nReplace this link?").format(snapshot.paper_id, snapshot.title or tr("无标题", "Untitled"), replace.path, plan.stored_path))
            if QMessageBox.question(parent, tr("确认替换 PDF", "Confirm PDF replacement"), message,
                                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return None
        backup = _Busy(parent).run(tr("正在备份并替换附件…", "Backing up and replacing PDF…") if replace else tr("正在保存附件关联…", "Saving file link…"),
                                   lambda: apply_binding(db, plan))
    except Exception as exc:
        QMessageBox.warning(parent, tr("未能{0} PDF", "Could not complete PDF operation ({0})").format(verb), str(exc))
        return None
    if backup:
        QMessageBox.information(parent, tr("已替换 PDF", "PDF replaced"), tr("操作前的数据库备份已保存到\n{0}", "A database backup was saved before changes to\n{0}").format(backup))
    return plan.stored_path


def _size(value):
    if not isinstance(value, (int, float)) or value < 0:
        return tr("未知", "Unknown")
    if value < 1024:
        return f"{value} B"
    if value < 1024 ** 2:
        return f"{value / 1024:.1f} KB"
    return f"{value / 1024 ** 2:.1f} MB"


def _label(text=""):
    label = QLabel(text)
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(True)
    return label


class PaperFilesDialog(QDialog):
    def __init__(self, db, paper_id, parent=None, *, keyword=""):
        super().__init__(parent)
        self.db = db
        self.root = Path(db.db_path).absolute().parent
        self.paper_id = paper_id
        self.changed = False
        self.locate_path = None
        self.setWindowTitle(tr("PDF 附件 · 论文 #{0}", "PDF files · Paper #{0}").format(paper_id))
        area = self.screen().availableGeometry()
        self.resize(min(790, area.width() - 42), min(476, area.height() - 72))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)
        self.title = _label()
        font = self.title.font()
        font.setBold(True)
        self.title.setFont(font)
        layout.addWidget(self.title)
        self.summary = _label()
        layout.addWidget(self.summary)
        self.table = QTableWidget(0, 5)
        self.table.setHorizontalHeaderLabels((tr("文件名", "File name"), tr("状态", "Status"), tr("大小", "Size"), tr("全文索引", "Full-text index"), tr("关联论文", "Linked papers")))
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(True)
        self.table.setWordWrap(False)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(36)
        for i in (1, 2, 3, 4):
            header_width = self.fontMetrics().horizontalAdvance(self.table.horizontalHeaderItem(i).text())
            self.table.setColumnWidth(i, max(86 if i == 1 else 94, header_width + 20))
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.itemSelectionChanged.connect(self._selection)
        self.table.doubleClicked.connect(lambda: self._open())
        layout.addWidget(self.table, 1)
        self.path = QLineEdit()
        self.path.setReadOnly(True)
        self.path.setAccessibleName(tr("所选 PDF 的路径", "Selected PDF path"))
        self.path.setPlaceholderText(tr("选择附件查看文件路径", "Select a file to see its path"))
        layout.addWidget(self.path)
        self.note = _label()
        layout.addWidget(self.note)
        footer = QHBoxLayout()
        layout.addLayout(footer)

        def button(text, action):
            btn = QPushButton(text)
            btn.setAutoDefault(False)
            btn.clicked.connect(action)
            footer.addWidget(btn)
            return btn

        self.open_button = button(tr("打开 PDF", "Open PDF"), lambda: self._open())
        self.folder_button = button(tr("打开文件夹", "Open folder"), lambda: self._open(folder=True))
        footer.addStretch()
        self.detach_button = button(tr("解除关联…", "Unlink…"), self._detach)
        self.detach_button.setToolTip(tr("可多选。只解除与当前论文的关联，保留原件。", "Select one or more files to unlink from this paper. Originals are kept."))
        self.replace_button = button(tr("替换所选…", "Replace selected…"), self._replace_or_locate)
        self.add_button = button(tr("添加 PDF…", "Add PDF…"), self._add)
        button(tr("关闭", "Close"), self.accept)
        self._load(keyword=keyword)

    def _load(self, *, keyword="", selected_path=None):
        self.table.clearSelection()
        self.snapshot = list_paper_files(self.db, self.paper_id)
        self.title.setText(self.snapshot.title or tr("无标题", "Untitled"))
        files = self.snapshot.files
        available = sum(item.available for item in files)
        self.summary.setText(tr("共 {0} 份 PDF    可用 {1}    失效 {2}", "PDFs: {0}    Available: {1}    Missing: {2}").format(len(files), available, len(files) - available)
                             if files else tr("尚未添加 PDF。可为同一篇论文保留正文、预印本和补充材料。", "No PDFs yet. Add the full text, a preprint or supplementary files to this paper."))
        self.table.setRowCount(0)
        self.table.setRowCount(len(files))
        terms = set(_terms(keyword, 0))
        match, best = 0, ()
        for row, item in enumerate(files):
            name = item.path.replace("\\", "/").rsplit("/", 1)[-1]
            # 新增或替换的文件优先。否则匹配最多的检索词，同分优先可用的附件。
            folded = _fold(name)
            rank = (item.path == selected_path, sum(term in folded for term in terms), item.available)
            if rank > best:
                match, best = row, rank
            values = (name, tr("可用", "Available") if item.available else tr("失效", "Missing"), _size(item.size),
                      tr("已建立", "Indexed") if item.indexed else tr("未建立", "Not indexed"), tr("{0} 篇", "{0}").format(len(item.owners)))
            for col, value in enumerate(values):
                cell = QTableWidgetItem(value)
                cell.setToolTip(item.path if col != 4 else tr("、", ", ").join(f"#{n}" for n in item.owners))
                if col:
                    cell.setTextAlignment(Qt.AlignCenter)
                self.table.setItem(row, col, cell)
        if files:
            self.table.selectRow(match)
            self.table.scrollToItem(self.table.item(match, 0))
        self._selection()

    def _selected_files(self):
        rows = sorted(i.row() for i in self.table.selectionModel().selectedRows())
        return [self.snapshot.files[row] for row in rows]

    def _selected(self):
        files = self._selected_files()
        return files[0] if len(files) == 1 else None

    def _selection(self):
        files = self._selected_files()
        self.detach_button.setEnabled(bool(files))
        item = files[0] if len(files) == 1 else None
        missing = item is not None and not item.available
        self.open_button.setEnabled(bool(item and item.available))
        self.folder_button.setEnabled(bool(item and item.available))
        self.replace_button.setEnabled(item is not None)
        self.replace_button.setText(tr("重新定位…", "Relocate…") if missing else tr("替换所选…", "Replace selected…"))
        path = attachment_path(self.root, item.path) if item and item.available else None
        self.path.setText(str(path) if path else (item.path if item else ""))
        self.path.setCursorPosition(0)
        if len(files) > 1:
            self.path.setText(tr("已选 {0} 份 PDF", "PDFs selected: {0}").format(len(files)))
            self.note.setText(tr("可以一起解除与本论文的关联，保留磁盘原件。打开、替换或重新定位时请单选。", "Unlink multiple PDFs without deleting originals. To open, replace or relocate, select just one."))
            return
        self.note.setText(tr("原路径已失效。可在文献库检查中重新定位，或按文件内容批量查找。", "The original path is unavailable. Relocate the file in Library check or search by file contents in bulk.")
                          if missing else tr("添加时保留已有附件，只记录所选文件的位置。外部文件请随文献库一起备份。", "Adding a link keeps existing attachments and records only the file location. Back up external files with the library."))

    def _open(self, *, folder=False):
        item = self._selected()
        if item and item.available:
            open_local_path(self, attachment_path(self.root, item.path), containing_folder=folder)

    def _replace_or_locate(self):
        item = self._selected()
        if not item:
            return
        if item.available:
            self._add(replace=item)
        else:
            self.locate_path = item.path
            self.accept()

    def _add(self, *, replace=None):
        path = bind_file(self, self.db, self.snapshot, replace)
        if path:
            self._refresh(path)

    def _detach(self):
        files = self._selected_files()
        if not files:
            return
        paths = "\n".join(f.path for f in files[:5])
        if len(files) > 5:
            paths += tr("\n另有 {0} 份", "\nPlus {0} more").format(len(files) - 5)
        count = len(files)
        remaining = len(self.snapshot.files) - count
        message = (tr(
            "解除以下 {0} 份 PDF 与论文 #{1} 的关联？\n\n{2}\n\n论文题录、磁盘文件和其他论文的关联均保留。本篇将剩余 {3} 份 PDF。操作前自动备份。原路径下内容未变的文件不会因重扫重新导入，之后可用「添加 PDF」恢复。",
            "Unlink {0} PDFs from paper #{1}?\n\n{2}\n\nMetadata, files on disk and links to other papers are kept. Remaining PDFs for this paper: {3}. A backup will be made first. Scanning skips unchanged files at their original paths. Use Add PDF to link them again.").format(count, self.paper_id, paths, remaining))
        if QMessageBox.question(self, tr("解除 PDF 关联", "Unlink PDFs"), message,
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        try:
            backup = _Busy(self).run(tr("正在备份并解除附件关联…", "Backing up and unlinking files…"),
                                     lambda: detach_files(self.db, self.snapshot, [f.id for f in files]))
        except (OSError, ValueError, sqlite3.Error, RuntimeError) as exc:
            QMessageBox.warning(self, tr("未解除 PDF 关联", "PDFs still linked"), str(exc))
            return
        if self._refresh():
            self.note.setText(tr("已解除 {0} 份 PDF 的关联，原文件已保留。备份保存在文献库目录的 {1}", "PDFs unlinked: {0}. Originals kept. Backup in library folder: {1}").format(count, backup.name))

    def _refresh(self, path=None):
        self.changed = True
        try:
            self._load(selected_path=path)
            return True
        except Exception as exc:
            QMessageBox.warning(self, tr("已保存更改，但无法刷新附件列表", "Changes saved, but the file list could not be refreshed"), str(exc))
            self.accept()
            return False
