"""本次核对始终以当前筛选范围为限，已核实的论文仅在手动勾选时参与。"""
import sqlite3

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from core.i18n import label as ui_label, tr
from core.llm_parser import load_settings
from core.model_review import LIMIT, configuration
from core.names import display_authors
from core.smart_review import SmartOptions, issues
from db.paper_review import set_reviewed
from ui.list_filter import _version
from ui.metadata_dialog import _button, _label

_MODES = {
    "smart": ("智能识别", "Smart recognition"),
    "pdf": ("只从 PDF 提取", "Extract from PDF only"),
    "online": ("只联网查题录", "Online metadata only"),
    "model": ("只用大模型核对", "AI review only"),
}


class SmartReviewDialog(QDialog):
    def __init__(self, parent, papers, reasons, selected, dirty=None):
        super().__init__(parent)
        self.setWindowTitle(tr("题录核对 · 选择论文", "Review metadata · Select papers"))
        screen = self.screen().availableGeometry()
        self.resize(min(1020, screen.width() - 32), min(630, screen.height() - 64))
        self.db = parent.db
        self._version = parent._list_filter.version
        self._author_style = getattr(parent.paper_model, "author_style", "original")
        self.review_changed = False
        self._papers = list(papers)
        ids = {p["id"] for p in papers}
        self._reviewed = parent._list_filter.reviewed & ids
        self._reasons = {pid: why for pid, why in reasons.items() if pid in ids}
        self._dirty = dirty
        self._selected = selected & ids
        self.rows = []
        self.config = configuration(load_settings())
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)
        choices = QHBoxLayout()
        choices.addWidget(QLabel(tr("核对方式", "Method")))
        self.method = QComboBox()
        for key, name in _MODES.items():
            self.method.addItem(tr(*name), key)
        choices.addWidget(self.method)
        choices.addSpacing(12)
        choices.addWidget(QLabel(tr("选择范围", "Scope")))
        self.scope = QComboBox()
        choices.addWidget(self.scope)
        choices.addStretch()
        self.hint = _label()
        layout.addLayout(choices)
        layout.addWidget(self.hint)
        actions = QHBoxLayout()
        actions.addWidget(_button(tr("全部勾选", "Select all"), lambda: self._select(None)))
        actions.addWidget(_button(tr("清空", "Clear"), lambda: self._select(set())))
        if self._selected:
            actions.addWidget(_button(tr("仅勾选列表选中项", "Select highlighted papers only"), self._choose_selected))
        actions.addStretch()
        self.summary = QLabel()
        actions.addWidget(self.summary)
        layout.addLayout(actions)
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels([tr("核对 · 论文标题", "Review · Paper title"), tr("当前作者", "Current authors"), tr("检查原因", "Reason for review"), tr("提醒设置", "Reminders")])
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(38)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.setColumnWidth(1, 168)
        self.table.setColumnWidth(3, self.fontMetrics().horizontalAdvance(tr("已核实，不再提醒", "Verified, stop reminders")) + 46)
        for col in (0, 2):
            self.table.horizontalHeader().setSectionResizeMode(col, QHeaderView.Stretch)
        layout.addWidget(self.table, 1)
        self.reread = QCheckBox(tr("署名仍不完整时，尝试本地 OCR 复读首页（耗时较长）", "Try local OCR on page one if authors are still incomplete (slower)"))
        self.reread.setChecked(True)
        self.online = QCheckBox(tr("联网核对公开题录 · 仅将 DOI 或题名发送给 Crossref 和 OpenAlex", "Check public metadata · Send only DOIs or titles to Crossref and OpenAlex"))
        self.model = QCheckBox(tr("疑点仍未解决时，调用大模型核对首页文字", "Ask AI to review first-page text if questions remain"))
        self.model.setEnabled(bool(self.config))
        for option in (self.reread, self.online, self.model):
            layout.addWidget(option)
        if self.config:
            info = (tr("{0} · {1}，每篇最多发送首页前 {2} 个字符，可能包含姓名、邮箱和摘要，服务可能计费。", "{0} · {1}. Up to {2} characters from page one per paper, possibly including names, emails and abstracts. Charges may apply.").format(self.config['llm_model'], self.config['host'], LIMIT))
        else:
            info = tr("如需使用 DeepSeek，请先在“设置 → 扫描设置”中启用并配置大模型。", "To use DeepSeek, enable and configure AI in Settings → Scan settings first.")
        self.model_info = _label(info)
        layout.addWidget(self.model_info)
        buttons = QHBoxLayout()
        self.privacy = _label(tr("联网选择仅本次有效。不会上传 PDF 或图片。", "Online options apply to this check only. No PDFs or images will be uploaded."))
        buttons.addWidget(self.privacy, 1)
        buttons.addWidget(_button(tr("关闭", "Close"), self.reject))
        self.start = QPushButton()
        self.start.setAutoDefault(False)
        self.start.clicked.connect(self.accept)
        buttons.addWidget(self.start)
        layout.addLayout(buttons)
        self.table.itemChanged.connect(self._update)
        self.online.toggled.connect(self._update)
        self.model.toggled.connect(self._update)
        self.method.currentIndexChanged.connect(self._change_method)
        self.scope.currentIndexChanged.connect(self._change_scope)
        initial = "pending" if self._reasons and self._selected <= self._reasons.keys() else "all"
        if self._selected and self._selected <= self._reviewed:
            initial = "reviewed"
        self._set_scope(initial)
        self._select((self._selected or self._reasons.keys()) - self._reviewed)
        self._change_method()

    @property
    def mode(self):
        return self.method.currentData()

    def _change_method(self):
        for control in (self.reread, self.online, self.model, self.model_info, self.privacy):
            control.setVisible(self.mode == "smart")
        self._update()

    def _set_scope(self, scope):
        with QSignalBlocker(self.scope):
            self.scope.clear()
            self.scope.addItem(tr("建议核对 ({0})", "Suggested ({0})").format(len(self._reasons)), "pending")
            self.scope.addItem(tr("已核实 ({0})", "Verified ({0})").format(len(self._reviewed)), "reviewed")
            self.scope.addItem(tr("全部论文 ({0})", "All papers ({0})").format(len(self._papers)), "all")
            self.scope.setCurrentIndex(self.scope.findData(scope))
        self._change_scope()

    def _change_scope(self):
        scope = self.scope.currentData()
        ids = {"pending": self._reasons, "reviewed": self._reviewed}.get(scope)
        self.rows = [p for p in self._papers if ids is None or p["id"] in ids]
        with QSignalBlocker(self.table):
            self.table.setRowCount(0)
            self.table.setRowCount(len(self.rows))
            for index, paper in enumerate(self.rows):
                self._fill_row(index, paper)
        self._update()

    def _fill_row(self, index, paper):
        pid = paper["id"]
        reviewed = pid in self._reviewed
        why = self._reasons.get(pid, {})
        full_reason = tr("、", ", ").join(ui_label(value) for value in why.values()) or (tr("已核实，不再提醒", "Verified, stop reminders") if reviewed else tr("未发现明显疑点", "No apparent issues"))
        reason = full_reason
        if len(why) > 1:
            short = {"authors": tr("作者", "Authors"), "title": tr("题名", "Title"), "year": tr("年份", "Year"), "venue": tr("期刊或会议", "Journal or conference")}
            reason = tr("、", ", ").join(short[key] for key in why) + tr("需核对", " · Needs review")
        if pid == self._dirty:
            reason = tr("请先保存修改 · ", "Save changes first · ") + reason
        for col, key in enumerate(("title", "authors", None)):
            value = str(paper.get(key) or "—") if key else reason
            if key == "authors":
                value = display_authors(value, self._author_style)
            item = QTableWidgetItem(value)
            item.setToolTip(value if key else full_reason)
            if col == 0:
                item.setCheckState(Qt.Unchecked)
                if pid == self._dirty:
                    item.setFlags(Qt.NoItemFlags)
            self.table.setItem(index, col, item)
        if reviewed or why:
            button = _button(tr("恢复提醒", "Restore reminders") if reviewed else tr("已核实，不再提醒", "Verified, stop reminders"), lambda: self._toggle_review(paper))
            button.setEnabled(pid != self._dirty)
            button.setToolTip(tr("立即保存。更改关键题录或关联附件后会重新判断。", "Saved immediately. Key metadata or file changes trigger a new check."))
            self.table.setCellWidget(index, 3, button)

    def _toggle_review(self, paper):
        pid = paper["id"]
        mark = pid not in self._reviewed
        try:
            if _version(self.db) != self._version:
                raise ValueError(tr("文献库已变化，请刷新后重试。", "Library changed. Refresh and try again."))
            set_reviewed(self.db, paper, mark)
        except (OSError, ValueError, sqlite3.Error) as exc:
            QMessageBox.warning(self, tr("提醒设置未保存", "Reminders not saved"), str(exc))
            return
        self.review_changed = True
        self._version = _version(self.db)
        keep = {p["id"] for p in self.papers} - {pid}
        scope = self.scope.currentData()
        if mark:
            self._reviewed.add(pid)
            self._reasons.pop(pid, None)
            if scope == "pending" and not self._reasons:
                scope = "reviewed"
        else:
            self._reviewed.remove(pid)
            if why := issues(paper):
                self._reasons[pid] = why
            if scope == "reviewed" and not self._reviewed:
                scope = "pending" if self._reasons else "all"
        self._set_scope(scope)
        self._select(keep)

    def _choose_selected(self):
        if self._selected - {p["id"] for p in self.rows}:
            self.scope.setCurrentIndex(self.scope.findData("all"))
        self._select(self._selected)

    def _select(self, ids):
        first = None
        with QSignalBlocker(self.table):
            for i, paper in enumerate(self.rows):
                item = self.table.item(i, 0)
                enabled = bool(item.flags() & Qt.ItemIsEnabled)
                checked = enabled and (ids is None or paper["id"] in ids)
                item.setCheckState(Qt.Checked if checked else Qt.Unchecked)
                if checked and first is None:
                    first = item
        if first is not None:
            self.table.scrollToItem(first)
        self._update()

    @property
    def papers(self):
        return [p for i, p in enumerate(self.rows) if self.table.item(i, 0).checkState() == Qt.Checked]

    @property
    def options(self):
        return SmartOptions(online=self.online.isChecked(), reread=self.reread.isChecked(),
                            model=self.config if self.model.isChecked() else None,
                            manual=any(p["id"] not in self._reasons for p in self.papers))

    def _update(self):
        hint = (tr("仅勾选本次要核对的论文。已核实的论文不会自动勾选，题录或附件变化后重新判断。", "Select papers to review. Verified papers stay unchecked unless their metadata or files change.")
                if self.rows else tr("此范围没有论文，可切换到其他范围。", "No papers in this scope. Try a different scope."))
        if self._dirty is not None:
            hint += tr(" 未保存修改的论文暂不参与。", " Papers with unsaved changes are excluded.")
        self.hint.setText(hint)
        count = len(self.papers)
        self.summary.setText(tr("已勾选 {0} 篇", "Papers selected: {0}").format(count))
        self.start.setEnabled(count > 0)
        cloud = self.online.isChecked() or self.model.isChecked()
        if self.mode == "smart":
            self.start.setText(tr("确认联网核对 {0} 篇", "Confirm online check ({0})").format(count) if cloud else tr("开始本地核对", "Start local check"))
        else:
            self.start.setText(tr("开始核对 {0} 篇", "Start review ({0})").format(count) if self.mode == "pdf" else tr("下一步 · 核对 {0} 篇", "Next · Review ({0})").format(count))
