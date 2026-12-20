"""项目台账的项目和待办编辑器。保存成功后才关闭窗口。"""
import os
import sqlite3
from dataclasses import replace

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
    QPlainTextEdit,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from db.projects import Project, Task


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
        self.cancel_button = _button("取消", self.reject)
        self.save_button = _button("保存", self.accept)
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
        self.form.addRow("备注", self.notes)
        self.layout().insertWidget(1, _hint(notice))

    def accept(self):
        if self.saved is not None:
            return
        try:
            if getattr(self.parentWidget(), "db", self.store.db) is not self.store.db:
                raise ValueError("文献库已切换，请重新打开项目台账。")
            self.saved = self._save()
        except ValueError as exc:
            self.error.setText(str(exc))
        except (OSError, sqlite3.Error):
            self.error.setText("保存失败，请检查文献库是否可写或被其他程序占用。")
        else:
            super().accept()
            return
        self.error.show()


class ProjectEditor(_Editor):
    def __init__(self, parent, store, tags, original=None):
        super().__init__(parent, store, original, "编辑项目" if original else "新建项目")
        project = original or Project()
        self.name = QLineEdit(project.name)
        self.name.setPlaceholderText("必填")
        self.form.addRow("项目名称", self.name)
        self.number = QLineEdit(project.number)
        self.number.setPlaceholderText("可选，如项目批准号")
        self.form.addRow("项目编号", self.number)
        self.tag = QComboBox()
        self.tag.setEditable(True)
        self.tag.setInsertPolicy(QComboBox.NoInsert)
        self.tag.completer().setCompletionMode(QCompleter.PopupCompletion)
        self.tag.completer().setCaseSensitivity(Qt.CaseSensitive)
        self.tag.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.tag.addItems(["", *sorted(set(tags))])
        self.tag.setEditText(project.tag)
        self.tag.lineEdit().setClearButtonEnabled(True)
        self.tag.lineEdit().setPlaceholderText("选择或输入一个标签，留空暂不关联")
        tags_row = QHBoxLayout()
        self.use_name = _button("用项目名", lambda: self.tag.setEditText(self.name.text().strip()))
        self.use_name.setEnabled(bool(self.name.text().strip()))
        self.name.textChanged.connect(lambda text: self.use_name.setEnabled(bool(text.strip())))
        tags_row.addWidget(self.tag, 1)
        tags_row.addWidget(self.use_name)
        self.form.addRow("成果标签", tags_row)
        self.form.addRow("", _hint("仅汇总标签完全匹配的成果。更换标签会调整汇总范围，原有成果及标签保持不变。"))
        row = QHBoxLayout()
        row.setSpacing(6)
        self.folder = QLineEdit(project.folder)
        self.folder.setAccessibleName("项目文件夹")
        self.folder.setPlaceholderText("可选，输入路径或选择文件夹")
        self.folder.setClearButtonEnabled(True)
        self.browse_button = _button("选择…", self._browse)
        row.addWidget(self.folder, 1)
        row.addWidget(self.browse_button)
        self.form.addRow("项目文件夹", row)
        self._add_notes(project, "文件夹路径和备注随文献库备份，文件夹内容需另行备份。")
        self.name.setFocus()

    def _browse(self):
        path = QFileDialog.getExistingDirectory(self, "选择项目文件夹", self.folder.text(),
                                                QFileDialog.DontResolveSymlinks)
        if path:
            self.folder.setText(path)

    def _save(self):
        project = replace(self.original or Project(), name=self.name.text().strip(),
                          number=self.number.text().strip(), tag=self.tag.currentText().strip(),
                          folder=os.path.expanduser(self.folder.text()), notes=self.notes.toPlainText())
        return self.store.save_project(project, self.original)


class TaskEditor(_Editor):
    def __init__(self, parent, store, project, original=None):
        super().__init__(parent, store, original, "编辑待办" if original else "添加待办")
        self.task = original or Task(project_id=project.id)
        name = QLineEdit(project.name)
        name.setReadOnly(True)
        name.setCursorPosition(0)
        name.setFocusPolicy(Qt.ClickFocus)
        self.form.addRow("所属项目", name)
        self.title = QLineEdit(self.task.title)
        self.title.setPlaceholderText("必填，如核对中期报告的成果清单")
        self.form.addRow("待办事项", self.title)
        self.owner = QLineEdit(self.task.owner)
        self.owner.setPlaceholderText("可选")
        self.form.addRow("负责人", self.owner)
        self.has_due = QCheckBox("截止日期")
        self.due = QDateEdit()
        self.due.setAccessibleName("截止日期")
        self.due.setCalendarPopup(True)
        self.due.setLocale(QLocale(QLocale.Chinese, QLocale.China))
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
        unset = QLabel("未设置")
        row.addWidget(unset, 1)
        for label, days in (("今天", 0), ("明天", 1), ("一周后", 7)):
            row.addWidget(_button(label, lambda checked=False, n=days: self._set_due(n)))
        self.form.addRow(self.has_due, row)
        self.has_due.toggled.connect(self.due.setVisible)
        self.has_due.toggled.connect(unset.setHidden)
        self.due.hide()
        self.has_due.setChecked(bool(self.task.due))
        self._add_notes(self.task, "待办和备注随文献库备份。截止日期可暂不设置。")
        self.title.setFocus()

    def _set_due(self, days):
        self.due.setDate(QDate.currentDate().addDays(days))
        self.has_due.setChecked(True)

    def _save(self):
        due = self.due.date().toString(Qt.ISODate) if self.has_due.isChecked() else ""
        task = replace(self.task, title=self.title.text().strip(), owner=self.owner.text().strip(),
                       due=due, notes=self.notes.toPlainText())
        return self.store.save_task(task, self.original)
