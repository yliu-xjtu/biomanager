"""只汇总本次导入仍有疑点的条目。查看与写入均使用本批候选，不再调用识别服务。"""
import sqlite3
from pathlib import Path

import fitz
from PySide6.QtCore import Qt
from PySide6.QtGui import QImage, QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPlainTextEdit,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from core.i18n import label as ui_label, tr
from core.attachments import _file_state
from core.metadata import LABELS as PAPER_LABELS
from core.paths import attachment_path
from core.scanner import compute_sha256
from ui.metadata_dialog import _button, _label
from ui.paper_files_dialog import _Busy
from ui.patent_review import LABELS as PATENT_LABELS
from ui.patent_review import _differences, _names


def _page_image(db, item):
    path = attachment_path(Path(db.db_path).absolute().parent, item.path)
    if not path or not path.is_file() or not item.digest:
        raise ValueError(tr("原件不可用，请先检查附件。", "Original unavailable. Check the attachment first."))
    state = _file_state(path)
    if compute_sha256(path) != item.digest:
        raise ValueError(tr("原件已变更，请重新识别。", "Original changed. Run recognition again."))
    with fitz.open(path) as doc:
        page = doc[0]
        scale = 2600 / max(page.rect.width, page.rect.height, 1)
        pix = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False, annots=False)
        image = QImage(pix.samples_mv, pix.width, pix.height, pix.stride, QImage.Format_RGB888).copy()
    if state != _file_state(path) or image.isNull():
        raise ValueError(tr("无法核实原件，请重新识别。", "Could not verify the original. Run recognition again."))
    return image


def _import_reasons(item):
    messages = []
    for reason in item.reasons:
        if reason.startswith("以下字段需核对原文："):
            fields = reason.split("：", 1)[1].split("、")
            reason = tr("以下字段需核对原文：", "Check against the original: ") + tr("、", ", ").join(
                ui_label(field) for field in fields
            )
        messages.append(ui_label(reason))
    return tr("、", " · ").join(messages)


class _PageDialog(QDialog):
    """在同一窗口内放大首页并对照候选，确认时仅勾选，不写入。"""

    def __init__(self, parent, image, comparison, can_select, patent):
        super().__init__(parent)
        self.setWindowTitle(tr("对照证书", "Check certificate") if patent else tr("对照论文", "Check paper"))
        area = self.screen().availableGeometry()
        self.resize(min(area.width() - 32, 850), min(area.height() - 64, 790))
        layout = QVBoxLayout(self)
        self.scroll = QScrollArea()
        self.page = QLabel()
        self.page.setPixmap(QPixmap.fromImage(image))
        self.page.setScaledContents(True)
        self.scroll.setWidget(self.page)
        self.center = .35 if patent else .18
        layout.addWidget(self.scroll, 1)
        details = QPlainTextEdit()
        details.setReadOnly(True)
        details.setMaximumHeight(96)
        details.setPlainText(comparison)
        layout.addWidget(details)
        controls = QHBoxLayout()
        self.zoom = QComboBox()
        self.zoom.addItems([tr("适合宽度", "Fit width"), "150%", "200%"])
        self.zoom.currentIndexChanged.connect(lambda: self._zoom())
        controls.addWidget(self.zoom)
        controls.addStretch()
        controls.addWidget(_button(tr("返回", "Back"), self.reject))
        if can_select:
            controls.addWidget(_button(tr("勾选此项", "Use this value"), self.accept))
        layout.addLayout(controls)

    def showEvent(self, event):
        super().showEvent(event)
        self._zoom(initial=True)

    def _zoom(self, *, initial=False):
        view = self.scroll.viewport().size()
        x, y = self.scroll.horizontalScrollBar(), self.scroll.verticalScrollBar()
        cx = (x.value() + view.width() / 2) / self.page.width() if x.maximum() else .5
        cy = self.center if initial or not y.maximum() else (y.value() + view.height() / 2) / self.page.height()
        width = round(view.width() * (1 + self.zoom.currentIndex() * .5))
        self.page.resize(width, width * self.page.pixmap().height() // self.page.pixmap().width())
        x.setValue(round(cx * width - view.width() / 2))
        y.setValue(round(cy * self.page.height() - view.height() / 2))


class ImportReviewDialog(QDialog):
    """一行一个候选，按原记录分组提交。无候选也可跳到详情核对。"""

    def __init__(self, parent, db, items, summary):
        super().__init__(parent)
        self.db, self.items = db, list(items)
        self.review_item = None
        self.updated = set()
        self.backup = None
        self.rows = [(i, key) for i, item in enumerate(self.items) for key in (item.offers or [None])]
        self.setWindowTitle(tr("导入完成 · {0} 条待核对", "Import complete · Items to review: {0}").format(len(self.items)))
        area = self.screen().availableGeometry()
        self.resize(min(area.width() - 32, 970), min(area.height() - 64, 605))
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        heading = _label(summary)
        heading.setStyleSheet("font-weight: bold;")
        layout.addWidget(heading)
        layout.addWidget(_label(tr("仅列出有疑点的记录。勾选后可一次写入，未勾选的字段保持原值。", "Only uncertain items are listed. Apply selected fields together. Unselected values stay unchanged.")))
        self.table = QTableWidget(len(self.rows), 4)
        self.table.setHorizontalHeaderLabels([tr("采用字段", "Use field"), tr("论文或专利", "Paper or patent"), tr("当前值", "Current value"), tr("候选值", "Candidate")])
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(36)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.setAlternatingRowColors(True)
        fields = (*PAPER_LABELS.values(), *PATENT_LABELS.values())
        field_width = max(self.fontMetrics().horizontalAdvance(ui_label(name)) for name in fields)
        self.table.setColumnWidth(0, max(120, field_width + 38))
        for col in range(1, 4):
            self.table.horizontalHeader().setSectionResizeMode(col, QHeaderView.Stretch)
        for row, (index, key) in enumerate(self.rows):
            item = self.items[index]
            paper = item.kind == "paper"
            labels = PAPER_LABELS if paper else PATENT_LABELS
            check = QTableWidgetItem(ui_label(labels.get(key, key)) if key else tr("需核对", "Needs review"))
            if key:
                check.setCheckState(Qt.Unchecked)
            else:
                check.setFlags(check.flags() & ~Qt.ItemIsUserCheckable)
            self.table.setItem(row, 0, check)
            title = (tr("论文", "Paper") if paper else tr("专利", "Patent")) + f" #{item.record['id']}  " + (item.record.get("title") or item.path)
            self.table.setItem(row, 1, QTableWidgetItem(title))
            old = str(item.record.get(key) or tr("（空）", "(empty)")) if key else "—"
            new = str(item.offers[key]) if key else tr("无可靠候选", "No reliable candidates")
            self.table.setItem(row, 2, QTableWidgetItem(old))
            self.table.setItem(row, 3, QTableWidgetItem(new))
        self.table.itemChanged.connect(self._count)
        self.table.currentCellChanged.connect(self._display)
        layout.addWidget(self.table, 1)
        self.details = QPlainTextEdit()
        self.details.setReadOnly(True)
        self.details.setAccessibleName(tr("核对原因和完整字段", "Reason and complete fields"))
        self.details.setMaximumHeight(134)
        layout.addWidget(self.details)
        self.status = _label()
        layout.addWidget(self.status)
        footer = QHBoxLayout()
        self.preview = _button(tr("放大首页", "Enlarge first page"), self._preview)
        self.review = _button(tr("打开详情", "Open details"), self._review)
        self.apply_button = _button(tr("备份并写入", "Back up and save"), self._apply)
        footer.addWidget(self.preview)
        footer.addWidget(self.review)
        footer.addStretch()
        footer.addWidget(_button(tr("关闭", "Close"), self.reject))
        footer.addWidget(self.apply_button)
        layout.addLayout(footer)
        self.table.setCurrentCell(0, 0)
        self._count()

    def _display(self):
        row = self.table.currentRow()
        if row < 0:
            return
        index, key = self.rows[row]
        item = self.items[index]
        lines = [self.table.item(row, 1).text(), _import_reasons(item)]
        if key:
            lines.append(self._comparison(row))
        self.details.setPlainText("\n".join(lines))

    def _comparison(self, row):
        index, key = self.rows[row]
        old, new = self.table.item(row, 2).text(), self.table.item(row, 3).text()
        label = tr("写入前", "Before changes") if self.updated else tr("当前值", "Current value")
        text = tr("{0}　{1}\n候选值　{2}", "{0}  {1}\nCandidate  {2}").format(label, old, new)
        if key == "inventors" and self.items[index].record.get(key):
            changes = tr("，", ", ").join(_differences(_names(old), _names(new)))
            if changes:
                text += tr("\n名单差异　{0}", "\nList differences  {0}").format(changes)
        return text

    def _selected(self):
        groups = {}
        for row, (index, key) in enumerate(self.rows):
            if key and self.table.item(row, 0).checkState() == Qt.Checked:
                groups.setdefault(index, {})[key] = self.items[index].offers[key]
        return [(self.items[i], fields) for i, fields in groups.items()]

    def _count(self):
        count = sum(len(fields) for _, fields in self._selected())
        self.apply_button.setEnabled(bool(count and not self.updated))
        self.preview.setEnabled(bool(self.rows))
        self.review.setEnabled(bool(self.rows and (not count or self.updated)))
        if not self.updated:
            self.status.setText(tr("已选 {0} 项。请先写入或取消勾选，再打开详情。", "Fields selected: {0}. Save or deselect them before opening details.").format(count) if count else
                                tr("关闭后保留已导入的记录，可在详情中继续核对。", "Imported records are kept when you close this window. Continue reviewing in details."))

    def _preview(self):
        row = self.table.currentRow()
        if row < 0:
            return
        index, key = self.rows[row]
        item = self.items[index]
        try:
            image = _Busy(self).run(tr("正在核对并读取首页…", "Checking and loading first page…"), lambda: _page_image(self.db, item))
        except (OSError, RuntimeError, ValueError, IndexError, fitz.mupdf.FzErrorBase):
            backup = tr("  备份位于 {0}", "  Backup: {0}").format(self.backup) if self.backup else ""
            self.status.setText(tr("无法预览首页，请核对附件是否已移动或有改动。", "Could not preview the first page. Check whether the file moved or changed.") + backup)
            return
        check = self.table.item(row, 0)
        can_select = bool(key and not self.updated and check.checkState() != Qt.Checked)
        page = _PageDialog(self, image, self._comparison(row) if key else _import_reasons(item),
                           can_select, item.kind == "patent")
        try:
            if page.exec() == QDialog.Accepted and can_select:
                check.setCheckState(Qt.Checked)
        finally:
            page.deleteLater()

    def _review(self):
        row = self.table.currentRow()
        if row >= 0 and self.review.isEnabled():
            self.review_item = self.items[self.rows[row][0]]
            self.accept()

    def _apply(self):
        from core.import_services import apply_pending

        selected = self._selected()
        if not selected or self.updated:
            return
        try:
            self.backup = _Busy(self).run(tr("正在复核附件并备份、写入选中的字段…", "Checking files, creating a backup and saving selected fields…"),
                                          lambda: apply_pending(self.db, selected))
        except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
            self.status.setText(str(exc) if isinstance(exc, ValueError) else tr("未写入，请检查附件和备份目录后重试。", "Changes not saved. Check the files and backup folder before retrying."))
            return
        self.updated = {(item.kind, item.record["id"]) for item, _ in selected}
        self.status.setText(tr("已写入 {0} 条记录，备份位于 {1}", "Records saved: {0}. Backup: {1}").format(len(self.updated), self.backup))
        self.table.blockSignals(True)
        self.table.horizontalHeaderItem(2).setText(tr("写入前", "Before changes"))
        for row in range(self.table.rowCount()):
            cell = self.table.item(row, 0)
            cell.setFlags(cell.flags() & ~Qt.ItemIsUserCheckable)
        self.table.blockSignals(False)
        self._display()
        self._count()
