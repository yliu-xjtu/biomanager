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

from core.i18n import label as ui_label, tr
from core.local_review import exclude_duplicate_dois, suggest_pdf
from core.metadata import LABELS, Suggestion, apply_batch, empty, suggest

_TITLES = {
    "find": ("查找 DOI", "Find DOI"),
    "doi": ("按 DOI 补全", "Fill from DOI"),
    "impact": ("核对影响因子", "Review impact factors"),
    "format": ("规范作者和出版物", "Standardize authors and venues"),
    "bibkey": ("核对 BibTeX 键", "Review BibTeX keys"),
    "pdf": ("从 PDF 重新提取题录", "Extract metadata from PDF again"),
    "online": ("联网核对论文题录", "Review metadata online"),
    "publication": ("检查出版信息", "Check publication details"),
    "model": ("用大模型核对论文题录", "Review metadata with AI"),
    "ocr": ("核对识别结果", "Review results"),
    "smart": ("智能识别 · 核对论文题录", "Smart recognition · Review metadata"),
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
                    result = Suggestion(paper, {}, tr("本篇有未保存的编辑，已跳过。请先保存，再进行批量核对。", "Skipped due to unsaved edits. Save before batch review."))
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
                        raise ValueError(tr("未确认模型服务。", "AI service not confirmed."))
                    result = suggest_pdf(self.db, self.batch, paper, model_settings=self.model_settings)
                else:
                    result = suggest(paper, self.mode)
                    if self.mode == "publication" and self.batch and not self.isInterruptionRequested():
                        from core.publication_update import compare_front
                        result = compare_front(result, self.batch)
            except Exception as exc:
                message = tr("未能提取题录。", "No metadata found.") if self.mode == "pdf" else tr("查询失败，请稍后重试。", "Lookup failed. Try again later.")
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
        self.setWindowTitle(tr(*_TITLES[mode]))
        screen = self.screen().availableGeometry()
        self.resize(min(screen.width() - 32, 1000 if len(papers) > 1 else 785), min(screen.height() - 64, 575))
        layout = QVBoxLayout(self)
        layout.setContentsMargins(18, 16, 18, 16)
        layout.setSpacing(10)
        hint = tr("默认只勾选空缺字段。已有值需逐项勾选才会替换。", "Only blank fields are selected by default. Select existing fields individually to replace them.")
        if mode == "ocr":
            hint = tr("勾选要采用的识别结果，已有内容不会自动覆盖。", "Select results to apply. Existing values are kept unless selected.")
        elif mode == "smart":
            hint = tr("已勾选可靠的补空和署名修正，可一次写入。其他建议默认保留原值。", "Reliable additions and author corrections are selected. Other suggestions keep the original values by default.")
        elif mode == "pdf":
            hint = tr("仅在本机读取已关联的 PDF。默认只勾选可补充的空缺字段。", "Linked PDFs are read locally. Only suggested additions to empty fields are selected by default.")
        elif mode in ("online", "doi", "find"):
            hint = (tr(
                "Crossref / OpenAlex · 优先按 DOI 核对。题名一致时会预选可靠的作者补全、刊名规范化和正式出版年。来源有分歧时，请核对原文后勾选。",
                "Crossref / OpenAlex · DOI checked first. When titles match, reliable author additions, standard journal names and final publication years are preselected. Check the original if sources disagree."))
        elif mode == "publication":
            hint = tr(
                "只勾选可信的空缺项。已有值需手动选择才会替换。可前往出版社获取新版 PDF，再用「管理 PDF 附件」替换。",
                "Only reliable additions are selected. Select existing fields to replace them. To update the PDF, download it from the publisher and replace it in PDF files.")
        elif mode == "model":
            hint = tr("请与原文核对模型建议，逐项勾选。模型不能修改 DOI 或链接。", "Compare AI suggestions against the original and select each change. AI cannot change DOIs or links.")
        hint += tr(" 写入前自动备份数据库。", " The database is backed up before changes.") if batch else tr(" 应用后仍需在详情中保存。", " After applying, save in the details panel.")
        layout.addWidget(_label(hint))

        self.progress = QProgressBar()
        self.progress.setRange(0, len(papers))
        self.progress.setValue(0)
        self.progress.setFormat(tr("正在核对 %v / %m", "Checking %v / %m"))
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
        self.table.setHorizontalHeaderLabels([tr("采用字段", "Use field"), tr("当前值", "Current value"), tr("建议值", "Suggested value")])
        self.table.verticalHeader().hide()
        self.table.verticalHeader().setDefaultSectionSize(36)
        field_width = self.fontMetrics().horizontalAdvance(ui_label(LABELS["venue"]) + tr(" · 可靠", " · Reliable"))
        self.table.setColumnWidth(0, max(132, field_width + 38))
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
        self.preview.setAccessibleName(tr("选中字段的完整内容", "Full contents of selected field"))
        self.preview.setMaximumHeight(95)
        area.addWidget(self.preview)
        split.addWidget(right)
        split.setSizes([260, 700])
        split.setChildrenCollapsible(False)
        layout.addWidget(split, 1)

        self.summary = _label(tr("正在准备建议，取消不会修改数据。", "Preparing suggestions. Canceling will leave data unchanged."))
        layout.addWidget(self.summary)
        footer = QHBoxLayout()
        self.reset = _button(tr("清空选择", "Clear selection") if mode in ("model", "ocr") else tr("仅勾选空缺", "Blank fields only"), self._defaults)
        self.reset.setEnabled(False)
        footer.addWidget(self.reset)
        if mode in ("smart", "publication"):
            self.reset.setText(tr("仅选可靠项", "Reliable only"))
            self.next_issue = _button(tr("下一篇待核对", "Next to review"), self._next_issue)
            self.next_issue.hide()
            footer.addWidget(self.next_issue)
        if mode in ("publication", "doi", "find", "online"):
            self.publisher = _button(tr("打开出版社页面", "Open publisher page"), self._open_publisher)
            self.publisher.setEnabled(False)
            footer.addWidget(self.publisher)
        self.select_format = _button(tr("勾选全部格式修正", "Select all format fixes"), self._all_format)
        self.select_format.setVisible(mode == "format")
        self.select_format.setEnabled(False)
        footer.addWidget(self.select_format)
        footer.addStretch()
        footer.addWidget(_button(tr("取消", "Cancel"), self.reject))
        self.apply_button = _button(tr("确认写入…", "Confirm changes…") if batch else tr("应用到表单", "Apply to form"), self._apply)
        self.apply_button.setEnabled(False)
        footer.addWidget(self.apply_button)
        layout.addLayout(footer)
        if mode == "ocr":
            if batch or suggestion is None or suggestion.paper != form:
                raise ValueError(tr("识别结果与当前表单不符。", "Recognition results differ from the form."))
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
            self.summary.setText(tr("已取消，等待当前查询结束。不会应用任何建议。", "Canceled. Waiting for the current lookup. No suggestions will be applied."))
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
        status = f"{len(self.checked[i])}/{count}" if count else tr("跳过", "Skip")
        if self.mode == "smart":
            status = (tr("待核对", "Review") if i in self.pending else tr("可补齐", "Can complete")) + tr(" · {0} 项", " · {0} fields").format(len(self.checked[i]))
        elif self.mode == "publication":
            stage = ui_label(getattr(self.results[i], "status", "已跳过"))
            status = (tr("待核对 · ", "Needs review · ") if i in self.pending else "") + stage + (f" · {status}" if count else "")
        item = self.list.item(i)
        item.setText("{0}   #{1}  {2}".format(status, paper['id'], paper.get('title') or tr("无标题", "Untitled")))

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
        self.title.setText("#{0}  {1}".format(result.paper['id'], result.paper.get('title') or tr("无标题", "Untitled")))
        self.note.setText(ui_label(result.note))
        if self.mode in ("publication", "doi", "find", "online"):
            from core.publication_update import publisher_link
            self.publisher.setEnabled(bool(publisher_link(result.paper)))
        self.table.blockSignals(True)
        self.table.setRowCount(0)
        for row, (key, value) in enumerate(result.values.items()):
            self.table.insertRow(row)
            reliable = ((self.mode in ("smart", "publication") and key in self.recommended[index])
                        or key in getattr(result, "doi_preferred", ()))
            check = QTableWidgetItem(ui_label(LABELS[key]) + (tr(" · 可靠", " · Reliable") if reliable else ""))
            check.setData(Qt.UserRole, key)
            check.setCheckState(Qt.Checked if key in self.checked[index] else Qt.Unchecked)
            self.table.setItem(row, 0, check)
            original = result.paper.get(key)
            self.table.setItem(row, 1, QTableWidgetItem(tr("（空）", "(empty)") if empty(original) else str(original)))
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
            self.preview.setPlainText(tr("当前值    {0}\n\n建议值    {1}", "Current value    {0}\n\nSuggested value    {1}").format(old, new))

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
        self.summary.setText(tr("已选 {0} / {1} 篇  ·  补空 {2} 项  ·  替换已有值 {3} 项", "Selected: {0} / {1} papers  ·  Fill: {2}  ·  Replace: {3}").format(len(self.updates), len(self.results), total - replaced, replaced))
        self.apply_button.setEnabled(bool(total))
        if self.mode in ("smart", "publication"):
            self.apply_button.setText(tr("写入可靠项 ({0})", "Apply reliable changes ({0})").format(total) if self._only_reliable() else tr("确认写入…", "Confirm changes…"))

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
                    self, tr("确认批量修改", "Confirm batch changes"), self.summary.text() + tr("\n\n将先备份当前数据库。确认写入勾选的字段吗？", "\n\nThe database will be backed up first. Save the selected fields?"),
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
                if answer != QMessageBox.Yes:
                    return
            if self.mode == "publication" and getattr(self.parentWidget(), "db", self.db) is not self.db:
                QMessageBox.warning(self, tr("未写入本次修改", "Changes not saved"), tr("文献库已切换，请重新核对。", "Library switched. Review again."))
                return
            try:
                if self.mode in ("pdf", "model", "online", "smart", "publication"):
                    from ui.paper_files_dialog import _Busy
                    self.backup = _Busy(self).run(
                        tr("正在复核记录、备份文献库并保存题录…", "Rechecking records, backing up the library and saving metadata…"),
                        lambda: apply_batch(self.db, self.batch, self.mode, self.updates, reviewed=self.results))
                else:
                    self.backup = apply_batch(self.db, self.batch, self.mode, self.updates)
            except Exception as exc:
                QMessageBox.warning(self, tr("未写入本次修改", "Changes not saved"), str(exc))
                return
        self.accept()
