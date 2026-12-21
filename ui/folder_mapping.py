"""Relocate one link in place, or map a common parent in the selected profile."""
import os
import sqlite3
from collections import Counter
from html import escape

from PySide6.QtCore import QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from core.favorites import stored_path
from core.folder_mapping import (
    FolderMap,
    new_profile_name,
    read_mappings,
    save_mappings,
    select_profile,
)
from core.i18n import tr
from db.advanced import AdvancedStore
from db.folder_profiles import delete_profile, profiles, save_profile
from db.projects import ProjectStore

_ERRORS = (ValueError, OSError, RecursionError, sqlite3.Error)


def profile_label(mapping):
    return mapping.profile.name if mapping.profile else tr("原始路径", "Original paths")


def _folders(db):
    """Suggest saved directories and their common parents without opening any files."""
    data = AdvancedStore(db).snapshot()
    favorites = data["favorites.json"]
    folders = [stored_path(e["path"]) for e in favorites.get("folders", [])]
    folders.extend(stored_path(e["path"]).parent for e in favorites.get("files", []))
    folders.extend(stored_path(p) for project in ProjectStore(db).snapshot()[0] for p in project.folders)
    # Idea sources may be files or directories. Include their parents and skip URLs.
    folders.extend(path.parent for idea in data["research_ideas.json"]["ideas"]
                   for source in idea["sources"] if (path := stored_path(source)))
    counts = Counter()
    for path in folders:
        if path and ".." not in path.parts:
            counts.update(p for p in (path, *path.parents) if len(p.parts) > 1)
    return counts


def _choose(parent, original, profile, *, file=False):
    caption = tr(f"定位到「{profile}」 · {original.name}", f"Locate in {profile} · {original.name}")
    if file:
        return QFileDialog.getOpenFileName(parent, caption, options=QFileDialog.DontResolveSymlinks)[0]
    return QFileDialog.getExistingDirectory(parent, caption, "", QFileDialog.DontResolveSymlinks)


def _set(db, current, original, target):
    pairs = [(str(a), str(b)) for a, b in current.pairs if a != original]
    if target and stored_path(FolderMap.build(current.library_dir, pairs).local(str(original))) != stored_path(target):
        pairs.append((str(original), target))
    return save_mappings(db, pairs, expected=current)


def _warning(parent, exc):
    message = str(exc) if isinstance(exc, ValueError) else ""
    QMessageBox.warning(parent, tr("目录配置", "Folder profiles"),
                        message or tr("无法读取文献库或保存本机设置，请检查文件和目录权限。",
                                      "Cannot read the library or save local settings. Check file permissions."))


class FolderMappingDialog(QDialog):
    def __init__(self, parent, db, current):
        super().__init__(parent)
        self.db = db
        self.mapping = current
        self.setWindowTitle(tr("目录配置", "Folder profiles"))
        self.resize(min(760, self.screen().availableGeometry().width() - 32), 470)
        box = QVBoxLayout(self)
        top = QHBoxLayout()
        top.addWidget(QLabel(tr("本机使用", "Use on this computer")))
        self.selector = QComboBox()
        self.selector.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.selector.currentIndexChanged.connect(self._switch)
        top.addWidget(self.selector, 1)
        self.create = QPushButton(tr("新建…", "New…"))
        self.create.clicked.connect(lambda: self._name(False))
        self.rename = QPushButton(tr("改名…", "Rename…"))
        self.rename.clicked.connect(lambda: self._name(True))
        self.delete = QPushButton(tr("删除配置…", "Delete profile…"))
        self.delete.clicked.connect(self._delete)
        for button in (self.create, self.rename, self.delete):
            top.addWidget(button)
        box.addLayout(top)
        hint = QLabel(tr(
            "每台电脑会记住自己的选择。配置随库同步，位置不同请选用不同配置。"
            "目录分散时，在项目或常用项上单独定位。共用上级目录时，在这里一次设置，单独定位优先。",
            "Each computer remembers its selection. Profiles sync with the library. Choose different profiles for "
            "different locations. Map a common parent here or locate individual links in Projects or Favorites. "
            "Individual locations take priority."))
        hint.setWordWrap(True)
        box.addWidget(hint)
        form = QHBoxLayout()
        form.addWidget(QLabel(tr("库中目录", "Original folder")))
        self.source = QComboBox()
        self.source.setEditable(True)
        self.source.setInsertPolicy(QComboBox.NoInsert)
        self.source.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.source.lineEdit().setPlaceholderText(tr("选择或输入上级目录", "Select or enter a parent folder"))
        # Suggestions are optional. A broken shortcut or project must not block
        # access to profiles and manually entered parent paths.
        try:
            self.counts = _folders(db)
        except _ERRORS:
            self.counts = None
        for folder in sorted(self.counts or (), key=lambda p: (-self.counts[p], -len(p.parts), str(p))):
            self.source.addItem(str(folder))
        self.source.setCurrentIndex(-1)
        form.addWidget(self.source, 1)
        self.choose = QPushButton(tr("选择本机目录…", "Choose local folder…"))
        self.choose.clicked.connect(self._add)
        form.addWidget(self.choose)
        box.addLayout(form)
        self.note = QLabel()
        self.note.setWordWrap(True)
        self.note.setTextFormat(Qt.PlainText)
        box.addWidget(self.note)
        self.source.currentTextChanged.connect(self._preview)
        self.table = QTableWidget(0, 2)
        self.table.setHorizontalHeaderLabels([tr("库中原路径", "Original path"), tr("当前配置中的位置", "Location in this profile")])
        self.table.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.table.setSelectionBehavior(QAbstractItemView.SelectRows)
        self.table.setSelectionMode(QAbstractItemView.SingleSelection)
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.verticalHeader().hide()
        box.addWidget(self.table)
        buttons = QHBoxLayout()
        self.remove = QPushButton(tr("移除所选对应关系", "Remove mapping"))
        self.remove.clicked.connect(self._remove)
        self.table.itemSelectionChanged.connect(lambda: self.remove.setEnabled(bool(self.table.selectedItems())))
        buttons.addWidget(self.remove)
        buttons.addStretch()
        close = QPushButton(tr("关闭", "Close"))
        close.clicked.connect(self.accept)
        buttons.addWidget(close)
        box.addLayout(buttons)
        self._populate()

    def _switch(self):
        try:
            self.mapping = select_profile(self.db, self.selector.currentData())
            self._populate()
        except _ERRORS as exc:
            _warning(self, exc)
            with QSignalBlocker(self.selector):
                self.selector.setCurrentIndex(self.selector.findData(self.mapping.profile.id if self.mapping.profile else ""))

    def _name(self, rename):
        original = self.mapping.profile if rename else None
        try:
            name, ok = QInputDialog.getText(
                self, tr("目录配置", "Folder profiles"),
                tr("配置名称，例如“办公室 Mac”或“家里 Windows”", "Profile name, for example Office Mac or Home Windows"),
                text=original.name if original else new_profile_name(self.db))
            if ok:
                saved = save_profile(self.db, name, original.pairs if original else (), original=original)
                self.mapping = select_profile(self.db, saved.id)
                self._populate()
        except _ERRORS as exc:
            _warning(self, exc)

    def _delete(self):
        profile = self.mapping.profile
        if not profile or QMessageBox.question(
                self, tr("删除目录配置", "Delete folder profile"),
                tr(f"从文献库删除「{profile.name}」？使用它的电脑将回到原始路径。保留项目、快捷项和磁盘原件。",
                   f"Delete {profile.name} from the library? Computers using it will revert to original paths. "
                   "Projects, shortcuts and files will be kept."),
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        try:
            delete_profile(self.db, profile)
            self.mapping = read_mappings(self.db)
            self._populate()
        except _ERRORS as exc:
            _warning(self, exc)

    def _populate(self):
        active = self.mapping.profile
        with QSignalBlocker(self.selector):
            self.selector.clear()
            self.selector.addItem(tr("原始路径", "Original paths"), "")
            for p in profiles(self.db):
                self.selector.addItem(p.name, p.id)
            self.selector.setCurrentIndex(self.selector.findData(active.id if active else ""))
        self.rename.setEnabled(bool(active))
        self.delete.setEnabled(bool(active))
        self.source.setEnabled(bool(active))
        self.source.setCurrentIndex(-1)
        self.source.clearEditText()
        self._preview()
        self.table.clearSelection()
        self.remove.setEnabled(False)
        self.table.setRowCount(len(self.mapping.pairs))
        for i, pair in enumerate(self.mapping.pairs):
            for col, path in enumerate(pair):
                item = QTableWidgetItem(str(path))
                item.setToolTip(escape(str(path)))
                self.table.setItem(i, col, item)

    def _preview(self):
        if not self.mapping.profile:
            self.choose.setEnabled(False)
            self.note.setText(tr("当前使用库中的原始路径。如需调整，请新建或选择一套目录配置。",
                                 "Using original library paths. Create or choose a profile to customize them."))
            return
        path = stored_path(self.source.currentText())
        self.choose.setEnabled(bool(path and len(path.parts) > 1))
        self.source.setToolTip(escape(self.source.currentText()))
        if self.counts is None:
            self.note.setText(tr("无法加载目录建议。可手动输入原目录，请检查常用项、研究想法和项目台账。",
                                 "Folder suggestions unavailable. Enter an original folder manually. "
                                 "Check Favorites, Ideas and Projects."))
            return
        n = self.counts[path]
        self.note.setText(tr(f"此目录下有 {n} 条已保存的路径。选择后立即保存，原路径保留。",
                             f"Saved links under this folder: {n}. Changes save immediately. Original paths are kept.")
                          if path else tr("仅当两台电脑的目录位置不同时才需要设置。",
                                          "Use this only when folders have different locations on your computers."))

    def _apply(self, source, target):
        try:
            self.mapping = _set(self.db, self.mapping, source, target)
        except _ERRORS as exc:
            _warning(self, exc)
            return
        self._populate()
        self.note.setText(tr("已保存到当前配置，其他配置保持不变。", "Saved to this profile. Other profiles are unchanged."))

    def _add(self):
        source = stored_path(self.source.currentText())
        if source and (target := _choose(self, source, profile_label(self.mapping))):
            self._apply(source, target)

    def _remove(self):
        if self.table.selectedItems():
            self._apply(self.mapping.pairs[self.table.currentRow()][0], "")


def configure_folders(parent, db, original="", *, file=False, select=None):
    """A direct action needs just one native picker. Never change the shared record."""
    if db is None:
        return False
    try:
        previous = read_mappings(db)
        if select is not None:
            current = select_profile(db, select)
        elif original:
            source = stored_path(original)
            if not source:
                raise ValueError(tr("无法识别原路径。", "Unrecognized original path."))
            name = previous.profile.name if previous.profile else new_profile_name(db)
            target = _choose(parent, source, name, file=file)
            if not target or not (os.path.isfile if file else os.path.isdir)(target):
                return False
            current = _set(db, previous, source, target)
        else:
            dialog = FolderMappingDialog(parent, db, previous)
            dialog.exec()
            current = dialog.mapping
            dialog.deleteLater()
    except _ERRORS as exc:
        _warning(parent, exc)
        return False
    if current != previous:
        window = parent.window()
        if hasattr(window, "refresh_mapped_paths"):
            window.refresh_mapped_paths(db)
        elif hasattr(parent, "reload"):
            parent.reload()
    return True


def populate_menu(menu, window):
    menu.clear()
    db = window.db
    if not db or window._library_busy():
        menu.addAction(tr("请先打开空闲的文献库", "Open a library and wait for active tasks")).setEnabled(False)
        return
    try:
        options = profiles(db)
        active = read_mappings(db, options).profile
    except _ERRORS:
        menu.addAction(tr("无法读取目录配置", "Cannot read folder profiles")).setEnabled(False)
        return
    for key, name in [("", tr("原始路径", "Original paths")), *((p.id, p.name) for p in options)]:
        action = menu.addAction(name.replace("&", "&&"))
        action.setCheckable(True)
        action.setChecked(key == (active.id if active else ""))
        action.triggered.connect(lambda _, key=key: configure_folders(window, db, select=key))
    menu.addSeparator()
    menu.addAction(tr("管理配置…", "Manage profiles…"), lambda: configure_folders(window, db))
