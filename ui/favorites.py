"""本机快捷项。只编辑快捷项，打开原件必须由用户主动触发。"""
import os
import sys
from html import escape
from unicodedata import normalize

from PySide6.QtCore import QItemSelectionModel, QProcess, QSignalBlocker, Qt, QUrl, Signal
from PySide6.QtGui import QDesktopServices, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QDialog,
    QDialogButtonBox,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QStyle,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.favorites import Favorites

MAC = sys.platform == "darwin"
LABELS = {"folders": "常用文件夹", "files": "常用文件"}


def _fold(text):
    return normalize("NFKC", text).casefold()


def local_paths(mime):
    paths = (u.toLocalFile() for u in mime.urls() if u.isLocalFile() and not u.host())
    return [path for path in paths if os.path.isabs(path) and not path.startswith(("//", "\\\\"))]


def _choose(parent, kind, title, multi=False):
    if kind == "folders":
        path = QFileDialog.getExistingDirectory(parent, title, "", QFileDialog.DontResolveSymlinks)
        return [path] if path else []
    if multi:
        return QFileDialog.getOpenFileNames(parent, title, options=QFileDialog.DontResolveSymlinks)[0]
    path = QFileDialog.getOpenFileName(parent, title, options=QFileDialog.DontResolveSymlinks)[0]
    return [path] if path else []


def _launch(path, reveal):
    if reveal and MAC:
        # 直接传递绝对路径参数，Finder 选中目标。不要用 shell 拼接文件名。
        return QProcess.startDetached("/usr/bin/open", ["-R", path])[0]
    return QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(path) if reveal else path))


class _Editor(QDialog):
    """多选时只改分组，单选时可同时改显示名称和位置。"""

    def __init__(self, page, entries):
        super().__init__(page)
        self.page = page
        self.entries = entries
        single = len(entries) == 1
        self.setWindowTitle("编辑快捷项" if single else f"更改分组（{len(entries)} 项）")
        self.resize(510, 180)
        form = QFormLayout(self)
        first = entries[0]
        if single:
            self.name = QLineEdit(first.name)
            form.addRow("显示名称", self.name)
            line = QHBoxLayout()
            self.path = QLineEdit(first.path)
            self.path.setCursorPosition(0)
            line.addWidget(self.path)
            choose = QPushButton("重新选择…")
            choose.clicked.connect(self.browse)
            line.addWidget(choose)
            form.addRow("路径", line)
        self.group = QComboBox()
        self.group.setEditable(True)
        self.group.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.group.addItems(["", *page.groups()])
        self.group.lineEdit().setPlaceholderText("输入或选择分组，留空取消分组")
        self.group.setCurrentText(first.group if all(e.group == first.group for e in entries) else "")
        form.addRow("分组", self.group)
        form.addRow(QLabel("更改仅对本机快捷项生效，原件的名称和位置不变。"))
        actions = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        actions.button(QDialogButtonBox.Save).setText("保存")
        actions.button(QDialogButtonBox.Cancel).setText("取消")
        actions.accepted.connect(self.save)
        actions.rejected.connect(self.reject)
        form.addRow(actions)

    def browse(self):
        paths = _choose(self, self.page.kind, "选择新位置")
        if paths:
            self.path.setText(paths[0])

    def save(self):
        group = self.group.currentText().strip()
        try:
            if len(self.entries) == 1:
                self.page.store.edit(self.entries[0].id, name=self.name.text().strip(),
                                     path=self.path.text(), group=group)
            else:
                self.page.store.regroup([e.id for e in self.entries], group)
        except (ValueError, OSError) as error:
            QMessageBox.warning(self, "无法保存快捷项", str(error))
            return
        self.accept()


class FavoritesPage(QWidget):
    project_requested = Signal(object)
    allow_projects = False

    def __init__(self, kind, parent=None):
        super().__init__(parent)
        self.kind = kind
        self.store = None
        self.noun = LABELS[kind][2:]
        self.rows = []
        layout = QVBoxLayout(self)
        tools = QHBoxLayout()
        layout.addLayout(tools)
        self.add_button = QPushButton(f"添加{self.noun}…")
        self.add_button.clicked.connect(self.choose)
        tools.addWidget(self.add_button)
        self.paste_button = QPushButton("粘贴路径")
        self.paste_button.setToolTip("粘贴已复制的本机路径或 Finder 中复制的项目，每行一条路径")
        self.paste_button.clicked.connect(self.paste_paths)
        tools.addWidget(self.paste_button)
        paste = QShortcut(QKeySequence.Paste, self, self.paste_paths)
        paste.setContext(Qt.WidgetWithChildrenShortcut)
        self.search = QLineEdit()
        self.search.setAcceptDrops(False)
        self.search.setClearButtonEnabled(True)
        self.search.setPlaceholderText("搜索名称、分组或路径…")
        self.search.textChanged.connect(self.filter)
        self.search.returnPressed.connect(self.enter_result)
        tools.addWidget(self.search, 1)
        self.group = QComboBox()
        self.group.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.group.setMinimumContentsLength(8)
        self.group.setMaximumWidth(210)
        self.group.setAccessibleName("按分组筛选")
        self.group.currentIndexChanged.connect(self.filter)
        tools.addWidget(self.group)
        self.reset_button = QPushButton("重置")
        self.reset_button.clicked.connect(self.reset)
        tools.addWidget(self.reset_button)
        refresh = QPushButton("刷新")
        refresh.clicked.connect(self.reload)
        tools.addWidget(refresh)

        self.table = table = QTableWidget(0, 3)
        table.setHorizontalHeaderLabels(["名称", "分组", "路径"])
        table.verticalHeader().hide()
        table.verticalHeader().setDefaultSectionSize(max(34, self.fontMetrics().height() + 12))
        table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        table.setColumnWidth(0, 245)
        table.setColumnWidth(1, 145)
        table.setTextElideMode(Qt.ElideMiddle)
        table.setWordWrap(False)
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setSelectionMode(QAbstractItemView.ExtendedSelection)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setAlternatingRowColors(True)
        table.itemSelectionChanged.connect(self._state)
        table.cellDoubleClicked.connect(lambda row, col: self.open_entry(self.rows[row]))
        table.setContextMenuPolicy(Qt.CustomContextMenu)
        table.customContextMenuRequested.connect(self.context_menu)
        layout.addWidget(table, 1)
        self.empty = QLabel()
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setTextFormat(Qt.PlainText)
        self.empty.setWordWrap(True)
        layout.addWidget(self.empty, 1)

        self.hint = QLabel()
        self.hint.setTextFormat(Qt.PlainText)
        self.hint.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        layout.addWidget(self.hint)
        actions = QHBoxLayout()
        layout.addLayout(actions)

        def button(text, handler, *keys):
            item = QPushButton(text)
            item.clicked.connect(handler)
            actions.addWidget(item)
            for key in keys:
                shortcut = QShortcut(QKeySequence(key), table, handler)
                shortcut.setContext(Qt.WidgetShortcut)
            if keys:
                item.setToolTip(text + "  " + QKeySequence(keys[0]).toString(QKeySequence.NativeText))
            return item

        self.open_button = button("打开", self.open_selected, "Return", "Enter")
        self.reveal_button = button("在 Finder 中显示" if MAC else "打开所在目录", self.reveal, "Ctrl+E")
        self.copy_button = button("复制路径", self.copy_paths, "Ctrl+C")
        actions.addStretch()
        self.edit_button = button("编辑…", self.edit, "F2")
        move = "Ctrl+Alt+" if MAC else "Ctrl+"
        self.up_button = button("上移", lambda: self.move(-1), move + "Up")
        self.down_button = button("下移", lambda: self.move(1), move + "Down")
        self.remove_button = button("移除", self.remove, "Ctrl+Backspace" if MAC else "Delete")
        self.setFocusProxy(table)
        self.reload()

    def selected(self):
        return [self.rows[i] for i in sorted(index.row() for index in self.table.selectionModel().selectedRows())]

    def groups(self):
        return sorted({entry.group for entry in self.store.entries if entry.group}, key=_fold)

    def reload(self):
        try:
            self.store = Favorites(self.kind)
        except (OSError, ValueError) as error:
            self.store = None
            self._render([])
            self.empty.setText(f"无法读取{LABELS[self.kind]}，请检查本机设置后刷新。\n{error}")
            return
        self.refresh()

    def refresh(self, ids=None, *, clear=False):
        group = self.group.currentData()
        with QSignalBlocker(self.group), QSignalBlocker(self.search):
            self.group.clear()
            self.group.addItem("全部分组", None)
            self.group.addItem("未分组", "")
            for name in self.groups():
                self.group.addItem(name, name)
            if clear:
                self.search.clear()
            elif group is not None:
                self.group.setCurrentIndex(max(0, self.group.findData(group)))
        self._render(ids)

    def reset(self):
        if self.store:
            self.refresh(clear=True)

    def filter(self):
        self._render()

    def _render(self, ids=None):
        if ids is None:
            ids = {entry.id for entry in self.selected()}
        group = self.group.currentData()
        words = _fold(self.search.text()).split()
        entries = self.store.entries if self.store else []
        with QSignalBlocker(self.table):
            self.table.setRowCount(0)
            self.rows = [e for e in entries if (group is None or e.group == group)
                         and all(w in _fold(f"{e.name} {e.group} {e.path}") for w in words)]
            self.table.setRowCount(len(self.rows))
            icon = self.style().standardIcon(QStyle.SP_DirIcon if self.kind == "folders" else QStyle.SP_FileIcon)
            for row, entry in enumerate(self.rows):
                for col, text in enumerate((entry.name, entry.group or "—", entry.path)):
                    item = QTableWidgetItem(text)
                    if col == 0:
                        item.setIcon(icon)
                    self.table.setItem(row, col, item)
                if entry.id in ids:
                    index = self.table.model().index(row, 0)
                    self.table.selectionModel().setCurrentIndex(
                        index, QItemSelectionModel.Select | QItemSelectionModel.Rows)
        self.table.setVisible(bool(self.rows))
        self.empty.setVisible(not self.rows)
        self.empty.setText("没有匹配的快捷项，试试重置筛选。" if entries else
                           f"将{self.noun}拖到这里，或点击“添加{self.noun}”\n\n只保存本机路径，不复制原件。")
        self.add_button.setEnabled(self.store is not None)
        self.paste_button.setEnabled(self.store is not None)
        self.reset_button.setEnabled(bool(words) or group is not None)
        self._state()

    def _state(self):
        items = self.selected()
        for button in (self.open_button, self.reveal_button):
            button.setEnabled(len(items) == 1)
        for button in (self.edit_button, self.copy_button, self.remove_button):
            button.setEnabled(bool(items))
        self.edit_button.setText("更改分组…" if len(items) > 1 else "编辑…")
        manual = len(items) == 1 and not self.reset_button.isEnabled()
        for button, edge in ((self.up_button, 0), (self.down_button, -1)):
            button.setEnabled(manual and items[0] != self.rows[edge])
            button.setToolTip("重置筛选后可调整顺序" if self.reset_button.isEnabled() else "调整快捷项顺序")
        total = len(self.store.entries) if self.store else 0
        prefix = f"已选 {len(items)} 项" if items else f"共 {total} 项"
        if self.reset_button.isEnabled():
            prefix += f"  ·  匹配 {len(self.rows)} 项"
        self.hint.setText(prefix + "    " + (items[0].path if len(items) == 1 else "双击打开，支持拖入多个快捷项"))
        self.hint.setToolTip("<qt>" + escape(items[0].path) + "</qt>" if len(items) == 1 else "")

    def choose(self):
        paths = _choose(self, self.kind, f"添加{self.noun}", multi=True)
        if paths:
            self.add_paths(paths)

    def paste_paths(self):
        mime = QApplication.clipboard().mimeData()
        paths = local_paths(mime) if mime and mime.hasUrls() else []
        if mime and not mime.hasUrls():
            paths = [os.path.expanduser(line) for line in mime.text().splitlines() if line.strip()]
        if paths:
            self.add_paths(paths)
        else:
            self.hint.setText(f"请在文件管理器中复制{self.noun}或完整路径后粘贴。")

    def add_paths(self, paths):
        if self.store is None:
            return
        paths = list(paths)
        self.table.selectionModel().clear()
        try:
            added, repeated, invalid = self.store.add(paths, group=self.group.currentData() or "")
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, "无法添加快捷项", str(error))
            return
        if added:
            with QSignalBlocker(self.search):
                self.search.clear()
            self.refresh({e.id for e in added})
            self.table.setFocus()
        elif repeated:
            self.refresh(self.store.matching_ids(paths), clear=True)
            self.table.setFocus()
        info = [f"已添加 {len(added)} 项"]
        if repeated:
            info.append(f"跳过 {repeated} 项重复路径")
        if invalid:
            info.append(f"{invalid} 项不可用或类型不符，请拖入{self.noun}")
        self.hint.setText("  ·  ".join(info))
        self.hint.setToolTip(self.hint.text())

    def enter_result(self):
        if self.rows:
            self.table.setFocus()
            self.table.selectRow(0)
            if len(self.rows) == 1:
                self.open_selected()

    def open_selected(self):
        items = self.selected()
        if len(items) == 1:
            self.open_entry(items[0])

    def reveal(self):
        items = self.selected()
        if len(items) == 1:
            self.open_entry(items[0], reveal=True)

    def open_entry(self, entry, reveal=False):
        valid = os.path.isdir if self.kind == "folders" else os.path.isfile
        if not valid(entry.path):
            answer = QMessageBox.question(self, "路径不可用",
                f"原位置可能已移动，或磁盘尚未连接。要重新选择{self.noun}吗？\n{entry.path}",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if answer == QMessageBox.Yes:
                paths = _choose(self, self.kind, "重新绑定快捷项")
                if paths:
                    self._write(self.store.edit, {entry.id}, entry.id,
                                name=entry.name, path=paths[0], group=entry.group)
            return
        if not _launch(entry.path, reveal):
            QMessageBox.warning(self, "无法打开", "请检查系统访问权限和默认打开程序。")

    def copy_paths(self):
        entries = self.selected()
        if entries:
            QApplication.clipboard().setText("\n".join(e.path for e in entries))
            self.hint.setText(f"已复制 {len(entries)} 条完整路径")

    def edit(self):
        entries = self.selected()
        if not entries:
            return
        dialog = _Editor(self, entries)
        if dialog.exec() == QDialog.Accepted:
            self.refresh({e.id for e in entries}, clear=True)
        dialog.deleteLater()

    def _write(self, fn, ids, *args, **kwargs):
        try:
            fn(*args, **kwargs)
        except (ValueError, OSError) as error:
            QMessageBox.warning(self, "无法更新快捷项", str(error))
            return
        self.refresh(ids)

    def move(self, offset):
        if (self.up_button if offset < 0 else self.down_button).isEnabled():
            entry, = self.selected()
            self._write(self.store.move, {entry.id}, entry.id, offset)

    def remove(self):
        items = self.selected()
        if items and QMessageBox.question(self, "移除快捷项",
                f"从{LABELS[self.kind]}中移除所选 {len(items)} 项？磁盘上的原件会保留。",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes:
            self._write(self.store.remove, set(), [e.id for e in items])

    def context_menu(self, pos):
        row = self.table.rowAt(pos.y())
        if row < 0:
            return
        if not self.table.selectionModel().isRowSelected(row):
            self.table.selectRow(row)
        menu = QMenu(self)
        entries = self.selected()
        if self.kind == "folders" and self.allow_projects and len(entries) == 1:
            menu.addAction("从此目录新建项目…", lambda: self.project_requested.emit(entries[0]))
            menu.addSeparator()
        for button in (self.open_button, self.reveal_button, self.copy_button, None, self.edit_button,
                       self.up_button, self.down_button, None, self.remove_button):
            if button is None:
                menu.addSeparator()
            else:
                menu.addAction(button.text(), button.click).setEnabled(button.isEnabled())
        menu.exec(self.table.viewport().mapToGlobal(pos))
        menu.deleteLater()
