"""随手记录研究想法，按需关联本地素材或分析。"""
import os
from dataclasses import replace
from html import escape

from PySide6.QtCore import QSignalBlocker, Qt, QTimer, QUrl
from PySide6.QtGui import QDesktopServices
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QHBoxLayout,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from core.folder_mapping import folder_map
from core.i18n import tr
from core.ideas import STAGES, Idea, IdeaStore, local_path, web_link
from ui.favorites import MAC, _launch, local_paths


def _error(exc):
    message = str(exc)
    return tr(message, {
        "文字中含有无效字符。": "The text contains invalid characters.",
        "请检查想法标题或状态。": "Check the title and stage.",
        "请添加本机文件、文件夹或 HTTP(S) 网页链接。": "Add a local file, folder or HTTP(S) link.",
        "研究想法文件是符号链接，请检查配置目录。": "Check the settings folder. research_ideas.json is a symbolic link.",
        "请检查 research_ideas.json 的内容。原文件已保留。": "Check research_ideas.json. The original file is unchanged.",
        "想法已不存在，请刷新。": "This idea no longer exists. Refresh the list.",
        "研究想法正在保存或配置目录不可写，请稍后重试。": "Ideas are busy or the folder is read-only. Try again later.",
        "研究想法已在其他窗口变更。请复制要保留的文字，放弃本次编辑后刷新。":
            "Ideas changed in another window. Copy any text you want to keep before discarding changes and refreshing.",
    }.get(message, message))


def _stage_label(stage):
    return tr(stage, {"待验证": "To verify", "进行中": "In progress", "已搁置": "On hold"}.get(stage, stage))


def _label(idea):
    if not (idea.title.strip() or idea.note.strip() or idea.analysis.strip() or idea.sources):
        return tr("未命名想法", "Untitled idea")
    return idea.label()


class IdeasPage(QWidget):
    def __init__(self, parent=None, *, db=None):
        super().__init__(parent)
        self.db = self._bound_db = db
        self.setAcceptDrops(True)
        self._timer = QTimer(self, interval=450, singleShot=True)
        self._timer.timeout.connect(self.finish_edit)
        self.store = self._active = None
        self._query = ""
        split = QSplitter(Qt.Horizontal)
        split.setChildrenCollapsible(False)
        QVBoxLayout(self).addWidget(split)
        left = QWidget()
        split.addWidget(left)
        left_layout = QVBoxLayout(left)
        self.search = QLineEdit()
        self.search.setPlaceholderText(tr("搜索想法…", "Search ideas…"))
        self.search.setToolTip(tr("搜索标题、笔记、素材、阶段和分析", "Search titles, notes, sources, stages and analysis"))
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._filter)
        self.new_button = QPushButton(tr("新想法", "New idea"))
        self.new_button.clicked.connect(self._new)
        top = QHBoxLayout()
        top.addWidget(self.search, 1)
        top.addWidget(self.new_button)
        left_layout.addLayout(top)
        self.list = QListWidget()
        self.list.setSpacing(3)
        self.list.currentItemChanged.connect(self._select)
        left_layout.addWidget(self.list)
        self.count = QLabel()
        left_layout.addWidget(self.count)
        saving = QLabel(tr("笔记自动保存到本机。素材只保存路径或链接。",
                           "Notes save locally as you type. Sources are saved as paths or links."))
        saving.setWordWrap(True)
        saving.setToolTip(tr("可在“设置 → 高级功能 → 保存与备份”中导出。素材原件需单独备份。",
                             "Export via Settings → Advanced Features → Saving and backup. Back up originals separately."))
        if db is not None:
            saving.setText(tr("笔记自动保存到当前文献库。素材只保存路径或链接，原件需另行备份。",
                              "Notes save to this library. Sources are links only. Back up originals separately."))
            saving.setToolTip(tr("换电脑后可在「设置 → 目录配置」中切换本机使用的目录。",
                                 "Choose this computer’s folders in Settings → Folder Profiles."))
        left_layout.addWidget(saving)

        self.editor = QWidget()
        split.addWidget(self.editor)
        split.setSizes([275, 680])
        split.setStretchFactor(1, 1)
        right = QVBoxLayout(self.editor)
        title_row = QHBoxLayout()
        self.title = QLineEdit()
        self.title.setMaxLength(2147483647)
        self.title.setPlaceholderText(tr("想法标题（可留空）", "Idea title (optional)"))
        font = self.title.font()
        font.setBold(True)
        self.title.setFont(font)
        self.stage = QComboBox()
        for stage in STAGES:
            self.stage.addItem(_stage_label(stage), stage)
        title_row.addWidget(self.title, 1)
        title_row.addWidget(self.stage)
        right.addLayout(title_row)
        self.note = QPlainTextEdit()
        self.note.setPlaceholderText(tr("随手记下问题、思路或素材摘录，编辑后自动保存。",
                                        "Jot down a question, an idea or an excerpt. Changes save automatically."))
        self.note.setTabChangesFocus(True)
        self.title.returnPressed.connect(self.note.setFocus)
        for control in (self.search, self.title, self.note):
            control.setAcceptDrops(False)
        right.addWidget(self.note, 3)
        self.title.textChanged.connect(self._changed)
        self.stage.currentIndexChanged.connect(self._changed)
        self.note.textChanged.connect(self._changed)

        bar = QHBoxLayout()
        self.materials_label = QLabel()
        bar.addWidget(self.materials_label)
        bar.addStretch()
        self.add_button = QPushButton(tr("添加素材", "Add source"))
        menu = QMenu(self.add_button)
        menu.addAction(tr("本机文件…", "Local files…"), self._choose_files)
        menu.addAction(tr("本机文件夹…", "Local folder…"), self._choose_folder)
        menu.addAction(tr("网页链接…", "Web link…"), self._add_link)
        menu.addSeparator()
        self.locate = menu.addMenu(tr("在本机定位", "Locate on this computer"))
        self.locate.addAction(tr("选择文件…", "Choose file…"), lambda: self._locate(True))
        self.locate.addAction(tr("选择文件夹…", "Choose folder…"), lambda: self._locate(False))
        self.relink_file = menu.addAction(tr("更换文件（全库）…", "Replace file for all profiles…"), lambda: self._relink(False))
        self.relink_folder = menu.addAction(tr("更换文件夹（全库）…", "Replace folder for all profiles…"), lambda: self._relink(True))
        self.add_button.setMenu(menu)
        self.excerpt = QPushButton(tr("摘录…", "Excerpt…"))
        self.excerpt.setToolTip(tr("从选中的 PDF、TXT 或 Markdown 文档摘录文字到笔记",
                                   "Insert text from the selected PDF, TXT or Markdown file into the note"))
        self.excerpt.clicked.connect(self._excerpt)
        self.reveal = QPushButton(tr("在 Finder 中显示", "Show in Finder") if MAC else tr("打开所在目录", "Open containing folder"))
        self.reveal.clicked.connect(lambda: self._open(reveal=True))
        self.unlink = QPushButton(tr("移除关联", "Unlink"))
        self.unlink.clicked.connect(self._unlink)
        for button in (self.add_button, self.excerpt, self.reveal, self.unlink):
            bar.addWidget(button)
        right.addLayout(bar)
        self.materials = QListWidget()
        self.materials.setTextElideMode(Qt.ElideMiddle)
        self.materials.setSpacing(2)
        self.materials.itemDoubleClicked.connect(lambda: self._open())
        self.materials.currentRowChanged.connect(self._material_state)
        right.addWidget(self.materials, 1)

        bottom = QHBoxLayout()
        self.delete = QPushButton(tr("删除想法…", "Delete idea…"))
        self.delete.clicked.connect(self._delete)
        self.analyse = QPushButton()
        self.analyse.clicked.connect(self._analyse)
        self.status = QLabel()
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        self.discard = QPushButton(tr("放弃更改…", "Discard changes…"))
        self.discard.clicked.connect(self._discard)
        bottom.addWidget(self.delete)
        bottom.addWidget(self.status, 1)
        bottom.addWidget(self.discard)
        bottom.addWidget(self.analyse)
        right.addLayout(bottom)
        self.reload()

    def reload(self):
        # Any pending edit belongs to the previous store, even if the parent has switched db.
        if not self.finish_edit():
            return False
        if self._bound_db is not self.db:
            self._bound_db = self.db
            self._active = self.store = None
            self._query = ""
            with QSignalBlocker(self.search), QSignalBlocker(self.list):
                self.search.clear()
                self.list.clear()
                self.count.clear()
            with QSignalBlocker(self.title), QSignalBlocker(self.note), QSignalBlocker(self.stage):
                self.title.setText("")
                self.note.setPlainText("")
                self.stage.setCurrentIndex(0)
            self._show_materials()
        try:
            self.store = IdeaStore(db=self.db)
        except (OSError, ValueError) as exc:
            self._active = None
            self.new_button.setEnabled(False)
            self.search.setEnabled(False)
            self.list.setEnabled(False)
            self.editor.setEnabled(False)
            self.status.setText(tr(f"无法加载。{exc} 请检查后刷新。",
                                   f"Could not load ideas. {_error(exc)} Check the file and refresh."))
            self.discard.hide()
            return False
        self.new_button.setEnabled(True)
        self.search.setEnabled(True)
        self.list.setEnabled(True)
        self._populate(self._active.id if self._active else None)
        return True

    def reset(self):
        self.search.clear()

    def _filter(self, text):
        if not self.finish_edit():
            with QSignalBlocker(self.search):
                self.search.setText(self._query)
            return
        self._query = text
        self._populate(self._active.id if self._active else None)

    def _populate(self, preferred=None):
        mapper = folder_map(self.db)
        with QSignalBlocker(self.list):
            self.list.clear()
            selected = None
            for idea in self.store.entries.values():
                # Search displayed stage names without changing the stored value.
                stage = _stage_label(idea.stage).casefold()
                remaining = " ".join(word for word in self._query.split() if word.casefold() not in stage)
                if not remaining or idea.matches(remaining, map(mapper.local, idea.sources)):
                    item = QListWidgetItem(self.list)
                    self._row(item, idea)
                    if idea.id == preferred:
                        selected = item
            self.list.setCurrentItem(selected or self.list.item(0))
        item = self.list.currentItem()
        self.count.setText(tr(f"共 {self.list.count()} 条想法", f"Ideas ({self.list.count()})"))
        self._load(self.store.entries[item.data(Qt.UserRole)] if item else None)

    @staticmethod
    def _row(item, idea):
        item.setData(Qt.UserRole, idea.id)
        title = _label(idea)
        count = tr(f"{len(idea.sources)} 份素材", f"Sources ({len(idea.sources)})")
        item.setText(f"{title}\n{_stage_label(idea.stage)}  ·  {count}")
        item.setToolTip("<qt>" + escape(title) + "</qt>")

    def _new(self):
        if self.finish_edit():
            self.reset()
            with QSignalBlocker(self.list):
                self.list.setCurrentRow(-1)
            self._load(Idea())
            self.title.setFocus()

    def _select(self, item, previous):
        if item is None:
            return
        if not self.finish_edit():
            with QSignalBlocker(self.list):
                self.list.setCurrentItem(previous)
            return
        # 若在输入新想法后立即切换，首次保存会在列表首行插入新条目。
        with QSignalBlocker(self.list):
            self.list.setCurrentItem(item)
        self._load(self.store.entries[item.data(Qt.UserRole)])

    def _load(self, idea):
        self._active = idea or (None if self._query.strip() else Idea())
        self.editor.setEnabled(self._active is not None)
        self.discard.hide()
        self.status.setText(tr("没有匹配项，试试清空搜索。", "No matches. Try clearing the search.") if not self._active else "")
        with QSignalBlocker(self.title), QSignalBlocker(self.note), QSignalBlocker(self.stage):
            self.title.setText(idea.title if idea else "")
            self.note.setPlainText(idea.note if idea else "")
            self.stage.setCurrentIndex(self.stage.findData(idea.stage if idea else STAGES[0]))
        self._show_materials()
        self._buttons()

    def _buttons(self):
        active = self._active
        self.delete.setEnabled(bool(active and active.id in self.store.entries))
        self.analyse.setEnabled(bool(active and (active.analysis or self.title.text().strip()
                                                 or self.note.toPlainText().strip())))
        self.analyse.setText(tr("查看分析…", "View analysis…") if active and active.analysis else tr("分析想法…", "Analyze idea…"))

    def _changed(self):
        self._timer.start()
        self.status.setText(tr("编辑中…", "Editing…"))
        self._buttons()

    def finish_edit(self):
        self._timer.stop()
        if self._active is None:
            return True
        try:
            idea = replace(self._active, title=self.title.text(), note=self.note.toPlainText(),
                           stage=self.stage.currentData())
            if idea.id not in self.store.entries and not (idea.title.strip() or idea.note.strip()
                                                           or idea.sources or idea.analysis):
                self.status.clear()
                self.discard.hide()
                return True
            idea = self.store.save(idea)
        except (OSError, ValueError) as exc:
            self.status.setText(tr(f"未保存。{exc}", f"Unsaved. {_error(exc)}"))
            self.discard.show()
            return False
        self._active = idea
        with QSignalBlocker(self.list):
            item = next((self.list.item(i) for i in range(self.list.count())
                         if self.list.item(i).data(Qt.UserRole) == idea.id), None)
            if item is None:
                item = QListWidgetItem()
                self.list.insertItem(0, item)
                self.list.setCurrentItem(item)
                self.count.setText(tr(f"共 {self.list.count()} 条想法", f"Ideas ({self.list.count()})"))
            self._row(item, idea)
        self._buttons()
        self.discard.hide()
        self.status.setText(tr("已保存到当前文献库", "Saved to this library")
                            if self.db is not None else tr("已保存到本机", "Saved locally"))
        return True

    def hideEvent(self, event):
        self.finish_edit()
        super().hideEvent(event)

    def _discard(self):
        if QMessageBox.question(self, tr("放弃更改", "Discard changes"),
                                tr("放弃尚未保存的修改并重新加载记录？", "Discard unsaved edits and reload the saved copy?"),
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes:
            self._active = None
            self.reload()

    def _delete(self):
        if not self.finish_edit():
            return
        if QMessageBox.question(self, tr("删除想法", "Delete idea"),
                                tr("删除这条想法、笔记和分析？原始素材会保留。",
                                   "Delete this idea, its notes and analysis? The original sources will be kept."),
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        try:
            self.store.remove(self._active.id)
        except (OSError, ValueError) as exc:
            self.status.setText(tr(f"删除失败。{exc}", f"Could not delete idea. {_error(exc)}"))
            return
        self._populate()

    def _analyse(self):
        from ui.idea_analysis import analyse_idea
        if self.finish_edit():
            idea = self._active
            result = analyse_idea(self, idea.title, idea.note, idea.analysis)
            if result is not None:
                self._active = replace(idea, analysis=result)
                self._buttons()
                self.finish_edit()

    def _choose_files(self):
        files, _ = QFileDialog.getOpenFileNames(self, tr("添加素材", "Add source"))
        self._add_sources(files)

    def _choose_folder(self):
        folder = QFileDialog.getExistingDirectory(self, tr("添加文件夹", "Add folder"))
        if folder:
            self._add_sources([folder])

    def _add_link(self):
        value, ok = QInputDialog.getText(self, tr("添加网页", "Add web page"),
                                         tr("网页链接（http 或 https）", "Web address (HTTP or HTTPS)"))
        if ok:
            if web_link(value.strip()):
                self._add_sources([value.strip()])
            else:
                QMessageBox.warning(self, tr("无效链接", "Invalid link"),
                                    tr("请输入完整的 HTTP(S) 网页地址，不要包含用户名或密码。",
                                       "Enter a complete HTTP(S) address without a username or password."))

    def _source_hint(self):
        if self.db is None:
            return tr("请在「素材操作」中更换文件或文件夹。", "Replace the file or folder in Sources.")
        return tr("请在「素材操作 → 在本机定位」中选择原件，或在「设置 → 目录配置」中切换。",
                  "Choose Sources → Locate on this computer, or switch profiles in Settings → Folder Profiles.")

    def refresh_mapped_paths(self):
        # A filter can depend on the displayed file path. Avoid reloading a draft.
        if self.store is not None and self._query.strip() and self.finish_edit():
            self._populate(self._active.id if self._active else None)
        else:
            self._show_materials()

    def _show_materials(self):
        sources = self._active.sources if self._active else ()
        mapper = folder_map(self.db)
        current = self.materials.currentItem()
        selected = current.data(Qt.UserRole) if current else None
        self.materials.clear()
        self.materials_label.setText(tr(f"素材（{len(sources)}）", f"Sources ({len(sources)})")
                                     if sources else tr("素材 · 可拖入文件或文件夹", "Drop files or folders"))
        for original in sources:
            source = mapper.local(original)
            item = QListWidgetItem(source, self.materials)
            item.setData(Qt.UserRole, original)
            if original == selected:
                self.materials.setCurrentItem(item)
            tip = escape(source)
            if not local_path(source) and not web_link(source):
                tip += "<br>" + self._source_hint()
            item.setToolTip("<qt>" + tip + "</qt>")
        self._material_state()

    def _material_state(self):
        from ui.idea_excerpt import can_excerpt
        item = self.materials.currentItem()
        file_selected = bool(item and not web_link(item.text()))
        self.add_button.setText(tr("素材操作", "Sources") if file_selected else tr("添加素材", "Add source"))
        self.locate.menuAction().setVisible(file_selected and self.db is not None)
        self.relink_file.setVisible(file_selected)
        self.relink_folder.setVisible(file_selected)
        self.reveal.setEnabled(bool(item and local_path(item.text())))
        self.excerpt.setEnabled(bool(item and can_excerpt(item.text())))
        self.unlink.setEnabled(item is not None)

    def _locate(self, file):
        from ui.folder_mapping import configure_folders
        item = self.materials.currentItem()
        if item and self.finish_edit():
            configure_folders(self, self.db, item.data(Qt.UserRole), file=file)

    def _relink(self, folder):
        index = self.materials.currentRow()
        if index < 0 or not self.finish_edit():
            return
        sources = self._active.sources
        if folder:
            path = QFileDialog.getExistingDirectory(self, tr("重新关联文件夹", "Relink folder"))
        else:
            path, _ = QFileDialog.getOpenFileName(self, tr("重新关联文件", "Relink file"))
        mapper = folder_map(self.db)
        if not path or path in (sources[index], mapper.local(sources[index])):
            return
        exists = os.path.isdir if folder else os.path.isfile
        if not local_path(path) or not exists(path) or mapper.local(path) in map(mapper.local, sources):
            QMessageBox.warning(self, tr("无法重新关联", "Could not relink"),
                                tr("请选择存在且尚未关联的本机原件。", "Choose an existing, unlinked local item."))
            return
        self._active = replace(self._active, sources=sources[:index] + (path,) + sources[index + 1:])
        self.finish_edit()
        self._show_materials()
        self.materials.setCurrentRow(index)

    def _excerpt(self):
        from ui.idea_excerpt import choose_excerpt
        item = self.materials.currentItem()
        if item and self.finish_edit():
            text = choose_excerpt(self, item.text())
            if text:
                self.note.appendPlainText(text)
                self.note.setFocus()
                self.finish_edit()

    def add_from_library(self, paths):
        """只关联选中的本机附件，不把文献库的其余字段复制到想法中。"""
        if not self.store or not self.search.isEnabled():
            QMessageBox.warning(self, tr("无法关联", "Could not link sources"),
                                tr("请先检查研究想法页的加载提示。", "Check the message on the Research ideas tab first."))
            return False
        if not self.finish_edit():
            return True  # 打开页面查看未保存的草稿
        entries = list(self.store.entries.values())
        choices = [tr("新建想法", "New idea")] + [f"{i}. {_label(idea)[:55]}" for i, idea in enumerate(entries, 1)]
        choice, ok = QInputDialog.getItem(self, tr("关联到研究想法", "Link to research idea"), tr(f"将 {len(paths)} 份附件加入",
                                        f"Add attachments ({len(paths)}) to"), choices, 0, False)
        if not ok:
            return False
        index = choices.index(choice)
        if index == 0:
            self._new()
        else:
            self.reset()
            self._populate(entries[index - 1].id)
        self._add_sources(paths)
        return True

    def _add_sources(self, paths):
        paths = list(paths)
        if not paths:
            return
        try:
            if any(not local_path(path) and not web_link(path) for path in paths):
                raise ValueError("请添加本机文件、文件夹或 HTTP(S) 网页链接。")
            mapper = folder_map(self.db)
            sources = list(self._active.sources)
            known = set(map(mapper.local, sources))
            for path in paths:
                local = mapper.local(path)
                if local not in known:
                    known.add(local)
                    sources.append(path)
            self._active = replace(self._active, sources=tuple(sources))
        except ValueError as exc:
            QMessageBox.warning(self, tr("无法添加素材", "Could not add source"), _error(exc))
            return
        self.finish_edit()
        self._show_materials()
        self.materials.setCurrentRow(len(sources) - 1)

    def _unlink(self):
        i = self.materials.currentRow()
        sources = self._active.sources
        if i >= 0:
            self._active = replace(self._active, sources=sources[:i] + sources[i + 1:])
            self._show_materials()
            self.finish_edit()

    def _open(self, *, reveal=False):
        item = self.materials.currentItem()
        if not item:
            return
        value = item.text()
        if web_link(value):
            opened = QDesktopServices.openUrl(QUrl(value, QUrl.StrictMode))
        elif local_path(value) and os.path.exists(value):
            opened = _launch(value, reveal)
        else:
            QMessageBox.warning(self, tr("素材路径不可用", "Source unavailable"), self._source_hint())
            return
        if not opened:
            QMessageBox.warning(self, tr("无法打开素材", "Could not open source"), tr("请检查原件是否已移动，或系统是否已设置默认打开程序。",
                                        "Check whether the original has moved and a default application is set."))

    def _accept_files(self, event):
        if self._active and self.editor.isEnabled() and event.possibleActions() & Qt.CopyAction:
            paths = local_paths(event.mimeData())
            if paths:
                event.setDropAction(Qt.CopyAction)
                event.accept()
                return paths
        event.ignore()
        return []

    def dragEnterEvent(self, event):
        self._accept_files(event)

    def dragMoveEvent(self, event):
        self._accept_files(event)

    def dropEvent(self, event):
        self._add_sources(self._accept_files(event))
