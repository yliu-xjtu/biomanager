"""本地证书核对。仅返回用户选中的表单修改，不直接写库。"""
from pathlib import Path

from PySide6.QtCore import Qt, QThread
from PySide6.QtWidgets import (
    QAbstractItemView, QDialog, QDialogButtonBox, QHeaderView, QLabel,
    QPlainTextEdit, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from core.attachments import _file_state, _IMAGE_TYPES
from core.patent_fields import number_key as _number

LABELS = {
    "title": "发明名称", "patent_type": "专利类型", "patent_number": "专利号",
    "grant_number": "授权公告号", "inventors": "发明人", "patentee": "专利权人",
    "application_date": "申请日期", "grant_date": "授权日期",
}


def check_numbers(db, record, form, values):
    existing = None
    for key in ("patent_number", "grant_number"):
        proposed = _number(values.get(key))
        if not proposed:
            continue
        if any(_number(origin.get(key)) not in ("", proposed) for origin in (record, form)):
            raise ValueError(f"{LABELS[key]}与当前记录不符，请先核对证书。")
        if db and existing is None:
            existing = db.get_all_patents()
        if any(row["id"] != record["id"] and _number(row.get(key)) == proposed for row in existing or ()):
            raise ValueError(f"{LABELS[key]}已关联其他专利，请先核对重复记录。")


class CertificateLookup(QThread):
    """保存发起时的目标和表单。工作线程中只读本地证书。"""

    def __init__(self, panel, path=None, *, number_only=False, model_settings=None, text=""):
        super().__init__(panel)
        self.path = Path(path) if path else None
        self.db, self.record = panel.db, panel.current_patent
        self.file_path = self.record.get("file_path")
        self.number_only = number_only
        self.model = model_settings is not None
        self.settings = model_settings
        self.text = text
        self.form = panel._form()
        self.values = {}
        self.error = ""
        self.ocr = False
        self.warning = ""

    def run(self):
        from core.extractor import extract_certificate_info

        try:
            if self.model:
                from core.patent_model import patent_model_fields
                self.values = patent_model_fields(self.text, self.settings)
                if not self.values:
                    self.error = "没有能与证书文字逐字核对的建议。请检查字段标签、识别文字及模型配置。"
                return
            if not self.path.is_file() or self.path.suffix.lower() not in _IMAGE_TYPES | {".pdf"}:
                self.error = "请先在文献库检查中重新定位证书。"
                return
            self.state = _file_state(self.path)
            result = extract_certificate_info(str(self.path))
            if result.get("type") != "patent":
                self.error = "未识别到专利证书，请检查原件和本地 OCR 设置。"
                return
            self.ocr = result.get("extraction_method") != "pdf_text"
            data = result["data"]
            uncertain = set(result.get("review_fields") or ())
            names = "、".join(label for key, label in LABELS.items() if key in uncertain)
            if names:
                self.warning = f"{names}识别结果不一致或姓名分隔不清，请对照原证书手动核对。"
            self.values = {k: data[k].strip() for k in LABELS if k not in uncertain
                           and isinstance(data.get(k), str) and data[k].strip()}
        except Exception:
            self.error = "模型核对失败，请检查配置。" if self.model else "无法读取证书，请检查文件和本地 OCR 设置。"
        finally:
            self.settings = None

    def check(self, panel):
        if (panel._form() != self.form or self.record.get("file_path") != self.file_path
                or (self.model and self.text != panel.ocr_result.toPlainText())
                or (not self.model and self.state != _file_state(self.path))):
            raise ValueError("表单或证书已变更，请重新核对。")
        if self.db:
            row = self.db.get_patent_by_id(self.record["id"])
            if not row or any(row.get(k) != panel._original.get(k)
                              for k in (*LABELS, "file_path", "created_at")):
                raise ValueError("专利已变更，请刷新后重新核对。")
        check_numbers(self.db, self.record, self.form, self.values)


class PatentReviewDialog(QDialog):
    def __init__(self, parent, worker, changes):
        super().__init__(parent)
        self.setWindowTitle("用大模型核对专利文字" if worker.model else "从证书核对专利信息")
        self.changes = changes
        area = self.screen().availableGeometry()
        self.resize(min(800, area.width() - 32), min(520, area.height() - 64))
        layout = QVBoxLayout(self)
        source = "含本地 OCR 识别结果，请逐项勾选。" if worker.ocr else "来自 PDF 文字层，默认只勾选空缺字段。"
        if worker.model:
            source = "建议已与输入文字比对。请查看证书原件，特别核实人名和分隔位置。"
        hint = QLabel(source + "应用到表单后，点击“保存”才会写入数据库。")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        if worker.warning:
            warning = QLabel(worker.warning)
            warning.setWordWrap(True)
            warning.setStyleSheet("font-weight: bold;")
            layout.addWidget(warning)
        self.table = table = QTableWidget(len(changes), 3)
        table.setHorizontalHeaderLabels(["采用字段", "当前值", "建议值"])
        table.verticalHeader().hide()
        table.verticalHeader().setDefaultSectionSize(36)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setSelectionMode(QAbstractItemView.SingleSelection)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setAlternatingRowColors(True)
        table.setWordWrap(False)
        table.setColumnWidth(0, 134)
        for i in (1, 2):
            table.horizontalHeader().setSectionResizeMode(i, QHeaderView.Stretch)
        for row, (key, new) in enumerate(changes.items()):
            old = worker.form[key]
            check = QTableWidgetItem(LABELS[key])
            default = not (worker.ocr or worker.model) and not old.strip() and old == parent._baseline[key]
            check.setCheckState(Qt.Checked if default else Qt.Unchecked)
            table.setItem(row, 0, check)
            table.setItem(row, 1, QTableWidgetItem(old or "（空）"))
            table.setItem(row, 2, QTableWidgetItem(new))
        layout.addWidget(table, 1)
        self.preview = QPlainTextEdit()
        self.preview.setReadOnly(True)
        self.preview.setMaximumHeight(112)
        layout.addWidget(self.preview)
        buttons = QDialogButtonBox(QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Cancel).setText("取消")
        self.apply = buttons.addButton("应用到表单", QDialogButtonBox.AcceptRole)
        self.apply.setEnabled(bool(self.selected()))
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        table.itemChanged.connect(lambda: self.apply.setEnabled(bool(self.selected())))
        table.currentCellChanged.connect(self._preview)
        table.setCurrentCell(0, 0)

    def _preview(self, row, *_):
        if row >= 0:
            self.preview.setPlainText(
                f"当前值    {self.table.item(row, 1).text()}\n\n建议值    {self.table.item(row, 2).text()}"
            )

    def selected(self):
        return {key: value for row, (key, value) in enumerate(self.changes.items())
                if self.table.item(row, 0).checkState() == Qt.Checked}
