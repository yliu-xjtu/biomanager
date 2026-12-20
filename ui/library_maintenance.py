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
from core.merge import compare_papers
from ui.merge_dialog import MergeDialog

_KIND = {"paper": "论文", "patent": "专利", "software": "软著"}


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
    return f"#{paper['id']}  {paper['title'] or '无标题'}{year}"


def _pair_row(pair):
    cells = (_paper(pair.left), _paper(pair.right), " · ".join(pair.reasons),
             "DOI 冲突" if pair.doi_conflict else "待核对")
    details = [f"#{p['id']}  {p['authors'] or '作者未知'}    {p['doi'] or '无 DOI'}"
               for p in (pair.left, pair.right)]
    return cells, "\n".join(details)


def _missing_row(item):
    return (_KIND[item.kind], f"#{item.record_id}  {item.title or '无标题'}", item.path,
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
        self.setWindowTitle(f"文献库检查 · {Path(db.db_path).name}")
        available = self.screen().availableGeometry()
        self.resize(min(1000, available.width() - 32), min(590, available.height() - 64))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(12)
        bar = QHBoxLayout()
        bar.addWidget(QLabel("检查只读取本地数据。每次更改前会自动备份数据库。"))
        bar.addStretch()
        self.search = QLineEdit()
        self.search.setMinimumWidth(280)
        self.search.setClearButtonEnabled(True)
        bar.addWidget(self.search)
        self.rescan = QPushButton("重新检查")
        self.rescan.setAutoDefault(False)
        self.rescan.clicked.connect(self.start_check)
        bar.addWidget(self.rescan)
        layout.addLayout(bar)

        self.tabs = QTabWidget()
        self._add_table("疑似重复论文", ("论文 A", "论文 B", "匹配依据", "状态"), _pair_row, (0, 1))
        self._add_table("失效附件", ("类型", "成果名称", "原路径", "检查结果"), _missing_row, (1, 2))
        layout.addWidget(self.tabs, 1)
        self.detail = QLabel()
        self.detail.setTextFormat(Qt.PlainText)
        self.detail.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.detail.setWordWrap(True)
        self.detail.setMinimumHeight(self.fontMetrics().lineSpacing() * 2 + 4)
        layout.addWidget(self.detail)
        footer = QHBoxLayout()
        self.status = QLabel()
        footer.addWidget(self.status)
        footer.addStretch()
        close = QPushButton("关闭")
        close.setAutoDefault(False)
        close.clicked.connect(self.reject)
        footer.addWidget(close)
        self.batch_action = QPushButton("批量查找 PDF…")
        self.batch_action.setAutoDefault(False)
        self.batch_action.setToolTip("从指定目录及其子目录中，按文件指纹查找当前筛选结果中的论文附件。")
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
            table.setColumnWidth(0, 80)
        table.setColumnWidth(3, 134)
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
            ("疑似重复论文", [] if self.error else worker.pairs, "对"),
            ("失效附件", [] if self.error else worker.missing, "项"),
        )):
            self.tabs.widget(i).model().populate(items, self.search.text())
            self.tabs.setTabText(i, label if self.error else f"{label}（{len(items)} {unit}）")
        self.worker = None
        self.rescan.setEnabled(True)
        self.tabs.setEnabled(True)
        self._show_selection()

    def reject(self):
        if self.worker:
            self.closing = True
            self.worker.requestInterruption()
            self.status.setText("正在停止检查…")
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
        self.search.setPlaceholderText("筛选标题、作者、DOI 或编号" if papers else "筛选名称、原路径或类型")
        self.action.setText("核对两条记录…" if papers else "重新定位附件…")
        selected = self._selected()
        self.action.setEnabled(bool(selected) and not self.worker and not self.error)
        count = self.tabs.currentWidget().model().rowCount()
        self.batch_action.setVisible(not papers)
        self.batch_action.setEnabled(bool(count) and not papers and not self.worker and not self.error)
        if self.worker:
            status, text = "正在检查…", "正在核对论文信息及附件路径，请稍候。"
        elif self.error:
            status, text = "检查失败", self.error
        elif not count:
            status = "无结果"
            text = "未发现疑似重复论文。" if papers else "未发现失效附件。"
            if self.search.text().strip():
                text = "没有符合当前筛选条件的结果。"
        else:
            status = f"显示 {count} 对候选" if papers else f"显示 {count} 项附件"
            text = selected[2] if selected else (
                "选择一对论文查看作者和 DOI。请逐项核对，系统不会自动合并。"
                if papers else "选择一项附件手动定位，或在指定文件夹中按文件指纹批量查找当前结果中的 PDF。")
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
            QMessageBox.warning(self, "未能完成操作", str(exc))

    def _editor_warning(self, kind, ids):
        current = self.open_records.get(kind)
        if current in ids and (kind, current) not in self.changed:
            return f"\n主窗口中 #{current} 的未保存编辑将丢失。如需保留，请取消并先保存。\n"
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
            QMessageBox.information(self, "无法批量查找", "当前结果没有带指纹的论文附件。请逐项重新定位。")
            return
        directory = QFileDialog.getExistingDirectory(
            self, "选择 PDF 所在文件夹（包含子文件夹）", str(Path(self.db.db_path).parent)
        )
        if not directory:
            return
        dialog = BatchRelinkDialog(self.db, items, directory, self, dirty_paper=self.dirty_paper)
        if dialog.exec() == QDialog.Accepted:
            self._success("paper", dialog.affected_ids, f"已重新定位 {len(dialog.plans)} 份 PDF", dialog.backup_path)
        dialog.deleteLater()

    def _compare(self, pair):
        ids = (pair.left["id"], pair.right["id"])
        dialog = MergeDialog(self.db, compare_papers(self.db, pair), self,
                             editor_warning=self._editor_warning("paper", ids))
        if dialog.exec() == QDialog.Accepted:
            self._success("paper", ids, "已合并论文", dialog.backup_path)
        dialog.deleteLater()

    def _relink(self, item):
        filters = "PDF (*.pdf)" if item.kind == "paper" else "证书 (*.pdf *.png *.jpg *.jpeg *.bmp *.tif *.tiff)"
        name, _ = QFileDialog.getOpenFileName(self, "选择移动或更名后的附件",
                                              str(Path(self.db.db_path).parent), filters)
        if not name:
            return
        plan = prepare_relink(self.db, item, name)
        check = {True: "文件指纹一致。", False: "文件指纹不同，内容已改变。",
                 None: "原附件没有文件指纹，请人工核实内容。"}[plan.match]
        if plan.merge_file_id is not None:
            check += " 此 PDF 已登记在同一篇论文下，将合并两条附件关联。"
        if item.kind == "paper" and not plan.match:
            check += " 将移除旧全文索引，并标记为待核对。"
        warning = self._editor_warning(item.kind, plan.affected_ids)
        message = (f"{_KIND[item.kind]} #{item.record_id}  {item.title}\n\n原路径    {item.path}"
                   f"\n新路径    {plan.new_path}\n\n{check}\n{warning}"
                   f"\n确认更新 {plan.affected_count} 条记录的附件关联吗？")
        if QMessageBox.question(self, "确认重新定位", message,
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        if plan.match is False and QMessageBox.warning(
            self, "所选文件与原件不同", "请再次确认所选 PDF 属于该论文。是否仍要替换附件关联？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) != QMessageBox.Yes:
            return
        self._success(item.kind, plan.affected_ids, "已重新定位附件", apply_relink(self.db, plan))

    def _success(self, kind, ids, title, backup):
        self.changed.update((kind, record_id) for record_id in ids)
        QMessageBox.information(self, title, f"{title}。操作前的数据库备份已保存到\n{backup}")
        self.start_check()
