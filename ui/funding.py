"""按项目号查成果、核对论文版本差异、登记专利归属。"""
import sqlite3

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QCompleter,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from core.doi import valid_doi
from core.funding_report import (
    candidates,
    export_funding,
    position_label,
    registered,
    report_date,
    resolve_query,
    select_records,
)
from core.i18n import tr
from db.funding import funding_records, number_key
from db.projects import ProjectStore
from ui.funding_editor import FundingEditor
from ui.funding_review import FundingProgress
from ui.paper_files_dialog import _Busy
from ui.reference_export import safe_target

_ERRORS = (OSError, ValueError, sqlite3.Error, RuntimeError)


def projects_for_lookup(db):
    try:
        return ProjectStore(db).snapshot()[0]
    except _ERRORS:
        return []  # 台账不可用时仍允许独立输入完整编号。


def edit_funding(parent, db, records, projects):
    if not records:
        return False
    dialog = FundingEditor(parent, db, records, projects)
    try:
        return dialog.exec() == QDialog.Accepted
    finally:
        dialog.deleteLater()


def _combo(layout, pairs):
    widget = QComboBox()
    for name, data in pairs:
        widget.addItem(name, data)
    layout.addWidget(widget)
    return widget


def _button(layout, title, action):
    widget = QPushButton(title)
    widget.setAutoDefault(False)
    widget.clicked.connect(action)
    layout.addWidget(widget)
    return widget


def _state(record, query):
    if query and not record.position(query):
        return tr("仅候选", "Candidate only")
    if record.pending:
        return tr("待核对", "Review")
    if record.mode == "manual" and not record.numbers:
        return tr("已确认无编号", "No numbers confirmed")
    if record.mode:
        return {"manual": tr("已核实", "Verified"), "pdf": "PDF", "single": tr("已登记", "Registered"),
                "legacy": tr("历史专利", "Historical")}[record.mode]
    if record.kind == "patent":
        return tr("未登记", "Unregistered")
    return tr("未检出", "No match") if record.evidence else tr("未检查", "Unchecked")


class FundingDialog(QDialog):
    def __init__(self, parent, db, number=""):
        super().__init__(parent)
        self.db = db
        self.setWindowTitle(tr("项目资助与成果", "Funding and research outputs"))
        screen = self.screen().availableGeometry()
        self.resize(min(1020, screen.width() - 32), min(600, screen.height() - 64))
        box = QVBoxLayout(self)
        bar = QHBoxLayout()
        self.search = QLineEdit(number)
        self.search.setPlaceholderText(tr("输入完整项目号、项目简称或全称", "Exact grant number, project name or short name"))
        self.search.setClearButtonEnabled(True)
        bar.addWidget(self.search, 1)
        self.kind = _combo(bar, [(tr("所有成果", "All outputs"), ""), (tr("论文", "Papers"), "paper"),
                                 (tr("专利", "Patents"), "patent")])
        self.year = _combo(bar, [(tr("全部年份", "All years"), "")])
        self.basis = _combo(bar, [(tr("专利按授权年", "Patents by grant year"), False),
                                  (tr("专利按申请年", "Patents by filing year"), True)])
        self.state = _combo(bar, [(tr("全部状态", "Any status"), ""), (tr("已登记编号", "Registered numbers"), "registered"),
                                  (tr("待核对", "Needs review"), "pending"), (tr("未登记", "Unregistered"), "missing")])
        box.addLayout(bar)
        summary = QHBoxLayout()
        self.count = QLabel()
        self.count.setTextFormat(Qt.PlainText)
        self.count.setWordWrap(True)
        summary.addWidget(self.count, 1)
        self.order = _combo(summary, [(tr("资助位次优先", "Funding position first"), "position"),
                                      (tr("年份从新到旧", "Newest first"), "year")])
        box.addLayout(summary)
        self.table = QTableWidget(0, 6)
        self.table.setHorizontalHeaderLabels([
            tr("类型", "Type"), tr("年份", "Year"), tr("成果名称", "Title"),
            tr("资助号", "Grant numbers"), tr("位次", "Position"), tr("状态", "Status")])
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setWordWrap(False)
        self.table.verticalHeader().hide()
        header = self.table.horizontalHeader()
        for column in (0, 1, 4, 5):
            header.setSectionResizeMode(column, QHeaderView.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.Stretch)
        self.table.setColumnWidth(3, 260)
        box.addWidget(self.table, 1)
        self.hint = QLabel(tr("双击编辑。位次按论文所列的全部资助号计算。仅候选的匹配不计入统计和导出。",
                              "Double-click to edit. Position counts all grant numbers on the paper. "
                              "Candidate-only matches are excluded from counts and exports."))
        self.hint.setWordWrap(True)
        box.addWidget(self.hint)
        self.notice = QLabel()
        self.notice.setTextFormat(Qt.PlainText)
        self.notice.setWordWrap(True)
        box.addWidget(self.notice)
        actions = QHBoxLayout()
        self.local = _button(actions, tr("补查本地 PDF", "Check local PDFs"), lambda: self._check(False))
        self.online = _button(actions, tr("用 DOI 查漏…", "Check via DOI…"), lambda: self._check(True))
        actions.addStretch()
        self.edit = _button(actions, tr("编辑资助号…", "Edit funding…"), self._edit)
        self.export = _button(actions, tr("导出 Excel…", "Export Excel…"), self._export)
        _button(actions, tr("关闭", "Close"), self.accept)
        box.addLayout(actions)
        self.rows = []
        self._load()
        self.table.itemSelectionChanged.connect(self._actions)
        self.table.cellDoubleClicked.connect(lambda row, _: self._edit_rows([self.rows[row]]))
        self.search.textChanged.connect(self._filter)
        for widget in (self.kind, self.year, self.state, self.basis, self.order):
            widget.currentIndexChanged.connect(self._filter)

    def _load(self):
        self.records = funding_records(self.db)
        self.projects = projects_for_lookup(self.db)
        options = {n for r in self.records for n in (*r.numbers, *candidates(r))}
        options.update(n for p in self.projects if p.number for n in (p.name, p.short_name, p.number) if n)
        completer = QCompleter(sorted(options, key=str.casefold), self.search)
        completer.setFilterMode(Qt.MatchContains)
        completer.setCaseSensitivity(Qt.CaseInsensitive)
        self.search.setCompleter(completer)
        years = {y for r in self.records for y in (r.year, r.application_year) if y}
        self.year.blockSignals(True)
        selected = self.year.currentData()
        self.year.clear()
        self.year.addItem(tr("全部年份", "All years"), "")
        for year in sorted(years, reverse=True):
            self.year.addItem(year, year)
        self.year.addItem(tr("年份未填", "Year missing"), "?")
        self.year.setCurrentIndex(max(0, self.year.findData(selected)))
        self.year.blockSignals(False)
        self._filter()

    def _filter(self):
        self.query = resolve_query(self.search.text(), self.projects)
        self.by_application = self.basis.currentData()
        self.rows = select_records(self.records, self.query, self.kind.currentData(), self.year.currentData(),
                                   self.state.currentData(), self.by_application, self.order.currentData())
        self.table.clearSelection()
        self.table.setRowCount(len(self.rows))
        self.table.setColumnHidden(4, not self.query or self.kind.currentData() == "patent")
        for i, record in enumerate(self.rows):
            paper = record.kind == "paper"
            numbers = "；".join(record.numbers)
            proposed = "；".join(candidates(record))
            if proposed and (not numbers or self.query and not record.position(self.query)):
                numbers = tr("候选  ", "Candidate  ") + proposed
            values = (tr("论文", "Paper") if paper else tr("专利", "Patent"),
                      report_date(record, self.by_application), record.title, numbers,
                      position_label(record, self.query), _state(record, self.query))
            for col, value in enumerate(values):
                item = QTableWidgetItem(value or "—")
                if col == 2:
                    item.setToolTip(f"{record.title}\n{record.identifier}")
                if col == 3:
                    tip = "；".join(record.numbers)
                    if proposed:
                        tip += tr(f"\n待核对  {proposed}", f"\nReview  {proposed}")
                    item.setToolTip(tip.strip())
                self.table.setItem(i, col, item)
        known = registered(self.rows, self.query)
        papers = sum(r.kind == "paper" for r in known)
        patents = len(known) - papers
        pending = sum(r.pending for r in self.rows)
        name = [p.display_name for p in self.projects if self.query and number_key(p.number) == number_key(self.query)]
        prefix = (f"{name[0]} · " if len(name) == 1 else "") + (f"{self.query}    " if self.query else "")
        if len(name) > 1:
            prefix += tr("台账有同号项目，按编号合计    ", "Shared number · combined    ")
        self.count.setText(prefix + tr(
            f"共 {len(self.rows)} 项    已登记论文 {papers} 篇、专利 {patents} 件    待核对 {pending} 项",
            f"{len(self.rows)} listed    Registered papers {papers} · patents {patents}    Review {pending}"))
        self.export.setEnabled(bool(known))
        self._actions()

    def _selected(self):
        return [self.rows[i.row()] for i in self.table.selectionModel().selectedRows()]

    def _actions(self):
        selected = self._selected()
        self.edit.setEnabled(len(selected) == 1 or (bool(selected) and all(r.kind == "patent" for r in selected)))
        papers = [r for r in selected or self.rows if r.kind == "paper"]
        self.local.setText(tr("补查所选 PDF", "Check selected PDFs") if selected else
                           tr("补查全库 PDF", "Check library PDFs"))
        self.local.setEnabled(bool(papers) if selected else any(r.kind == "paper" for r in self.records))
        self.online.setEnabled(any(valid_doi(r.identifier) for r in papers))
        note = tr("处理选中的论文", "Selected papers") if selected else tr("处理当前列表中的论文", "Papers in this list")
        self.online.setToolTip(note)
        self.local.setToolTip(note if selected else tr("检查全库尚未提取资助号的 PDF，保留已登记的编号。",
                                                       "Scan unchecked PDFs across the library. Saved numbers are kept."))

    def _edit(self):
        self._edit_rows(self._selected())

    def _edit_rows(self, records):
        if edit_funding(self, self.db, records, self.projects):
            self._reload(tr("已保存资助信息。", "Funding saved."))

    def _reload(self, message):
        try:
            self._load()
            self.notice.setText(message)
        except _ERRORS:
            QMessageBox.warning(self, self.windowTitle(), tr("文献库已变更，请重新打开。", "Library changed. Reopen the dialog."))
            self.reject()

    def _check(self, online):
        scope = self._selected() or (self.rows if online else self.records)
        rows = [r for r in scope if r.kind == "paper"]
        if online:
            rows = [r for r in rows if valid_doi(r.identifier)]
            if QMessageBox.question(self, "Crossref", tr(
                    f"本次只向 Crossref 发送 {len(rows)} 篇论文的 DOI 查资助号。差异仅供核对。继续吗？",
                    f"Send only the {len(rows)} DOIs to Crossref to check grant numbers? Changes are suggestions only."),
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
                return
        if rows:
            self._reload(FundingProgress(self, self.db, rows, online).run())

    def _export(self):
        name, _ = QFileDialog.getSaveFileName(self, tr("导出已登记成果", "Export registered outputs"),
                                              tr("项目资助成果.xlsx", "Funded outputs.xlsx"), "Excel (*.xlsx)")
        if not name:
            return
        try:
            path = safe_target(self.db, name, ".xlsx")
            _Busy(self).run(tr("导出中…", "Exporting…"), lambda: export_funding(
                self.db, path, self.rows, self.query, self.projects, self.by_application))
            self.notice.setText(tr(f"已导出到 {path}", f"Exported to {path}"))
        except _ERRORS as exc:
            self.notice.setText(tr(f"导出失败  {exc}", f"Export failed  {exc}"))
