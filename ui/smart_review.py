"""智能识别只列出当前筛选范围内的可疑记录，联网选择只对本次有效。"""
from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from core.llm_parser import load_settings
from core.model_review import LIMIT, configuration
from core.smart_review import SmartOptions
from ui.metadata_dialog import _button, _label


class SmartReviewDialog(QDialog):
    def __init__(self, parent, papers, reasons, selected, dirty=None):
        super().__init__(parent)
        self.setWindowTitle("智能识别 · 选择论文")
        screen = self.screen().availableGeometry()
        self.resize(min(920, screen.width() - 32), min(580, screen.height() - 64))
        self.rows = [p for p in papers if p["id"] in reasons]
        self.config = configuration(load_settings())
        layout = QVBoxLayout(self)
        layout.setContentsMargins(16, 16, 16, 16)
        layout.setSpacing(10)
        hint = (f"当前列表 {len(papers)} 篇，建议核对 {len(self.rows)} 篇。"
                "先从本机 PDF 核对，可靠项可一次写入。单人署名可能是独著。")
        if dirty in reasons:
            hint += " 有未保存修改的论文暂不参与。"
        layout.addWidget(_label(hint))
        actions = QHBoxLayout()
        actions.addWidget(_button("全部勾选", lambda: self._select(None)))
        actions.addWidget(_button("清空", lambda: self._select(set())))
        if selected:
            actions.addWidget(_button("仅勾选列表选中项", lambda: self._select(selected)))
        actions.addStretch()
        self.summary = QLabel()
        actions.addWidget(self.summary)
        layout.addLayout(actions)
        self.table = QTableWidget(len(self.rows), 3)
        self.table.setHorizontalHeaderLabels(["核对 · 论文标题", "当前作者", "检查原因"])
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(38)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.setColumnWidth(1, 168)
        for col in (0, 2):
            self.table.horizontalHeader().setSectionResizeMode(col, QHeaderView.Stretch)
        layout.addWidget(self.table, 1)
        for index, paper in enumerate(self.rows):
            pid = paper["id"]
            full_reason = "、".join(reasons[pid].values())
            reason = full_reason
            if len(reasons[pid]) > 1:
                short = {"authors": "作者", "title": "题名", "year": "年份", "venue": "期刊或会议"}
                reason = "、".join(short[key] for key in reasons[pid]) + "需核对"
            if pid == dirty:
                reason = "请先保存修改 · " + reason
            for col, key in enumerate(("title", "authors", None)):
                value = str(paper.get(key) or "—") if key else reason
                item = QTableWidgetItem(value)
                item.setToolTip(value if key else full_reason)
                if col == 0:
                    item.setCheckState(Qt.Unchecked)
                    if pid == dirty:
                        item.setFlags(Qt.NoItemFlags)
                self.table.setItem(index, col, item)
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
        layout.addWidget(_label(info))
        buttons = QHBoxLayout()
        buttons.addWidget(_label("联网选择仅本次有效。不会上传 PDF 或图片。"), 1)
        buttons.addWidget(_button("取消", self.reject))
        self.start = QPushButton()
        self.start.setAutoDefault(False)
        self.start.clicked.connect(self.accept)
        buttons.addWidget(self.start)
        layout.addLayout(buttons)
        self.table.itemChanged.connect(self._update)
        self.online.toggled.connect(self._update)
        self.model.toggled.connect(self._update)
        self._select(selected or None)

    def _select(self, ids):
        with QSignalBlocker(self.table):
            for i, paper in enumerate(self.rows):
                item = self.table.item(i, 0)
                enabled = bool(item.flags() & Qt.ItemIsEnabled)
                checked = enabled and (ids is None or paper["id"] in ids)
                item.setCheckState(Qt.Checked if checked else Qt.Unchecked)
        self._update()

    @property
    def papers(self):
        return [p for i, p in enumerate(self.rows) if self.table.item(i, 0).checkState() == Qt.Checked]

    @property
    def options(self):
        return SmartOptions(online=self.online.isChecked(), reread=self.reread.isChecked(),
                            model=self.config if self.model.isChecked() else None)

    def _update(self):
        count = len(self.papers)
        self.summary.setText(f"已勾选 {count} 篇")
        self.start.setEnabled(count > 0)
        cloud = self.online.isChecked() or self.model.isChecked()
        self.start.setText(f"确认联网核对 {count} 篇" if cloud else "开始本地核对")
