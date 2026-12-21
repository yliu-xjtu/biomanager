"""从同一份项目快照预览和导出未完成任务的截止日。"""
import sqlite3
from html import escape

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from core.i18n import tr
from core.project_agenda import calendar_bytes, calendar_entries
from db.maintenance import library_file
from ui.reference_export import _save, safe_target


class ProjectCalendar(QDialog):
    def __init__(self, parent, db, projects, tasks, today):
        super().__init__(parent)
        self.setWindowTitle(tr("截止日历", "Deadline calendar"))
        self.db, self.library, self.today = db, library_file(db), today
        self.output = None
        self.projects = [p for p in projects if not p.archived]
        self.entries = calendar_entries(self.projects, tasks)

        layout = QVBoxLayout(self)
        scope = self.projects[0].name if len(self.projects) == 1 else tr(
            f"进行中的项目（{len(self.projects)} 个）", f"Active projects ({len(self.projects)})")
        label = QLabel()
        label.setTextFormat(Qt.PlainText)
        label.setWordWrap(True)
        label.setText(tr(f"范围　{scope}　·　不受台账搜索和筛选影响", f"{scope}  ·  Project search and filters do not apply"))
        layout.addWidget(label)

        self.table = table = QTableWidget(len(self.entries), 4)
        table.setHorizontalHeaderLabels([tr("截止日期", "Due date"), tr("项目", "Project"),
                                         tr("任务", "Task"), tr("负责人", "Owner")])
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setSelectionMode(QAbstractItemView.NoSelection)
        table.setAlternatingRowColors(True)
        table.setWordWrap(False)
        table.verticalHeader().hide()
        table.setColumnWidth(0, max(116, self.fontMetrics().horizontalAdvance("0000-00-00") + 26))
        for col in (1, 2):
            table.horizontalHeader().setSectionResizeMode(col, QHeaderView.Stretch)
        for row, (name, task) in enumerate(self.entries):
            for col, text in enumerate((task.due, name, task.title, task.owner or "—")):
                item = QTableWidgetItem(text)
                item.setToolTip("<qt>" + escape(text) + "</qt>")
                table.setItem(row, col, item)
        layout.addWidget(table, 1)

        self.hint, self.status = QLabel(), QLabel()
        for part in (self.hint, self.status):
            part.setTextFormat(Qt.PlainText)
            part.setWordWrap(True)
            layout.addWidget(part)
        if self.entries:
            self.hint.setText(tr(f"{len(self.entries)} 项待办（含逾期）将导出为全天事件。可将 .ics 文件导入 Apple 日历。"
                                 "文件不会自动同步，重复导入可能产生重复事件。",
                                 f"Open tasks ({len(self.entries)}), including overdue ones, export as all-day events. "
                                 "Import the .ics file into Apple Calendar once. It does not sync. "
                                 "Importing again may duplicate events."))
        else:
            self.hint.setText(tr("没有可导出的待办。请先为未完成的任务设置截止日期。",
                                 "No tasks to export. Set a due date for an open task first."))
        footer = QHBoxLayout()
        layout.addLayout(footer)
        footer.addStretch()
        self.export_button = QPushButton(tr("导出日历…", "Export calendar…"))
        self.export_button.setEnabled(bool(self.entries))
        close = QPushButton(tr("关闭", "Close"))
        for button, action in ((self.export_button, self._export), (close, self.reject)):
            button.setAutoDefault(False)
            button.clicked.connect(action)
            footer.addWidget(button)
        area = self.screen().availableGeometry()
        self.resize(min(760, area.width() - 32), min(560, area.height() - 64))

    def _export(self):
        name, _ = QFileDialog.getSaveFileName(self, tr("导出截止日历", "Export deadline calendar"), f"项目截止日_{self.today}.ics",
                                              tr("日历文件 (*.ics)", "Calendar files (*.ics)"))
        if not name:
            return
        try:
            if getattr(self.parentWidget(), "db", self.db) is not self.db or library_file(self.db) != self.library:
                self.status.setText(tr("文献库已切换，请重新打开截止日历。", "The library changed. Reopen the deadline calendar."))
                return
            target = safe_target(self.db, name, ".ics")
            # _save 对普通文本按 UTF-8 原样写入，保留日历要求的 CRLF。
            tasks = (task for _, task in self.entries)
            _save(target, calendar_bytes(self.projects, tasks).decode("utf-8"))
        except ValueError as exc:
            message = str(exc)
            self.status.setText(tr(message, {
                "没有设置截止日期的未完成任务可导出。": "No open tasks with due dates to export.",
                "截止日期过晚，无法生成次日结束的日历事件。": "Choose an earlier due date for an all-day event.",
            }.get(message, message)))
        except (OSError, RuntimeError, sqlite3.Error):
            self.status.setText(tr("导出失败，请检查文献库、文件占用及目标目录的写入权限。",
                                   "Export failed. Check the library, file usage and folder permissions."))
        else:
            self.output = target
            self.status.setText(tr(f"已导出 {len(self.entries)} 项到 {target.name}。",
                                   f"Exported {len(self.entries)} events to {target.name}."))
