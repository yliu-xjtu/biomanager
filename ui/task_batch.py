"""在一个项目下校验并成批添加待办。"""
import csv
import re
import sqlite3
from datetime import date
from io import StringIO

from PySide6.QtGui import QKeySequence, QShortcut, QTextCursor
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QVBoxLayout,
)

from core.i18n import tr
from db.projects import Task
from ui.project_editors import _button, _hint, project_error


class _RowError(ValueError):
    def __init__(self, line, reason):
        self.line = line
        super().__init__(tr(f"第 {line} 行{reason}", f"Line {line} · {reason}"))


def _due(text, line):
    if not text:
        return ""
    if re.fullmatch(r"[0-9]{4}(?:-[0-9]{2}-[0-9]{2}|/[0-9]{1,2}/[0-9]{1,2})", text):
        try:
            day = date(*map(int, text.replace("/", "-").split("-")))
        except ValueError:
            pass
        else:
            if day < date.max:
                return day.isoformat()
            raise _RowError(line, tr("截止日期需早于 9999-12-31。", "The due date must be earlier than 9999-12-31."))
    raise _RowError(line, tr("截止日期无效，请用 YYYY-MM-DD 或 YYYY/M/D。", "Invalid due date. Use YYYY-MM-DD or YYYY/M/D."))


def _parse(text, project_id):
    # Excel 用引号包裹带换行的单元格，不能将它拆成多项待办。
    reader = csv.reader(StringIO(text.lstrip("\ufeff")), delimiter="\t", strict=True,
                        quoting=csv.QUOTE_MINIMAL if "\t" in text else csv.QUOTE_NONE)
    tasks = []
    first = True
    while True:
        line = reader.line_num + 1
        try:
            cells = next(reader)
        except StopIteration:
            break
        except csv.Error as exc:
            raise _RowError(line, tr("表格格式有误，请检查引号和分列。", "Check the quotation marks and column separators.")) from exc
        if reader.line_num != line or any("\0" in cell for cell in cells):
            raise _RowError(line, tr("含有换行或无效字符，请将每项待办放在同一行。",
                                     "Invalid character or line break. Keep each task on one line."))
        if not any(cell.strip() for cell in cells):
            continue
        if len(cells) > 3:
            raise _RowError(line, tr("超过三列，请仅保留任务、负责人和截止日期。",
                                     "Too many columns. Keep only the task, owner and due date."))
        title, owner, due = [cell.strip() for cell in cells] + [""] * (3 - len(cells))
        header = (title in {"任务", "任务名称", "待办", "待办事项", "任务标题"} and
                  owner == "负责人" and due in {"", "截止日", "截止日期"})
        if first and header:
            first = False
            continue
        first = False
        if not title:
            raise _RowError(line, tr("缺少任务名称。", "A task name is required."))
        tasks.append(Task(project_id=project_id, title=title, owner=owner, due=_due(due, line)))
    if not tasks:
        raise ValueError(tr("请先输入或粘贴至少一项待办。", "Enter or paste at least one task."))
    return tasks


class TaskBatch(QDialog):
    def __init__(self, parent, store, project):
        super().__init__(parent)
        self.store, self.project = store, project
        self.saved, self.skipped = [], 0
        self.setWindowTitle(tr("批量录入待办", "Add multiple tasks"))
        layout = QVBoxLayout(self)
        header = QHBoxLayout()
        header.addWidget(QLabel(tr("所属项目", "Project")))
        name = QLineEdit(project.name)
        name.setReadOnly(True)
        name.setCursorPosition(0)
        header.addWidget(name, 1)
        layout.addLayout(header)
        layout.addWidget(_hint(tr("每行一项，也可从 Excel 按“任务、负责人、截止日期”顺序粘贴。"
                                  "后两列可留空，日期用 YYYY-MM-DD 或 YYYY/M/D。",
                                  "Enter one task per line or paste task, owner and due date columns from Excel. "
                                  "Owner and date are optional. Use YYYY-MM-DD or YYYY/M/D.")))
        self.text = QPlainTextEdit()
        self.text.setAccessibleName(tr("每行一项待办，列间用 Tab 分隔", "One task per line with tab-separated columns"))
        self.text.setPlaceholderText(tr("输入任务，按 Tab 切换列，按回车换行。可粘贴带表头的表格。",
                                        "Press Tab for columns and Enter for rows. Paste data rows without a header."))
        self.text.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.text.setTabStopDistance(self.fontMetrics().horizontalAdvance(tr("示例任务名称", "Sample task")) * 2)
        layout.addWidget(self.text, 1)
        layout.addWidget(_hint(tr("同一项目内，标题、负责人和截止日期均相同的未完成待办会自动跳过。",
                                  "Skips open tasks with the same project, title, owner and due date.")))
        self.status = _hint("")
        self.status.setVisible(False)
        self.text.textChanged.connect(self.status.hide)
        layout.addWidget(self.status)
        footer = QHBoxLayout()
        footer.addStretch()
        self.cancel_button = _button(tr("取消", "Cancel"), self.reject)
        self.save_button = _button(tr("批量保存", "Save tasks"), self.accept)
        footer.addWidget(self.cancel_button)
        footer.addWidget(self.save_button)
        layout.addLayout(footer)
        QShortcut(QKeySequence.Save, self, self.accept)
        self.text.setFocus()
        area = self.screen().availableGeometry()
        self.resize(min(630, area.width() - 32), min(430, area.height() - 64))

    def accept(self):
        if self.result() == QDialog.Accepted:
            return
        try:
            if getattr(self.parentWidget(), "db", self.store.db) is not self.store.db:
                raise ValueError(tr("文献库已切换，请重新打开项目台账。", "The library changed. Reopen Projects."))
            tasks = _parse(self.text.toPlainText(), self.project.id)
            self.saved = self.store.add_tasks(self.project, tasks)
        except _RowError as exc:
            self.status.setText(str(exc))
            cursor = QTextCursor(self.text.document().findBlockByNumber(exc.line - 1))
            cursor.select(QTextCursor.LineUnderCursor)
            self.text.setTextCursor(cursor)
            self.text.setFocus()
        except ValueError as exc:
            self.status.setText(project_error(exc))
        except (OSError, sqlite3.Error):
            self.status.setText(tr("本批未保存，请检查文献库是否可写或被其他程序占用。",
                                   "No tasks saved. Check whether the library is writable or in use."))
        else:
            self.skipped = len(tasks) - len(self.saved)
            super().accept()
            return
        self.status.show()
