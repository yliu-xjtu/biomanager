"""从文献库维护菜单打开的文献库检查。检查在后台只读执行，所有变更均需确认。"""
from pathlib import Path

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt, QThread, Slot
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableView,
    QTabWidget,
    QVBoxLayout,
)

from core.attachments import apply_relink, find_missing, prepare_relink
from core.duplicates import find_duplicates
from core.i18n import label as field_label
from core.i18n import tr
from core.merge import compare_papers
from ui.merge_dialog import MergeDialog


def _kind(key):
    return {"paper": tr("论文", "Paper"), "patent": tr("专利", "Patent"), "software": tr("软著", "Software")}[key]


class _CheckThread(QThread):
    def __init__(self, db, parent):
        super().__init__(parent)
        self.db = db
        self.error = None

    def run(self):
        try:
            self.pairs = find_duplicates(self.db)
            self.missing = find_missing(self.db, cancelled=self.isInterruptionRequested)
        except Exception as exc:
            self.error = str(exc) or type(exc).__name__


def _paper(paper):
    year = f" ({paper['year']})" if paper["year"] else ""
    return f"#{paper['id']}  {paper['title'] or tr('无标题', 'Untitled')}{year}"


def _pair_row(pair):
    cells = (_paper(pair.left), _paper(pair.right), " · ".join(map(field_label, pair.reasons)),
             tr("DOI 冲突", "DOI conflict") if pair.doi_conflict else tr("待核对", "Needs review"))
    details = [f"#{p['id']}  {p['authors'] or tr('作者未知', 'Unknown author')}    {p['doi'] or tr('无 DOI', 'No DOI')}"
               for p in (pair.left, pair.right)]
    return cells, "\n".join(details)


def _missing_row(item):
    return (_kind(item.kind), f"#{item.record_id}  {item.title or tr('无标题', 'Untitled')}", item.path,
            item.reason), item.path


class _Results(QAbstractTableModel):
    """筛选后仍直接引用原对象，不用可见行号反查数据库。"""

    def __init__(self, headers, format_row, parent):
        super().__init__(parent)
        self.headers = headers
        self.format_row = format_row
        self.rows = []
        self.visible = []

    def populate(self, items, keyword):
        self.rows = []
        for item in items:
            cells, detail = self.format_row(item)
            self.rows.append((item, cells, detail, "\n".join((*cells, detail)).casefold()))
        self.filter(keyword)

    def filter(self, keyword):
        self.beginResetModel()
        key = keyword.strip().casefold()
        self.visible = [r for r in self.rows if key in r[3]] if key else self.rows
        self.endResetModel()

    def rowCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.visible)

    def columnCount(self, parent=QModelIndex()):
        return 0 if parent.isValid() else len(self.headers)

    def headerData(self, section, orientation, role):
        if role == Qt.DisplayRole and orientation == Qt.Horizontal:
            return self.headers[section]

    def data(self, index, role=Qt.DisplayRole):
        if not index.isValid():
            return None
        if role in (Qt.DisplayRole, Qt.ToolTipRole):
            return self.visible[index.row()][1][index.column()]


class LibraryMaintenanceDialog(QDialog):
    def __init__(self, db, parent=None, *, open_records=None, dirty_paper=None):
        super().__init__(parent)
        self.db = db
        self.open_records = open_records or {}
        self.dirty_paper = dirty_paper
        self.changed = set()
        self.worker = None
        self.closing = False
        self.error = None
        self.setWindowTitle(tr(f"文献库检查 · {Path(db.db_path).name}", f"Check Library · {Path(db.db_path).name}"))
        available = self.screen().availableGeometry()
        self.resize(min(1000, available.width() - 32), min(590, available.height() - 64))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)
        bar = QHBoxLayout()
        note = QLabel(tr("检查只读取本地数据。每次更改前会自动备份数据库。", "Local read-only check. The app backs up the database before each change."))
        note.setWordWrap(True)
        bar.addWidget(note)
        bar.addStretch()
        self.search = QLineEdit()
        self.search.setMinimumWidth(280)
        self.search.setClearButtonEnabled(True)
        bar.addWidget(self.search)
        self.rescan = QPushButton(tr("重新检查", "Check again"))
        self.rescan.setAutoDefault(False)
        self.rescan.clicked.connect(self.start_check)
        bar.addWidget(self.rescan)
        layout.addLayout(bar)

        self.tabs = QTabWidget()
        self._add_table(
            tr("疑似重复论文", "Possible duplicates"),
            (tr("论文 A", "Paper A"), tr("论文 B", "Paper B"), tr("匹配依据", "Matched by"), tr("状态", "Status")),
            _pair_row,
            (0, 1),
        )
        self._add_table(
            tr("失效附件", "Missing attachments"),
            (tr("类型", "Type"), tr("成果名称", "Title"), tr("原路径", "Original path"), tr("检查结果", "Result")),
            _missing_row,
            (1, 2),
        )
        layout.addWidget(self.tabs, 1)
        self.detail = QLabel()
        self.detail.setTextFormat(Qt.PlainText)
        self.detail.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.detail.setWordWrap(True)
        self.detail.setMinimumHeight(self.fontMetrics().lineSpacing() * 2 + 4)
        layout.addWidget(self.detail)
        footer = QHBoxLayout()
        self.status = QLabel()
        self.status.setWordWrap(True)
        footer.addWidget(self.status, 1)
        close = QPushButton(tr("关闭", "Close"))
        close.setAutoDefault(False)
        close.clicked.connect(self.reject)
        footer.addWidget(close)
        self.batch_action = QPushButton(tr("批量查找 PDF…", "Find missing PDFs…"))
        self.batch_action.setAutoDefault(False)
        self.batch_action.setToolTip(
            tr(
                "从指定目录及其子目录中，按文件指纹查找当前筛选结果中的论文附件。",
                "Search a folder and its subfolders for PDFs matching the fingerprints of filtered attachments.",
            )
        )
        self.batch_action.clicked.connect(self._batch_relink)
        footer.addWidget(self.batch_action)
        self.action = QPushButton()
        self.action.setAutoDefault(False)
        self.action.clicked.connect(self.process_selected)
        footer.addWidget(self.action)
        layout.addLayout(footer)
        self.search.textChanged.connect(self._filter)
        self.tabs.currentChanged.connect(self._show_selection)
        self.start_check()

    def _add_table(self, label, headers, format_row, stretch):
        table = QTableView()
        table.setModel(_Results(headers, format_row, table))
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setSelectionMode(QAbstractItemView.SingleSelection)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setWordWrap(False)
        table.setShowGrid(False)
        table.setAlternatingRowColors(True)
        table.verticalHeader().hide()
        table.verticalHeader().setDefaultSectionSize(38)
        for col in stretch:
            table.horizontalHeader().setSectionResizeMode(col, QHeaderView.Stretch)
        if format_row is _pair_row:
            table.setColumnWidth(2, 230)
        else:
            table.setColumnWidth(0, max(80, table.fontMetrics().horizontalAdvance(_kind("software")) + 20))
        table.setColumnWidth(3, max(134, table.fontMetrics().horizontalAdvance(tr("无法访问原路径", "Path inaccessible")) + 24))
        self.tabs.addTab(table, label)
        table.selectionModel().selectionChanged.connect(self._show_selection)
        table.doubleClicked.connect(self.process_selected)

    def start_check(self):
        if self.worker:
            return
        self.error = None
        self.worker = _CheckThread(self.db, self)
        self.worker.finished.connect(self._finished)
        self.rescan.setEnabled(False)
        self.tabs.setEnabled(False)
        self._show_selection()
        self.worker.start()

    @Slot()
    def _finished(self):
        worker = self.worker
        worker.wait()
        worker.deleteLater()
        if self.closing:
            self.worker = None
            super().reject()
            return
        self.error = worker.error
        for i, (label, items, unit) in enumerate((
            (tr("疑似重复论文", "Possible duplicates"), [] if self.error else worker.pairs, "对"),
            (tr("失效附件", "Missing attachments"), [] if self.error else worker.missing, "项"),
        )):
            self.tabs.widget(i).model().populate(items, self.search.text())
            self.tabs.setTabText(i, label if self.error else tr(f"{label}（{len(items)} {unit}）", f"{label} ({len(items)})"))
        self.worker = None
        self.rescan.setEnabled(True)
        self.tabs.setEnabled(True)
        self._show_selection()

    def reject(self):
        if self.worker:
            self.closing = True
            self.worker.requestInterruption()
            self.status.setText(tr("正在停止检查…", "Stopping check…"))
        else:
            super().reject()

    def _filter(self, text):
        for i in range(self.tabs.count()):
            self.tabs.widget(i).model().filter(text)
        self._show_selection()

    def _selected(self):
        table = self.tabs.currentWidget()
        rows = table.selectionModel().selectedRows()
        return table.model().visible[rows[0].row()] if rows else None

    @Slot()
    def _show_selection(self):
        papers = self.tabs.currentIndex() == 0
        self.search.setPlaceholderText(
            tr("筛选标题、作者、DOI 或编号", "Title, author, DOI or ID")
            if papers
            else tr("筛选名称、原路径或类型", "Title, path or type")
        )
        self.action.setText(tr("核对两条记录…", "Compare records…") if papers else tr("重新定位附件…", "Relink attachment…"))
        selected = self._selected()
        self.action.setEnabled(bool(selected) and not self.worker and not self.error)
        count = self.tabs.currentWidget().model().rowCount()
        self.batch_action.setVisible(not papers)
        self.batch_action.setEnabled(bool(count) and not papers and not self.worker and not self.error)
        if self.worker:
            status, text = tr("正在检查…", "Checking…"), tr("正在核对论文信息及附件路径，请稍候。", "Checking paper details and attachment paths…")
        elif self.error:
            status, text = tr("检查失败", "Check failed"), self.error
        elif not count:
            status = tr("无结果", "No results")
            text = tr("未发现疑似重复论文。", "No duplicate papers found.") if papers else tr("未发现失效附件。", "No missing attachments found.")
            if self.search.text().strip():
                text = tr("没有符合当前筛选条件的结果。", "No results match this filter.")
        else:
            status = (
                tr(f"显示 {count} 对候选", f"Candidate pairs · {count}")
                if papers
                else tr(f"显示 {count} 项附件", f"Attachments · {count}")
            )
            text = (
                selected[2]
                if selected
                else (
                    tr(
                        "选择一对论文查看作者和 DOI。请逐项核对，系统不会自动合并。",
                        "Select a pair to compare authors and DOIs. Each merge requires your confirmation.",
                    )
                    if papers
                    else tr(
                        "选择一项附件手动定位，或在指定文件夹中按文件指纹批量查找当前结果中的 PDF。",
                        "Select an attachment to relink it, or search a folder for matching PDFs by fingerprint.",
                    )
                )
            )
        self.status.setText(status)
        self.detail.setText(text)

    @Slot()
    def process_selected(self):
        selected = self._selected()
        if not selected or self.worker or self.error:
            return
        try:
            if self.tabs.currentIndex() == 0:
                self._compare(selected[0])
            else:
                self._relink(selected[0])
        except Exception as exc:
            QMessageBox.warning(self, tr("未能完成操作", "Operation Failed"), str(exc))

    def _editor_warning(self, kind, ids):
        current = self.open_records.get(kind)
        if current in ids and (kind, current) not in self.changed:
            return tr(
                f"\n主窗口中 #{current} 的未保存编辑将丢失。如需保留，请取消并先保存。\n",
                f"\nUnsaved edits to #{current} in the main window will be lost. Cancel and save them first to keep them.\n",
            )
        return ""

    @Slot()
    def _batch_relink(self):
        from ui.batch_relink_dialog import BatchRelinkDialog

        if self.worker or self.error or self.tabs.currentIndex() != 1:
            return
        items = tuple(row[0] for row in self.tabs.currentWidget().model().visible)
        if not items:
            return
        if not any(item.kind == "paper" and item.sha256 for item in items):
            QMessageBox.information(
                self,
                tr("无法批量查找", "Cannot Search in Bulk"),
                tr(
                    "当前结果没有带指纹的论文附件。请逐项重新定位。",
                    "No paper attachment in these results has a fingerprint. Relink files individually.",
                ),
            )
            return
        directory = QFileDialog.getExistingDirectory(
            self, tr("选择 PDF 所在文件夹（包含子文件夹）", "Select a PDF folder including subfolders"), str(Path(self.db.db_path).parent)
        )
        if not directory:
            return
        dialog = BatchRelinkDialog(self.db, items, directory, self, dirty_paper=self.dirty_paper)
        if dialog.exec() == QDialog.Accepted:
            self._success(
                "paper",
                dialog.affected_ids,
                tr(f"已重新定位 {len(dialog.plans)} 份 PDF", f"PDFs relinked · {len(dialog.plans)}"),
                dialog.backup_path,
            )
        dialog.deleteLater()

    def _compare(self, pair):
        ids = (pair.left["id"], pair.right["id"])
        dialog = MergeDialog(self.db, compare_papers(self.db, pair), self,
                             editor_warning=self._editor_warning("paper", ids))
        if dialog.exec() == QDialog.Accepted:
            self._success("paper", ids, tr("已合并论文", "Papers merged"), dialog.backup_path)
        dialog.deleteLater()

    def _relink(self, item):
        filters = (
            "PDF (*.pdf)"
            if item.kind == "paper"
            else tr(
                "证书 (*.pdf *.png *.jpg *.jpeg *.bmp *.tif *.tiff)",
                "Certificates (*.pdf *.png *.jpg *.jpeg *.bmp *.tif *.tiff)",
            )
        )
        name, _ = QFileDialog.getOpenFileName(self, tr("选择移动或更名后的附件", "Choose the moved or renamed attachment"),
                                              str(Path(self.db.db_path).parent), filters)
        if not name:
            return
        plan = prepare_relink(self.db, item, name)
        check = {
            True: tr("文件指纹一致。", "File fingerprints match."),
            False: tr("文件指纹不同，内容已改变。", "Fingerprints differ. The file contents have changed."),
            None: tr(
                "原附件没有文件指纹，请人工核实内容。", "No fingerprint is available. Verify the contents manually."
            ),
        }[plan.match]
        if plan.merge_file_id is not None:
            check += tr(" 此 PDF 已登记在同一篇论文下，将合并两条附件关联。", " This PDF is already linked to this paper. Both links will be merged.")
        if item.kind == "paper" and not plan.match:
            check += tr(" 将移除旧全文索引，并标记为待核对。", " The old full-text index will be removed and the paper marked for review.")
        warning = self._editor_warning(item.kind, plan.affected_ids)
        message = f"{_kind(item.kind)} #{item.record_id}  {item.title}\n\n" + tr(
            f"原路径    {item.path}\n新路径    {plan.new_path}\n\n{check}\n{warning}"
            f"\n确认更新 {plan.affected_count} 条记录的附件关联吗？",
            f"Original path    {item.path}\nNew path    {plan.new_path}\n\n{check}\n{warning}"
            f"\nUpdate attachment links for these records ({plan.affected_count})?",
        )
        if QMessageBox.question(self, tr("确认重新定位", "Confirm Relinking"), message,
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        if (
            plan.match is False
            and QMessageBox.warning(
                self,
                tr("所选文件与原件不同", "Selected File Differs"),
                tr(
                    "请再次确认所选 PDF 属于该论文。是否仍要替换附件关联？",
                    "Verify this PDF belongs to the paper. Replace the attachment link anyway?",
                ),
                QMessageBox.Yes | QMessageBox.No,
                QMessageBox.No,
            )
            != QMessageBox.Yes
        ):
            return
        self._success(item.kind, plan.affected_ids, tr("已重新定位附件", "Attachment relinked"), apply_relink(self.db, plan))

    def _success(self, kind, ids, title, backup):
        self.changed.update((kind, record_id) for record_id in ids)
        QMessageBox.information(self, title, tr(f"{title}。操作前的数据库备份已保存到\n{backup}", f"{title}. Database backup saved to\n{backup}"))
        self.start_check()
