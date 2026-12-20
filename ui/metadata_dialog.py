"""单篇查询和批量题录更新共用的字段预览。"""
from PySide6.QtCore import Qt, QThread, Signal, Slot
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.local_review import exclude_duplicate_dois, suggest_pdf
from core.metadata import LABELS, Suggestion, apply_batch, empty, suggest

_TITLES = {
    "find": "查找 DOI", "doi": "按 DOI 补全", "impact": "核对影响因子",
    "format": "规范作者和出版物", "bibkey": "核对 BibTeX 键",
    "pdf": "从 PDF 重新提取题录",
    "online": "联网核对论文题录",
    "publication": "检查出版信息",
    "model": "用大模型核对论文题录",
    "ocr": "核对识别结果",
    "smart": "智能识别 · 核对论文题录",
}


class _Lookup(QThread):
    progress = Signal(int)

    def __init__(self, papers, mode, parent, dirty, model_settings=None, smart_options=None):
        super().__init__(parent)
        self.dirty = dirty
        self.papers = papers
        self.db, self.batch = parent.db, parent.batch
        self.mode = mode
        self.model_settings = model_settings
        self.smart_options = smart_options
        self.results = []

    def run(self):
        for paper in self.papers:
            if self.isInterruptionRequested():
                break
            try:
                if paper["id"] == self.dirty:
                    result = Suggestion(paper, {}, "本篇有未保存的编辑，已跳过。请先保存，再进行批量核对。")
                elif self.mode == "smart":
                    from core.smart_review import suggest_smart
                    result = suggest_smart(self.db, self.batch, paper, self.smart_options,
                                           cancelled=self.isInterruptionRequested)
                elif self.mode == "pdf":
                    result = suggest_pdf(self.db, self.batch, paper)
                elif self.mode == "online":
                    from core.online_review import suggest_online
                    result = suggest_online(self.db, paper)
                elif self.mode == "model":
                    if not self.model_settings:
                        raise ValueError("未确认模型服务。")
                    result = suggest_pdf(self.db, self.batch, paper, model_settings=self.model_settings)
                else:
                    result = suggest(paper, self.mode)
                    if self.mode == "publication" and self.batch and not self.isInterruptionRequested():
                        from core.publication_update import compare_front
                        result = compare_front(result, self.batch)
            except Exception as exc:
                message = "未能提取题录。" if self.mode == "pdf" else "查询失败，请稍后重试。"
                private = self.mode in ("online", "model", "smart", "publication")
                result = Suggestion(paper, {}, message if private else f"{message}\n{exc}")
            self.results.append(result)
            self.progress.emit(len(self.results))
        self.model_settings = None
        self.smart_options = None
        if self.mode in ("pdf", "online", "smart"):
            exclude_duplicate_dois(self.results, online=self.mode != "pdf")


def _label(text=""):
    label = QLabel(text)
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(True)
    label.setTextInteractionFlags(Qt.TextSelectableByMouse)
    return label


def _button(text, action):
    button = QPushButton(text)
    button.setAutoDefault(False)
    button.clicked.connect(action)
    return button


class MetadataDialog(QDialog):
    """单篇只返回表单改动。批量模式需要数据库快照，确认后直接写入。"""

    def __init__(self, mode, parent=None, *, form=None, db=None, batch=None, dirty=None,
                 model_settings=None, suggestion=None, smart_options=None):
        super().__init__(parent)
        self.mode, self.db, self.batch = mode, db, batch
        self.updates = {}
        self.backup = None
        self.results = []
        self.checked = []
        self.recommended = []
        self.index = -1
        self.closing = False
        papers = batch.papers if batch else [form]
        self.setWindowTitle(_TITLES[mode])
        screen = self.screen().availableGeometry()
        self.resize(min(screen.width() - 32, 1000 if len(papers) > 1 else 785), min(screen.height() - 64, 575))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)
        hint = "默认只勾选空缺字段。已有值需逐项勾选才会替换。"
        if mode == "ocr":
            hint = "勾选要采用的识别结果，已有内容不会自动覆盖。"
        elif mode == "smart":
            hint = "已勾选可靠的补空和署名修正，可一次写入。其他建议默认保留原值。"
        elif mode == "pdf":
            hint = "仅在本机读取已关联的 PDF。默认只勾选可补充的空缺字段。"
        elif mode in ("online", "doi", "find"):
            hint = ("Crossref / OpenAlex · 优先按 DOI 核对。题名一致时会预选可靠的作者补全、"
                    "刊名规范化和正式出版年。来源有分歧时，请核对原文后勾选。")
        elif mode == "publication":
            hint = "只勾选可信的空缺项。已有值需手动选择才会替换。可前往出版社获取新版 PDF，再用「管理 PDF 附件」替换。"
        elif mode == "model":
            hint = "请与原文核对模型建议，逐项勾选。模型不能修改 DOI 或链接。"
        hint += " 写入前自动备份数据库。" if batch else " 应用后仍需在详情中保存。"
        layout.addWidget(_label(hint))

        self.progress = QProgressBar()
        self.progress.setRange(0, len(papers))
        self.progress.setValue(0)
        self.progress.setFormat("正在核对 %v / %m")
        layout.addWidget(self.progress)
        split = QSplitter()
        split.setHandleWidth(12)
        self.list = QListWidget(self)
        self.list.setStyleSheet("QListWidget::item { padding: 8px 5px; }")
        self.list.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.list.setVisible(len(papers) > 1)
        self.list.setTextElideMode(Qt.ElideRight)
        self.list.setWordWrap(False)
        self.list.currentRowChanged.connect(self._display)
        split.addWidget(self.list)
        right = QWidget()
        area = QVBoxLayout(right)
        area.setContentsMargins(0, 0, 0, 0)
        self.title = _label()
        self.title.setStyleSheet("font-weight: bold;")
        self.note = _label()
        area.addWidget(self.title)
        area.addWidget(self.note)
        self.table = QTableWidget(0, 3)
        self.table.setHorizontalHeaderLabels(["采用字段", "当前值", "建议值"])
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(36)
        self.table.setColumnWidth(0, 132)
        for col in (1, 2):
            self.table.horizontalHeader().setSectionResizeMode(col, QHeaderView.Stretch)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.setAlternatingRowColors(True)
        self.table.setShowGrid(False)
        self.table.setWordWrap(False)
        self.table.itemChanged.connect(self._toggle)
        self.table.currentCellChanged.connect(self._preview)
        area.addWidget(self.table, 1)
        self.preview = QPlainTextEdit()
        self.preview.setReadOnly(True)
        self.preview.setAccessibleName("选中字段的完整内容")
        self.preview.setMaximumHeight(95)
        area.addWidget(self.preview)
        split.addWidget(right)
        split.setSizes([260, 700])
        split.setChildrenCollapsible(False)
        layout.addWidget(split, 1)

        self.summary = _label("正在准备建议，取消不会修改数据。")
        layout.addWidget(self.summary)
        footer = QHBoxLayout()
        self.reset = _button("清空选择" if mode in ("model", "ocr") else "仅勾选空缺", self._defaults)
        self.reset.setEnabled(False)
        footer.addWidget(self.reset)
        if mode in ("smart", "publication"):
            self.reset.setText("仅选可靠项")
            self.next_issue = _button("下一篇待核对", self._next_issue)
            self.next_issue.hide()
            footer.addWidget(self.next_issue)
        if mode in ("publication", "doi", "find", "online"):
            self.publisher = _button("打开出版社页面", self._open_publisher)
            self.publisher.setEnabled(False)
            footer.addWidget(self.publisher)
        self.select_format = _button("勾选全部格式修正", self._all_format)
        self.select_format.setVisible(mode == "format")
        self.select_format.setEnabled(False)
        footer.addWidget(self.select_format)
        footer.addStretch()
        footer.addWidget(_button("取消", self.reject))
        self.apply_button = _button("确认写入…" if batch else "应用到表单", self._apply)
        self.apply_button.setEnabled(False)
        footer.addWidget(self.apply_button)
        layout.addLayout(footer)
        if mode == "ocr":
            if batch or suggestion is None or suggestion.paper != form:
                raise ValueError("识别结果与当前表单不符。")
            self.worker = None
            self._show_results([suggestion])
            return
        self.worker = _Lookup(papers, mode, self, dirty, model_settings, smart_options)
        self.worker.progress.connect(self.progress.setValue)
        self.worker.finished.connect(self._finished)
        self.worker.start()

    def exec(self):
        try:
            return super().exec()
        finally:
            if self.worker:
                self.worker.requestInterruption()
                self.worker.wait()

    def reject(self):
        if self.worker:
            self.closing = True
            self.worker.requestInterruption()
            self.summary.setText("已取消，等待当前查询结束。不会应用任何建议。")
        else:
            super().reject()

    @Slot()
    def _finished(self):
        worker = self.worker
        worker.wait()
        worker.deleteLater()
        self.worker = None
        if self.closing:
            super().reject()
            return
        self._show_results(worker.results)

    def _show_results(self, results):
        self.results = results
        self.progress.hide()
        self.reset.setEnabled(True)
        self.select_format.setEnabled(True)
        if self.mode == "smart":
            from core.smart_review import SmartSuggestion, issues
            self.recommended = [r.defaults if isinstance(r, SmartSuggestion) else set() for r in results]
            self.pending = [i for i, (r, keys) in enumerate(zip(results, self.recommended))
                            if issues({**r.paper, **{k: r.values[k] for k in keys}})]
            self.next_issue.setVisible(bool(self.pending) and len(results) > 1)
        elif self.mode == "publication":
            self.recommended = [result.defaults for result in results]
            self.pending = [i for i, r in enumerate(results)
                            if r.values.keys() - r.defaults or getattr(r, "pdf_update", False)]
            self.next_issue.setVisible(bool(self.pending) and len(results) > 1)
        self.checked = self._initial_selection()
        for _ in self.results:
            self.list.addItem("")
        for i in range(len(self.results)):
            self._list_text(i)
        self.list.setCurrentRow(next((i for i, r in enumerate(self.results) if r.values), 0))

    def _next_issue(self):
        if self.pending:
            self.list.setCurrentRow(next((i for i in self.pending if i > self.index), self.pending[0]))

    def _open_publisher(self):
        from ui.publication_update import open_publisher
        open_publisher(self, self.results[self.index].paper)

    def _list_text(self, i):
        paper = self.results[i].paper
        count = len(self.results[i].values)
        status = f"{len(self.checked[i])}/{count}" if count else "跳过"
        if self.mode == "smart":
            status = ("待核对" if i in self.pending else "可补齐") + f" · {len(self.checked[i])} 项"
        elif self.mode == "publication":
            stage = getattr(self.results[i], "status", "已跳过")
            status = ("待核对 · " if i in self.pending else "") + stage + (f" · {status}" if count else "")
        item = self.list.item(i)
        item.setText(f"{status}   #{paper['id']}  {paper.get('title') or '无标题'}")

    @Slot()
    def _defaults(self):
        choices = self._initial_selection()
        if self.mode in ("doi", "find", "online"):
            choices = [{k for k in fields if empty(result.paper.get(k))}
                       for fields, result in zip(choices, self.results)]
        self._set_all(choices)

    def _initial_selection(self):
        if self.mode in ("smart", "publication"):
            return [set(fields) for fields in self.recommended]
        return [set() if self.mode == "ocr" else r.defaults for r in self.results]

    @Slot()
    def _all_format(self):
        if self.mode == "format":
            self._set_all([set(r.values) for r in self.results])

    def _set_all(self, choices):
        self.checked = choices
        for i in range(len(self.results)):
            self._list_text(i)
        self._display(self.index)

    def _display(self, index):
        if index < 0:
            return
        self.index = index
        result = self.results[index]
        self.title.setText(f"#{result.paper['id']}  {result.paper.get('title') or '无标题'}")
        self.note.setText(result.note)
        if self.mode in ("publication", "doi", "find", "online"):
            from core.publication_update import publisher_link
            self.publisher.setEnabled(bool(publisher_link(result.paper)))
        self.table.blockSignals(True)
        self.table.setRowCount(0)
        for row, (key, value) in enumerate(result.values.items()):
            self.table.insertRow(row)
            reliable = ((self.mode in ("smart", "publication") and key in self.recommended[index])
                        or key in getattr(result, "doi_preferred", ()))
            check = QTableWidgetItem(LABELS[key] + (" · 可靠" if reliable else ""))
            check.setData(Qt.UserRole, key)
            check.setCheckState(Qt.Checked if key in self.checked[index] else Qt.Unchecked)
            self.table.setItem(row, 0, check)
            original = result.paper.get(key)
            self.table.setItem(row, 1, QTableWidgetItem("（空）" if empty(original) else str(original)))
            self.table.setItem(row, 2, QTableWidgetItem(str(value)))
        self.table.blockSignals(False)
        self.preview.clear()
        if result.values:
            self.table.setCurrentCell(0, 0)
        self._counts()

    @Slot()
    def _preview(self):
        row = self.table.currentRow()
        if row >= 0:
            old, new = (self.table.item(row, col).text() for col in (1, 2))
            self.preview.setPlainText(f"当前值    {old}\n\n建议值    {new}")

    def _toggle(self, item):
        if item.column() != 0:
            return
        selected = self.checked[self.index]
        key = item.data(Qt.UserRole)
        if item.checkState() == Qt.Checked:
            selected.add(key)
        else:
            selected.discard(key)
        self._list_text(self.index)
        self._counts()

    def _counts(self):
        self.updates = {r.paper["id"]: {k: v for k, v in r.values.items() if k in keys}
                        for r, keys in zip(self.results, self.checked) if keys}
        total = sum(map(len, self.checked))
        replaced = sum(not empty(r.paper.get(k)) for r, keys in zip(self.results, self.checked) for k in keys)
        self.summary.setText(f"已选 {len(self.updates)} / {len(self.results)} 篇  ·  补空 {total - replaced} 项"
                             f"  ·  替换已有值 {replaced} 项")
        self.apply_button.setEnabled(bool(total))
        if self.mode in ("smart", "publication"):
            self.apply_button.setText(f"写入可靠项 ({total})" if self._only_reliable() else "确认写入…")

    def _only_reliable(self):
        return (self.mode in ("smart", "publication") and len(self.checked) == len(self.recommended)
                and all(chosen <= allowed for chosen, allowed in zip(self.checked, self.recommended)))

    @Slot()
    def _apply(self):
        if self.worker or not self.updates:
            return
        if self.batch:
            if not self._only_reliable():
                answer = QMessageBox.question(
                    self, "确认批量修改", self.summary.text() + "\n\n将先备份当前数据库。确认写入勾选的字段吗？",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
                if answer != QMessageBox.Yes:
                    return
            if self.mode == "publication" and getattr(self.parentWidget(), "db", self.db) is not self.db:
                QMessageBox.warning(self, "未写入本次修改", "文献库已切换，请重新核对。")
                return
            try:
                if self.mode in ("pdf", "model", "online", "smart", "publication"):
                    from ui.paper_files_dialog import _Busy
                    self.backup = _Busy(self).run(
                        "正在复核记录、备份文献库并保存题录…",
                        lambda: apply_batch(self.db, self.batch, self.mode, self.updates, reviewed=self.results))
                else:
                    self.backup = apply_batch(self.db, self.batch, self.mode, self.updates)
            except Exception as exc:
                QMessageBox.warning(self, "未写入本次修改", str(exc))
                return
        self.accept()
