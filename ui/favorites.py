"""本机快捷项。只编辑快捷项，打开原件必须由用户主动触发。"""
import os
import sys
from collections.abc import Mapping
from html import escape
from typing import ClassVar
from unicodedata import normalize

from PySide6.QtCore import (
    QItemSelectionModel,
    QProcess,
    QSignalBlocker,
    Qt,
    QUrl,
    Signal,
)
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

from core.favorites import Favorites, local_path
from core.folder_mapping import folder_map
from core.i18n import tr

MAC = sys.platform == "darwin"


class _FavoriteLabels(Mapping):
    """The main menu and the tabs share the same labels, resolved at widget creation."""

    _names: ClassVar = {"folders": ("常用文件夹", "Favorite Folders"), "files": ("常用文件", "Favorite Files")}

    def __iter__(self):
        return iter(self._names)

    def __len__(self):
        return len(self._names)

    def __getitem__(self, key):
        return tr(*self._names[key])


LABELS = _FavoriteLabels()


def _error(exc):
    message = str(exc)
    return tr(message, {
        "请填写有效的名称或分组，不能包含换行。": "Enter a valid name or group without line breaks.",
        "请选择有效的绝对路径。": "Choose a valid absolute path.",
        "未知的常用项类型。": "Unknown shortcut type.",
        "常用项配置文件是符号链接，请检查配置目录。": "Check the settings folder. favorites.json is a symbolic link.",
        "常用项配置损坏，请先检查配置目录中的 favorites.json。原文件已保留。":
            "Check favorites.json in the settings folder. The original file is unchanged.",
        "无法读取常用项，请检查配置目录的访问权限。": "Cannot read shortcuts. Check settings folder permissions.",
        "常用项正在保存或目录不可写，请稍后重试。": "Shortcuts are busy or the folder is read-only. Try again later.",
        "常用项已在其他窗口修改，请刷新后重试。": "Shortcuts changed in another window. Refresh and try again.",
        "无法保存常用项，请检查配置目录的权限和可用空间。": "Check settings folder permissions and free space.",
        "请选择现有的文件夹。": "Choose an existing folder.",
        "请选择现有的文件。": "Choose an existing file.",
        "常用项已不存在，请刷新后重新选择。": "The shortcut no longer exists. Refresh and select another.",
        "该路径已在常用项中。": "This path is already in Favorites.",
        "每次只能上移或下移一项。": "Move one shortcut at a time.",
    }.get(message, message))


def _fold(text):
    return normalize("NFKC", text).casefold()


def local_paths(mime):
    paths = (u.toLocalFile() for u in mime.urls() if u.isLocalFile() and not u.host())
    return [path for path in paths if local_path(path)]


def _choose(parent, kind, title, multi=False):
    if kind == "folders":
        path = QFileDialog.getExistingDirectory(parent, title, "", QFileDialog.DontResolveSymlinks)
        return [path] if path else []
    if multi:
        return QFileDialog.getOpenFileNames(parent, title, options=QFileDialog.DontResolveSymlinks)[0]
    path = QFileDialog.getOpenFileName(parent, title, options=QFileDialog.DontResolveSymlinks)[0]
    return [path] if path else []


def _launch(path, reveal):
    if not local_path(path):
        return False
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
        self.setWindowTitle(tr("编辑快捷项", "Edit shortcut") if single else
                            tr(f"更改分组（{len(entries)} 项）", f"Change group ({len(entries)} selected)"))
        self.resize(510, 180)
        form = QFormLayout(self)
        form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        first = entries[0]
        if single:
            self.name = QLineEdit(first.name)
            form.addRow(tr("显示名称", "Display name"), self.name)
            line = QHBoxLayout()
            self.path = QLineEdit(page.mapper.local(first.path))
            self.path.setCursorPosition(0)
            line.addWidget(self.path)
            choose = QPushButton(tr("重新选择…", "Browse…"))
            choose.clicked.connect(self.browse)
            line.addWidget(choose)
            form.addRow(tr("路径", "Path"), line)
        self.group = QComboBox()
        self.group.setEditable(True)
        self.group.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.group.addItems(["", *page.groups()])
        self.group.lineEdit().setPlaceholderText(tr("输入或选择分组，留空取消分组",
                                        "Select or enter a group. Leave blank to ungroup."))
        self.group.setCurrentText(first.group if all(e.group == first.group for e in entries) else "")
        form.addRow(tr("分组", "Group"), self.group)
        hint = QLabel(tr("更改仅对快捷项生效，原件的名称和位置不变。",
                         "Only the shortcut changes. The original stays in place."))
        if single and page.db is not None:
            hint.setText(tr("修改路径会同步到其他电脑。只调整当前配置，请右键选“在本机定位”。",
                            "Changing this path affects all computers. To update just this profile, "
                            "right-click the shortcut and choose Locate on this computer."))
        hint.setWordWrap(True)
        form.addRow(hint)
        actions = QDialogButtonBox(QDialogButtonBox.Save | QDialogButtonBox.Cancel)
        actions.button(QDialogButtonBox.Save).setText(tr("保存", "Save"))
        actions.button(QDialogButtonBox.Cancel).setText(tr("取消", "Cancel"))
        actions.accepted.connect(self.save)
        actions.rejected.connect(self.reject)
        form.addRow(actions)

    def browse(self):
        paths = _choose(self, self.page.kind, tr("选择新位置", "Select new location"))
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
            QMessageBox.warning(self, tr("无法保存快捷项", "Could not save shortcut"), _error(error))
            return
        self.accept()


class FavoritesPage(QWidget):
    project_requested = Signal(object)
    allow_projects = False

    def __init__(self, kind, parent=None, *, db=None):
        super().__init__(parent)
        self.db = self._bound_db = db
        self.kind = kind
        self.store = None
        self.noun = tr("文件夹", "folder") if kind == "folders" else tr("文件", "file")
        self.rows = []
        layout = QVBoxLayout(self)
        tools = QHBoxLayout()
        layout.addLayout(tools)
        self.add_button = QPushButton(tr(f"添加{self.noun}…", f"Add {self.noun}…"))
        self.add_button.clicked.connect(self.choose)
        tools.addWidget(self.add_button)
        self.paste_button = QPushButton(tr("粘贴路径", "Paste paths"))
        self.paste_button.setToolTip(tr("粘贴已复制的本机路径或 Finder 中复制的项目，每行一条路径",
                                        "Paste items copied in Finder or local paths, one per line"))
        self.paste_button.clicked.connect(self.paste_paths)
        tools.addWidget(self.paste_button)
        paste = QShortcut(QKeySequence.Paste, self, self.paste_paths)
        paste.setContext(Qt.WidgetWithChildrenShortcut)
        self.search = QLineEdit()
        self.search.setAcceptDrops(False)
        self.search.setClearButtonEnabled(True)
        self.search.setPlaceholderText(tr("搜索名称、分组或路径…", "Search names, groups or paths…"))
        self.search.textChanged.connect(self.filter)
        self.search.returnPressed.connect(self.enter_result)
        tools.addWidget(self.search, 1)
        self.group = QComboBox()
        self.group.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.group.setMinimumContentsLength(8)
        self.group.setMaximumWidth(210)
        self.group.setAccessibleName(tr("按分组筛选", "Filter by group"))
        self.group.currentIndexChanged.connect(self.filter)
        tools.addWidget(self.group)
        self.reset_button = QPushButton(tr("重置", "Reset"))
        self.reset_button.clicked.connect(self.reset)
        tools.addWidget(self.reset_button)
        refresh = QPushButton(tr("刷新", "Refresh"))
        refresh.clicked.connect(self.reload)
        tools.addWidget(refresh)

        self.table = table = QTableWidget(0, 3)
        table.setHorizontalHeaderLabels([tr("名称", "Name"), tr("分组", "Group"), tr("路径", "Path")])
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

        self.open_button = button(tr("打开", "Open"), self.open_selected, "Return", "Enter")
        reveal = tr("在 Finder 中显示", "Show in Finder") if MAC else tr("打开所在目录", "Open containing folder")
        self.reveal_button = button(reveal, self.reveal, "Ctrl+E")
        self.copy_button = button(tr("复制路径", "Copy path"), self.copy_paths, "Ctrl+C")
        actions.addStretch()
        self.edit_button = button(tr("编辑…", "Edit…"), self.edit, "F2")
        move = "Ctrl+Alt+" if MAC else "Ctrl+"
        self.up_button = button(tr("上移", "Move up"), lambda: self.move(-1), move + "Up")
        self.down_button = button(tr("下移", "Move down"), lambda: self.move(1), move + "Down")
        self.remove_button = button(tr("移除", "Remove"), self.remove, "Ctrl+Backspace" if MAC else "Delete")
        self.setFocusProxy(table)
        self.reload()

    def selected(self):
        return [self.rows[i] for i in sorted(index.row() for index in self.table.selectionModel().selectedRows())]

    def groups(self):
        return sorted({entry.group for entry in self.store.entries if entry.group}, key=_fold)

    def reload(self):
        self.mapper = folder_map(self.db)
        switched = self._bound_db is not self.db
        if switched:
            self._bound_db = self.db
            with QSignalBlocker(self.search), QSignalBlocker(self.group):
                self.search.clear()
                self.group.clear()
        try:
            self.store = Favorites(self.kind, db=self.db)
        except (OSError, ValueError) as error:
            self.store = None
            self._render([])
            self.empty.setText(tr(f"无法读取{LABELS[self.kind]}，请检查后刷新。\n{error}",
                                  f"Could not load {LABELS[self.kind]}. Refresh to try again.\n{_error(error)}"))
            return
        self.refresh(set() if switched else None)

    def refresh(self, ids=None, *, clear=False):
        self.mapper = folder_map(self.db)
        group = self.group.currentData()
        with QSignalBlocker(self.group), QSignalBlocker(self.search):
            self.group.clear()
            self.group.addItem(tr("全部分组", "All groups"), None)
            self.group.addItem(tr("未分组", "Ungrouped"), "")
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
                         and all(w in _fold(f"{e.name} {e.group} {e.path} {self.mapper.local(e.path)}") for w in words)]
            self.table.setRowCount(len(self.rows))
            icon = self.style().standardIcon(QStyle.SP_DirIcon if self.kind == "folders" else QStyle.SP_FileIcon)
            for row, entry in enumerate(self.rows):
                path = self.mapper.local(entry.path)
                for col, text in enumerate((entry.name, entry.group or "—", path)):
                    item = QTableWidgetItem(text)
                    if col == 0:
                        item.setIcon(icon)
                    if col == 2 and path != entry.path:
                        item.setToolTip(tr(f"本机　{escape(path)}<br>库中　{escape(entry.path)}",
                                           f"Local　{escape(path)}<br>Original　{escape(entry.path)}"))
                    self.table.setItem(row, col, item)
                if entry.id in ids:
                    index = self.table.model().index(row, 0)
                    self.table.selectionModel().setCurrentIndex(
                        index, QItemSelectionModel.Select | QItemSelectionModel.Rows)
        self.table.setVisible(bool(self.rows))
        self.empty.setVisible(not self.rows)
        self.empty.setText(tr("没有匹配的快捷项，试试重置筛选。", "No matching shortcuts. Try resetting the filters.") if entries else
                           tr(f"将{self.noun}拖到这里，或点击“添加{self.noun}”\n\n只保存本机路径，不复制原件。",
                              f"Drop a {self.noun} here or click “Add {self.noun}”.\n\nOnly the local path is saved."))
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
        self.edit_button.setText(tr("更改分组…", "Change group…") if len(items) > 1 else tr("编辑…", "Edit…"))
        manual = len(items) == 1 and not self.reset_button.isEnabled()
        for button, edge in ((self.up_button, 0), (self.down_button, -1)):
            button.setEnabled(manual and items[0] != self.rows[edge])
            button.setToolTip(tr("重置筛选后可调整顺序", "Reset filters to reorder shortcuts")
                              if self.reset_button.isEnabled() else tr("调整快捷项顺序", "Reorder shortcuts"))
        total = len(self.store.entries) if self.store else 0
        prefix = tr(f"已选 {len(items)} 项", f"Selected {len(items)}") if items else tr(f"共 {total} 项", f"Total {total}")
        if self.reset_button.isEnabled():
            prefix += tr(f"  ·  匹配 {len(self.rows)} 项", f"  ·  Matches {len(self.rows)}")
        help_text = tr("双击打开，可批量拖入。快捷项自动保存在本机。",
                       "Double-click to open. Drop multiple items to add them. Shortcuts save locally.")
        if self.db is not None:
            help_text = tr("双击打开，可批量拖入。快捷项自动保存到当前文献库，原件需单独备份。",
                           "Double-click to open. Shortcuts save to this library. Back up originals separately.")
        path = self.mapper.local(items[0].path) if len(items) == 1 else ""
        if path and not local_path(path):
            help_text = tr("这是其他系统的路径。双击重新选择本机原件。",
                           "Path from another system. Double-click to relink the original on this computer.")
        elif len(items) == 1:
            help_text = path
        self.hint.setText(prefix + "    " + help_text)
        backup = tr("在“设置 → 高级功能 → 保存与备份”中备份快捷项。原件需单独备份。",
                    "Back up shortcuts in Settings → Advanced Features → Saving and backup. Back up originals separately.")
        if self.db is not None:
            backup = tr("换电脑后，若路径不同，请双击重新选择本机原件。",
                        "If the path differs on another computer, double-click to relink the original.")
        self.hint.setToolTip("<qt>" + escape(path) + "</qt>" if len(items) == 1 else backup)

    def choose(self):
        paths = _choose(self, self.kind, tr(f"添加{self.noun}", f"Add {self.noun}"), multi=True)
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
            self.hint.setText(tr(f"请在文件管理器中复制{self.noun}或完整路径后粘贴。",
                                 f"Copy a {self.noun} or its full path in your file manager before pasting."))

    def add_paths(self, paths):
        if self.store is None:
            return
        paths = list(paths)
        self.table.selectionModel().clear()
        try:
            added, repeated, invalid = self.store.add(paths, group=self.group.currentData() or "")
        except (OSError, ValueError) as error:
            QMessageBox.warning(self, tr("无法添加快捷项", "Could not add shortcut"), _error(error))
            return
        if added:
            with QSignalBlocker(self.search):
                self.search.clear()
            self.refresh({e.id for e in added})
            self.table.setFocus()
        elif repeated:
            self.refresh(self.store.matching_ids(paths), clear=True)
            self.table.setFocus()
        info = [tr(f"已添加 {len(added)} 项", f"Added {len(added)}")]
        if added:
            info.append(tr("已保存到当前文献库", "Saved to this library")
                        if self.db is not None else tr("已保存到本机", "Saved locally"))
        if repeated:
            info.append(tr(f"跳过 {repeated} 项重复路径", f"Skipped duplicates {repeated}"))
        if invalid:
            info.append(tr(f"{invalid} 项不可用或类型不符，请拖入{self.noun}",
                           f"Unavailable or wrong type ({invalid}). Drop a {self.noun} instead."))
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
        path = self.mapper.local(entry.path)
        if not local_path(path) or not valid(path):
            message = tr(f"原件可能在另一台电脑或已移动。要在本机重新选择{self.noun}吗？",
                         f"The item may have moved. Relink the {self.noun} here?")
            if self.db is not None:
                message = tr(f"要在这台电脑上重新定位{self.noun}吗？只更新当前目录配置。",
                             f"Locate this {self.noun} on this computer? Only this folder profile will change.")
            answer = QMessageBox.question(self, tr("路径不可用", "Path unavailable"),
                message + "\n" + path,
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if answer == QMessageBox.Yes:
                if self.db is not None:
                    self.locate(entry)
                    return
                paths = _choose(self, self.kind, tr("重新绑定快捷项", "Relink shortcut"))
                if paths:
                    self._write(self.store.edit, {entry.id}, entry.id,
                                name=entry.name, path=paths[0], group=entry.group)
            return
        if not _launch(path, reveal):
            QMessageBox.warning(self, tr("无法打开", "Could not open item"), tr("请检查系统访问权限和默认打开程序。",
                                        "Check file permissions and the default application."))

    def locate(self, entry):
        from ui.folder_mapping import configure_folders
        configure_folders(self, self.db, entry.path, file=self.kind == "files")

    def copy_paths(self):
        entries = self.selected()
        if entries:
            QApplication.clipboard().setText("\n".join(self.mapper.local(e.path) for e in entries))
            self.hint.setText(tr(f"已复制 {len(entries)} 条完整路径", f"Copied full paths ({len(entries)})"))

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
            QMessageBox.warning(self, tr("无法更新快捷项", "Could not update shortcut"), _error(error))
            return
        self.refresh(ids)

    def move(self, offset):
        if (self.up_button if offset < 0 else self.down_button).isEnabled():
            entry, = self.selected()
            self._write(self.store.move, {entry.id}, entry.id, offset)

    def remove(self):
        items = self.selected()
        if items and QMessageBox.question(self, tr("移除快捷项", "Remove shortcuts"),
                tr(f"从{LABELS[self.kind]}中移除所选 {len(items)} 项？磁盘上的原件会保留。",
                   f"Remove the selection ({len(items)}) from {LABELS[self.kind]}? The originals will remain on disk."),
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
        if len(entries) == 1 and self.db is not None:
            menu.addAction(tr("在本机定位…", "Locate on this computer…"), lambda: self.locate(entries[0]))
        if self.kind == "folders" and self.allow_projects and len(entries) == 1 and local_path(self.mapper.local(entries[0].path)):
            menu.addAction(tr("从此目录新建项目…", "New project from folder…"), lambda: self.project_requested.emit(entries[0]))
            menu.addSeparator()
        for button in (self.open_button, self.reveal_button, self.copy_button, None, self.edit_button,
                       self.up_button, self.down_button, None, self.remove_button):
            if button is None:
                menu.addSeparator()
            else:
                menu.addAction(button.text(), button.click).setEnabled(button.isEnabled())
        menu.exec(self.table.viewport().mapToGlobal(pos))
        menu.deleteLater()
