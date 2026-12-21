"""按研究方向查看学生，在表格内更新目标和进度。"""
from functools import partial
from html import escape

from PySide6.QtCore import QRect, QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QMenu,
    QMessageBox,
    QPushButton,
    QStyledItemDelegate,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.directions import DirectionStore
from core.i18n import tr


class _StudentDelegate(QStyledItemDelegate):
    """QTreeView 默认按单行估算行高，读取实际列宽以便长目标换行。"""

    def sizeHint(self, option, index):
        size = super().sizeHint(option, index)
        if index.column() > 0 and index.parent().isValid() and index.data():
            width = max(1, self.parent().columnWidth(index.column()) - 16)
            bounds = option.fontMetrics.boundingRect(QRect(0, 0, width, 0), Qt.TextWordWrap, index.data())
            size.setHeight(max(size.height(), bounds.height() + 12))
        return size


class _DegreeDelegate(QStyledItemDelegate):
    """模型和文件只用稳定的代码，显示时才转换为当前语言。"""

    def __init__(self, parent):
        super().__init__(parent)
        self.labels = {"": tr("未填", "Unset"), "master": tr("硕士", "Master’s"), "phd": tr("博士", "PhD"),
                       "undergrad": tr("本科（大四）", "Final-year undergrad")}

    def displayText(self, value, locale):
        return self.labels.get(value, "")

    def createEditor(self, parent, option, index):
        editor = QComboBox(parent)
        for code, label in self.labels.items():
            editor.addItem(label, code)
        editor.activated.connect(self._selected)
        return editor

    def _selected(self):
        editor = self.sender()
        self.commitData.emit(editor)
        self.closeEditor.emit(editor)

    def setEditorData(self, editor, index):
        editor.setCurrentIndex(editor.findData(index.data()))

    def setModelData(self, editor, model, index):
        model.setData(index, editor.currentData())


class DirectionsPage(QWidget):
    FIELDS = ("name", "goal", "progress", "degree")
    DEGREE_COLUMN = FIELDS.index("degree")

    def __init__(self, parent=None, *, db=None):
        super().__init__(parent)
        self.db = db
        self._shown_db = db
        self.store = None
        layout = QVBoxLayout(self)
        controls = QHBoxLayout()
        layout.addLayout(controls)
        self.add_group = QPushButton(tr("添加方向", "Add group"))
        self.add_group.clicked.connect(self._add_direction)
        self.add_person = QPushButton(tr("添加学生", "Add student"))
        self.add_person.clicked.connect(self._add_student)
        self.up = QPushButton(tr("上移", "Up"))
        self.down = QPushButton(tr("下移", "Down"))
        self.up.clicked.connect(partial(self._move, -1))
        self.down.clicked.connect(partial(self._move, 1))
        self.archive = QPushButton()
        self.archive.clicked.connect(self._toggle_archive)
        self.more = QPushButton(tr("更多操作", "More"))
        self.more.clicked.connect(self._show_menu)
        for button in (self.add_group, self.add_person, self.up, self.down, self.archive, self.more):
            controls.addWidget(button)
        controls.addStretch()

        info = QHBoxLayout()
        layout.addLayout(info)
        self.hint = QLabel()
        self.hint.setWordWrap(True)
        self.hint.setTextFormat(Qt.PlainText)
        self.summary = QLabel()
        info.addWidget(self.hint, 1)
        self.archive_filter = QComboBox()
        self.archive_filter.addItem(tr("在读学生", "Active students"), False)
        self.archive_filter.addItem(tr("已毕业", "Graduates"), True)
        self.archive_filter.currentIndexChanged.connect(self._filter_changed)
        info.addWidget(self.archive_filter)
        info.addWidget(self.summary)
        self.tree = tree = QTreeWidget()
        layout.addWidget(tree)
        tree.setObjectName("directions")
        tree.setHeaderLabels([tr("学生", "Student"), tr("当前目标", "Current goal"),
                              tr("目前进度", "Progress"), tr("培养层次", "Degree")])
        tree.setAlternatingRowColors(True)
        tree.setWordWrap(True)
        tree.setItemDelegate(_StudentDelegate(tree))
        tree.setItemDelegateForColumn(self.DEGREE_COLUMN, _DegreeDelegate(tree))
        tree.header().sectionResized.connect(tree.scheduleDelayedItemsLayout)
        tree.setIndentation(18)
        tree.setStyleSheet("QTreeWidget::item { padding: 6px 4px; }")
        tree.setColumnWidth(0, 170)
        tree.header().setStretchLastSection(False)
        tree.header().moveSection(self.DEGREE_COLUMN, 1)
        tree.header().setMinimumSectionSize(max(90, tree.header().sectionSizeHint(1), tree.header().sectionSizeHint(2)))
        # 为下拉框的边距和箭头预留空间，避免大字号下截掉选项。
        labels = tree.itemDelegateForColumn(self.DEGREE_COLUMN).labels
        widest = max(tree.fontMetrics().horizontalAdvance(v) for v in labels.values())
        tree.setColumnWidth(self.DEGREE_COLUMN, max(116, widest + 64))
        tree.header().setSectionResizeMode(1, QHeaderView.Stretch)
        tree.header().setSectionResizeMode(2, QHeaderView.Stretch)
        tree.setEditTriggers(QAbstractItemView.DoubleClicked | QAbstractItemView.EditKeyPressed)
        tree.itemChanged.connect(self._edited)
        tree.currentItemChanged.connect(self._update_actions)
        tree.setContextMenuPolicy(Qt.CustomContextMenu)
        tree.customContextMenuRequested.connect(self._context_menu)
        self.reload()

    def finish_edit(self):
        if self.tree.state() == QAbstractItemView.EditingState:
            self.tree.setFocus()

    @property
    def archived(self):
        return self.archive_filter.currentData()

    def _filter_changed(self):
        self.finish_edit()
        if self.store is not None:
            self._render()

    def reload(self):
        self.finish_edit()
        if self.db is not self._shown_db:
            # 两个库可能来自同一份备份，不能沿用旧库里的选择和折叠状态。
            with QSignalBlocker(self.tree):
                self.tree.clear()
            with QSignalBlocker(self.archive_filter):
                self.archive_filter.setCurrentIndex(0)
            self._shown_db = self.db
        try:
            self.store = DirectionStore(self.db)
        except (OSError, ValueError) as exc:
            self.store = None
            self.hint.setText(tr(f"{exc}  请检查后使用“刷新研究方向”重试。", f"{exc}  Check the data and refresh this tab."))
            self.tree.clear()
            self.summary.clear()
            self._update_actions()
            return
        self._render()

    def _render(self, select_id=None):
        tree = self.tree
        collapsed = {
            group.data(0, Qt.UserRole) for i in range(tree.topLevelItemCount())
            if not (group := tree.topLevelItem(i)).isExpanded()
        }
        if select_id is None and tree.currentItem():
            select_id = tree.currentItem().data(0, Qt.UserRole)
        groups = self.store.directions
        archived = self.archived
        visible = [(g, [s for s in g.students if s.archived == archived]) for g in groups]
        if archived:
            visible = [(g, students) for g, students in visible if students]
        total = sum(len(students) for _, students in visible)
        self.summary.setText(tr(f"{len(visible)} 个方向 · {total} 名学生", f"Groups {len(visible)} · Students {total}"))
        if archived and not total:
            hint = tr("暂无已毕业学生。", "No graduates yet.")
        elif archived:
            hint = tr("选中学生可恢复在读，在“更多操作”中可删除归档记录。",
                      "Select a graduate to restore. Use More to delete a record.")
        elif not groups:
            hint = tr("先添加研究方向，再添加学生。", "Add a research group, then add students.")
        elif not total and any(g.students for g in groups):
            hint = tr("暂无在读学生。切换到“已毕业”可查看归档记录。",
                      "No active students. Select Graduates to see archived records.")
        elif not total:
            hint = tr("选中方向，点“添加学生”录入姓名。", "Select a group and click Add student.")
        else:
            hint = tr("双击编辑或选择培养层次，回车或点别处保存。学生和方向均可上移、下移。",
                      "Double-click to edit or choose a degree. Press Enter or click away to save. Use Up or Down to reorder.")
        if self.db is None:
            saved = tr("自动保存到本机配置目录。", "Auto-saved in the local settings folder. ")
        else:
            saved = tr("自动保存到当前文献库（.db），随文献库一起备份。",
                       "Auto-saved in the current library (.db) and included in its backups. ")
        self.hint.setText(saved + hint)
        selected = None
        with QSignalBlocker(tree):
            tree.clear()
            for group, students in visible:
                count = len(students)
                hidden = len(group.students) - count
                title = tr(f"{group.name}（{count} 人）", f"{group.name} ({count})")
                if not archived and hidden:
                    title = tr(f"{group.name}（在读 {count} 人 · 已毕业 {hidden} 人）",
                               f"{group.name} ({count} active · {hidden} graduated)")
                root = QTreeWidgetItem(tree, [title])
                root.setData(0, Qt.UserRole, group.id)
                root.setFirstColumnSpanned(True)
                font = root.font(0)
                font.setBold(True)
                root.setFont(0, font)
                root.setExpanded(group.id not in collapsed)
                if group.id == select_id:
                    selected = root
                for student in students:
                    row = QTreeWidgetItem(root)
                    row.setData(0, Qt.UserRole, student.id)
                    if not archived:
                        row.setFlags(row.flags() | Qt.ItemIsEditable)
                    for column, key in enumerate(self.FIELDS):
                        self._cell(row, column, getattr(student, key))
                    if select_id == student.id:
                        selected = row
                        root.setExpanded(True)
            if visible:
                tree.setCurrentItem(selected or tree.topLevelItem(0))
        self._update_actions()

    def _cell(self, row, column, text):
        row.setText(column, text)
        if column == self.DEGREE_COLUMN:
            hint = (self.tree.itemDelegateForColumn(column).labels[text] if self.archived else
                    tr("双击选择培养层次", "Double-click to choose a degree"))
        else:
            hint = "<qt>" + escape(text).replace("\n", "<br>") + "</qt>" if text else ""
            if not text and not self.archived:
                hint = tr("双击填写", "Double-click to edit")
        row.setToolTip(column, hint)

    def _selection(self, row=None):
        # 归档过滤后可见行号会跳过学生或整个方向，必须按原始 ID 找回记录。
        row = row or self.tree.currentItem()
        group = row.parent() or row
        direction = next(d for d in self.store.directions if d.id == group.data(0, Qt.UserRole))
        student = next(s for s in direction.students if s.id == row.data(0, Qt.UserRole)) if row.parent() else None
        return direction, student

    def _update_actions(self):
        row = self.tree.currentItem()
        active = row is not None and self.store is not None
        student = active and row.parent() is not None
        self.archive_filter.setEnabled(self.store is not None)
        self.add_group.setEnabled(self.store is not None and not self.archived)
        self.add_person.setEnabled(active and not self.archived)
        self.archive.setText(tr("恢复在读", "Restore") if self.archived else tr("毕业归档", "Graduate"))
        self.archive.setEnabled(student)
        self.more.setEnabled(student or (active and not self.archived))
        index = count = 0
        if student or (active and not self.archived):
            parent = row.parent() or self.tree.invisibleRootItem()
            index, count = parent.indexOfChild(row), parent.childCount()
        self.up.setEnabled(index > 0)
        self.down.setEnabled(0 <= index < count - 1)

    def _toggle_archive(self):
        self.finish_edit()
        group, student = self._selection()
        if student:
            self._change(self.store.edit_student, student.id, "archived", not student.archived, select_id=group.id)

    def _move(self, step):
        self.finish_edit()
        group, student = self._selection()
        if student:
            self._change(self.store.reorder_student, student.id, step, select_id=student.id)
        else:
            self._change(self.store.move_direction, group.id, step, select_id=group.id)

    def _edited(self, row, column):
        group = row.parent()
        if group is None:
            return
        key, value = self.FIELDS[column], row.text(column)
        _, old = self._selection(row)
        try:
            self.store.edit_student(old.id, key, value)
        except (ValueError, OSError) as exc:
            with QSignalBlocker(self.tree):
                self._cell(row, column, getattr(old, key))
            QMessageBox.warning(self, tr("修改未保存", "Changes not saved"), str(exc))
            return
        with QSignalBlocker(self.tree):
            self._cell(row, column, value.strip() if key == "name" else value)

    def _change(self, operation, *args, select_id=None):
        try:
            created = operation(*args)
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, tr("修改未保存", "Changes not saved"), str(exc))
            return
        self._render(created.id if created else select_id)

    def _add_direction(self):
        name, ok = QInputDialog.getText(self, tr("添加方向", "Add group"), tr("研究方向", "Research group"))
        if ok:
            self._change(self.store.add_direction, name)

    def _add_student(self):
        group, _ = self._selection()
        name, ok = QInputDialog.getText(
            self, tr(f"添加学生 · {group.name}", f"Add student · {group.name}"), tr("学生姓名", "Student name")
        )
        if ok:
            self._change(self.store.add_student, group.id, name)

    def _rename(self, group):
        name, ok = QInputDialog.getText(
            self, tr("重命名方向", "Rename group"), tr("研究方向", "Research group"), text=group.name
        )
        if ok:
            self._change(self.store.rename_direction, group.id, name)

    def _remove(self, group, student):
        if student:
            if student.archived:
                prompt = tr(f"永久删除“{group.name}”中“{student.name}”的毕业归档记录？目标和进度也将删除。",
                            f"Permanently delete the record for {student.name} in {group.name}, including goal and progress?")
            else:
                prompt = tr(f"从“{group.name}”移除学生“{student.name}”？目标和进度也将删除。毕业请使用“毕业归档”。",
                            f"Remove {student.name} from {group.name}? Their goal and progress will be deleted. "
                            "Choose Graduate to keep the record.")
            operation, key = self.store.remove_student, student.id
        else:
            prompt = tr(f"删除空的研究方向“{group.name}”？", f"Delete the empty group “{group.name}”?")
            operation, key = self.store.remove_direction, group.id
        if QMessageBox.question(self, tr("确认删除", "Confirm deletion"), prompt, QMessageBox.Yes | QMessageBox.No,
                                QMessageBox.No) == QMessageBox.Yes:
            self._change(operation, key, select_id=group.id)

    def _menu(self):
        group, student = self._selection()
        menu = QMenu(self)
        if student and not self.archived:
            move = menu.addMenu(tr("移至其他方向", "Move to another group"))
            for target in self.store.directions:
                if target.id != group.id:
                    move.addAction(target.name.replace("&", "&&"), partial(
                        self._change, self.store.move_student, student.id, target.id, select_id=student.id
                    ))
            move.setEnabled(len(self.store.directions) > 1)
        if student:
            menu.addAction(self.archive.text(), self._toggle_archive)
            up, down = tr("上移学生", "Move student up"), tr("下移学生", "Move student down")
        elif self.archived:
            return menu
        else:
            menu.addAction(tr("添加学生…", "Add student…"), self._add_student)
            menu.addAction(tr("重命名方向…", "Rename group…"), partial(self._rename, group))
            up, down = tr("上移方向", "Move group up"), tr("下移方向", "Move group down")
        menu.addAction(up, partial(self._move, -1)).setEnabled(self.up.isEnabled())
        menu.addAction(down, partial(self._move, 1)).setEnabled(self.down.isEnabled())
        menu.addSeparator()
        if student:
            label = tr("删除归档记录…", "Delete record…") if student.archived else tr("移除学生…", "Remove student…")
            menu.addAction(label, partial(self._remove, group, student))
        else:
            remove = menu.addAction(tr("删除空方向…", "Delete empty group…"), partial(self._remove, group, None))
            remove.setEnabled(not group.students)
        return menu

    def _context_menu(self, pos):
        row = self.tree.itemAt(pos)
        if row is not None:
            self.tree.setCurrentItem(row)
            if self.more.isEnabled():
                self._show_menu(self.tree.viewport().mapToGlobal(pos))

    def _show_menu(self, position=None):
        self.finish_edit()
        menu = self._menu()
        menu.exec(position or self.more.mapToGlobal(self.more.rect().bottomLeft()))
        menu.deleteLater()
