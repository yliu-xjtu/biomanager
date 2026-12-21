"""批量核对专利。识别只读，用户一次确认后才备份并提交。"""
from PySide6.QtCore import QThread, Qt, Signal, Slot
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QDialog, QHBoxLayout, QHeaderView,
    QPlainTextEdit, QProgressBar, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from core import patent_batch
from core.i18n import label as ui_label, tr
from core.llm_parser import load_settings
from core.model_review import configuration
from ui.metadata_dialog import _button, _label
from ui.patent_review import LABELS


def _reason(text):
    translated = ui_label(text)
    if translated != text or "，" not in text:
        return translated
    # A source may be followed by one or more fixed review flags.
    return tr("，", ", ").join(ui_label(part) for part in text.split("，"))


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
                self.error = tr("核对未完成，请刷新列表并检查证书附件后重试。", "Review incomplete. Refresh the list and check certificate files before retrying.")
            elif isinstance(exc, ValueError) and str(exc):
                self.error = ui_label(str(exc))
            else:
                self.error = tr("操作未完成，请检查附件、备份目录和数据库权限后重试。", "Operation incomplete. Check the files, backup folder and database permissions.")
        finally:
            self.settings = None


class PatentBatchDialog(QDialog):
    def __init__(self, parent, db, rows):
        super().__init__(parent)
        self.db, self.rows = db, tuple(dict(row) for row in rows)
        self.updated_ids, self.review_id = set(), None
        self.batch = self.worker = None
        self.stopping = False
        self.setWindowTitle(tr("智能识别 · 批量核对专利", "Smart recognition · Review patents"))
        screen = self.screen().availableGeometry()
        self.resize(min(screen.width() - 32, 940), min(screen.height() - 64, 620))
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        self.model = QCheckBox(tr("仅本次用大模型辅助分隔发明人姓名", "Use AI to separate inventor names this time"))
        self.settings = configuration(load_settings())
        self.model.setEnabled(bool(self.settings))
        layout.addWidget(self.model)
        self.notice = _label()
        if self.settings:
            self.notice.setText(
                tr(
                    "默认只在本机识别。勾选后，仅当姓名分隔不清时向 {0} 发送发明人栏的 OCR 文字（每份最多 {1} 字，含姓名），可能产生费用。不会上传证书或其他字段。",
                    "Local by default. If checked, only unclear inventor fields are sent as OCR text to {0} (up to {1} characters per certificate, including names). Charges may apply. No certificates or other fields are sent.").format(self.settings['host'], patent_batch.MODEL_LIMIT)
            )
        else:
            self.notice.setText(tr("仅在本机识别。如需辅助分隔姓名，请先在扫描设置中配置并启用大模型。", "Local only. To separate names with AI, configure and enable a model in Scan settings."))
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
        self.preview.setAccessibleName(tr("当前专利的完整核对结果", "Full results for this patent"))
        self.preview.hide()
        layout.addWidget(self.preview)
        self.summary = _label(tr("共 {0} 项待核对。仅补全证据充分的空缺项，保留已有值。写入前自动备份。", "Items to review: {0}. Only well-supported missing fields will be filled. Existing values are kept. A backup is made before changes.").format(len(self.rows)))
        layout.addWidget(self.summary)
        buttons = QHBoxLayout()
        layout.addLayout(buttons)
        self.review_button = _button(tr("看原图核对发明人", "Check inventors against original"), self._review)
        self.review_button.setToolTip(tr("退出批量核对并打开选中的专利，未应用的建议不会保存", "Exit batch review and open this patent. Unapplied suggestions will be discarded."))
        self.cancel_button = _button(tr("关闭", "Close"), self.reject)
        self.start_button = _button(tr("开始核对", "Start review"), self._start)
        self.apply_button = _button(tr("备份并应用", "Back up and apply"), self._apply)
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
        self.table.setHorizontalHeaderLabels([tr("专利名称", "Patent title"), tr("当前专利号", "Current patent number"), tr("当前发明人", "Current inventors")])
        for i, row in enumerate(self.rows):
            for j, key in enumerate(("title", "patent_number", "inventors")):
                self.table.setItem(i, j, QTableWidgetItem(row.get(key) or tr("（空）", "(empty)")))

    def _start(self):
        if self.worker or self.batch or not self.rows:
            return
        self.model.setEnabled(False)
        self.start_button.setEnabled(False)
        self.summary.setText(tr("正在核对，取消不会写入任何数据。", "Reviewing. Canceling will leave your data unchanged."))
        self.progress.setRange(0, len(self.rows))
        self.progress.setValue(0)
        self.progress.setFormat(tr("已核对 %v / %m", "Reviewed %v / %m"))
        self.cancel_button.setText(tr("取消核对", "Cancel review"))
        self._run(_Work(self, settings=self.settings if self.model.isChecked() else None))

    def _apply(self):
        if self.worker or self.updated_ids or not self.batch or not self.batch.ready:
            return
        self.apply_button.setEnabled(False)
        self.review_button.setEnabled(False)
        self.cancel_button.setEnabled(False)
        self.progress.setRange(0, 0)
        self.summary.setText(tr("正在备份并应用修改，请等待写入完成。", "Backing up and applying changes. Please wait…"))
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
        self.cancel_button.setText(tr("关闭", "Close"))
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
            self.table.setHorizontalHeaderItem(2, QTableWidgetItem(tr("已写入内容", "Saved changes")))
            self.summary.setText(tr("已更新 {0} 项。备份位于 {1}", "Items updated: {0}. Backup: {1}").format(count, backup))
            self.apply_button.setText(tr("已应用", "Applied"))
        else:
            self.batch = worker.result
            if self.batch.cancelled:
                super().reject()
                return
            self.table.setHorizontalHeaderLabels([tr("专利名称", "Patent title"), tr("核对结果", "Review results"), tr("拟写入内容", "Proposed changes")])
            for i, item in enumerate(self.batch.items):
                self.table.setItem(i, 1, QTableWidgetItem(_reason(item.reason)))
                changes = tr("，", ", ").join(f"{ui_label(LABELS[k])} {v}" for k, v in item.changes.items())
                self.table.setItem(i, 2, QTableWidgetItem(changes or tr("保持原值", "Keep current value")))
            count = len(self.batch.ready)
            review = sum(bool(item.needs_inventors) for item in self.batch.items)
            self.summary.setText(tr("{0} 项可应用，{1} 项仍需核对发明人。只写入右栏列出的修改。", "Ready to apply: {0}. Inventor lists to review: {1}. Only changes on the right will be saved.").format(count, review))
            self.apply_button.setText(tr("备份并应用 {0} 项", "Back up and apply ({0})").format(count))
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
        lines = [self.table.item(index, 0).text(), _reason(item.reason)]
        for key, value in item.changes.items():
            lines.append(tr("{0}　{1} → {2}", "{0}  {1} → {2}").format(ui_label(LABELS[key]), item.record.get(key) or tr("（空）", "(empty)"), value))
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
            self.summary.setText(tr("正在取消，等待当前识别结束。不会写入数据。", "Canceling after the current item. No data will be written."))

    def exec(self):
        try:
            return super().exec()
        finally:
            if self.worker:
                self.worker.requestInterruption()
                self.worker.wait()
