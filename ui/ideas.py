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

from core.ideas import STAGES, Idea, IdeaStore, local_path, web_link
from ui.favorites import MAC, _launch, local_paths


class IdeasPage(QWidget):
    def __init__(self, parent=None):
        super().__init__(parent)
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
        self.search.setPlaceholderText("搜索想法、素材、分析…")
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._filter)
        self.new_button = QPushButton("新想法")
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

        self.editor = QWidget()
        split.addWidget(self.editor)
        split.setSizes([275, 680])
        split.setStretchFactor(1, 1)
        right = QVBoxLayout(self.editor)
        title_row = QHBoxLayout()
        self.title = QLineEdit()
        self.title.setMaxLength(2147483647)
        self.title.setPlaceholderText("想法标题（可留空）")
        font = self.title.font()
        font.setBold(True)
        self.title.setFont(font)
        self.stage = QComboBox()
        self.stage.addItems(STAGES)
        title_row.addWidget(self.title, 1)
        title_row.addWidget(self.stage)
        right.addLayout(title_row)
        self.note = QPlainTextEdit()
        self.note.setPlaceholderText("随手记下问题、思路或素材摘录，编辑后自动保存。")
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
        self.add_button = QPushButton("添加素材")
        menu = QMenu(self.add_button)
        menu.addAction("本机文件…", self._choose_files)
        menu.addAction("本机文件夹…", self._choose_folder)
        menu.addAction("网页链接…", self._add_link)
        self.add_button.setMenu(menu)
        self.excerpt = QPushButton("摘录…")
        self.excerpt.setToolTip("从选中的 PDF、TXT 或 Markdown 文档摘录文字到笔记")
        self.excerpt.clicked.connect(self._excerpt)
        self.reveal = QPushButton("在 Finder 中显示" if MAC else "打开所在目录")
        self.reveal.clicked.connect(lambda: self._open(reveal=True))
        self.unlink = QPushButton("移除关联")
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
        self.delete = QPushButton("删除想法…")
        self.delete.clicked.connect(self._delete)
        self.analyse = QPushButton()
        self.analyse.clicked.connect(self._analyse)
        self.status = QLabel()
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        self.discard = QPushButton("放弃更改…")
        self.discard.clicked.connect(self._discard)
        bottom.addWidget(self.delete)
        bottom.addWidget(self.status, 1)
        bottom.addWidget(self.discard)
        bottom.addWidget(self.analyse)
        right.addLayout(bottom)
        self.reload()

    def reload(self):
        if not self.finish_edit():
            return False
        try:
            self.store = IdeaStore()
        except (OSError, ValueError) as exc:
            self._active = None
            self.new_button.setEnabled(False)
            self.search.setEnabled(False)
            self.list.setEnabled(False)
            self.editor.setEnabled(False)
            self.status.setText(f"无法加载。{exc} 请检查后刷新。")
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
        with QSignalBlocker(self.list):
            self.list.clear()
            selected = None
            for idea in self.store.entries.values():
                if idea.matches(self._query):
                    item = QListWidgetItem(self.list)
                    self._row(item, idea)
                    if idea.id == preferred:
                        selected = item
            self.list.setCurrentItem(selected or self.list.item(0))
        item = self.list.currentItem()
        self.count.setText(f"共 {self.list.count()} 条想法")
        self._load(self.store.entries[item.data(Qt.UserRole)] if item else None)

    @staticmethod
    def _row(item, idea):
        item.setData(Qt.UserRole, idea.id)
        item.setText(f"{idea.label()}\n{idea.stage}  ·  {len(idea.sources)} 份素材")
        item.setToolTip("<qt>" + escape(idea.label()) + "</qt>")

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
        self.status.setText("没有匹配项，试试清空搜索。" if not self._active else "")
        with QSignalBlocker(self.title), QSignalBlocker(self.note), QSignalBlocker(self.stage):
            self.title.setText(idea.title if idea else "")
            self.note.setPlainText(idea.note if idea else "")
            self.stage.setCurrentText(idea.stage if idea else STAGES[0])
        self._show_materials()
        self._buttons()

    def _buttons(self):
        active = self._active
        self.delete.setEnabled(bool(active and active.id in self.store.entries))
        self.analyse.setEnabled(bool(active and (active.analysis or self.title.text().strip()
                                                 or self.note.toPlainText().strip())))
        self.analyse.setText("查看分析…" if active and active.analysis else "分析想法…")

    def _changed(self):
        self._timer.start()
        self.status.setText("编辑中…")
        self._buttons()

    def finish_edit(self):
        self._timer.stop()
        if self._active is None:
            return True
        try:
            idea = replace(self._active, title=self.title.text(), note=self.note.toPlainText(),
                           stage=self.stage.currentText())
            if idea.id not in self.store.entries and not (idea.title.strip() or idea.note.strip()
                                                           or idea.sources or idea.analysis):
                self.status.clear()
                self.discard.hide()
                return True
            self.store.save(idea)
        except (OSError, ValueError) as exc:
            self.status.setText(f"未保存。{exc}")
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
                self.count.setText(f"共 {self.list.count()} 条想法")
            self._row(item, idea)
        self._buttons()
        self.discard.hide()
        self.status.setText("已保存到本机")
        return True

    def hideEvent(self, event):
        self.finish_edit()
        super().hideEvent(event)

    def _discard(self):
        if QMessageBox.question(self, "放弃更改", "放弃尚未保存的修改并重新加载本机记录？",
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) == QMessageBox.Yes:
            self._active = None
            self.reload()

    def _delete(self):
        if not self.finish_edit():
            return
        if QMessageBox.question(self, "删除想法", "删除这条想法、笔记和分析？原始素材会保留。",
                                QMessageBox.Yes | QMessageBox.No, QMessageBox.No) != QMessageBox.Yes:
            return
        try:
            self.store.remove(self._active.id)
        except (OSError, ValueError) as exc:
            self.status.setText(f"删除失败。{exc}")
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
        files, _ = QFileDialog.getOpenFileNames(self, "添加素材")
        self._add_sources(files)

    def _choose_folder(self):
        folder = QFileDialog.getExistingDirectory(self, "添加文件夹")
        if folder:
            self._add_sources([folder])

    def _add_link(self):
        value, ok = QInputDialog.getText(self, "添加网页", "网页链接（http 或 https）")
        if ok:
            if web_link(value.strip()):
                self._add_sources([value.strip()])
            else:
                QMessageBox.warning(self, "无效链接", "请输入完整的 HTTP(S) 网页地址，不要包含用户名或密码。")

    def _show_materials(self):
        sources = self._active.sources if self._active else ()
        self.materials.clear()
        self.materials_label.setText(f"素材（{len(sources)}）" if sources else "素材 · 可拖入文件或文件夹")
        for source in sources:
            item = QListWidgetItem(source, self.materials)
            item.setToolTip("<qt>" + escape(source) + "</qt>")
        self._material_state()

    def _material_state(self):
        from ui.idea_excerpt import can_excerpt
        item = self.materials.currentItem()
        self.reveal.setEnabled(bool(item and local_path(item.text())))
        self.excerpt.setEnabled(bool(item and can_excerpt(item.text())))
        self.unlink.setEnabled(item is not None)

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
            QMessageBox.warning(self, "无法关联", "请先检查研究想法页的加载提示。")
            return False
        if not self.finish_edit():
            return True  # 打开页面查看未保存的草稿
        entries = list(self.store.entries.values())
        choices = ["新建想法"] + [f"{i}. {idea.label()[:55]}" for i, idea in enumerate(entries, 1)]
        choice, ok = QInputDialog.getItem(self, "关联到研究想法", f"将 {len(paths)} 份附件加入", choices, 0, False)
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
        if not paths:
            return
        try:
            sources = tuple(dict.fromkeys((*self._active.sources, *paths)))
            self._active = replace(self._active, sources=sources)
        except ValueError as exc:
            QMessageBox.warning(self, "无法添加素材", str(exc))
            return
        self._show_materials()
        self.materials.setCurrentRow(len(sources) - 1)
        self.finish_edit()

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
            opened = False
        if not opened:
            QMessageBox.warning(self, "无法打开素材", "请检查原件是否已移动，或系统是否已设置默认打开程序。")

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
