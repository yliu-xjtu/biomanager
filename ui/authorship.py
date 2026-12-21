"""本人署名与通讯作者核对，不修改论文原始署名。"""
from dataclasses import replace
from html import escape

from PySide6.QtCore import QSignalBlocker, Qt, QThread, QTimer, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QGridLayout,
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

from core.authorship import (
    REVIEW,
    Decision,
    Profile,
    byline,
    inspect_pdf,
    key_for,
    read_cache,
    save_cache,
)
from core.i18n import tr

# 缓存中的证据及首页读取结果沿用原有值，仅在显示时翻译。
_STATUS = {
    "通讯作者标注匹配姓名": "Name matches the correspondence note",
    "通讯作者标注匹配邮箱": "Email matches the correspondence note",
    "署名星号对应通讯作者脚注": "Asterisk matches the correspondence note",
    "未发现明确通讯作者标注": "No clear correspondence note",
    "缺少本地附件": "No local attachment",
    "未找到 PDF": "PDF not found",
    "附件已变化，请重新扫描": "Attachment changed. Scan again.",
    "读取时文件已变更": "File changed while reading",
    "无法读取 PDF 首页": "Could not read the first page",
    "首页无可读文字": "No readable text on the first page",
}


def _hint(text):
    label = QLabel(text)
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(True)
    return label


class _Check(QThread):
    result = Signal(int, str, str)

    def __init__(self, dialog):
        super().__init__(dialog)
        self.path, self.rows, self.profile = dialog.path, dialog.rows, dialog.profile
        self.count = 0

    def run(self):
        for i, row in enumerate(self.rows):
            if self.isInterruptionRequested():
                break
            found, status = inspect_pdf(self.path, row, self.profile)
            self.result.emit(i, found, status)
            self.count += 1


class AuthorshipDialog(QDialog):
    def __init__(self, parent, db_path, records, *, filtered=None, selected=None):
        super().__init__(parent)
        self.setWindowTitle(tr("本人署名与通讯作者", "My authorship and correspondence"))
        self.path = db_path
        self.worker = None
        self.changed = False
        self.pending = {}
        self.last_check = {}
        self.original = Profile.load()
        self.profile = None
        layout = QVBoxLayout(self)
        layout.addWidget(_hint(tr(
            "按署名识别你的作者位次。“检查首页”会在本机查找当前范围内论文的通讯作者标注。",
            "Find your author position by name. Use “Check first pages” to find corresponding authors "
            "in local PDFs within the selected scope."
        )))
        self._make_profile_form(layout)
        self._make_scopes(layout, records, filtered, selected)

        self.table = table = QTableWidget(0, 4)
        headers = [tr("论文", "Paper"), tr("本人位次", "My position"), tr("通讯作者", "Corresponding?"),
                   tr("判断依据", "Evidence")]
        table.setHorizontalHeaderLabels(headers)
        table.verticalHeader().hide()
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setSelectionMode(QAbstractItemView.SingleSelection)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        for i in (1, 2):
            table.setColumnWidth(i, max(92, table.fontMetrics().horizontalAdvance(headers[i]) + 36))
        table.setColumnWidth(3, 220)
        table.currentCellChanged.connect(self._select)
        layout.addWidget(table, 1)

        actions = QHBoxLayout()
        layout.addLayout(actions)
        self.rank, self.contact = QComboBox(), QComboBox()
        self.rank.setMinimumContentsLength(12)
        self.rank.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        for label, value in ((tr("自动判断", "Automatic"), ""), (tr("是", "Yes"), "是"), (tr("否", "No"), "否")):
            self.contact.addItem(label, value)
        for label, box in ((tr("本人位次", "My position"), self.rank),
                           (tr("通讯作者", "Corresponding author"), self.contact)):
            actions.addWidget(QLabel(label))
            actions.addWidget(box, int(box is self.rank))
            box.currentIndexChanged.connect(self._override)
        layout.addWidget(_hint(tr(
            "“未确认”表示证据不足或尚未检查。选中一行可手动校正，不改动论文原始署名。"
            "保存后可在论文列表按第一作者或通讯作者筛选。",
            "Unknown means unchecked or inconclusive. Select a row to correct your role without changing "
            "the author list. Save to filter papers by first or corresponding author."
        )))
        footer = QHBoxLayout()
        layout.addLayout(footer)
        self.status = _hint("")
        footer.addWidget(self.status, 1)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        self.buttons.button(QDialogButtonBox.Save).setText(tr("保存", "Save"))
        self.buttons.button(QDialogButtonBox.Cancel).setText(tr("取消", "Cancel"))
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        footer.addWidget(self.buttons)
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)

        try:
            self.cache = read_cache(self.path) if self.scopes[0] else {}
        except (OSError, ValueError, RecursionError):
            self.cache = None
            self.buttons.button(QDialogButtonBox.Save).setEnabled(False)
        self._change_scope()
        available = self.screen().availableGeometry()
        self.resize(min(940, available.width() - 40), min(610, available.height() - 60))

    def _make_profile_form(self, layout):
        form = QGridLayout()
        form.setColumnStretch(1, 1)
        layout.addLayout(form)
        self.names = QLineEdit(self.original.names)
        self.names.setPlaceholderText(tr("填写论文中的完整署名", "Your full name as published"))
        self.emails = QLineEdit(self.original.emails)
        self.emails.setPlaceholderText(tr("可选，用于核对通讯作者", "Optional, for correspondence checks"))
        self.preview = QTimer(self, singleShot=True, interval=250)
        self.preview.timeout.connect(self._reload)
        for i, field, title, example in (
            (0, self.names, tr("本人署名", "My names"), tr(
                "多种署名用分号隔开，如 李明；Ming Li。同一英文名写成 Li, Ming 也能匹配。",
                "Use semicolons, e.g. 李明; Ming Li. You can also write Ming Li as Li, Ming."
            )),
            (2, self.emails, tr("本人邮箱", "My emails"), tr(
                "多个邮箱用分号或逗号隔开，例如 ming@example.org；li@example.edu",
                "Separate addresses with semicolons or commas, e.g. ming@example.org; li@example.edu"
            )),
        ):
            label = QLabel(title)
            label.setBuddy(field)
            form.addWidget(label, i, 0)
            form.addWidget(field, i, 1)
            form.addWidget(_hint(example), i + 1, 1)
            field.textChanged.connect(lambda: self.preview.start())
            field.editingFinished.connect(self._reload)

    def _make_scopes(self, layout, records, filtered, selected):
        bar = QHBoxLayout()
        layout.addLayout(bar)
        bar.addWidget(QLabel(tr("范围", "Scope")))
        self.scope = QComboBox()
        self.scopes = []
        records = list(records)
        by_id = {row["id"]: row for row in records}
        for label, subset in ((tr("全部论文", "All papers"), records),
                              (tr("当前筛选", "Filtered"), filtered),
                              (tr("仅选中", "Selected"), selected)):
            if subset is None:
                continue
            rows = [by_id[r["id"]] for r in subset if r["id"] in by_id]
            self.scopes.append(rows)
            self.scope.addItem(f"{label} ({len(rows)})")
        self.scope.currentIndexChanged.connect(self._change_scope)
        bar.addWidget(self.scope)
        self.summary = _hint("")
        bar.addWidget(self.summary, 1)
        self.check = QPushButton(tr("检查首页", "Check first pages"))
        self.check.clicked.connect(self._check)
        bar.addWidget(self.check)

    def _change_scope(self):
        self.rows = self.scopes[self.scope.currentIndex()]
        table = self.table
        with QSignalBlocker(table):
            table.setRowCount(0)
            table.setRowCount(len(self.rows))
            for i, row in enumerate(self.rows):
                title = str(row.get("title") or tr("未命名论文", "Untitled paper"))
                authors = str(row.get("authors") or tr("未记录署名", "No authors recorded"))
                for col, text in enumerate((title, "", "", "")):
                    table.setItem(i, col, QTableWidgetItem(text))
                table.item(i, 0).setToolTip(f"<qt>{escape(title)}<br>{escape(authors)}</qt>")
            if self.rows:
                table.selectRow(0)
        self.profile = None
        self._reload()

    def _reload(self):
        self.preview.stop()
        profile = Profile(self.names.text().strip(), self.emails.text().strip())
        if self.profile == profile or self.worker:
            return
        self.profile = profile
        self.keys = [key_for(row, profile) for row in self.rows]
        self.values = [None] * len(self.rows)
        if self.cache is None:
            message = tr("无法读取本机署名记录。请检查配置目录中的 authorship 文件，原文件已保留。",
                         "Could not read local authorship records. Check the authorship file in your settings folder.")
        elif not self.rows:
            message = tr("当前范围没有论文，仍可保存本人资料。", "No papers in this scope. You can still save your profile.")
        elif self.profile != self.original and (self.original.aliases or self.pending):
            message = tr("署名或邮箱已更改。仅显示和保存与当前资料匹配的核对结果。",
                         "Names or emails changed. Only results for the current profile are shown and saved.")
        else:
            message = ""
        self.status.setText(message)
        for i in range(len(self.rows)):
            self._display(i)
        self._summarize()
        self._select()
        self.check.setEnabled(bool(self.rows and self.cache is not None))

    def _decision(self, i):
        key = self.keys[i]
        return self.pending.get(key) or (self.cache or {}).get(key) or Decision()

    def _display(self, i):
        item = self._decision(i)
        rank, contact = self.values[i] = item.values(self.rows[i], self.profile.aliases)
        status = self.last_check.get(self.keys[i]) or item.evidence
        status = tr(status, _STATUS.get(status, status))
        if item.contact:
            status = tr("已手动指定通讯身份", "Correspondence set manually")
        elif item.rank:
            status = tr("已手动指定位次", "Position set manually") + (" · " + status if status else "")
        elif rank == REVIEW:
            status = tr("匹配到多个署名，请核对", "Multiple matching names")
        elif not status and self.profile.aliases and not rank:
            status = tr("未匹配到署名", "No matching name")
        elif not status and rank:
            status = tr("署名匹配，尚未检查首页", "Matched by name")
        review = tr(REVIEW, "Review")
        position_text = review if rank == REVIEW else str(rank or "—")
        contact_text = {"是": tr("是", "Yes"), "否": tr("否", "No"), REVIEW: review, "": tr("未确认", "Unknown")}
        for j, text in enumerate((position_text, contact_text[contact], status), 1):
            cell = self.table.item(i, j)
            cell.setText(text)
            cell.setToolTip(text)

    def _summarize(self):
        if not self.profile.aliases:
            self.summary.setText(tr("填写本人署名后显示匹配结果", "Enter your name to see matches"))
            return
        first = sum(rank == 1 for rank, _ in self.values)
        contact = sum(answer == "是" for _, answer in self.values)
        unknown = sum(answer in ("", REVIEW) for _, answer in self.values)
        self.summary.setText(tr(
            f"第一作者 {first} 篇  ·  通讯作者 {contact} 篇  ·  通讯待确认 {unknown} 篇",
            f"First author {first}  ·  Corresponding {contact}  ·  Unconfirmed {unknown}"
        ))

    def _select(self):
        i = self.table.currentRow()
        active = i >= 0 and self.cache is not None and bool(self.profile.aliases) and not self.worker
        self.rank.setEnabled(active)
        self.contact.setEnabled(active)
        with QSignalBlocker(self.rank), QSignalBlocker(self.contact):
            self.rank.clear()
            self.rank.addItem(tr("自动判断", "Automatic"), None)
            self.contact.setCurrentIndex(0)
            if active:
                for n, name in enumerate(byline(self.rows[i]), 1):
                    self.rank.addItem(tr(f"第 {n} 位  {name}", f"{n}  {name}"), n)
                item = self._decision(i)
                if item.rank:
                    self.rank.setCurrentIndex(item.rank)
                self.contact.setCurrentIndex(self.contact.findData(item.contact))

    def _override(self):
        i = self.table.currentRow()
        if i >= 0:
            self.pending[self.keys[i]] = replace(self._decision(i), rank=self.rank.currentData(),
                                                  contact=self.contact.currentData())
            self._display(i)
            self._summarize()

    def _check(self):
        if self.worker:
            self.worker.requestInterruption()
            self.check.setEnabled(False)
            return
        self._reload()
        try:
            self.profile.validate()
        except ValueError as exc:
            self.status.setText(str(exc))
            return
        if not self.profile.aliases:
            self.status.setText(tr("请先填写本人署名。", "Enter your name first."))
            return
        self.check.setText(tr("停止检查", "Stop checking"))
        for widget in (self.names, self.emails, self.scope, self.buttons):
            widget.setEnabled(False)
        self.status.setText(tr("正在本机读取首页…", "Reading first pages locally…"))
        self.worker = _Check(self)
        self._select()
        self.worker.result.connect(self._result)
        self.worker.finished.connect(self._done)
        self.worker.start()

    def _result(self, i, found, status):
        self.pending[self.keys[i]] = replace(self._decision(i), evidence=found)
        self.last_check[self.keys[i]] = status
        self._display(i)
        self.status.setText(tr(f"已检查 {i + 1} / {len(self.rows)} 篇", f"Checked {i + 1} / {len(self.rows)}"))

    def _done(self):
        progress = f"{self.worker.count} / {len(self.rows)}"
        self.status.setText(tr(f"本机已检查 {progress} 篇。保存后生效。",
                               f"Checked {progress} locally. Save to apply."))
        self.worker.deleteLater()
        self.worker = None
        self._summarize()
        self._select()
        self.check.setText(tr("检查首页", "Check first pages"))
        for widget in (self.names, self.emails, self.scope, self.buttons, self.check):
            widget.setEnabled(True)

    def reject(self):
        if self.worker:
            self.worker.requestInterruption()
            return
        super().reject()

    def accept(self):
        if self.worker or self.cache is None:
            return
        self._reload()
        try:
            self.profile.validate()
            if Profile.load() != self.original:
                raise ValueError(tr("本人资料已在其他窗口修改，请重新打开后重试。",
                                    "Your profile changed in another window. Reopen this dialog to try again."))
            if self.profile != self.original:
                self.profile.save()
                self.original = self.profile
                self.changed = True
            # 切换范围不能丢失修改。只提交当前署名资料对应的结果。
            keys = (key_for(row, self.profile) for row in self.scopes[0])
            changes = {key: self.pending[key] for key in keys
                       if key in self.pending and self.pending[key] != self.cache.get(key, Decision())}
            if changes:
                save_cache(self.path, self.cache, changes)
                self.changed = True
        except (OSError, ValueError, RecursionError) as exc:
            QMessageBox.warning(self, tr("未能保存全部署名信息", "Could not save all authorship changes"), str(exc))
            return
        super().accept()
