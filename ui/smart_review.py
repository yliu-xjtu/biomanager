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

from core.llm_parser import load_settings
from core.model_review import LIMIT, configuration
from core.names import display_authors
from core.smart_review import SmartOptions, issues
from db.paper_review import set_reviewed
from ui.list_filter import _version
from ui.metadata_dialog import _button, _label

_MODES = {"smart": "智能识别", "pdf": "只从 PDF 提取", "online": "只联网查题录", "model": "只用大模型核对"}


class SmartReviewDialog(QDialog):
    def __init__(self, parent, papers, reasons, selected, dirty=None):
        super().__init__(parent)
        self.setWindowTitle("题录核对 · 选择论文")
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
        choices.addWidget(QLabel("核对方式"))
        self.method = QComboBox()
        for key, name in _MODES.items():
            self.method.addItem(name, key)
        choices.addWidget(self.method)
        choices.addSpacing(12)
        choices.addWidget(QLabel("选择范围"))
        self.scope = QComboBox()
        choices.addWidget(self.scope)
        choices.addStretch()
        self.hint = _label()
        layout.addLayout(choices)
        layout.addWidget(self.hint)
        actions = QHBoxLayout()
        actions.addWidget(_button("全部勾选", lambda: self._select(None)))
        actions.addWidget(_button("清空", lambda: self._select(set())))
        if self._selected:
            actions.addWidget(_button("仅勾选列表选中项", self._choose_selected))
        actions.addStretch()
        self.summary = QLabel()
        actions.addWidget(self.summary)
        layout.addLayout(actions)
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["核对 · 论文标题", "当前作者", "检查原因", "提醒设置"])
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(38)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.setColumnWidth(1, 168)
        self.table.setColumnWidth(3, self.fontMetrics().horizontalAdvance("已核实，不再提醒") + 46)
        for col in (0, 2):
            self.table.horizontalHeader().setSectionResizeMode(col, QHeaderView.Stretch)
        layout.addWidget(self.table, 1)
        self.reread = QCheckBox("署名仍不完整时，尝试本地 OCR 复读首页（耗时较长）")
        self.reread.setChecked(True)
        self.online = QCheckBox("联网核对公开题录 · 仅将 DOI 或题名发送给 Crossref 和 OpenAlex")
        self.model = QCheckBox("疑点仍未解决时，调用大模型核对首页文字")
        self.model.setEnabled(bool(self.config))
        for option in (self.reread, self.online, self.model):
            layout.addWidget(option)
        if self.config:
            info = (f"{self.config['llm_model']} · {self.config['host']}，每篇最多发送首页前 {LIMIT} 个字符，"
                    "可能包含姓名、邮箱和摘要，服务可能计费。")
        else:
            info = "如需使用 DeepSeek，请先在“设置 → 扫描设置”中启用并配置大模型。"
        self.model_info = _label(info)
        layout.addWidget(self.model_info)
        buttons = QHBoxLayout()
        self.privacy = _label("联网选择仅本次有效。不会上传 PDF 或图片。")
        buttons.addWidget(self.privacy, 1)
        buttons.addWidget(_button("关闭", self.reject))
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
            self.scope.addItem(f"建议核对 ({len(self._reasons)})", "pending")
            self.scope.addItem(f"已核实 ({len(self._reviewed)})", "reviewed")
            self.scope.addItem(f"全部论文 ({len(self._papers)})", "all")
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
        full_reason = "、".join(why.values()) or ("已核实，不再提醒" if reviewed else "未发现明显疑点")
        reason = full_reason
        if len(why) > 1:
            short = {"authors": "作者", "title": "题名", "year": "年份", "venue": "期刊或会议"}
            reason = "、".join(short[key] for key in why) + "需核对"
        if pid == self._dirty:
            reason = "请先保存修改 · " + reason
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
            button = _button("恢复提醒" if reviewed else "已核实，不再提醒", lambda: self._toggle_review(paper))
            button.setEnabled(pid != self._dirty)
            button.setToolTip("立即保存。更改关键题录或关联附件后会重新判断。")
            self.table.setCellWidget(index, 3, button)

    def _toggle_review(self, paper):
        pid = paper["id"]
        mark = pid not in self._reviewed
        try:
            if _version(self.db) != self._version:
                raise ValueError("文献库已变化，请刷新后重试。")
            set_reviewed(self.db, paper, mark)
        except (OSError, ValueError, sqlite3.Error) as exc:
            QMessageBox.warning(self, "提醒设置未保存", str(exc))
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
        hint = ("仅勾选本次要核对的论文。已核实的论文不会自动勾选，题录或附件变化后重新判断。"
                if self.rows else "此范围没有论文，可切换到其他范围。")
        if self._dirty is not None:
            hint += " 未保存修改的论文暂不参与。"
        self.hint.setText(hint)
        count = len(self.papers)
        self.summary.setText(f"已勾选 {count} 篇")
        self.start.setEnabled(count > 0)
        cloud = self.online.isChecked() or self.model.isChecked()
        if self.mode == "smart":
            self.start.setText(f"确认联网核对 {count} 篇" if cloud else "开始本地核对")
        else:
            self.start.setText(f"开始核对 {count} 篇" if self.mode == "pdf" else f"下一步 · 核对 {count} 篇")
