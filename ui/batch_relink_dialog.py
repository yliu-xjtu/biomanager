"""在后台按指纹找回已移动的论文附件，核对后一次写入。"""
from time import monotonic

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, QThread, Signal, Slot
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QTableView,
    QVBoxLayout,
)

from core.batch_relink import apply_batch_relink, preview_batch_relink
from core.i18n import tr


class _Worker(QThread):
    progress = Signal(int, int, str)

    def __init__(self, parent, task, args):
        super().__init__(parent)
        self.task, self.args = task, args
        self.result = self.error = None
        self.next_update = 0

    def run(self):
        try:
            self.result = self.task(*self.args, cancelled=self.isInterruptionRequested, progress=self._progress)
        except InterruptedError:
            if not self.isInterruptionRequested():
                self.error = tr("操作意外中断，请重新检查文献库。", "Operation interrupted. Check the library again.")
        except Exception as exc:
            self.error = str(exc) or type(exc).__name__

    def _progress(self, done, total, path):
        now = monotonic()
        if not total or now >= self.next_update:
            self.progress.emit(done, total, str(path))
            self.next_update = now + 0.1


class _Matches(QAbstractTableModel):
    def __init__(self, rows, items, dirty_paper, parent):
        super().__init__(parent)
        self.headers = (
            tr("选择", "Select"),
            tr("成果名称", "Title"),
            tr("原路径", "Original path"),
            tr("找到的 PDF", "Located PDF"),
            tr("核对结果", "Result"),
        )
        self.rows = rows
        self.eligible = set()
        self.reasons = []
        visible = {(i.file_id, i.record_id) for i in items if i.kind == "paper"}
        for n, row in enumerate(rows):
            reason = row.reason
            if row.plan:
                ids = row.plan.affected_ids
                if dirty_paper in ids:
                    reason = tr(f"论文 #{dirty_paper} 有未保存的编辑，请先保存", f"Save edits to paper #{dirty_paper} first")
                elif any((row.item.file_id, i) not in visible for i in ids):
                    reason = tr("与筛选外的论文共享，请清除筛选后重试", "Shared with hidden papers. Clear the filter and try again")
                else:
                    self.eligible.add(n)
                    reason = (
                        tr("指纹一致", "Matching fingerprint")
                        if len(ids) == 1
                        else tr(f"指纹一致，{len(ids)} 篇共享", f"Match shared by {len(ids)} papers")
                    )
            self.reasons.append(reason)
        self.checked = self.eligible.copy()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.rows)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.headers)

    def headerData(self, section, orientation, role):
        if orientation == Qt.Horizontal and role == Qt.DisplayRole:
            return self.headers[section]

    def flags(self, index):
        flags = super().flags(index)
        if index.column() == 0 and index.row() in self.eligible:
            flags |= Qt.ItemIsUserCheckable
        return flags

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        n, column = index.row(), index.column()
        if role == Qt.CheckStateRole and not column and n in self.eligible:
            return Qt.Checked if n in self.checked else Qt.Unchecked
        if role in (Qt.DisplayRole, Qt.ToolTipRole):
            row = self.rows[n]
            title = f"#{row.item.record_id}  {row.item.title or tr('无标题', 'Untitled')}"
            return (None, title, row.item.path, row.plan.new_path if row.plan else "—", self.reasons[n])[column]

    def setData(self, index, value, role=Qt.EditRole):
        if role != Qt.CheckStateRole or index.column() != 0 or index.row() not in self.eligible:
            return False
        if Qt.CheckState(value) == Qt.Checked:
            self.checked.add(index.row())
        else:
            self.checked.discard(index.row())
        self.dataChanged.emit(index, index, [Qt.CheckStateRole])
        return True

    def toggle_all(self):
        self.checked = set() if self.checked == self.eligible else self.eligible.copy()
        self.dataChanged.emit(self.index(0, 0), self.index(len(self.rows) - 1, 0), [Qt.CheckStateRole])


class BatchRelinkDialog(QDialog):
    def __init__(self, db, items, directory, parent=None, *, dirty_paper=None):
        super().__init__(parent)
        self.db, self.items, self.dirty_paper = db, items, dirty_paper
        self.closing = False
        self.plans = ()
        self.affected_ids = set()
        self.backup_path = None
        self.setWindowTitle(tr("批量查找 PDF", "Find Missing PDFs"))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)
        path_bar = QHBoxLayout()
        path_bar.addWidget(QLabel(tr("查找范围", "Search in")))
        path = QLineEdit(str(directory))
        path.setReadOnly(True)
        path.setAccessibleName(tr("查找范围", "Search in"))
        path.setToolTip(tr("包含子文件夹", "Includes subfolders"))
        path_bar.addWidget(path)
        layout.addLayout(path_bar)

        self.summary = QLabel(
            tr(
                "正在按文件指纹查找 PDF，包含子文件夹。预览期间不会修改数据库。",
                "Searching for matching PDFs in this folder and subfolders. Previewing leaves the database unchanged.",
            )
        )
        self.summary.setWordWrap(True)
        self.summary.setTextFormat(Qt.PlainText)
        layout.addWidget(self.summary)
        self.progress = QProgressBar()
        self.progress.setRange(0, 0)
        layout.addWidget(self.progress)

        self.table = QTableView()
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setWordWrap(False)
        self.table.setTextElideMode(Qt.ElideMiddle)
        self.table.setShowGrid(False)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(36)
        self.table.hide()
        layout.addWidget(self.table, 1)
        self.detail = QPlainTextEdit()
        self.detail.setReadOnly(True)
        self.detail.setMaximumHeight(self.fontMetrics().lineSpacing() * 6 + 16)
        self.detail.hide()
        layout.addWidget(self.detail)
        footer = QHBoxLayout()
        layout.addLayout(footer)
        self.toggle = QPushButton(tr("取消全选", "Clear selection"))
        self.toggle.clicked.connect(lambda: self.model.toggle_all())
        self.show_warnings = QPushButton()
        self.show_warnings.clicked.connect(self._warnings)
        self.cancel = QPushButton(tr("取消查找", "Cancel search"))
        self.cancel.clicked.connect(self.reject)
        self.apply_button = QPushButton()
        self.apply_button.clicked.connect(self._submit)
        for button in (self.toggle, self.show_warnings, self.cancel, self.apply_button):
            button.setAutoDefault(False)
            if button == self.cancel:
                footer.addStretch()
            else:
                button.hide()
            footer.addWidget(button)
        self.resize(min(640, self.screen().availableGeometry().width() - 32), self.sizeHint().height())
        self._start(preview_batch_relink, db, items, directory)

    def exec(self):
        try:
            return super().exec()
        finally:
            # 整个应用退出时，模态循环可能早于线程结束。
            if self.worker:
                self.worker.requestInterruption()
                self.worker.wait()

    def _start(self, task, *args):
        self.worker = _Worker(self, task, args)
        self.worker.progress.connect(self._progress)
        self.worker.finished.connect(self._finished)
        self.worker.start()

    @Slot(int, int, str)
    def _progress(self, done, total, path):
        if self.closing:
            return
        self.progress.setRange(0, total)
        self.progress.setValue(done)
        self.progress.setFormat("%v / %m")
        if not total:
            self.summary.setText(path)
            return
        action = tr("正在复核并更新", "Verifying and updating") if self.plans else tr("正在查找", "Searching")
        self.summary.setText(f"{action}    {self.fontMetrics().elidedText(path, Qt.ElideMiddle, self.width() - 170)}")

    def reject(self):
        if self.worker:
            self.closing = True
            self.cancel.setEnabled(False)
            self.worker.requestInterruption()
            self.summary.setText(tr("正在停止，请等待当前步骤结束…", "Stopping after the current step…"))
        else:
            super().reject()

    @Slot()
    def _finished(self):
        worker = self.worker
        worker.wait()
        worker.deleteLater()
        self.worker = None
        self.progress.hide()
        if worker.error:
            QMessageBox.warning(self, tr("未能完成批量定位", "Could Not Relink PDFs"), worker.error)
            self.reject()
        elif self.plans and worker.result is not None:
            # 用户点击取消的瞬间，事务可能已经提交。此时仍应通知主窗口刷新。
            self.backup_path = worker.result
            self.accept()
        elif self.closing or worker.result is None:
            self.reject()
        else:
            self._show_preview(worker.result)

    def _show_preview(self, preview):
        self.preview = preview
        self.model = _Matches(preview.rows, self.items, self.dirty_paper, self.table)
        self.table.setModel(self.model)
        self.table.setColumnWidth(0, max(58, self.table.horizontalHeader().sectionSizeHint(0)))
        self.table.setColumnWidth(4, 174)
        for column in (1, 2, 3):
            self.table.horizontalHeader().setSectionResizeMode(column, QHeaderView.Stretch)
        self.table.selectionModel().currentRowChanged.connect(self._detail)
        self.model.dataChanged.connect(self._update)
        self.cancel.setText(tr("关闭", "Close"))
        self.toggle.setVisible(bool(self.model.eligible))
        self.show_warnings.setText(tr(f"查看提醒（{len(preview.warnings)}）", f"Warnings ({len(preview.warnings)})"))
        self.show_warnings.setVisible(bool(preview.warnings))
        self.apply_button.show()
        self.table.show()
        self.detail.show()
        available = self.screen().availableGeometry()
        self.resize(min(1000, available.width() - 32), min(580, available.height() - 64))
        self.move(available.center() - self.rect().center())
        self._update()
        self.table.selectRow(0)

    @Slot()
    def _warnings(self):
        message = QMessageBox(self)
        message.setWindowTitle(tr("查找提醒", "Search Warnings"))
        message.setText(tr("部分文件或目录未能完成检查，请查看详情。", "Some files or folders could not be checked. See details."))
        message.setDetailedText("\n".join(self.preview.warnings))
        message.exec()

    @Slot(QModelIndex)
    def _detail(self, index):
        if not index.isValid():
            return
        row = self.model.rows[index.row()]
        lines = [f"#{row.item.record_id}  {row.item.title}    {self.model.reasons[index.row()]}",
                 tr(f"原路径    {row.item.path}", f"Original path    {row.item.path}")]
        if row.plan:
            lines.append(tr(f"新路径    {row.plan.new_path}", f"New path    {row.plan.new_path}"))
            if len(row.plan.affected_ids) > 1:
                lines.append(tr("共享论文    ", "Shared by    ") + tr("、", ", ").join(f"#{i}" for i in row.plan.affected_ids))
        self.detail.setPlainText("\n".join(lines))

    @Slot()
    def _update(self):
        total = len(self.model.rows)
        count = len(self.model.eligible)
        checked = len(self.model.checked)
        self.summary.setText(tr(
            f"已检查 {self.preview.scanned} 份 PDF    可定位 {count} 项    需手动核对 {total - count} 项    已选 {checked} 项",
            f"PDFs checked {self.preview.scanned}    Matches {count}    Needs review {total - count}    Selected {checked}",
        ))
        self.toggle.setText(tr("取消全选", "Clear selection") if checked == count else tr("全选可定位项", "Select all matches"))
        self.apply_button.setText(tr(f"更新 {checked} 个路径…", f"Update paths ({checked})…"))
        self.apply_button.setEnabled(bool(checked))

    @Slot()
    def _submit(self):
        if self.worker or not self.model.checked:
            return
        plans = tuple(self.model.rows[i].plan for i in sorted(self.model.checked))
        ids = {i for plan in plans for i in plan.affected_ids}
        message = tr(
            f"将更新 {len(plans)} 份 PDF 的路径，涉及 {len(ids)} 篇论文。\n"
            "确认后会再次核对文件指纹并自动备份数据库。\n"
            "保留原全文索引，不移动或覆盖文件。是否继续？",
            f"Update PDF paths for the selected records? Files {len(plans)} · Papers {len(ids)}.\n"
            "The app will verify fingerprints again and back up the database.\n"
            "The full-text index will be kept. No files will be moved or overwritten.",
        )
        if QMessageBox.question(self, tr("确认批量定位", "Confirm Relinking"), message,
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        self.plans, self.affected_ids = plans, ids
        self.table.setEnabled(False)
        self.toggle.setEnabled(False)
        self.apply_button.setEnabled(False)
        self.summary.setText(tr("正在复核附件并备份数据库…", "Verifying attachments and backing up the database…"))
        self.cancel.setText(tr("取消更新", "Cancel update"))
        self.progress.setRange(0, 0)
        self.progress.show()
        self._start(apply_batch_relink, self.db, plans)
