"""项目台账的项目和待办编辑器。保存成功后才关闭窗口。"""
import os
import sqlite3
from dataclasses import replace
from html import escape

from PySide6.QtCore import QDate, QLocale, Qt
from PySide6.QtGui import QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QCompleter,
    QDateEdit,
    QDialog,
    QFileDialog,
    QFormLayout,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from core.favorites import local_path
from core.folder_mapping import folder_map
from core.i18n import tr
from db.projects import Project, Task


def project_error(exc):
    """Localize known validation errors without changing database or system messages."""
    message = str(exc)
    return tr(message, {
        "记录已变更或删除，请刷新项目台账后重试。": "The record changed or was deleted. Refresh Projects and try again.",
        "项目台账结构不兼容，请检查文献库版本。": "Incompatible project data. Check the library version.",
        "请检查输入的文本格式。": "Check the text format.",
        "请输入有效日期，格式为 YYYY-MM-DD。": "Enter a valid date in YYYY-MM-DD format.",
        "请填写项目名称。": "Enter a project name.",
        "标签不能包含分号或特殊字符。": "Remove semicolons and special characters from the tag.",
        "请选择项目文件夹的完整路径。": "Enter the full path to the project folder.",
        "该目录已关联到当前项目。": "This folder is already linked to the project.",
        "项目归档状态无效。": "Invalid project archive status.",
        "请填写任务名称。": "Enter a task name.",
        "请选择早于 9999-12-31 的截止日期，以便导出全天日历。": "Choose a due date before 9999-12-31 for calendar export.",
        "项目台账记录格式有误，请检查文献库。": "Invalid project record. Check the library.",
        "请选择当前文献库中的项目。": "Choose a project in the current library.",
        "项目已归档，请先恢复项目再修改任务。": "Restore the archived project before changing its tasks.",
        "文献库已切换或更新，请刷新项目台账后重试。": "The library changed. Refresh Projects and try again.",
        "存在未关联项目的任务，请检查文献库。": "Some tasks have no project. Check the library.",
        "文献库已切换，请重新打开项目台账。": "The library changed. Reopen Projects.",
        "项目名称已存在。": "A project with this name already exists.",
        "该标签已关联其他项目。": "This tag belongs to another project.",
        "只能批量添加当前项目下尚未保存、未完成的任务。": "Only new, open tasks for this project can be added in bulk.",
        "任务存在自定义关联，无法安全移除。": "Custom links prevent this task from being removed safely.",
    }.get(message, message))


def _button(text, handler):
    button = QPushButton(text)
    # 编辑标签、选择日期和使用输入法时，回车不应提交表单。
    button.setAutoDefault(False)
    button.clicked.connect(handler)
    return button


def _hint(text):
    label = QLabel(text)
    label.setTextFormat(Qt.PlainText)
    label.setWordWrap(True)
    return label


class _Notes(QPlainTextEdit):
    def sizeHint(self):
        size = super().sizeHint()
        size.setHeight(self.fontMetrics().lineSpacing() * 3 + 8)
        return size


class _Editor(QDialog):
    def __init__(self, parent, store, original, title):
        super().__init__(parent)
        self.store, self.original, self.saved = store, original, None
        self.setWindowTitle(title)
        layout = QVBoxLayout(self)
        scroll = QScrollArea()
        scroll.setFrameShape(QFrame.NoFrame)
        scroll.setWidgetResizable(True)
        body = QWidget()
        self.form = QFormLayout(body)
        self.form.setContentsMargins(2, 2, 2, 2)
        self.form.setVerticalSpacing(9)
        self.form.setFieldGrowthPolicy(QFormLayout.AllNonFixedFieldsGrow)
        scroll.setWidget(body)
        body.setAutoFillBackground(False)
        layout.addWidget(scroll, 1)
        self.error = _hint("")
        self.error.hide()
        layout.addWidget(self.error)
        actions = QHBoxLayout()
        self.cancel_button = _button(tr("取消", "Cancel"), self.reject)
        self.save_button = _button(tr("保存", "Save"), self.accept)
        actions.addStretch()
        actions.addWidget(self.cancel_button)
        actions.addWidget(self.save_button)
        layout.addLayout(actions)
        QShortcut(QKeySequence.Save, self, self.accept)
        area = self.screen().availableGeometry()
        self.resize(min(550, area.width() - 32), min(410, area.height() - 64))

    def _add_notes(self, record, notice):
        self.notes = _Notes()
        self.notes.setPlainText(record.notes)
        self.notes.setTabChangesFocus(True)
        self.form.addRow(tr("备注", "Notes"), self.notes)
        self.layout().insertWidget(1, _hint(notice))

    def accept(self):
        if self.saved is not None:
            return
        try:
            if getattr(self.parentWidget(), "db", self.store.db) is not self.store.db:
                raise ValueError(tr("文献库已切换，请重新打开项目台账。", "The library changed. Reopen Projects."))
            self.saved = self._save()
        except ValueError as exc:
            self.error.setText(project_error(exc))
        except (OSError, sqlite3.Error):
            self.error.setText(tr("保存失败，请检查文献库是否可写或被其他程序占用。",
                                  "Could not save. Check whether the library is writable or in use."))
        else:
            super().accept()
            return
        self.error.show()


class ProjectEditor(_Editor):
    def __init__(self, parent, store, tags, original=None, *, folder=""):
        super().__init__(parent, store, original, tr("编辑项目", "Edit project") if original else tr("新建项目", "New project"))
        project = original or Project(folder=folder)
        self.name = QLineEdit(project.name)
        self.name.setPlaceholderText(tr("必填", "Required"))
        self.form.addRow(tr("项目名称", "Project name"), self.name)
        self.short_name = QLineEdit(project.short_name)
        self.short_name.setClearButtonEnabled(True)
        self.short_name.setPlaceholderText(tr("可选，用于列表显示和搜索", "Optional, for display and search"))
        self.form.addRow(tr("项目简称", "Short name"), self.short_name)
        self.number = QLineEdit(project.number)
        self.number.setPlaceholderText(tr("可选，填写资助号可查询资助成果", "Optional grant number to find funded outputs"))
        self.form.addRow(tr("项目编号", "Project number"), self.number)
        self.tag = QComboBox()
        self.tag.setEditable(True)
        self.tag.setInsertPolicy(QComboBox.NoInsert)
        self.tag.completer().setCompletionMode(QCompleter.PopupCompletion)
        self.tag.completer().setCaseSensitivity(Qt.CaseSensitive)
        self.tag.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.tag.addItems(["", *sorted(set(tags))])
        self.tag.setEditText(project.tag)
        self.tag.lineEdit().setClearButtonEnabled(True)
        self.tag.lineEdit().setPlaceholderText(tr("选择或输入一个标签，留空暂不关联", "Select a tag, enter one or leave blank"))
        tags_row = QHBoxLayout()
        self.use_name = _button(tr("用项目名", "Use name"), lambda: self.tag.setEditText(self.name.text().strip()))
        self.use_name.setEnabled(bool(self.name.text().strip()))
        self.name.textChanged.connect(lambda text: self.use_name.setEnabled(bool(text.strip())))
        tags_row.addWidget(self.tag, 1)
        tags_row.addWidget(self.use_name)
        self.form.addRow(tr("成果标签", "Output tag"), tags_row)
        self.form.addRow("", _hint(tr("仅汇总标签完全匹配的成果。更换标签会调整汇总范围，原有成果及标签保持不变。",
                                      "Only exact matches count. Existing records and tags stay unchanged.")))
        row = QHBoxLayout()
        row.setSpacing(6)
        self.mapper = folder_map(store.db)
        self._shared_folder = project.folder
        self._original_path = self.mapper.local(project.folder)
        self.folder = QLineEdit(self._original_path)
        self.folder.setAccessibleName(tr("主目录", "Main folder"))
        self.folder.setPlaceholderText(tr("可选，输入路径或选择文件夹", "Optional path to a folder"))
        self.folder.setClearButtonEnabled(True)
        self.browse_button = _button(tr("选择…", "Browse…"), self._browse)
        row.addWidget(self.folder, 1)
        row.addWidget(self.browse_button)
        self.form.addRow(tr("主目录", "Main folder"), row)
        self.extra_folders = QListWidget()
        self.extra_folders.setAccessibleName(tr("其他目录", "Other folders"))
        self.extra_folders.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.extra_folders.setTextElideMode(Qt.ElideMiddle)
        self.extra_folders.setFixedHeight(max(76, self.fontMetrics().lineSpacing() * 4))
        for path in project.extra_folders:
            self._append_folder(path)
        self.add_folder = _button(tr("添加…", "Add…"), self._add_folder)
        self.unlink_folder = _button(tr("移除", "Unlink"), self._unlink_folder)
        self.unlink_folder.setToolTip(tr("只解除项目关联，保留文件夹和内容", "Unlink only. The folder and files stay in place."))
        self.unlink_folder.setEnabled(False)
        self.extra_folders.itemSelectionChanged.connect(
            lambda: self.unlink_folder.setEnabled(bool(self.extra_folders.selectedItems())))
        buttons = QVBoxLayout()
        buttons.addWidget(self.add_folder)
        buttons.addWidget(self.unlink_folder)
        buttons.addStretch()
        extras = QHBoxLayout()
        extras.addWidget(self.extra_folders, 1)
        extras.addLayout(buttons)
        self.form.addRow(tr("其他目录", "Other folders"), extras)
        self._add_notes(project, tr(
            "目录关联和备注随库保存，文件需另行备份。只调整当前配置，请用「管理项目 → 在本机定位」。",
            "Folder links and notes are shared with the library. Back up files separately. "
            "To update just this profile, use Manage project → Locate on this device."))
        self.resize(self.width(), min(570, self.screen().availableGeometry().height() - 64))
        self.name.setFocus()

    def _browse(self):
        current = self.folder.text()
        path = QFileDialog.getExistingDirectory(self, tr("选择项目文件夹", "Choose project folder"),
                                                current if local_path(current) else "", QFileDialog.DontResolveSymlinks)
        if path:
            self.folder.setText(path)

    def _append_folder(self, original):
        path = self.mapper.local(original)
        item = QListWidgetItem(path)
        item.setToolTip(escape(path))
        item.setData(Qt.UserRole, original)
        self.extra_folders.addItem(item)

    def _add_folder(self):
        current = self.folder.text()
        path = QFileDialog.getExistingDirectory(self, tr("添加项目目录", "Link another folder"),
                                                current if local_path(current) else "", QFileDialog.DontResolveSymlinks)
        if not path:
            return
        if path == current or self.extra_folders.findItems(path, Qt.MatchExactly | Qt.MatchCaseSensitive):
            self.error.setText(tr("该目录已关联到当前项目。", "This folder is already linked to the project."))
            self.error.show()
            return
        try:
            self._append_folder(self.mapper.shared(path))
        except ValueError as exc:
            self.error.setText(project_error(exc))
            self.error.show()
            return
        self.error.hide()
        self.extra_folders.setCurrentRow(self.extra_folders.count() - 1)

    def _unlink_folder(self):
        for item in self.extra_folders.selectedItems():
            self.extra_folders.takeItem(self.extra_folders.row(item))
        self.error.hide()

    def _save(self):
        # Preserve shared paths during unrelated edits, even when a mapping is not reversible.
        folder = (self._shared_folder if self.folder.text() == self._original_path
                  else self.mapper.shared(os.path.expanduser(self.folder.text())))
        extras = tuple(self.extra_folders.item(i).data(Qt.UserRole) for i in range(self.extra_folders.count()))
        project = replace(self.original or Project(), name=self.name.text().strip(),
                          short_name=self.short_name.text().strip(),
                          number=self.number.text().strip(), tag=self.tag.currentText().strip(),
                          folder=folder, extra_folders=extras, notes=self.notes.toPlainText())
        return self.store.save_project(project, self.original)


class TaskEditor(_Editor):
    def __init__(self, parent, store, project, original=None):
        super().__init__(parent, store, original, tr("编辑待办", "Edit task") if original else tr("添加待办", "Add task"))
        self.task = original or Task(project_id=project.id)
        name = QLineEdit(project.display_name)
        name.setToolTip(escape(project.name))
        name.setReadOnly(True)
        name.setCursorPosition(0)
        name.setFocusPolicy(Qt.ClickFocus)
        self.form.addRow(tr("所属项目", "Project"), name)
        self.title = QLineEdit(self.task.title)
        self.title.setPlaceholderText(tr("必填，如核对中期报告的成果清单", "Required, e.g. verify the list of publications"))
        self.form.addRow(tr("待办事项", "Task"), self.title)
        self.owner = QLineEdit(self.task.owner)
        self.owner.setPlaceholderText(tr("可选", "Optional"))
        self.form.addRow(tr("负责人", "Owner"), self.owner)
        self.has_due = QCheckBox(tr("截止日期", "Due date"))
        self.due = QDateEdit()
        self.due.setAccessibleName(tr("截止日期", "Due date"))
        self.due.setCalendarPopup(True)
        self.due.setLocale(QLocale(tr("zh_CN", "en_US")))
        self.due.setDisplayFormat("yyyy-MM-dd")
        self.due.setDateRange(QDate(1, 1, 1), QDate(9999, 12, 30))
        self.due.setDate(QDate.fromString(self.task.due, Qt.ISODate) if self.task.due else QDate.currentDate())
        # 日期框默认使用白色背景，深色主题下需沿用文本框的配色。
        self.title.ensurePolished()
        background = self.title.palette().base().color().name()
        self.due.setStyleSheet(f"QDateEdit {{ background-color: {background}; padding: 4px; min-height: 20px; }}")
        row = QHBoxLayout()
        row.setSpacing(5)
        row.addWidget(self.due, 1)
        unset = QLabel(tr("未设置", "Not set"))
        row.addWidget(unset, 1)
        for label, days in ((tr("今天", "Today"), 0), (tr("明天", "Tomorrow"), 1), (tr("一周后", "In a week"), 7)):
            row.addWidget(_button(label, lambda checked=False, n=days: self._set_due(n)))
        self.form.addRow(self.has_due, row)
        self.has_due.toggled.connect(self.due.setVisible)
        self.has_due.toggled.connect(unset.setHidden)
        self.due.hide()
        self.has_due.setChecked(bool(self.task.due))
        self._add_notes(self.task, tr("待办和备注随文献库备份。截止日期可暂不设置。",
                                      "Library backups include tasks and notes. The due date is optional."))
        self.title.setFocus()

    def _set_due(self, days):
        self.due.setDate(QDate.currentDate().addDays(days))
        self.has_due.setChecked(True)

    def _save(self):
        due = self.due.date().toString(Qt.ISODate) if self.has_due.isChecked() else ""
        task = replace(self.task, title=self.title.text().strip(), owner=self.owner.text().strip(),
                       due=due, notes=self.notes.toPlainText())
        return self.store.save_task(task, self.original)
