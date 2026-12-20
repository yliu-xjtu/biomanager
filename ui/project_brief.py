"""从同一份项目快照预览周报和未完成任务的截止日。"""
import sqlite3
from html import escape

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPlainTextEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
)

from core.project_agenda import calendar_bytes, weekly_report
from db.maintenance import library_file
from ui.reference_export import _save, safe_target


class ProjectBrief(QDialog):
    def __init__(self, parent, db, projects, tasks, today):
        super().__init__(parent)
        self.setWindowTitle("项目周报和截止日历")
        self.db, self.library, self.today = db, library_file(db), today
        self.output = None
        self.projects = [p for p in projects if not p.archived]
        names = {p.id: p.name for p in self.projects}
        self.tasks = [t for t in tasks if t.project_id in names]
        self.dated = sorted((t for t in self.tasks if t.due and not t.completed), key=lambda t: t.due)

        layout = QVBoxLayout(self)
        scope = self.projects[0].name if len(self.projects) == 1 else f"进行中的项目（{len(names)} 个）"
        label = QLabel()
        label.setTextFormat(Qt.PlainText)
        label.setWordWrap(True)
        label.setText(f"范围　{scope}　·　不受台账搜索和筛选影响")
        layout.addWidget(label)
        self.pages = QTabWidget()
        layout.addWidget(self.pages, 1)

        self.report = QPlainTextEdit()
        self.report.setReadOnly(True)
        self.report.setAccessibleName("本周简报预览")
        self.report.setPlainText(weekly_report(self.projects, self.tasks, today)
                                 if names else "暂无进行中的项目。")
        self.pages.addTab(self.report, "本周简报")

        self.table = table = QTableWidget(len(self.dated), 4)
        table.setHorizontalHeaderLabels(["截止日期", "项目", "任务", "负责人"])
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setSelectionMode(QAbstractItemView.NoSelection)
        table.setAlternatingRowColors(True)
        table.setWordWrap(False)
        table.verticalHeader().hide()
        table.setColumnWidth(0, max(116, self.fontMetrics().horizontalAdvance("0000-00-00") + 26))
        for col in (1, 2):
            table.horizontalHeader().setSectionResizeMode(col, QHeaderView.Stretch)
        for row, task in enumerate(self.dated):
            for col, text in enumerate((task.due, names[task.project_id], task.title, task.owner or "—")):
                item = QTableWidgetItem(text)
                item.setToolTip("<qt>" + escape(text) + "</qt>")
                table.setItem(row, col, item)
        self.pages.addTab(table, f"截止日历（{len(self.dated)}）")

        self.hint, self.status = QLabel(), QLabel()
        for part in (self.hint, self.status):
            part.setTextFormat(Qt.PlainText)
            part.setWordWrap(True)
            layout.addWidget(part)
        footer = QHBoxLayout()
        layout.addLayout(footer)
        footer.addStretch()
        self.copy_button = QPushButton("复制周报")
        self.copy_button.setEnabled(bool(names))
        self.export_button = QPushButton("导出日历…")
        self.export_button.setEnabled(bool(self.dated))
        close = QPushButton("关闭")
        for button, action in ((self.copy_button, self._copy), (self.export_button, self._export),
                               (close, self.reject)):
            button.setAutoDefault(False)
            button.clicked.connect(action)
            footer.addWidget(button)
        self.pages.currentChanged.connect(self._show_page)
        self._show_page(0)
        area = self.screen().availableGeometry()
        self.resize(min(760, area.width() - 32), min(560, area.height() - 64))

    def _show_page(self, index):
        self.copy_button.setVisible(index == 0)
        self.export_button.setVisible(index == 1)
        self.status.clear()
        if index == 0:
            self.hint.setText("按本周一至今天的完成记录、逾期任务和未来 7 日到期任务整理。省略备注和目录路径。")
        elif not self.dated:
            self.hint.setText("没有可导出的任务。为未完成的任务设置截止日期后再试。")
        else:
            self.hint.setText("全部已设截止日期的待办（含逾期）将保存为全天事件。可将 .ics 文件手动导入 Apple 日历。"
                              "文件不会自动同步，重复导入可能产生重复事件。")

    def _copy(self):
        QApplication.clipboard().setText(self.report.toPlainText())
        self.status.setText("周报已复制。")

    def _export(self):
        name, _ = QFileDialog.getSaveFileName(self, "导出截止日历", f"项目截止日_{self.today}.ics",
                                              "日历文件 (*.ics)")
        if not name:
            return
        try:
            if getattr(self.parentWidget(), "db", self.db) is not self.db or library_file(self.db) != self.library:
                self.status.setText("文献库已切换，请重新打开项目周报。")
                return
            target = safe_target(self.db, name, ".ics")
            # _save 对普通文本按 UTF-8 原样写入，保留日历要求的 CRLF。
            _save(target, calendar_bytes(self.projects, self.dated).decode("utf-8"))
        except ValueError as exc:
            self.status.setText(str(exc))
        except (OSError, RuntimeError, sqlite3.Error):
            self.status.setText("导出失败，请检查文献库、文件占用及目标目录的写入权限。")
        else:
            self.output = target
            self.status.setText(f"已导出 {len(self.dated)} 项到 {target.name}。")
