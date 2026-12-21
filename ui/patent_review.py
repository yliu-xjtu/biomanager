"""本地证书核对。仅返回用户选中的表单修改，不直接写库。"""
from difflib import SequenceMatcher
from itertools import zip_longest
from pathlib import Path

from PySide6.QtCore import Qt, QThread
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView, QComboBox, QDialog, QDialogButtonBox, QHeaderView, QLabel,
    QPlainTextEdit, QScrollArea, QTableWidget, QTableWidgetItem, QVBoxLayout,
)

from core.i18n import label as ui_label, tr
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
            raise ValueError(tr("{0}与当前记录不符，请先核对证书。", "{0} differs from this record. Check the certificate first.").format(ui_label(LABELS[key])))
        if db and existing is None:
            existing = db.get_all_patents()
        if any(row["id"] != record["id"] and _number(row.get(key)) == proposed for row in existing or ()):
            raise ValueError(tr("{0}已关联其他专利，请先核对重复记录。", "{0} is linked to another patent. Check for duplicates first.").format(ui_label(LABELS[key])))


class CertificateLookup(QThread):
    """保存发起时的目标和表单。工作线程中只读本地证书。"""

    def __init__(self, panel, path=None, *, number_only=False, inventors_only=False, model_settings=None, text=""):
        super().__init__(panel)
        self.path = Path(path) if path else None
        self.db, self.record = panel.db, panel.current_patent
        self.original = panel._original.copy()
        self.file_path = self.record.get("file_path")
        self.number_only = number_only
        self.inventors_only = inventors_only
        self.model = model_settings is not None
        self.settings = model_settings
        self.text = panel.ocr_result.toPlainText() if inventors_only else text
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
                    self.error = tr("没有能与证书文字逐字核对的建议。请检查字段标签、识别文字及模型配置。", "No suggestions could be verified against the certificate text. Check the field labels, OCR text and model settings.")
                return
            if not self.path.is_file() or self.path.suffix.lower() not in _IMAGE_TYPES | {".pdf"}:
                self.error = tr("请先在文献库检查中重新定位证书。", "Relocate the certificate in Library check first.")
                return
            self.state = _file_state(self.path)
            result = extract_certificate_info(str(self.path))
            # 本机无文字层或 OCR 语言包时，仍允许对照原图核实手动 OCR 文本。
            if result.get("type") != "patent" and not (self.inventors_only and not result.get("type")):
                self.error = tr("未识别到专利证书，请检查原件和本地 OCR 设置。", "No patent certificate found. Check the original and local OCR settings.")
                return
            self.ocr = result.get("extraction_method") != "pdf_text"
            data = result["data"]
            uncertain = set(result.get("review_fields") or ())
            names = tr("、", ", ").join(ui_label(label) for key, label in LABELS.items() if key in uncertain)
            if names:
                self.warning = tr("{0}识别结果不一致或姓名分隔不清，请对照原证书手动核对。", "Conflicting readings or unclear name boundaries for {0}. Check the original certificate.").format(names)
                if "inventors" in uncertain:
                    self.warning += tr("可点击发明人栏旁的按钮比较名单。", " Use the button next to Inventors to compare lists.")
            self.values = {k: data[k].strip() for k in LABELS if k not in uncertain
                           and isinstance(data.get(k), str) and data[k].strip()}
            if self.inventors_only:
                self._prepare_inventors(result, uncertain)
        except Exception:
            self.error = tr("模型核对失败，请检查配置。", "AI review failed. Check the configuration.") if self.model else tr("无法读取证书，请检查文件和本地 OCR 设置。", "Could not read the certificate. Check the file and local OCR settings.")
        finally:
            self.settings = None

    def _prepare_inventors(self, result, uncertain):
        import fitz
        from core.patent_fields import has_conflicting_numbers, inventor_candidates, ocr_number, parse

        self.warning = ""
        text = self.text.strip()
        if text.startswith("[OCR "):
            text = ""
        if (uncertain.intersection(("patent_number", "grant_number"))
                or has_conflicting_numbers(text) or has_conflicting_numbers(result.get("raw_text"))):
            self.error = tr("证书或 OCR 文字中的编号有冲突，请对照原件核实。", "Conflicting numbers in certificate or OCR text. Check the original.")
            return
        self.text_values = parse(text)
        self.text_values["patent_number"] = ocr_number(text) or self.text_values.get("patent_number")
        self.lists = {}
        for names in inventor_candidates(text):
            self.lists[names] = tr("OCR 文本", "OCR text")
        for names in (*result.get("inventor_candidates", ()), self.values.get("inventors")):
            if names:
                self.lists.setdefault(names, tr("本机证书", "Local certificate"))
        if self.form["inventors"].strip():
            self.lists.setdefault(self.form["inventors"].strip(), tr("当前表单", "Current form"))
        with fitz.open(self.path) as doc:
            page = doc[0]
            scale = 2600 / max(page.rect.width, page.rect.height, 1)
            pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False, annots=False)
            self.image = QImage(pix.samples_mv, pix.width, pix.height, pix.stride, QImage.Format_RGB888).copy()
            if self.image.isNull():
                self.error = tr("无法预览证书首页，请检查原件。", "Could not preview the first page. Check the original.")

    def check(self, panel):
        if (panel._form() != self.form or self.record.get("file_path") != self.file_path
                or self.original != panel._original or self.record.get("id") != self.original.get("id")
                or ((self.model or self.inventors_only) and self.text != panel.ocr_result.toPlainText())
                or (not self.model and self.state != _file_state(self.path))):
            raise ValueError(tr("表单或证书已变更，请重新核对。", "Form or certificate changed. Review again."))
        if self.path and panel.get_abs_path and Path(panel.get_abs_path(self.file_path)) != self.path:
            raise ValueError(tr("证书路径已变更，请重新核对。", "Certificate path changed. Review again."))
        if self.db:
            row = self.db.get_patent_by_id(self.record["id"])
            if not row or any(row.get(k) != panel._original.get(k)
                              for k in (*LABELS, "file_path", "created_at")):
                raise ValueError(tr("专利已变更，请刷新后重新核对。", "Patent changed. Refresh and review again."))
        check_numbers(self.db, self.record, self.form, self.values)
        if self.inventors_only:
            check_numbers(self.db, self.record, self.form, self.text_values)
            check_numbers(None, self.values, {}, self.text_values)


def _names(text):
    return [item.strip() for item in text.replace("；", ";").replace("\n", ";").split(";") if item.strip()]


def _differences(before, after):
    # 先对齐完整姓名，避免漏掉一人时把后面所有人的字都标为不符。
    for action, a, b, c, d in SequenceMatcher(None, before, after, autojunk=False).get_opcodes():
        if action == "equal":
            continue
        for i, (old, new) in enumerate(zip_longest(before[a:b], after[c:d])):
            if not old:
                yield tr("第{0}位新增 {1}", "Added {1} at position {0}").format(c + i + 1, new)
            elif not new:
                yield tr("原第{0}位缺少 {1}", "Missing {1} from position {0}").format(a + i + 1, old)
            else:
                chars = tr("、", ", ").join(tr("第{0}字 {1}→{2}", "Character {0}: {1} → {2}").format(j, x or tr("空", "empty"), y or tr("空", "empty")) for j, (x, y) in enumerate(
                    zip_longest(old, new), 1) if x != y)
                yield tr("第{0}位 {1}→{2}（{3}）", "Position {0}: {1} → {2} ({3})").format(c + i + 1, old, new, chars)


class InventorReviewDialog(QDialog):
    """只允许把人工确认的名单送回发明人栏。"""

    def __init__(self, parent, worker):
        super().__init__(parent)
        self.setWindowTitle(tr("核对发明人", "Review inventors"))
        area = self.screen().availableGeometry()
        self.resize(min(860, area.width() - 32), min(760, area.height() - 64))
        layout = QVBoxLayout(self)
        self.current = _names(worker.form["inventors"])
        self.scroll = QScrollArea()
        self.page = QLabel()
        self.page.setPixmap(QPixmap.fromImage(worker.image))
        self.page.setScaledContents(True)
        self.scroll.setWidget(self.page)
        self.zoom = QComboBox()
        self.zoom.addItems([tr("证书首页 · 适合宽度", "First page · Fit width"), tr("证书首页 · 150%", "First page · 150%"), tr("证书首页 · 200%", "First page · 200%")])
        self.zoom.currentIndexChanged.connect(lambda: self._zoom())
        layout.addWidget(self.zoom)
        layout.addWidget(self.scroll, 1)
        hint = QLabel(tr("请选择候选名单，对照上方原图逐字核实。可直接编辑，用分号分隔姓名。确认后还需点击“保存”。", "Choose a list and check each name against the image. Edit using semicolons between names. Click Save after confirming."))
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.sources = QComboBox()
        self.sources.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.sources.setAccessibleName(tr("候选名单", "Candidate lists"))
        for i, (names, label) in enumerate(worker.lists.items(), 1):
            self.sources.addItem(f"{i} · {label}  {names}", names)
        self.sources.setVisible(bool(worker.lists))
        layout.addWidget(self.sources)
        self.edit = QPlainTextEdit()
        self.edit.setAccessibleName(tr("待确认名单", "Names to confirm"))
        self.edit.setPlaceholderText(tr("未读到名单，请对照原图输入发明人", "No names found. Enter inventors from the original."))
        self.edit.setFixedHeight(68)
        layout.addWidget(self.edit)
        self.diff = QPlainTextEdit()
        self.diff.setReadOnly(True)
        self.diff.setAccessibleName(tr("各名单与待确认名单的差异", "Differences from names to confirm"))
        self.diff.setMaximumHeight(100)
        layout.addWidget(self.diff)
        buttons = QDialogButtonBox(QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Cancel).setText(tr("取消", "Cancel"))
        self.apply = buttons.addButton(tr("确认并填入发明人", "Confirm and fill inventors"), QDialogButtonBox.AcceptRole)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)
        self.sources.currentIndexChanged.connect(lambda: self.edit.setPlainText(self.sources.currentData()))
        self.edit.textChanged.connect(self._compare)
        self.edit.setPlainText(self.sources.currentData() or "")
        self._compare()

    def showEvent(self, event):
        super().showEvent(event)
        self._zoom(initial=True)

    def _zoom(self, *, initial=False):
        # 按页面比例保留视野中心，初次显示定位到证书上半部的表格。
        view = self.scroll.viewport().size()
        x, y = self.scroll.horizontalScrollBar(), self.scroll.verticalScrollBar()
        cx = (x.value() + view.width() / 2) / self.page.width() if x.maximum() else .5
        cy = .35 if initial or not y.maximum() else (y.value() + view.height() / 2) / self.page.height()
        width = int(view.width() * (1 + .5 * self.zoom.currentIndex()))
        self.page.resize(width, self.page.pixmap().height() * width // self.page.pixmap().width())
        x.setValue(round(cx * width - view.width() / 2))
        y.setValue(round(cy * self.page.height() - view.height() / 2))

    def _compare(self):
        proposed = _names(self.edit.toPlainText())
        self.apply.setEnabled(bool(proposed) and proposed != self.current)
        lines = [tr("当前表单　", "Current form  ") + (";".join(self.current) or tr("（空）", "(empty)"))]
        for i in range(self.sources.count()):
            changes = tr("，", ", ").join(_differences(_names(self.sources.itemData(i)), proposed))
            if changes:
                lines.append(tr("名单 {0} → 编辑框　{1}", "List {0} → editor  {1}").format(i + 1, changes))
        self.diff.setPlainText("\n".join(lines))

    def selected(self):
        return {"inventors": ";".join(_names(self.edit.toPlainText()))} if self.apply.isEnabled() else {}


class PatentReviewDialog(QDialog):
    def __init__(self, parent, worker, changes):
        super().__init__(parent)
        self.setWindowTitle(tr("用大模型核对专利文字", "Review patent text with AI") if worker.model else tr("从证书核对专利信息", "Check patent details against certificate"))
        self.changes = changes
        area = self.screen().availableGeometry()
        self.resize(min(800, area.width() - 32), min(520, area.height() - 64))
        layout = QVBoxLayout(self)
        source = tr("含本地 OCR 识别结果，请逐项勾选。", "Includes local OCR results. Select fields individually.") if worker.ocr else tr("来自 PDF 文字层，默认只勾选空缺字段。", "Extracted from PDF text. Only blank fields are selected by default.")
        if worker.model:
            source = tr("建议已与输入文字比对。请查看证书原件，特别核实人名和分隔位置。", "Suggestions were checked against your text. Verify names and separators against the original.")
        hint = QLabel(source + tr("应用到表单后，点击“保存”才会写入数据库。", " After applying to the form, click Save to update the database."))
        hint.setWordWrap(True)
        layout.addWidget(hint)
        if worker.warning:
            warning = QLabel(worker.warning)
            warning.setWordWrap(True)
            warning.setStyleSheet("font-weight: bold;")
            layout.addWidget(warning)
        self.table = table = QTableWidget(len(changes), 3)
        table.setHorizontalHeaderLabels([tr("采用字段", "Use field"), tr("当前值", "Current value"), tr("建议值", "Suggested value")])
        table.verticalHeader().hide()
        table.verticalHeader().setDefaultSectionSize(36)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setSelectionMode(QAbstractItemView.SingleSelection)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setAlternatingRowColors(True)
        table.setWordWrap(False)
        field_width = max(self.fontMetrics().horizontalAdvance(ui_label(name)) for name in LABELS.values())
        table.setColumnWidth(0, max(134, field_width + 38))
        for i in (1, 2):
            table.horizontalHeader().setSectionResizeMode(i, QHeaderView.Stretch)
        for row, (key, new) in enumerate(changes.items()):
            old = worker.form[key]
            check = QTableWidgetItem(ui_label(LABELS[key]))
            default = not (worker.ocr or worker.model) and not old.strip() and old == parent._baseline[key]
            check.setCheckState(Qt.Checked if default else Qt.Unchecked)
            table.setItem(row, 0, check)
            if key == "patent_type":
                old, new = ui_label(old), ui_label(new)
            table.setItem(row, 1, QTableWidgetItem(old or tr("（空）", "(empty)")))
            table.setItem(row, 2, QTableWidgetItem(new))
        layout.addWidget(table, 1)
        self.preview = QPlainTextEdit()
        self.preview.setReadOnly(True)
        self.preview.setMaximumHeight(112)
        layout.addWidget(self.preview)
        buttons = QDialogButtonBox(QDialogButtonBox.Cancel)
        buttons.button(QDialogButtonBox.Cancel).setText(tr("取消", "Cancel"))
        self.apply = buttons.addButton(tr("应用到表单", "Apply to form"), QDialogButtonBox.AcceptRole)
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
                tr("当前值    {0}\n\n建议值    {1}", "Current value    {0}\n\nSuggested value    {1}").format(self.table.item(row, 1).text(), self.table.item(row, 2).text())
            )

    def selected(self):
        return {key: value for row, (key, value) in enumerate(self.changes.items())
                if self.table.item(row, 0).checkState() == Qt.Checked}
