"""批量核对专利。识别只读，用户一次确认后才备份并提交。"""
from PySide6.QtCore import QThread, Qt, Signal, Slot
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QDialog, QHBoxLayout, QHeaderView,
    QPlainTextEdit, QProgressBar, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from core import patent_batch
from core.llm_parser import load_settings
from core.model_review import configuration
from ui.metadata_dialog import _button, _label
from ui.patent_review import LABELS


class _Work(QThread):
    progress = Signal(int, int)

    def __init__(self, dialog, *, batch=None, settings=None):
        super().__init__(dialog)
        self.db, self.rows = dialog.db, dialog.rows
        self.batch, self.settings = batch, settings
        self.error = ""
        self.result = None

    def run(self):
        try:
            if self.batch is None:
                self.result = patent_batch.prepare_patents(
                    self.db, self.rows, model_settings=self.settings,
                    cancelled=self.isInterruptionRequested, progress=self.progress.emit,
                )
            else:
                self.result = patent_batch.apply_patents(self.db, self.batch)
        except Exception as exc:
            # 仅展示写库前核验产生的错误，绝不透传第三方响应。
            if self.batch is None:
                self.error = "核对未完成，请刷新列表并检查证书附件后重试。"
            elif isinstance(exc, ValueError) and str(exc):
                self.error = str(exc)
            else:
                self.error = "操作未完成，请检查附件、备份目录和数据库权限后重试。"
        finally:
            self.settings = None


class PatentBatchDialog(QDialog):
    def __init__(self, parent, db, rows):
        super().__init__(parent)
        self.db, self.rows = db, tuple(dict(row) for row in rows)
        self.updated_ids, self.review_id = set(), None
        self.batch = self.worker = None
        self.stopping = False
        self.setWindowTitle("智能识别 · 批量核对专利")
        screen = self.screen().availableGeometry()
        self.resize(min(screen.width() - 32, 940), min(screen.height() - 64, 620))
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        self.model = QCheckBox("仅本次用大模型辅助分隔发明人姓名")
        self.settings = configuration(load_settings())
        self.model.setEnabled(bool(self.settings))
        layout.addWidget(self.model)
        self.notice = _label()
        if self.settings:
            self.notice.setText(
                f"默认只在本机识别。勾选后，仅当姓名分隔不清时向 {self.settings['host']} 发送发明人栏的 OCR 文字"
                f"（每份最多 {patent_batch.MODEL_LIMIT} 字，含姓名），可能产生费用。不会上传证书或其他字段。"
            )
        else:
            self.notice.setText("仅在本机识别。如需辅助分隔姓名，请先在扫描设置中配置并启用大模型。")
        layout.addWidget(self.notice)
        self.progress = QProgressBar()
        self.progress.hide()
        layout.addWidget(self.progress)
        self.table = QTableWidget(len(self.rows), 3)
        self.table.verticalHeader().hide()
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setWordWrap(False)
        self.table.setAlternatingRowColors(True)
        self._show_originals()
        layout.addWidget(self.table, 1)
        self.preview = QPlainTextEdit()
        self.preview.setReadOnly(True)
        self.preview.setMaximumHeight(105)
        self.preview.setAccessibleName("当前专利的完整核对结果")
        self.preview.hide()
        layout.addWidget(self.preview)
        self.summary = _label(f"共 {len(self.rows)} 项待核对。仅补全证据充分的空缺项，保留已有值。写入前自动备份。")
        layout.addWidget(self.summary)
        buttons = QHBoxLayout()
        layout.addLayout(buttons)
        self.review_button = _button("看原图核对发明人", self._review)
        self.review_button.setToolTip("退出批量核对并打开选中的专利，未应用的建议不会保存")
        self.cancel_button = _button("关闭", self.reject)
        self.start_button = _button("开始核对", self._start)
        self.apply_button = _button("备份并应用", self._apply)
        self.start_button.setEnabled(bool(self.rows))
        self.review_button.setEnabled(False)
        self.apply_button.setEnabled(False)
        buttons.addWidget(self.review_button)
        buttons.addStretch()
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(self.start_button)
        buttons.addWidget(self.apply_button)
        self.table.currentCellChanged.connect(self._select)

    def _show_originals(self):
        self.table.setHorizontalHeaderLabels(["专利名称", "当前专利号", "当前发明人"])
        for i, row in enumerate(self.rows):
            for j, key in enumerate(("title", "patent_number", "inventors")):
                self.table.setItem(i, j, QTableWidgetItem(row.get(key) or "（空）"))

    def _start(self):
        if self.worker or self.batch or not self.rows:
            return
        self.model.setEnabled(False)
        self.start_button.setEnabled(False)
        self.summary.setText("正在核对，取消不会写入任何数据。")
        self.progress.setRange(0, len(self.rows))
        self.progress.setValue(0)
        self.progress.setFormat("已核对 %v / %m")
        self.cancel_button.setText("取消核对")
        self._run(_Work(self, settings=self.settings if self.model.isChecked() else None))

    def _apply(self):
        if self.worker or self.updated_ids or not self.batch or not self.batch.ready:
            return
        self.apply_button.setEnabled(False)
        self.review_button.setEnabled(False)
        self.cancel_button.setEnabled(False)
        self.progress.setRange(0, 0)
        self.summary.setText("正在备份并应用修改，请等待写入完成。")
        self._run(_Work(self, batch=self.batch))

    def _run(self, worker):
        self.worker = worker
        self.progress.show()
        worker.progress.connect(self._progress)
        worker.finished.connect(self._finished, Qt.QueuedConnection)
        worker.start()

    @Slot(int, int)
    def _progress(self, done, total):
        self.progress.setMaximum(total)
        self.progress.setValue(done)

    @Slot()
    def _finished(self):
        worker = self.worker
        worker.wait()
        worker.deleteLater()
        self.worker = None
        self.progress.hide()
        self.cancel_button.setText("关闭")
        self.cancel_button.setEnabled(True)
        if self.stopping:
            super().reject()
            return
        if worker.error:
            self.summary.setText(worker.error)
            self.batch = None
            self.start_button.setEnabled(True)
            self.model.setChecked(False)
            self.model.setEnabled(bool(self.settings))
            self.preview.hide()
            self._show_originals()
            return
        if worker.batch is not None:
            count, backup = worker.result
            self.updated_ids = {item.record["id"] for item in self.batch.ready}
            self.table.setHorizontalHeaderItem(2, QTableWidgetItem("已写入内容"))
            self.summary.setText(f"已更新 {count} 项。备份位于 {backup}")
            self.apply_button.setText("已应用")
        else:
            self.batch = worker.result
            if self.batch.cancelled:
                super().reject()
                return
            self.table.setHorizontalHeaderLabels(["专利名称", "核对结果", "拟写入内容"])
            for i, item in enumerate(self.batch.items):
                self.table.setItem(i, 1, QTableWidgetItem(item.reason))
                changes = "，".join(f"{LABELS[k]} {v}" for k, v in item.changes.items())
                self.table.setItem(i, 2, QTableWidgetItem(changes or "保持原值"))
            count = len(self.batch.ready)
            review = sum(bool(item.needs_inventors) for item in self.batch.items)
            self.summary.setText(f"{count} 项可应用，{review} 项仍需核对发明人。只写入右栏列出的修改。")
            self.apply_button.setText(f"备份并应用 {count} 项")
            self.apply_button.setEnabled(bool(count))
            self.preview.show()
        first = next((i for i, item in enumerate(self.batch.items) if item.needs_inventors), 0)
        self.table.setCurrentCell(first, 0)
        self._select()

    def _select(self):
        index = self.table.currentRow()
        if not self.batch or self.worker or index < 0:
            self.review_button.setEnabled(False)
            return
        item = self.batch.items[index]
        lines = [self.table.item(index, 0).text(), item.reason]
        for key, value in item.changes.items():
            lines.append(f"{LABELS[key]}　{item.record.get(key) or '（空）'} → {value}")
        self.preview.setPlainText("\n".join(lines))
        self.review_button.setEnabled(item.needs_inventors)

    def _review(self):
        if not self.worker and self.review_button.isEnabled():
            self.review_id = self.batch.items[self.table.currentRow()].record["id"]
            self.accept()

    def reject(self):
        if not self.worker:
            super().reject()
        elif self.worker.batch is None:
            self.stopping = True
            self.worker.requestInterruption()
            self.cancel_button.setEnabled(False)
            self.summary.setText("正在取消，等待当前识别结束。不会写入数据。")

    def exec(self):
        try:
            return super().exec()
        finally:
            if self.worker:
                self.worker.requestInterruption()
                self.worker.wait()
