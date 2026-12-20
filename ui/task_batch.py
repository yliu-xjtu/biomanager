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

from db.projects import Task
from ui.project_editors import _button, _hint

_TEMPLATES = {
    "项目申报": ("核对申报指南和限项要求", "确认分工和考核指标", "汇总合作单位材料", "复核预算和正文", "提交并留存回执"),
    "阶段检查": ("对照任务书梳理完成情况", "归集成果和证明材料", "核对经费执行情况", "完成阶段报告和汇报材料"),
    "论文返修": ("逐条拆解审稿意见", "补充实验并核对数据", "修改正文和图表", "撰写逐条回复", "核对上传文件并提交"),
}


class _RowError(ValueError):
    def __init__(self, line, reason):
        self.line = line
        super().__init__(f"第 {line} 行{reason}")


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
            raise _RowError(line, "截止日期需早于 9999-12-31。")
    raise _RowError(line, "截止日期无效，请用 YYYY-MM-DD 或 YYYY/M/D。")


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
            raise _RowError(line, "表格格式有误，请检查引号和分列。") from exc
        if reader.line_num != line or any("\0" in cell for cell in cells):
            raise _RowError(line, "含有换行或无效字符，请将每项待办放在同一行。")
        if not any(cell.strip() for cell in cells):
            continue
        if len(cells) > 3:
            raise _RowError(line, "超过三列，请仅保留任务、负责人和截止日期。")
        title, owner, due = [cell.strip() for cell in cells] + [""] * (3 - len(cells))
        header = (title in {"任务", "任务名称", "待办", "待办事项", "任务标题"} and
                  owner == "负责人" and due in {"", "截止日", "截止日期"})
        if first and header:
            first = False
            continue
        first = False
        if not title:
            raise _RowError(line, "缺少任务名称。")
        tasks.append(Task(project_id=project_id, title=title, owner=owner, due=_due(due, line)))
    if not tasks:
        raise ValueError("请先输入任务，或选择下方模板。")
    return tasks


class TaskBatch(QDialog):
    def __init__(self, parent, store, project):
        super().__init__(parent)
        self.store, self.project = store, project
        self.saved, self.skipped = [], 0
        self.setWindowTitle("批量录入待办")
        layout = QVBoxLayout(self)
        header = QHBoxLayout()
        header.addWidget(QLabel("所属项目"))
        name = QLineEdit(project.name)
        name.setReadOnly(True)
        name.setCursorPosition(0)
        header.addWidget(name, 1)
        layout.addLayout(header)
        layout.addWidget(_hint("每行一项，也可从 Excel 按“任务、负责人、截止日期”顺序粘贴。"
                               "后两列可留空，日期用 YYYY-MM-DD 或 YYYY/M/D。"))
        self.text = QPlainTextEdit()
        self.text.setAccessibleName("每行一项待办，列间用 Tab 分隔")
        self.text.setPlaceholderText("输入任务，按 Tab 切换列，按回车换行。可粘贴带表头的表格。")
        self.text.setLineWrapMode(QPlainTextEdit.NoWrap)
        self.text.setTabStopDistance(self.fontMetrics().horizontalAdvance("示例任务名称") * 2)
        layout.addWidget(self.text, 1)
        templates = QHBoxLayout()
        templates.addWidget(QLabel("末尾插入模板"))
        for label, titles in _TEMPLATES.items():
            templates.addWidget(_button(label, lambda checked=False, items=titles: self._append(items)))
        templates.addStretch()
        layout.addLayout(templates)
        layout.addWidget(_hint("同一项目内，标题、负责人和截止日期均相同的未完成待办会自动跳过。"))
        self.status = _hint("")
        self.status.setVisible(False)
        self.text.textChanged.connect(self.status.hide)
        layout.addWidget(self.status)
        footer = QHBoxLayout()
        footer.addStretch()
        self.cancel_button = _button("取消", self.reject)
        self.save_button = _button("批量保存", self.accept)
        footer.addWidget(self.cancel_button)
        footer.addWidget(self.save_button)
        layout.addLayout(footer)
        QShortcut(QKeySequence.Save, self, self.accept)
        self.text.setFocus()
        area = self.screen().availableGeometry()
        self.resize(min(630, area.width() - 32), min(430, area.height() - 64))

    def _append(self, titles):
        self.text.appendPlainText("\n".join(titles))
        self.text.moveCursor(QTextCursor.End)
        self.text.setFocus()

    def accept(self):
        if self.result() == QDialog.Accepted:
            return
        try:
            if getattr(self.parentWidget(), "db", self.store.db) is not self.store.db:
                raise ValueError("文献库已切换，请重新打开项目台账。")
            tasks = _parse(self.text.toPlainText(), self.project.id)
            self.saved = self.store.add_tasks(self.project, tasks)
        except _RowError as exc:
            self.status.setText(str(exc))
            cursor = QTextCursor(self.text.document().findBlockByNumber(exc.line - 1))
            cursor.select(QTextCursor.LineUnderCursor)
            self.text.setTextCursor(cursor)
            self.text.setFocus()
        except ValueError as exc:
            self.status.setText(str(exc))
        except (OSError, sqlite3.Error):
            self.status.setText("本批未保存，请检查文献库是否可写或被其他程序占用。")
        else:
            self.skipped = len(tasks) - len(self.saved)
            super().accept()
            return
        self.status.show()
