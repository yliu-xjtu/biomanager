"""成果清单的导出范围、年度数量和明细共用一次数据库快照。"""
import sqlite3

from PySide6.QtCore import QAbstractTableModel, QModelIndex, Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QApplication,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QTableView,
    QTabWidget,
    QVBoxLayout,
)

from core.achievement_export import (
    annual_counts,
    report_snapshot,
    report_year,
    write_achievements,
)
from db.maintenance import library_file
from ui.paper_files_dialog import _Busy
from ui.reference_export import safe_target

_NAMES = ("论文", "专利", "软著")
_ROOT = QModelIndex()


class _Grid(QAbstractTableModel):
    def __init__(self, table):
        super().__init__(table)
        self.labels, self.rows = (), ()
        table.setModel(self)
        table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        table.verticalHeader().hide()
        table.setSelectionBehavior(QAbstractItemView.SelectRows)
        table.setAlternatingRowColors(True)
        table.setWordWrap(False)

    def show_rows(self, labels, rows):
        self.beginResetModel()
        self.labels, self.rows = labels, rows
        self.endResetModel()

    def columnCount(self, parent=_ROOT):
        return 0 if parent.isValid() else len(self.labels)

    def rowCount(self, parent=_ROOT):
        return 0 if parent.isValid() else len(self.rows)

    def headerData(self, section, orientation, role=Qt.DisplayRole):
        if role == Qt.DisplayRole and orientation == Qt.Horizontal and 0 <= section < len(self.labels):
            return self.labels[section]

    def data(self, index, role=Qt.DisplayRole):
        if index.isValid() and role in (Qt.DisplayRole, Qt.ToolTipRole):
            value = self.rows[index.row()][index.column()]
            return "" if value is None else str(value)


class AchievementReport(QDialog):
    @classmethod
    def for_project(cls, parent, db, name, tag, dirty=False, *, project_id=None):
        return cls(parent, db, None, (), (), dirty, project=(name, tag), project_id=project_id)

    def __init__(self, parent, db, tab, visible, selected, dirty=False, *, project=None, project_id=None):
        if project is not None and (not isinstance(project[1], str) or not project[1].strip()):
            raise ValueError("请先在项目中设置成果标签。")
        super().__init__(parent)
        self.setWindowTitle(f"{project[0]} · 项目成果清单" if project else "成果清单与年度汇总")
        self.db, self.tab, self.output, self.total = db, tab, None, 0
        self.library = library_file(db)
        rows = (report_snapshot(db, tag=project[1], project_id=project_id, project_name=project[0])
                if project else report_snapshot(db))
        categories = {key: list(group.values()) for key, group in rows.items()}
        self.empty_project = project is not None and not any(categories.values())
        self.scope = QComboBox()
        if project:
            self.scopes = [categories]
            self.scope.addItem("本项目 · 跨类别统计")
            self.scope.setEnabled(False)
        else:
            self.scopes = [
                {tab: [rows[tab][item["id"]] for item in records]} for records in (selected, visible)
            ] + [categories]
            self.scope.addItems([f"已选{_NAMES[tab]}（{len(selected)} 项）",
                                 f"当前{_NAMES[tab]}列表（{len(visible)} 项）", "全库 · 跨类别统计"])
            self.scope.setCurrentIndex(0 if selected else 1)
            self.scope.model().item(0).setEnabled(bool(selected))

        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        top = QHBoxLayout()
        top.addWidget(QLabel("范围"))
        top.addWidget(self.scope)
        top.addStretch()
        self.kinds = [QCheckBox(name) for name in _NAMES]
        for box in self.kinds:
            box.setChecked(True)
            top.addWidget(box)
            box.toggled.connect(self._update)
        layout.addLayout(top)
        self.start, self.end, self.tag = QComboBox(), QComboBox(), QComboBox()
        self.start.addItem("不限起年")
        self.end.addItem("不限止年")
        self.tag.addItem(project[1] if project else "全部标签")
        self.tag.setEnabled(project is None)
        self.tag.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.tag.setMinimumWidth(100)
        years, tags = set(), set()
        for category, records in categories.items():
            for item in records:
                years.add(report_year(category, item))
                tags.update(item["tag_names"])
        for year in sorted(years - {0}):
            for box in (self.start, self.end):
                box.addItem(str(year), year)
        if not project:
            self.tag.addItems(sorted(tags))
        filters = QHBoxLayout()
        filters.addWidget(QLabel("年份"))
        filters.addWidget(self.start)
        filters.addWidget(QLabel("至"))
        filters.addWidget(self.end)
        filters.addSpacing(10)
        filters.addWidget(QLabel("标签"))
        filters.addWidget(self.tag, 1)
        layout.addLayout(filters)
        for combo in (self.scope, self.start, self.end, self.tag):
            combo.currentIndexChanged.connect(self._update)
        self.pages = QTabWidget()
        summary, detail = QTableView(), QTableView()
        self.summary, self.detail = _Grid(summary), _Grid(detail)
        summary.horizontalHeader().setSectionResizeMode(QHeaderView.Stretch)
        self.pages.addTab(summary, "年度汇总")
        self.pages.addTab(detail, "导出明细")
        layout.addWidget(self.pages, 1)
        self.detail.show_rows(("类别", "年份", "名称", "作者 / 发明人 / 著作权人"), [])
        detail.setColumnWidth(0, 64)
        detail.setColumnWidth(1, 90)
        detail.setColumnWidth(3, 190)
        detail.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        tag_note = "标签列仅显示本项目标签" if project else "清单包含标签"
        note = QLabel("论文按发表年、专利按授权年、软著按开发完成年统计。限定年份时不计入年份未填的记录。"
                      f"\n{tag_note}，省略私人笔记、摘要和附件路径。")
        note.setWordWrap(True)
        layout.addWidget(note)
        if dirty:
            layout.addWidget(QLabel("当前有未保存的编辑。清单只包含已保存的内容。"))
        self.notice = QLabel()
        self.notice.setWordWrap(True)
        self.notice.setTextFormat(Qt.PlainText)
        layout.addWidget(self.notice)
        footer = QHBoxLayout()
        self.copy = QPushButton("复制汇总")
        self.copy.clicked.connect(self._copy)
        footer.addWidget(self.copy)
        footer.addStretch()
        close = QPushButton("关闭")
        close.clicked.connect(self.reject)
        footer.addWidget(close)
        self.save = QPushButton("导出 Excel…")
        self.save.clicked.connect(self._export)
        self.save.setDefault(True)
        footer.addWidget(self.save)
        layout.addLayout(footer)
        area = self.screen().availableGeometry()
        self.resize(min(780, area.width()-32), min(570, area.height()-64))
        self._update()

    def _update(self):
        scope = self.scopes[self.scope.currentIndex()]
        multi = len(scope) > 1
        for box in self.kinds:
            box.setVisible(multi)
        first, last = self.start.currentData(), self.end.currentData()
        tag = self.tag.currentText() if self.tag.currentIndex() > 0 else None
        self.tag.setToolTip(self.tag.currentText())
        self.groups, detail = {}, []
        for category, rows in scope.items():
            if multi and not self.kinds[category].isChecked():
                continue
            self.groups[category] = items = []
            for row in rows:
                year = report_year(category, row)
                if ((first and year < first) or (last and (not year or year > last))
                        or (tag and tag not in row["tag_names"])):
                    continue
                items.append(row)
                people = ("authors", "inventors", "copyright_holder")[category]
                detail.append((_NAMES[category], year or "未注明", row.get("software_name") or row["title"], row[people]))
        self.total = len(detail)
        labels = ["年份", *(_NAMES[k] for k in self.groups), "合计"]
        summary = [[year or "未注明", *values] for year, *values in annual_counts(self.groups)]
        summary.append(["合计", *(len(rows) for rows in self.groups.values()), self.total])
        self.summary.show_rows(labels, summary)
        self.detail.show_rows(self.detail.labels, detail)
        self.pages.setTabText(1, f"导出明细 ({self.total})")
        self.save.setEnabled(bool(self.total))
        self.copy.setEnabled(bool(self.total))
        if self.empty_project:
            note = "当前项目暂无关联成果。请核对项目标签，或在成果列表中为对应记录添加此标签。"
        elif not self.groups:
            note = "请至少选择一种成果。"
        elif first and last and first > last:
            note = "起始年份不能晚于结束年份。"
        elif not self.total:
            note = "当前条件下没有成果，请调整范围或筛选条件。"
        else:
            sheets = (["年度汇总"] if len(self.groups) > 1 else []) + labels[1:-1]
            note = f"共 {self.total} 项，将生成工作表“{'、'.join(sheets)}”。"
        self.notice.setText(note)

    def _copy(self):
        rows = [self.summary.labels, *self.summary.rows]
        QApplication.clipboard().setText("\n".join("\t".join(map(str, row)) for row in rows))
        self.notice.setText("已复制年度汇总，可直接粘贴到表格。")

    def _export(self):
        name, _ = QFileDialog.getSaveFileName(self, "导出成果清单", "科研成果清单.xlsx", "Excel 工作簿 (*.xlsx)")
        if not name:
            return
        groups = self.groups

        def save():
            if library_file(self.db) != self.library:
                raise ValueError("文献库已更换，请重新打开成果清单。")
            target = safe_target(self.db, name, ".xlsx")
            write_achievements(target, groups)
            return target

        try:
            self.output = _Busy(self).run("正在写入成果清单…", save)
        except ValueError as exc:
            self.notice.setText(str(exc))
        except (OSError, RuntimeError, sqlite3.Error):
            self.notice.setText("未能导出，请检查文件是否被占用、目标目录权限及剩余空间。")
        else:
            self.accept()
