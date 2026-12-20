"""按选区或当前筛选范围一次更新多篇论文的期刊影响因子。"""
import sqlite3
from collections import Counter
from datetime import date

from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QHBoxLayout,
    QHeaderView,
    QInputDialog,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from core.impact_update import (
    ANNUAL,
    HISTORICAL,
    Catalog,
    YearRequired,
    apply_updates,
    proposed,
    read_catalog,
)
from core.metadata import prepare_batch
from core.paper_kind import paper_entry
from ui.library_view import selected_rows


class ImpactDialog(QDialog):
    def __init__(self, window, batch, scope):
        super().__init__(window)
        self.setWindowTitle("更新期刊影响因子")
        self.resize(680, 450)
        self.batch = batch
        box = QVBoxLayout(self)
        box.addWidget(QLabel(scope + "。只按刊名或已知别名精确匹配，跳过会议及类型未确认的论文。"))
        sources = QHBoxLayout()
        self.source = QComboBox()
        self.source.addItem(HISTORICAL)
        sources.addWidget(self.source, 1)
        choose = QPushButton("导入年度表…")
        choose.clicked.connect(self._import)
        sources.addWidget(choose)
        box.addLayout(sources)
        help_text = QLabel("支持 CSV 和 XLSX 首张表，需含「期刊名称」「影响因子」或 Journal name、JIF。"
                           "导入会替换本机上次保存的年度表，各文献库共用。")
        help_text.setWordWrap(True)
        box.addWidget(help_text)
        self.replace = QCheckBox("同时替换同年不同值、手填或年份不明的已有值")
        self.replace.toggled.connect(self._refresh)
        box.addWidget(self.replace)
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels(["待更新期刊", "原值（年度）", "新值", "篇数"])
        self.table.verticalHeader().hide()
        self.table.setEditTriggers(QAbstractItemView.NoEditTriggers)
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        box.addWidget(self.table)
        self.message = QLabel()
        self.message.setWordWrap(True)
        box.addWidget(self.message)
        actions = QHBoxLayout()
        actions.addStretch()
        close = QPushButton("关闭")
        close.clicked.connect(self.reject)
        actions.addWidget(close)
        self.submit = QPushButton()
        self.submit.clicked.connect(self.accept)
        actions.addWidget(self.submit)
        box.addLayout(actions)
        self.source.currentIndexChanged.connect(self._refresh)
        try:
            saved = Catalog.load()
        except (OSError, ValueError, RecursionError):
            saved = None
            help_text.setText("无法读取已保存的年度表，请重新导入。")
        self._select(saved)

    def _select(self, catalog):
        if catalog:
            self.source.removeItem(1)
            self.source.addItem(f"{ANNUAL} · {catalog.year} JIF · {len(catalog.factors)} 种期刊", catalog)
            self.source.setCurrentIndex(1)
        self._refresh()

    def _import(self):
        path, _ = QFileDialog.getOpenFileName(self, "导入影响因子年度表", "", "年度表 (*.csv *.xlsx)")
        if not path:
            return
        try:
            try:
                catalog = read_catalog(path)
            except YearRequired:
                today = date.today().year
                year, ok = QInputDialog.getInt(self, "核实指标年度", "表中未列年度。请填写 JIF 对应的统计年度"
                                               "（通常早于发布年度）", today - 1, 1900, today)
                if not ok:
                    return
                catalog = read_catalog(path, year)
            catalog.save()
        except (OSError, ValueError) as exc:
            QMessageBox.warning(self, "导入失败", str(exc) if isinstance(exc, ValueError) else "请检查文件及目录权限。")
            return
        self._select(catalog)

    def _refresh(self, *_):
        catalog = self.source.currentData()
        self.replace.setVisible(bool(catalog))
        if self.sender() is self.source:
            self.replace.setChecked(False)
        changes = Counter()
        skipped = Counter()
        for paper in self.batch.papers:
            value = proposed(paper, catalog, self.replace.isChecked())
            if value:
                old = paper["impact_factor"]
                old_text = "—" if old is None else f"{old}（{paper['impact_factor_year'] or '未知'}）"
                changes[paper["venue"], old_text, value[0]] += 1
            elif paper_entry(paper) != "article":
                skipped["类型不适用"] += 1
            elif paper["impact_factor"] is not None:
                skipped["保留原值"] += 1
            else:
                skipped["刊名未匹配"] += 1
        self.table.setRowCount(len(changes))
        for row, ((name, old, new), count) in enumerate(changes.items()):
            for column, value in enumerate((name, old, new, count)):
                item = QTableWidgetItem(str(value))
                item.setToolTip(str(value))
                self.table.setItem(row, column, item)
        self.count = sum(changes.values())
        tip = ("优先补空或更新较旧的已导入值，始终保留较新年度。" if catalog
               else "内置历史参考仅补空。使用指定年度的 JIF 请导入年度表。")
        summary = "，".join(f"{reason} {n} 篇" for reason, n in skipped.items())
        self.message.setText(f"{tip}写入前自动备份。" + (f"\n{summary}" if summary else ""))
        self.submit.setText(f"一键更新 {self.count} 篇")
        self.submit.setEnabled(bool(self.count))


def update_impact_factors(window, papers=None):
    if window.tab_widget.currentIndex() != 0 or not window.db:
        window.statusBar().showMessage("请切换到论文列表。")
        return
    panel = window.detail_panel
    if not panel._can_review():
        return
    if not window._list_filter or not window._list_filter.is_current(window.db, 0):
        window.refresh_table()
        window.statusBar().showMessage("论文列表已刷新，请重新选择。")
        return
    selected = papers if papers is not None else selected_rows(window.paper_table_view)
    rows = selected or (window.paper_model._data if papers is None else [])
    current = panel.current_paper
    dirty = current["id"] if current and panel._form() != panel._baseline else None
    ids = [p["id"] for p in rows if p["id"] != dirty]
    if not ids:
        window.statusBar().showMessage("当前没有可更新的论文，请检查筛选条件或保存修改。")
        return
    scope = ("已选择" if selected else "当前筛选") + f" {len(ids)} 篇"
    if len(ids) != len(rows):
        scope += "，已跳过未保存的编辑"
    dialog = None
    try:
        batch = prepare_batch(window.db, ids)
        dialog = ImpactDialog(window, batch, scope)
        if dialog.exec() != QDialog.Accepted:
            return
        table = dialog.source.currentData()
        replace = dialog.replace.isChecked()
        backup = apply_updates(window.db, batch, table, replace)
        if current and current["id"] in ids and panel.current_paper is current and proposed(current, table, replace):
            saved = window.db.get_paper_by_id(current["id"])
            if saved:
                text, parsed = panel.ocr_result.toPlainText(), panel.parsed_data
                modified = panel.ocr_result.document().isModified()
                panel.load_paper({**current, **saved})
                panel.ocr_result.setPlainText(text)
                panel.ocr_result.document().setModified(modified)
                panel.parsed_data = parsed
        window.refresh_table()
        window.statusBar().showMessage(f"已更新 {dialog.count} 篇论文。操作前备份已保存到 {backup}")
    except (OSError, ValueError, sqlite3.Error) as exc:
        QMessageBox.warning(window, "更新影响因子", str(exc) if isinstance(exc, ValueError) else "请检查数据库及备份目录。")
    finally:
        if dialog:
            dialog.deleteLater()
