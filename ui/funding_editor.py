"""登记资助号。PDF 和索引的候选清单只修改草稿，保存后才写入文献库。"""
import sqlite3

from PySide6.QtCore import Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QFrame,
    QHBoxLayout,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from core.i18n import tr
from db.funding import parse_numbers, save_funding


def _label(text=""):
    label = QLabel(text)
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(True)
    label.setTextInteractionFlags(Qt.TextSelectableByMouse)
    return label


def _button(text, handler):
    button = QPushButton(text)
    button.setAutoDefault(False)
    button.clicked.connect(handler)
    return button


def _ordered(numbers):
    return "     ".join(f"{i}. {number}" for i, number in enumerate(numbers, 1))


class FundingEditor(QDialog):
    def __init__(self, parent, db, records, projects):
        super().__init__(parent)
        if not records or (len(records) > 1 and any(r.kind != "patent" for r in records)):
            raise ValueError(tr("请选择一篇论文或一项以上专利。", "Select one paper or one or more patents."))
        self.db = db
        self.paper = records[0].kind == "paper"
        self.batch = len(records) > 1
        self.records = [r for r in records if not r.numbers] if self.batch else records
        self.pending = sum(e.pending for e in records[0].evidence) if self.paper else 0
        self.setWindowTitle(tr("论文资助号", "Paper funding") if self.paper else
                            tr("登记专利资助号", "Register patent funding"))
        layout = QVBoxLayout(self)
        scroll = QScrollArea()
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidgetResizable(True)
        body = QWidget()
        scroll.setWidget(body)
        body.setAutoFillBackground(False)
        layout.addWidget(scroll, 1)
        form = QVBoxLayout(body)
        form.setContentsMargins(2, 2, 2, 2)
        form.setSpacing(8)
        if self.batch:
            count = len(self.records)
            skip = len(records) - count
            form.addWidget(_label(tr(
                f"将给 {count} 项专利登记相同的资助号，跳过已登记的 {skip} 项。已有登记可单独修改。",
                f"Apply the same funding to {count} patents. Skip {skip} registered patents. Edit those individually.")))
        else:
            title = _label(records[0].title)
            title.setToolTip(records[0].identifier)
            form.addWidget(title)
        original = records[0] if not self.batch else None
        self.legacy = QCheckBox(tr("早期专利可登记多个项目，用分号分隔",
                                   "Earlier patent · Allow multiple projects separated by semicolons"))
        if self.paper:
            form.addWidget(_label(tr(
                "按论文标注顺序填写资助号，可用分号、逗号或换行分隔。项目无需提前建档。",
                "Enter grant numbers in paper order, separated by commas, semicolons or line breaks. "
                "Projects do not need to be on file.")))
        else:
            form.addWidget(_label(tr("默认每项专利只登记一个资助号。项目无需提前建档。",
                                     "One grant number per patent by default. Projects do not need to be on file.")))
            self.legacy.setChecked(bool(original and original.mode == "legacy"))
            form.addWidget(self.legacy)
        self.numbers = QPlainTextEdit()
        self.numbers.setAccessibleName(tr("资助号", "Grant numbers"))
        self.numbers.setPlaceholderText(tr("输入资助号", "Enter grant numbers"))
        self.numbers.setTabChangesFocus(True)
        self.numbers.setFixedHeight(self.numbers.fontMetrics().height() * 3 + 24)
        if original:
            self.numbers.setPlainText("; ".join(original.numbers))
        form.addWidget(self.numbers)
        self.preview = _label()
        form.addWidget(self.preview)
        self.picker = QComboBox()
        self.picker.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.picker.setPlaceholderText(tr("从项目台账选填资助号…", "Fill from a project on file…"))
        for p in sorted(projects, key=lambda p: p.display_name.casefold()):
            if p.number:
                name = self.picker.fontMetrics().elidedText(p.display_name, Qt.ElideMiddle, 260)
                self.picker.addItem(f"{name}  ·  {p.number}", p.number)
                self.picker.setItemData(self.picker.count() - 1, p.name, Qt.ToolTipRole)
        self.picker.setCurrentIndex(-1)
        self.picker.activated.connect(self._pick)
        form.addWidget(self.picker)
        self.picker.setVisible(self.picker.count() > 0)
        self.empty = QCheckBox(tr("已确认无资助号", "Confirmed no grant numbers") if self.paper else
                               tr("取消此专利的资助登记", "Remove this patent’s funding registration"))
        self.empty.setChecked(bool(self.paper and original.mode == "manual" and not original.numbers))
        form.addWidget(self.empty)
        self.empty.setVisible(self.paper or bool(original and original.numbers))
        if self.paper and original.evidence:
            self._add_evidence(form, original)
        form.addStretch()
        self.error = _label()
        self.error.hide()
        layout.addWidget(self.error)
        buttons = QHBoxLayout()
        buttons.addStretch()
        buttons.addWidget(_button(tr("取消", "Cancel"), self.reject))
        self.save = _button(tr("保存", "Save"), self.accept)
        buttons.addWidget(self.save)
        layout.addLayout(buttons)
        QShortcut(QKeySequence.Save, self, self.accept)
        self.numbers.textChanged.connect(self._refresh)
        self.legacy.toggled.connect(self._refresh)
        self.empty.toggled.connect(self._refresh)
        self._refresh()
        screen = self.screen().availableGeometry()
        height = 600 if self.paper and original.evidence else 350
        self.resize(min(660, screen.width() - 32), min(height, screen.height() - 64))

    def _pick(self, index):
        number = self.picker.itemData(index)
        self.picker.setCurrentIndex(-1)
        if self.paper or self.legacy.isChecked():
            self.numbers.appendPlainText(number)
        else:
            self.numbers.setPlainText(number)

    def _add_evidence(self, form, original):
        if self.pending:
            saved = _ordered(original.numbers)
            if not saved:
                saved = tr("已确认无资助号", "Confirmed none") if original.mode else tr("未登记", "Unregistered")
            form.addWidget(_label(tr(
                f"原登记  {saved}\n有 {self.pending} 份依据与登记不同。保存后这些差异将标为已核对。",
                f"Saved  {saved}\nSources differing from this record · {self.pending}. Saving marks all as reviewed.")))
        row = QHBoxLayout()
        self.sources = QComboBox()
        self.sources.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        for i, evidence in enumerate(original.evidence):
            name = "PDF" if evidence.source == "pdf" else "Crossref"
            if i == 0:
                name += tr(" · 最近检查", " · Last checked")
            if evidence.pending:
                name += tr(" · 待核对", " · Needs review")
            if evidence.filename:
                name += " · " + self.sources.fontMetrics().elidedText(evidence.filename, Qt.ElideMiddle, 170)
            self.sources.addItem(f"{i + 1}  {name}")
            self.sources.setItemData(i, evidence.filename, Qt.ToolTipRole)
        row.addWidget(self.sources, 1)
        self.use = _button(tr("填入上方", "Use list"), self._use_list)
        row.addWidget(self.use)
        form.addLayout(row)
        self.detected = _label()
        form.addWidget(self.detected)
        self.excerpts = QPlainTextEdit()
        self.excerpts.setReadOnly(True)
        self.excerpts.setFixedHeight(self.excerpts.fontMetrics().height() * 4 + 24)
        form.addWidget(self.excerpts)
        self.order = QCheckBox(tr("已核实 Crossref 列表顺序与原文一致", "I verified that the Crossref order matches the paper"))
        self.order.toggled.connect(self.use.setEnabled)
        form.addWidget(self.order)
        index = next((i for i, e in enumerate(original.evidence) if e.pending), 0)
        self.sources.setCurrentIndex(index)
        self.sources.currentIndexChanged.connect(self._source_changed)
        self._source_changed(index)

    def _source_changed(self, index):
        evidence = self.records[0].evidence[index]
        self.sources.setToolTip(evidence.filename)
        pdf = evidence.source == "pdf"
        self.order.setChecked(False)
        self.order.setVisible(not pdf and bool(evidence.hits))
        self.use.setEnabled(pdf and bool(evidence.hits))
        numbers = [hit.number for hit in evidence.hits]
        text = _ordered(numbers) if pdf else "   ·   ".join(numbers)
        self.detected.setText(text or tr("未提取到资助号，已有登记保留。", "No grant numbers found. Saved entries are kept."))
        lines = []
        for hit in evidence.hits:
            page = tr(f"第 {hit.page} 页", f"Page {hit.page}") if pdf else hit.number
            lines.append(f"{page}   {hit.excerpt}")
        self.excerpts.setPlainText("\n\n".join(dict.fromkeys(lines)))

    def _use_list(self):
        evidence = self.records[0].evidence[self.sources.currentIndex()]
        self.empty.setChecked(False)
        self.numbers.setPlainText("; ".join(h.number for h in evidence.hits))

    def _refresh(self):
        empty = self.empty.isChecked()
        self.numbers.setEnabled(not empty)
        self.picker.setEnabled(not empty)
        self.legacy.setEnabled(not empty)
        self.error.hide()
        try:
            numbers = () if empty else parse_numbers(self.numbers.toPlainText())
        except ValueError as exc:
            self.preview.setText(str(exc))
            self.preview.show()
            self.save.setEnabled(False)
            return
        single = not self.paper and not self.legacy.isChecked()
        too_many = single and len(numbers) > 1
        if too_many:
            text = tr("请只填写一个资助号。", "Enter one grant number.")
        elif self.paper and numbers:
            text = tr("资助位次  ", "Grant order  ") + _ordered(numbers)
        else:
            text = ""
        self.preview.setText(text)
        self.preview.setVisible(bool(text))
        keep = self.pending and self.records[0].mode and numbers == self.records[0].numbers
        self.save.setText(tr("保留当前登记", "Keep current") if keep else tr("保存", "Save"))
        self.save.setEnabled(bool(self.records) and not too_many and (empty or bool(numbers)))

    def accept(self):
        if not self.save.isEnabled():
            return
        try:
            if getattr(self.parentWidget(), "db", self.db) is not self.db:
                raise ValueError(tr("文献库已切换，请重新打开。", "The library changed. Reopen the editor."))
            numbers = () if self.empty.isChecked() else parse_numbers(self.numbers.toPlainText())
            save_funding(self.db, self.records, numbers, legacy=self.legacy.isChecked() and bool(numbers))
        except ValueError as exc:
            self.error.setText(str(exc))
        except (OSError, sqlite3.Error):
            self.error.setText(tr("无法保存，请检查文献库是否可写。", "Could not save. Check library permissions."))
        else:
            super().accept()
            return
        self.error.show()
