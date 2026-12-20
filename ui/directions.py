"""按研究方向查看学生，在表格内更新目标和进度。"""
from functools import partial
from html import escape

from PySide6.QtCore import QRect, QSignalBlocker, Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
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


class _StudentDelegate(QStyledItemDelegate):
    """QTreeView 默认按单行估算行高，读取实际列宽以便长目标换行。"""

    def sizeHint(self, option, index):
        size = super().sizeHint(option, index)
        if index.column() > 0 and index.parent().isValid() and index.data():
            width = max(1, self.parent().columnWidth(index.column()) - 16)
            bounds = option.fontMetrics.boundingRect(QRect(0, 0, width, 0), Qt.TextWordWrap, index.data())
            size.setHeight(max(size.height(), bounds.height() + 12))
        return size


class DirectionsPage(QWidget):
    FIELDS = ("name", "goal", "progress")

    def __init__(self, parent=None):
        super().__init__(parent)
        self.store = None
        layout = QVBoxLayout(self)
        controls = QHBoxLayout()
        layout.addLayout(controls)
        self.add_group = QPushButton("添加方向")
        self.add_group.clicked.connect(self._add_direction)
        self.add_person = QPushButton("添加学生")
        self.add_person.clicked.connect(self._add_student)
        self.more = QPushButton("更多操作")
        self.more.clicked.connect(self._show_menu)
        self.summary = QLabel()
        for button in (self.add_group, self.add_person, self.more):
            controls.addWidget(button)
        controls.addStretch()
        controls.addWidget(self.summary)

        self.hint = QLabel()
        self.hint.setWordWrap(True)
        self.hint.setTextFormat(Qt.PlainText)
        layout.addWidget(self.hint)
        self.tree = tree = QTreeWidget()
        layout.addWidget(tree)
        tree.setObjectName("directions")
        tree.setHeaderLabels(["学生", "当前目标", "目前进度"])
        tree.setAlternatingRowColors(True)
        tree.setWordWrap(True)
        tree.setItemDelegate(_StudentDelegate(tree))
        tree.header().sectionResized.connect(tree.scheduleDelayedItemsLayout)
        tree.setIndentation(18)
        tree.setStyleSheet("QTreeWidget::item { padding: 6px 4px; }")
        tree.setColumnWidth(0, 170)
        tree.header().setMinimumSectionSize(90)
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

    def reload(self):
        self.finish_edit()
        try:
            self.store = DirectionStore()
        except (OSError, ValueError) as exc:
            self.store = None
            self.hint.setText(f"{exc}  请检查后使用“刷新研究方向”重试。")
            self.tree.clear()
            self.summary.clear()
            self.add_group.setEnabled(False)
            self._update_actions()
            return
        self.add_group.setEnabled(True)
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
        total = sum(len(group.students) for group in groups)
        self.summary.setText(f"{len(groups)} 个方向 · {total} 名学生")
        if not groups:
            self.hint.setText("先添加一个研究方向，再在该方向下添加学生。")
        elif not total:
            self.hint.setText("选中研究方向，点“添加学生”录入姓名。")
        else:
            self.hint.setText("双击单元格修改，回车或移开焦点自动保存。右键可调整方向或移动学生。")
        selected = None
        with QSignalBlocker(tree):
            tree.clear()
            for group in groups:
                root = QTreeWidgetItem(tree, [f"{group.name}（{len(group.students)} 人）"])
                root.setData(0, Qt.UserRole, group.id)
                root.setFirstColumnSpanned(True)
                font = root.font(0)
                font.setBold(True)
                root.setFont(0, font)
                root.setExpanded(group.id not in collapsed)
                if group.id == select_id:
                    selected = root
                for student in group.students:
                    row = QTreeWidgetItem(root)
                    row.setData(0, Qt.UserRole, student.id)
                    row.setFlags(row.flags() | Qt.ItemIsEditable)
                    for column, key in enumerate(self.FIELDS):
                        self._cell(row, column, getattr(student, key))
                    if select_id == student.id:
                        selected = row
                        root.setExpanded(True)
            if groups:
                tree.setCurrentItem(selected or tree.topLevelItem(0))
        self._update_actions()

    @staticmethod
    def _cell(row, column, text):
        row.setText(column, text)
        row.setToolTip(column, "<qt>" + escape(text).replace("\n", "<br>") + "</qt>" if text else "双击填写")

    def _selection(self):
        row = self.tree.currentItem()
        group = row.parent() or row
        direction = self.store.directions[self.tree.indexOfTopLevelItem(group)]
        student = direction.students[group.indexOfChild(row)] if row.parent() else None
        return direction, student

    def _update_actions(self):
        active = self.tree.currentItem() is not None and self.store is not None
        self.add_person.setEnabled(active)
        self.more.setEnabled(active)

    def _edited(self, row, column):
        group = row.parent()
        if group is None:
            return
        key, value = self.FIELDS[column], row.text(column)
        old = self.store.directions[self.tree.indexOfTopLevelItem(group)].students[group.indexOfChild(row)]
        try:
            self.store.edit_student(old.id, key, value)
        except (ValueError, OSError) as exc:
            with QSignalBlocker(self.tree):
                self._cell(row, column, getattr(old, key))
            QMessageBox.warning(self, "修改未保存", str(exc))
            return
        with QSignalBlocker(self.tree):
            self._cell(row, column, value.strip() if key == "name" else value)

    def _change(self, operation, *args, select_id=None):
        try:
            created = operation(*args)
        except (ValueError, OSError) as exc:
            QMessageBox.warning(self, "修改未保存", str(exc))
            return
        self._render(created.id if created else select_id)

    def _add_direction(self):
        name, ok = QInputDialog.getText(self, "添加方向", "研究方向")
        if ok:
            self._change(self.store.add_direction, name)

    def _add_student(self):
        group, _ = self._selection()
        name, ok = QInputDialog.getText(self, f"添加学生 · {group.name}", "学生姓名")
        if ok:
            self._change(self.store.add_student, group.id, name)

    def _rename(self, group):
        name, ok = QInputDialog.getText(self, "重命名方向", "研究方向", text=group.name)
        if ok:
            self._change(self.store.rename_direction, group.id, name)

    def _remove(self, group, student):
        if student:
            prompt = f"从“{group.name}”移除学生“{student.name}”？目标和进度也将删除。"
            operation, key = self.store.remove_student, student.id
        else:
            prompt = f"删除空的研究方向“{group.name}”？"
            operation, key = self.store.remove_direction, group.id
        if QMessageBox.question(self, "确认删除", prompt, QMessageBox.Yes | QMessageBox.No,
                                QMessageBox.No) == QMessageBox.Yes:
            self._change(operation, key, select_id=group.id)

    def _menu(self):
        group, student = self._selection()
        menu = QMenu(self)
        if student:
            move = menu.addMenu("移至其他方向")
            for target in self.store.directions:
                if target.id != group.id:
                    move.addAction(target.name.replace("&", "&&"), partial(
                        self._change, self.store.move_student, student.id, target.id, select_id=student.id
                    ))
            move.setEnabled(len(self.store.directions) > 1)
            menu.addAction("移除学生…", partial(self._remove, group, student))
        else:
            menu.addAction("添加学生…", self._add_student)
            menu.addAction("重命名方向…", partial(self._rename, group))
            index = self.store.directions.index(group)
            for label, step in (("上移方向", -1), ("下移方向", 1)):
                action = menu.addAction(label, partial(self._change, self.store.move_direction, group.id, step))
                action.setEnabled(0 <= index + step < len(self.store.directions))
            menu.addSeparator()
            remove = menu.addAction("删除空方向…", partial(self._remove, group, None))
            remove.setEnabled(not group.students)
        return menu

    def _context_menu(self, pos):
        row = self.tree.itemAt(pos)
        if row is not None:
            self.tree.setCurrentItem(row)
            self._show_menu(self.tree.viewport().mapToGlobal(pos))

    def _show_menu(self, position=None):
        self.finish_edit()
        menu = self._menu()
        menu.exec(position or self.more.mapToGlobal(self.more.rect().bottomLeft()))
        menu.deleteLater()
