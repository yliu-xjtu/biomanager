"""本人署名与通讯作者核对，不修改论文原始署名。"""
from dataclasses import replace
from html import escape

from PySide6.QtCore import QSignalBlocker, Qt, QThread, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFormLayout,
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
    Decision,
    Profile,
    byline,
    inspect_pdf,
    key_for,
    read_cache,
    save_cache,
)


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
    def __init__(self, parent, db_path, records):
        super().__init__(parent)
        self.setWindowTitle("本人署名与通讯作者")
        self.path, self.rows = db_path, list(records)
        self.worker = None
        self.changed = False
        self.pending = {}
        self.original = Profile.load()
        layout = QVBoxLayout(self)
        form = QFormLayout()
        layout.addLayout(form)
        self.names = QLineEdit(self.original.names)
        self.names.setPlaceholderText("输入本人中英文署名或别名，用分号分隔")
        self.emails = QLineEdit(self.original.emails)
        self.emails.setPlaceholderText("可选，多个邮箱用分号分隔")
        for field, label in ((self.names, "本人署名"), (self.emails, "本人邮箱")):
            form.addRow(label, field)
            field.editingFinished.connect(self._reload)
        hint = QLabel("按完整署名匹配位次。点击“检查首页”在本机核对 PDF 通讯作者标注。"
                      "空白表示未确认，重名请手动核对。")
        hint.setWordWrap(True)
        layout.addWidget(hint)
        self.table = table = QTableWidget(len(self.rows), 4)
        table.setHorizontalHeaderLabels(["论文", "本人位次", "通讯作者", "依据"])
        table.verticalHeader().hide()
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setSelectionMode(QAbstractItemView.SingleSelection)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        table.setColumnWidth(1, 92)
        table.setColumnWidth(2, 92)
        table.setColumnWidth(3, 212)
        for i, row in enumerate(self.rows):
            for col, text in enumerate((row.get("title") or "未命名论文", "", "", "")):
                table.setItem(i, col, QTableWidgetItem(str(text)))
            title = escape(table.item(i, 0).text())
            authors = escape(str(row.get("authors") or "未记录署名"))
            table.item(i, 0).setToolTip(f"<qt>{title}<br>{authors}</qt>")
        layout.addWidget(table)
        actions = QHBoxLayout()
        layout.addLayout(actions)
        self.rank, self.contact = QComboBox(), QComboBox()
        self.rank.setMinimumContentsLength(12)
        self.rank.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        for label, value in (("自动判断", ""), ("是", "是"), ("否", "否")):
            self.contact.addItem(label, value)
        for label, box in (("本人位次", self.rank), ("通讯作者", self.contact)):
            actions.addWidget(QLabel(label))
            actions.addWidget(box, int(box is self.rank))
            box.currentIndexChanged.connect(self._override)
        self.check = QPushButton("检查首页")
        self.check.clicked.connect(self._check)
        actions.addWidget(self.check)
        self.status = QLabel()
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        self.buttons = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        self.buttons.button(QDialogButtonBox.Save).setText("保存")
        self.buttons.button(QDialogButtonBox.Cancel).setText("取消")
        self.buttons.accepted.connect(self.accept)
        self.buttons.rejected.connect(self.reject)
        layout.addWidget(self.buttons)
        for button in self.findChildren(QPushButton):
            button.setAutoDefault(False)

        try:
            self.cache = read_cache(self.path) if self.rows else {}
        except (OSError, ValueError, RecursionError):
            self.cache = None
            self.status.setText("无法读取本机署名记录。请检查配置目录中的 authorship 文件，原文件已保留。")
            self.buttons.button(QDialogButtonBox.Save).setEnabled(False)
        table.currentCellChanged.connect(self._select)
        self.profile = None
        self._reload()
        if self.rows:
            table.selectRow(0)
        self.resize(min(880, self.screen().availableGeometry().width() - 40), 485)

    def _reload(self):
        profile = Profile(self.names.text().strip(), self.emails.text().strip())
        if self.profile == profile:
            return
        self.profile = profile
        self.keys = [key_for(row, profile) for row in self.rows]
        if self.cache is not None:
            if not self.rows:
                self.status.setText("当前范围没有论文，仍可保存本人资料。")
            else:
                self.status.setText(f"当前范围共 {len(self.rows)} 篇。选中一行可手动校正，保存后生效。")
        for i in range(len(self.rows)):
            self._display(i)
        self._select()
        self.check.setEnabled(bool(self.rows and self.cache is not None))

    def _decision(self, i):
        key = self.keys[i]
        return self.pending.get(key) or (self.cache or {}).get(key) or Decision()

    def _display(self, i, status=""):
        item = self._decision(i)
        rank, contact = item.values(self.rows[i], self.profile.aliases)
        if item.contact:
            status = "已指定通讯身份"
        elif item.rank:
            status = "已指定顺序  " + (status or item.evidence)
        for j, text in enumerate((rank, contact, status or item.evidence), 1):
            self.table.item(i, j).setText(str(text or ""))
        self.table.item(i, 3).setToolTip(self.table.item(i, 3).text())

    def _select(self):
        i = self.table.currentRow()
        active = i >= 0 and self.cache is not None and bool(self.profile.aliases)
        self.rank.setEnabled(active)
        self.contact.setEnabled(active)
        with QSignalBlocker(self.rank), QSignalBlocker(self.contact):
            self.rank.clear()
            self.rank.addItem("自动判断", None)
            self.contact.setCurrentIndex(0)
            if active:
                for n, name in enumerate(byline(self.rows[i]), 1):
                    self.rank.addItem(f"第 {n} 位  {name}", n)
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
            self.status.setText("请先填写本人署名。")
            return
        self.check.setText("停止检查")
        for widget in (self.names, self.emails, self.buttons):
            widget.setEnabled(False)
        self.status.setText("正在本机读取首页…")
        self.worker = _Check(self)
        self.worker.result.connect(self._result)
        self.worker.finished.connect(self._done)
        self.worker.start()

    def _result(self, i, found, status):
        self.pending[self.keys[i]] = replace(self._decision(i), evidence=found)
        self._display(i, status)
        self.status.setText(f"已检查 {i + 1} / {len(self.rows)} 篇")

    def _done(self):
        self.status.setText(f"本机已检查 {self.worker.count} / {len(self.rows)} 篇。保存后生效，空白表示未知。")
        self.worker.deleteLater()
        self.worker = None
        self.check.setText("检查首页")
        for widget in (self.names, self.emails, self.buttons, self.check):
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
                raise ValueError("本人资料已在其他窗口修改，请重新打开后重试。")
            if self.profile != self.original:
                self.profile.save()
                self.original = self.profile
                self.changed = True
            changes = {key: self.pending[key] for key in self.keys
                       if key in self.pending and self.pending[key] != self.cache.get(key, Decision())}
            if changes:
                save_cache(self.path, self.cache, changes)
                self.changed = True
        except (OSError, ValueError, RecursionError) as exc:
            QMessageBox.warning(self, "未能保存全部署名信息", str(exc))
            return
        super().accept()
