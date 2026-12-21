"""当前库的项目台账和跨项目待办。项目和任务可分别查找。"""
import os
import sqlite3
from collections import Counter
from dataclasses import replace
from datetime import date
from html import escape

from PySide6.QtCore import QSignalBlocker, QSize, Qt, QTimer, QUrl, Signal
from PySide6.QtGui import QColor, QDesktopServices, QPalette
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QComboBox,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from core.achievement_export import project_counts
from core.favorites import local_path
from core.folder_mapping import folder_map
from core.i18n import tr
from db.projects import ProjectStore
from ui.project_editors import ProjectEditor, TaskEditor, project_error

_ERRORS = (OSError, sqlite3.Error, ValueError)


def _day():
    return date.today()


def _status(task, today):
    if task.completed:
        return tr("完成 ", "Done ") + task.completed
    if not task.due:
        return tr("未设日期", "No due date")
    days = (date.fromisoformat(task.due) - today).days
    if days < 0:
        return tr(f"逾期 {-days} 天", "1 day overdue" if days == -1 else f"{-days} days overdue")
    return {0: tr("今天到期", "Due today"), 1: tr("明天到期", "Due tomorrow")}.get(days, tr(f"{days} 天后", f"In {days} days"))


def _button(layout, label, handler):
    button = QPushButton(label)
    button.clicked.connect(handler)
    layout.addWidget(button)
    return button


def _line(layout, text=""):
    label = QLabel(text)
    label.setTextFormat(Qt.PlainText)
    label.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
    layout.addWidget(label, 1)
    return label


def _project_hint(project):
    return " · ".join(filter(None, (project.name, project.number)))


class ProjectPage(QWidget):
    deadlines = Signal(int, int)
    report_requested = Signal(object)
    funding_requested = Signal(str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.db = self.store = None
        self.projects, self.tasks, self.counts, self.rows = {}, [], {}, []
        self.filtered_projects = []
        self.today = _day()
        layout = QHBoxLayout(self)
        left = QVBoxLayout()
        self.archive_filter = QComboBox()
        self.archive_filter.addItems([tr("在研项目", "Active projects"), tr("已归档项目", "Archived projects")])
        left.addWidget(self.archive_filter)
        self.project_search = QLineEdit()
        self.project_search.setPlaceholderText(tr("简称、全称或编号", "Find project"))
        self.project_search.setToolTip(tr("按项目简称、全称或编号查找", "Find by short name, full name or project number"))
        self.project_search.setAccessibleName(self.project_search.toolTip())
        self.project_search.setClearButtonEnabled(True)
        self.project_search.setAcceptDrops(False)
        left.addWidget(self.project_search)
        self.sidebar = QListWidget()
        self.sidebar.setMinimumWidth(155)
        self.sidebar.setMaximumWidth(295)
        self.sidebar.setTextElideMode(Qt.ElideRight)
        self.sidebar.setHorizontalScrollBarPolicy(Qt.ScrollBarAlwaysOff)
        self.sidebar.setAccessibleName(tr("项目选择", "Select project"))
        left.addWidget(self.sidebar, 1)
        self.create = _button(left, tr("新建项目…", "New project…"), lambda: self.project_editor())
        saving = QLabel(tr("项目和待办随当前文献库备份。项目文件夹需另行备份。",
                           "Library backups include projects and tasks. Back up project folders separately."))
        saving.setWordWrap(True)
        left.addWidget(saving)
        layout.addLayout(left, 1)
        body = QVBoxLayout()
        layout.addLayout(body, 4)
        header = QHBoxLayout()
        body.addLayout(header)
        self.heading = _line(header)
        self.heading.setStyleSheet("font-size: 17px; font-weight: bold;")
        self.folder = _button(header, tr("打开目录", "Open folder"), lambda: self.open_folder())
        self.manage = QPushButton(tr("管理项目", "Manage project"))
        self.menu = QMenu(self.manage)
        self.manage.setMenu(self.menu)
        self.edit_project = self.menu.addAction(tr("编辑项目…", "Edit project…"), lambda: self.project_editor(self.project))
        self.copy_folder = self.menu.addAction(tr("复制目录路径", "Copy folder path"), lambda: self._copy_folder())
        self.locate_folder = self.menu.addAction(tr("在本机定位…", "Locate on this device…"), lambda: self._locate_folder())
        self.locate_folder.setToolTip(tr("只更新当前目录配置，其他配置不变", "Only changes the selected folder profile"))
        self.folder_menus = {}
        for target, callback in ((self.folder, self.open_folder), (self.copy_folder, self._copy_folder),
                                 (self.locate_folder, self._locate_folder)):
            menu = QMenu(self)
            menu.setToolTipsVisible(True)
            menu.triggered.connect(lambda action, fn=callback: fn(action.data()))
            self.folder_menus[target] = menu
        self.menu.addSeparator()
        self.archive = self.menu.addAction(tr("归档项目", "Archive project"), self._archive)
        header.addWidget(self.manage)
        self.refresh = _button(header, tr("刷新", "Refresh"), self.reload)
        info = QHBoxLayout()
        body.addLayout(info)
        self.summary = _line(info)
        self.report = _button(info, tr("成果清单…", "Outputs…"), self._report)
        self.report.setToolTip(tr("按项目标签查看成果", "Find outputs by project tag"))
        self.funding = _button(info, tr("资助成果…", "Funded outputs…"), self._funding)
        self.calendar = _button(info, tr("截止日历…", "Calendar…"), self._calendar)
        rule = QFrame()
        rule.setFrameShape(QFrame.HLine)
        body.addWidget(rule)
        searchbar = QHBoxLayout()
        body.addLayout(searchbar)
        self.state = QComboBox()
        self.state.setSizeAdjustPolicy(QComboBox.AdjustToContents)
        self.state.setAccessibleName(tr("按任务状态筛选", "Filter by task status"))
        self.states = (tr("全部待办", "All open"), tr("已逾期", "Overdue"), tr("7 日内到期", "Next 7 days"),
                       tr("未设日期", "No due date"), tr("已完成", "Completed"), tr("近期及逾期", "Due soon or overdue"))
        self.state.addItems(self.states)
        searchbar.addWidget(self.state)
        self.search = QLineEdit()
        self.search.setPlaceholderText(tr("搜索任务、负责人、项目或备注…", "Search tasks…"))
        self.search.setToolTip(tr("搜索任务、负责人、项目、日期或备注", "Search tasks, owners, projects, dates or notes"))
        self.search.setClearButtonEnabled(True)
        self.search.setAcceptDrops(False)
        searchbar.addWidget(self.search, 1)
        self.add_task = _button(searchbar, tr("新增待办…", "Add task…"), self._add)
        self.batch = _button(searchbar, tr("批量录入…", "Add multiple…"), lambda: self._add(batch=True))
        self.batch.setToolTip(tr("每行输入一项待办，也可从 Excel 粘贴任务、负责人和截止日期",
                                 "Enter one task per line or paste tasks, owners and due dates from Excel"))
        self.table = table = QTableWidget(0, 5)
        table.setHorizontalHeaderLabels([tr("任务", "Task"), tr("项目", "Project"), tr("负责人", "Owner"),
                                         tr("截止日期", "Due date"), tr("进度", "Status")])
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setSelectionMode(QAbstractItemView.SingleSelection)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.setAlternatingRowColors(True)
        table.setWordWrap(False)
        table.verticalHeader().hide()
        table.verticalHeader().setDefaultSectionSize(max(33, self.fontMetrics().height()+10))
        table.horizontalHeader().setMinimumSectionSize(74)
        table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        for index, width in enumerate((135, 84, 106, 138), 1):
            table.setColumnWidth(index, width)
        body.addWidget(table, 1)
        self.empty = QLabel()
        self.empty.setTextFormat(Qt.PlainText)
        self.empty.setAlignment(Qt.AlignCenter)
        self.empty.setWordWrap(True)
        body.addWidget(self.empty, 1)
        self.notes = QLabel()
        self.notes.setTextFormat(Qt.PlainText)
        self.notes.setTextInteractionFlags(Qt.TextSelectableByMouse)
        self.notes.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        body.addWidget(self.notes)
        footer = QHBoxLayout()
        body.addLayout(footer)
        self.stats = _line(footer)
        self.finish = _button(footer, tr("标为完成", "Mark done"), self._complete)
        self.edit_task = _button(footer, tr("编辑…", "Edit…"), self._edit)
        self.remove = _button(footer, tr("删除…", "Delete…"), self._remove)
        self.archive_filter.currentIndexChanged.connect(self._change_archive_filter)
        self.project_search.textChanged.connect(self._filter_projects)
        self.sidebar.currentRowChanged.connect(self._scope_changed)
        self.state.currentIndexChanged.connect(self._render)
        self.search.textChanged.connect(self._render)
        self.table.itemSelectionChanged.connect(self._selection)
        self.table.cellDoubleClicked.connect(self._edit)
        self.clock = QTimer(self)
        self.clock.timeout.connect(self.check_day)
        self.clock.start(60_000)

    @property
    def project(self):
        item = self.sidebar.currentItem()
        return self.projects.get(item.data(Qt.UserRole)) if item else None

    @property
    def archived(self):
        return self.archive_filter.currentIndex() == 1

    def bind(self, db):
        self.db = db
        with QSignalBlocker(self.archive_filter):
            self.archive_filter.setCurrentIndex(0)
        self._clear_filters(all_projects=True)
        self._load("", task_id="")

    def _change_archive_filter(self):
        self._clear_filters(all_projects=True)
        self._populate("", task_id="")

    def _filter_projects(self):
        self._clear_filters()
        self._populate("", task_id="", select_only_match=True)

    def check_day(self):
        if self.today != _day():
            self.reload()

    def reload(self):
        self._load(self.project.id if self.project else "")

    def _load(self, project_id, task_id=None):
        self.today = _day()
        self.mapper = folder_map(self.db)
        try:
            store = ProjectStore(self.db)
            projects, tasks = store.snapshot()
            counts = project_counts(self.db)
        except _ERRORS as error:
            self.store, self.projects, self.tasks, self.counts = None, {}, [], {}
            self._populate("")
            self.empty.setText(tr(f"暂时无法读取项目台账，请刷新重试。\n{error}",
                                  f"Could not load projects. Refresh to try again.\n{project_error(error)}"))
            self.deadlines.emit(0, 0)
            return
        self.store, self.projects, self.tasks, self.counts = store, {p.id: p for p in projects}, tasks, counts
        self._populate(project_id, task_id)
        pending = [t for t in tasks if not t.completed and t.due and not self.projects[t.project_id].archived]
        days = [(date.fromisoformat(t.due) - self.today).days for t in pending]
        self.deadlines.emit(sum(d < 0 for d in days), sum(0 <= d < 7 for d in days))

    def _populate(self, project_id, task_id=None, *, select_only_match=False):
        self.create.setEnabled(bool(self.store))
        self.archive_filter.setEnabled(bool(self.store))
        self.project_search.setEnabled(bool(self.store))
        words = self.project_search.text().casefold().split()
        ordered = []
        for project in self.projects.values():
            details = f"{project.short_name} {project.name} {project.number}".casefold()
            if project.archived == self.archived and all(word in details for word in words):
                ordered.append(project)
        ordered.sort(key=lambda p: (p.display_name.casefold(), p.name.casefold()))
        self.filtered_projects = ordered
        counts = Counter(p.display_name.casefold() for p in ordered)
        with QSignalBlocker(self.sidebar):
            self.sidebar.clear()
            overview = tr("全部已归档", "All archived") if self.archived else tr("全部在研项目", "All active")
            self._sidebar_item(tr("全部匹配项目", "All matches") if words else overview, "")
            row = 1 if words and select_only_match and len(ordered) == 1 else 0
            for index, project in enumerate(ordered, 1):
                title = project.display_name
                if counts[title.casefold()] > 1 and project.short_name:
                    title += " · " + project.name
                self._sidebar_item(title, project.id, _project_hint(project))
                if project.id == project_id:
                    row = index
            self.sidebar.setCurrentRow(row)
        self._render(task_id=task_id)

    def _sidebar_item(self, title, key, hint=""):
        item = QListWidgetItem(title)
        item.setData(Qt.UserRole, key)
        item.setSizeHint(QSize(0, max(36, self.fontMetrics().height()+10)))
        item.setToolTip(escape(hint or title))
        self.sidebar.addItem(item)

    def _scope_changed(self):
        self._clear_filters()
        self._render()

    def _clear_filters(self, state=0, *, all_projects=False):
        if all_projects:
            with QSignalBlocker(self.project_search):
                self.project_search.clear()
        with QSignalBlocker(self.search), QSignalBlocker(self.state):
            self.search.clear()
            self.state.setCurrentIndex(state)

    def reset(self):
        self._clear_filters(all_projects=True)
        self._populate(self.project.id if self.project else "")

    def show_deadlines(self):
        with QSignalBlocker(self.archive_filter):
            self.archive_filter.setCurrentIndex(0)
        self._clear_filters(5, all_projects=True)
        self._populate("")

    def _scope(self):
        if self.project:
            return [self.project]
        return list(self.filtered_projects)

    def _selected(self):
        rows = self.table.selectionModel().selectedRows()
        return self.rows[rows[0].row()] if rows else None

    def _render(self, *, task_id=None):
        previous = self._selected()
        if task_id is None and previous:
            task_id = previous.id
        project = self.project
        scope = self._scope()
        ids = {p.id for p in scope}
        self.heading.setText(project.display_name if project else tr(f"任务总览 · {len(scope)} 个项目",
                                        f"Task overview · Projects ({len(scope)})"))
        self.heading.setToolTip(escape(_project_hint(project) if project else self.heading.text()))
        self.manage.setVisible(bool(project))
        self._folder_actions(project)
        self.archive.setText(tr("恢复项目", "Restore project") if self.archived else tr("归档项目…", "Archive project…"))
        self.edit_project.setEnabled(not self.archived)
        self.report.setVisible(bool(project))
        self.report.setEnabled(bool(project and project.tag))
        self.funding.setVisible(bool(project))
        self.funding.setEnabled(bool(project and project.number))
        self.funding.setToolTip(tr(f"按资助号 {escape(project.number)} 查找论文和专利",
                                   f"Find papers and patents for grant {escape(project.number)}")
                                if project and project.number else
                                tr("编辑项目并填写项目编号即可查询。", "Enter the project number in Edit project."))
        self.calendar.setEnabled(bool(scope) and not self.archived)
        self.add_task.setEnabled(bool(scope) and not self.archived)
        self.batch.setEnabled(self.add_task.isEnabled())
        if project and project.tag:
            papers, patents, software = self.counts.get(project.tag, (0, 0, 0))
            text = tr(f"论文 {papers}  ·  专利 {patents}  ·  软著 {software}    #{project.tag}",
                      f"Papers {papers}  ·  Patents {patents}  ·  Software {software}    #{project.tag}")
        elif project and project.number:
            text = tr(f"可按资助号 {project.number} 查询论文和专利。", f"Find papers and patents for grant {project.number}.")
        elif project:
            text = tr("编辑项目并关联标签，即可统计项目成果。", "Edit the project and choose a tag to count its outputs.")
        else:
            text = tr("选择左侧项目可查看关联成果、打开项目目录。", "Choose a project to view its outputs or open its folder.")
        self.summary.setText(text)
        self.summary.setToolTip(escape(text))
        self.scoped_tasks = [t for t in self.tasks if t.project_id in ids]
        groups = [[] for _ in self.states]
        for task in self.scoped_tasks:
            if task.completed:
                groups[4].append(task)
                continue
            groups[0].append(task)
            if not task.due:
                groups[3].append(task)
            else:
                days = (date.fromisoformat(task.due) - self.today).days
                if days < 7:
                    groups[1 if days < 0 else 2].append(task)
                    groups[5].append(task)
        with QSignalBlocker(self.state):
            for i, name in enumerate(self.states):
                self.state.setItemText(i, f"{name} ({len(groups[i])})")
        status = self.state.currentIndex()
        words = self.search.text().casefold().split()
        rows = []
        for task in groups[status]:
            parent = self.projects[task.project_id]
            details = f"{task.title} {task.owner} {task.notes} {parent.name} {parent.short_name} {parent.number} {task.due}"
            if all(word in details.casefold() for word in words):
                rows.append(task)
        if status == 4:
            rows.sort(key=lambda t: t.completed, reverse=True)
        else:
            rows.sort(key=lambda t: (not t.due, t.due))
        urgent = {t.id for t in groups[5]}
        past_due = {t.id for t in groups[1]}
        dark = self.table.palette().color(QPalette.Base).lightness() < 128
        with QSignalBlocker(self.table):
            self.table.clearSelection()
            self.table.setRowCount(0)
            self.table.setColumnHidden(1, bool(project))
            self.rows = rows
            self.table.setRowCount(len(rows))
            for row, task in enumerate(rows):
                parent = self.projects[task.project_id]
                values = (task.title, parent.display_name, task.owner or "—",
                          task.due or "—", _status(task, self.today))
                for col, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    item.setToolTip(escape(_project_hint(parent) if col == 1 else value))
                    if col == 4 and task.id in urgent:
                        font = item.font()
                        font.setBold(True)
                        item.setFont(font)
                        if task.id in past_due:
                            item.setForeground(QColor("#ff9289" if dark else "#b02322"))
                    self.table.setItem(row, col, item)
                if task.id == task_id:
                    self.table.selectRow(row)
        self.table.setVisible(bool(rows))
        self.empty.setVisible(not rows)
        if not scope and self.project_search.text().strip():
            message = tr("没有匹配的项目，请修改或清空左侧搜索。", "No matching projects. Change or clear the project search.")
        elif not scope:
            message = tr("暂无归档项目", "No archived projects") if self.archived else tr(
                "点击左下角「新建项目」开始，或从常用文件夹右键创建。",
                "Click “New project” or right-click a folder in Favorite Folders.")
        elif not self.scoped_tasks:
            message = tr("项目暂无任务", "No tasks in this project") if self.archived else tr(
                "还没有任务，点击「新增待办」设置截止日期和负责人。", "Click “Add task” to set a due date and owner.")
        else:
            message = tr("没有符合条件的任务，可切换状态或清空搜索。",
                         "No matching tasks. Try a different status or clear the search.")
        self.empty.setText(message)
        self.stats.setText(tr(f"逾期 {len(groups[1])}  ·  7 日内 {len(groups[2])}  ·  已完成 {len(groups[4])}",
                              f"Overdue {len(groups[1])}  ·  Next 7 days {len(groups[2])}  ·  Done {len(groups[4])}"))
        self._selection()

    def _selection(self):
        task = self._selected()
        for button in (self.edit_task, self.finish, self.remove):
            button.setEnabled(bool(task) and not self.archived)
        self.finish.setText(tr("重新打开", "Reopen") if task and task.completed else tr("标为完成", "Mark done"))
        if task:
            value = f"{task.title}  ·  {task.notes}" if task.notes else task.title
        elif self.project:
            paths = tuple(self.mapper.local(path) for path in self.project.folders)
            value = "  ·  ".join(s for s in (self.project.number, self.project.notes, *paths) if s)
        else:
            value = tr("选择一项任务查看备注，双击可编辑。", "Select a task to view notes or double-click to edit.")
        self.notes.setText(" ".join(value.splitlines()))
        self.notes.setToolTip(escape(value))


    def _failed(self, error):
        QMessageBox.warning(self, tr("台账未更新", "Could not update projects"), project_error(error))
        self.reload()

    def project_editor(self, original=None, *, name="", folder=""):
        if self.store is None or (original and original.archived):
            return
        dialog = ProjectEditor(self, self.store, sorted(self.counts), original, folder=folder)
        if not original:
            dialog.name.setText(name)
        try:
            dialog.exec()
            if dialog.saved:
                with QSignalBlocker(self.archive_filter):
                    self.archive_filter.setCurrentIndex(0)
                self._clear_filters(all_projects=True)
                self._load(dialog.saved.id)
        finally:
            dialog.deleteLater()

    def _archive(self):
        project = self.project
        if not project:
            return
        if not project.archived:
            pending = sum(not task.completed for task in self.scoped_tasks)
            answer = QMessageBox.question(
                self, tr("归档项目", "Archive project"),
                tr(f"归档当前项目后，{pending} 项待办将退出提醒和截止日历。项目、任务和成果均保留，可随时恢复。继续吗？",
                   f"Archiving removes open tasks ({pending}) from reminders and the deadline calendar. "
                   "You can restore the project with all its tasks and outputs at any time. Archive this project?"),
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if answer != QMessageBox.Yes:
                return
        try:
            saved = self.store.save_project(replace(project, archived=not project.archived), project)
        except _ERRORS as exc:
            self._failed(exc)
            return
        with QSignalBlocker(self.archive_filter):
            self.archive_filter.setCurrentIndex(int(saved.archived))
        self._clear_filters(all_projects=True)
        self._load(saved.id)

    def _folder_actions(self, project):
        paths = project.folders if project else ()
        multiple = len(paths) > 1
        self.folder.setVisible(bool(paths))
        self.folder.setText(tr(f"打开目录 ({len(paths)})", f"Open folder ({len(paths)})") if multiple
                            else tr("打开目录", "Open folder"))
        self.copy_folder.setEnabled(bool(paths))
        self.locate_folder.setEnabled(bool(paths))
        for target, menu in self.folder_menus.items():
            target.setMenu(menu if multiple else None)
            menu.clear()
        if not multiple:
            return
        for original in paths:
            path = self.mapper.local(original)
            label = self.fontMetrics().elidedText(path, Qt.ElideMiddle, 400)
            if original == project.folder:
                label = tr("主目录 · ", "Main · ") + label
            for menu in self.folder_menus.values():
                item = menu.addAction(label.replace("&", "&&"))
                item.setData(original)
                item.setToolTip(escape(path))

    def _folder_path(self, original):
        paths = self.project.folders if self.project else ()
        if original is None and len(paths) == 1:
            return paths[0]
        return original if original in paths else None

    def _copy_folder(self, original=None):
        original = self._folder_path(original)
        if original:
            QApplication.clipboard().setText(self.mapper.local(original))
            self.notes.setText(tr("已复制项目目录路径", "Project folder path copied"))

    def _locate_folder(self, original=None):
        original = self._folder_path(original)
        if original:
            from ui.folder_mapping import configure_folders
            configure_folders(self, self.db, original)

    def open_folder(self, original=None):
        original = self._folder_path(original)
        if not original:
            return
        path = self.mapper.local(original)
        if not local_path(path) or not os.path.isdir(path):
            answer = QMessageBox.warning(
                self, tr("项目目录不可用", "Project folder unavailable"),
                tr("在这台电脑上重新定位此目录？只更新当前目录配置。",
                   "Locate this folder on this device? Only this folder profile will change."),
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
            if answer == QMessageBox.Yes:
                self._locate_folder(original)
        elif not QDesktopServices.openUrl(QUrl.fromLocalFile(path)):
            QMessageBox.warning(self, tr("无法打开目录", "Could not open folder"), tr("请检查目录访问权限。", "Check folder permissions."))

    def _add(self, *, batch=False):
        if self.archived:
            return
        scope = self._scope()
        if not scope:
            return
        if len(scope) > 1:
            names = [f"{index}. {p.short_name} · {p.name}" if p.short_name else f"{index}. {p.name}"
                     for index, p in enumerate(scope, 1)]
            name, ok = QInputDialog.getItem(self, tr("新增待办", "Add task"), tr("所属项目", "Project"), names, 0, False)
            if not ok:
                return
            project = scope[names.index(name)]
        else:
            project = scope[0]
        if batch:
            self._batch_editor(project)
        else:
            self._task_editor(project)

    def _batch_editor(self, project):
        from ui.task_batch import TaskBatch
        dialog = TaskBatch(self, self.store, project)
        try:
            if dialog.exec():
                self._clear_filters()
                self._load(project.id, task_id="")
                self.notes.setText(tr(f"已录入 {len(dialog.saved)} 项待办，跳过 {dialog.skipped} 项重复任务。",
                                      f"Added {len(dialog.saved)} tasks. Skipped {dialog.skipped} duplicates."))
        finally:
            dialog.deleteLater()

    def _edit(self):
        task = self._selected()
        if task and not self.archived:
            self._task_editor(self.projects[task.project_id], task)

    def _task_editor(self, project, task=None):
        dialog = TaskEditor(self, self.store, project, task)
        try:
            dialog.exec()
            if dialog.saved:
                self._clear_filters(4 if dialog.saved.completed else 0)
                self._load(self.project.id if self.project else "", dialog.saved.id)
        finally:
            dialog.deleteLater()

    def _complete(self):
        task = self._selected()
        if not task or self.archived:
            return
        stamp = "" if task.completed else _day().isoformat()
        try:
            self.store.save_task(replace(task, completed=stamp), task)
        except _ERRORS as exc:
            self._failed(exc)
            return
        self.reload()
        self.notes.setText(tr("已完成，可在「已完成」中重新打开。", "Done. You can reopen the task under “Completed”.")
                           if stamp else tr("已重新打开，可在「全部待办」中查看。", "Reopened. Find the task under “All open”."))

    def _remove(self):
        task = self._selected()
        if not task or self.archived:
            return
        answer = QMessageBox.question(
            self, tr("删除任务", "Delete task"), tr("确定删除所选任务及其备注？此操作无法撤销。\n",
                             "Delete the selected task and its notes? This cannot be undone.\n") + task.title,
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No)
        if answer == QMessageBox.Yes:
            try:
                self.store.remove_task(task)
            except _ERRORS as exc:
                self._failed(exc)
                return
            self.reload()

    def _report(self):
        if self.project and self.project.tag:
            self.report_requested.emit(self.project)

    def _funding(self):
        if self.project and self.project.number:
            self.funding_requested.emit(self.project.number)

    def _calendar(self):
        from ui.project_calendar import ProjectCalendar
        scope = self._scope()
        if self.archived or not scope:
            return
        # 其他窗口可能归档了所选项目。刷新时绝不能把单个项目的日历扩展为全库。
        self.reload()
        if scope != self._scope():
            QMessageBox.warning(self, tr("项目范围已变化", "Project selection changed"), tr("台账已刷新，请确认项目范围后重新打开。",
                                        "Projects have been refreshed. Check the selection and reopen the calendar."))
            return
        dialog = ProjectCalendar(self, self.db, scope, self.scoped_tasks, self.today)
        try:
            dialog.exec()
        finally:
            dialog.deleteLater()
