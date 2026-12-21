"""按选区或当前筛选范围一次更新多篇论文的期刊影响因子。"""
import sqlite3
from collections import Counter
from datetime import date
from threading import Event

from PySide6.QtCore import QObject, Qt, QThreadPool, Signal, Slot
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
    QMenu,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from core.i18n import tr
from core.impact_package import (
    check_interval,
    check_intervals,
    fetch_catalog,
    needs_check,
)
from core.impact_update import (
    ANNUAL,
    JCR,
    PACKAGE,
    REFERENCE,
    Catalog,
    YearRequired,
    apply_updates,
    proposed,
    read_catalog,
    source_label,
)
from core.jcr import journal_names
from core.metadata import prepare_batch
from core.paper_kind import paper_entry
from core.settings import read_preferences
from ui.jcr import JcrDialog
from ui.library_view import selected_rows


class _PackageUpdate(QObject):
    completed = Signal(object)

    def __init__(self, cached):
        super().__init__()
        self.cached = cached
        self.cancelled = Event()

    def run(self):
        try:
            result = fetch_catalog(self.cached, self.cancelled)
        except Exception:
            # Invalid/changed releases and connection failures leave the cache intact.
            # Never surface raw network exceptions containing proxy credentials.
            result = None
        if not self.cancelled.is_set():
            self.completed.emit(result)


class ImpactDialog(QDialog):
    def __init__(self, window, batch, scope):
        super().__init__(window)
        self.setWindowTitle(tr("更新期刊影响因子", "Update journal impact factors"))
        self.resize(760, 500)
        self.batch = batch
        box = QVBoxLayout(self)
        caption = QLabel(scope + tr("。仅匹配完整刊名或已知别名，跳过会议及类型未确认的论文。",
                                    ". Exact journal names or known aliases only. Conferences and unknown types are skipped."))
        caption.setWordWrap(True)
        box.addWidget(caption)
        sources = QHBoxLayout()
        self.source = QComboBox()
        self.source.addItem(tr("impact_factor · 暂无缓存", "impact_factor · not cached"))
        sources.addWidget(self.source, 1)
        self.names = journal_names(batch.papers)
        self.unconfirmed = sum(not paper_entry(paper) for paper in batch.papers)
        self.job = None
        self.started = False
        self.check = QPushButton(tr("检查更新", "Check for updates"))
        self.check.setEnabled(bool(self.names))
        self.check.clicked.connect(self._check)
        sources.addWidget(self.check)
        self.other = QPushButton(tr("其他来源", "Other sources"))
        menu = QMenu(self.other)
        menu.addAction(tr("查询 Clarivate…", "Clarivate lookup…"), self._query).setEnabled(bool(self.names))
        menu.addAction(tr("导入年度表…", "Import JIF file…"), self._import)
        self.other.setMenu(menu)
        sources.addWidget(self.other)
        box.addLayout(sources)
        self.interval = check_interval(read_preferences())
        frequency = check_intervals()[self.interval]
        help_text = QLabel(tr(
            f"检查频率为「{frequency}」，可在「设置 → 文献设置」中更改。"
            "从 PyPI 下载期刊数据，刊名和论文留在本机。",
            f"Update checks · {frequency}. Change this in Settings → Literature Settings. "
            "Data comes from PyPI. Journal names and papers stay on this device."))
        help_text.setWordWrap(True)
        box.addWidget(help_text)
        self.status = QLabel()
        self.status.setTextFormat(Qt.PlainText)
        self.status.setWordWrap(True)
        box.addWidget(self.status)
        self.replace = QCheckBox(tr("同时替换同年不同值、手填或年份不明的已有值", "Also replace same-year, manual and undated values"))
        self.replace.toggled.connect(self._refresh)
        box.addWidget(self.replace)
        self.table = QTableWidget(0, 4)
        self.table.setHorizontalHeaderLabels([tr("待更新期刊", "Journal"), tr("原值（年度）", "Current (year)"),
                                              tr("新值", "New"), tr("篇数", "Papers")])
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
        close = QPushButton(tr("关闭", "Close"))
        close.clicked.connect(self.reject)
        actions.addWidget(close)
        self.submit = QPushButton()
        self.submit.clicked.connect(self.accept)
        actions.addWidget(self.submit)
        box.addLayout(actions)
        self.source.currentIndexChanged.connect(self._refresh)
        saved = []
        for source in (ANNUAL, JCR, REFERENCE, PACKAGE):
            try:
                catalog = Catalog.load(source)
            except (OSError, ValueError, RecursionError):
                if source != PACKAGE:
                    help_text.setText(help_text.text() + tr(f" 无法读取“{source_label(source)}”缓存。",
                                                            f" Unreadable {source_label(source)} cache."))
                continue
            if catalog:
                saved.append(catalog)
        for catalog in sorted(saved, key=lambda c: (c.source == PACKAGE, c.source != REFERENCE, c.year, c.source == JCR)):
            self._select(catalog)
        self._refresh()

    def showEvent(self, event):
        super().showEvent(event)
        if not self.started and self.names:
            self.started = True
            self.source.setCurrentIndex(0)
            cached = self.source.itemData(0)
            if needs_check(cached, self.interval):
                self._check()
            elif not cached:
                self.status.setText(tr("点击「检查更新」下载期刊数据。",
                                       "Click Check for updates to download journal data."))

    def _check(self):
        if self.job or not self.names:
            return
        self.job = _PackageUpdate(self.source.itemData(0))
        self.source.setCurrentIndex(0)
        self.replace.setChecked(False)
        for widget in (self.check, self.source, self.other, self.replace, self.submit):
            widget.setEnabled(False)
        self.status.setText(tr("正在检查 impact_factor 更新…", "Checking for impact_factor updates…"))
        self.job.completed.connect(self._finish_check, Qt.QueuedConnection)
        QThreadPool.globalInstance().start(self.job.run)

    @Slot(object)
    def _finish_check(self, catalog):
        if not self.job:
            return
        self.job = None
        for widget in (self.check, self.source, self.other, self.replace):
            widget.setEnabled(True)
        if catalog:
            self._select(catalog)
            try:
                catalog.save()
                self.status.setText(tr(f"已获取最新数据 · {catalog.year} 年影响因子",
                                       f"Latest data available · {catalog.year} JIF"))
            except OSError:
                self.status.setText(tr("本次可用，缓存写入失败。", "Available for this session. Could not save cache."))
        elif self.source.itemData(0):
            year = self.source.itemData(0).year
            self.status.setText(tr(f"暂时无法获取最新数据，沿用 {year} 年缓存。",
                                   f"Could not check for updates. Using the {year} cache."))
        else:
            self.status.setText(tr("未能下载或验证数据，请检查网络或代理设置后重试。",
                                   "Could not download or verify the data. Check your connection or proxy and retry."))
        self._refresh()

    def done(self, result):
        if self.job:
            self.job.cancelled.set()
            self.job = None
        super().done(result)

    def _select(self, catalog):
        count = len(catalog.factors)
        title = f"{source_label(catalog.source)} · {catalog.year} JIF · " + tr(
            f"{count} 种期刊", "1 journal" if count == 1 else f"{count} journals")
        if catalog.source == PACKAGE:
            self.source.setItemText(0, title)
            self.source.setItemData(0, catalog)
            self.source.setCurrentIndex(0)
            self._refresh()
            return
        for index in range(1, self.source.count()):
            if self.source.itemData(index).source == catalog.source:
                self.source.removeItem(index)
                break
        self.source.addItem(title, catalog)
        self.source.setCurrentIndex(self.source.count() - 1)
        self._refresh()

    def _query(self):
        dialog = JcrDialog(self, self.names)
        try:
            if dialog.exec() != QDialog.Accepted:
                return
            year = dialog.year.value()
            # Keep cached matches outside this selection for the same year, never mix years.
            values = {}
            for index in range(1, self.source.count()):
                previous = self.source.itemData(index)
                if previous.source == JCR and previous.year == year:
                    values.update(previous.factors)
                    for name in self.names:
                        values.pop(name.casefold(), None)
            values.update(dialog.values)
            catalog = Catalog(year, values, JCR)
            catalog.save()
            self._select(catalog)
        except (ValueError, OSError):
            QMessageBox.warning(self, tr("缓存失败", "Cache error"),
                                tr("未能保存查询结果，请检查配置目录。", "Could not save results. Check the configuration folder."))
        finally:
            dialog.deleteLater()

    def _import(self):
        path, _ = QFileDialog.getOpenFileName(self, tr("导入影响因子年度表", "Import impact factors"), "",
                                             tr("年度表", "JIF data") + " (*.csv *.xlsx *.sqlite3)")
        if not path:
            return
        try:
            try:
                catalog = read_catalog(path)
            except YearRequired:
                today = date.today().year
                year, ok = QInputDialog.getInt(self, tr("核实指标年度", "Confirm JIF year"),
                                               tr("文件中未列年度。请核实并填写 JIF 统计年度，通常早于发布年份。"
                                                  "无法核实时请取消。",
                                                  "No year in this file. Enter the verified JIF year, usually before "
                                                  "the release year. Cancel if unsure."), today - 1, 1900, today)
                if not ok:
                    return
                catalog = read_catalog(path, year)
            catalog.save()
        except (OSError, ValueError) as exc:
            error = tr("请检查文件及目录权限。", "Check file and folder permissions.")
            QMessageBox.warning(self, tr("导入失败", "Import failed"), str(exc) if isinstance(exc, ValueError) else error)
            return
        self._select(catalog)

    def _refresh(self, *_):
        catalog = self.source.currentData()
        self.status.setVisible(self.source.currentIndex() == 0)
        self.replace.setVisible(bool(catalog and catalog.source != REFERENCE))
        if self.sender() is self.source:
            self.replace.setChecked(False)
        if not catalog or not self.names:
            self.table.setRowCount(0)
            self.count = 0
            self.submit.setEnabled(False)
            self.submit.setText(tr("一键更新", "Update papers"))
            if self.names:
                self.message.clear()
            elif self.unconfirmed:
                self.message.setText(tr(
                    f"{self.unconfirmed} 篇类型待确认。如为期刊论文，请在详情中选择「期刊论文」并保存后再更新。",
                    f"Unconfirmed type ({self.unconfirmed}). For journal articles, select Journal article in "
                    "the details, save and try again."))
            elif any(paper_entry(p) == "article" for p in self.batch.papers):
                self.message.setText(tr("请在论文详情中补全刊名，保存后再更新。",
                                        "Enter a valid journal name in the paper details, save and try again."))
            else:
                self.message.setText(tr("没有可匹配的期刊论文。", "No eligible journal articles."))
            return
        changes = Counter()
        skipped = Counter()
        for paper in self.batch.papers:
            value = proposed(paper, catalog, self.replace.isChecked())
            if value:
                old = paper["impact_factor"]
                year = paper["impact_factor_year"] or tr("未知", "unknown")
                old_text = "—" if old is None else tr(f"{old}（{year}）", f"{old} ({year})")
                changes[paper["venue"], old_text, value[0]] += 1
            elif not paper_entry(paper):
                skipped[tr("类型待确认", "Unconfirmed type")] += 1
            elif paper_entry(paper) != "article":
                skipped[tr("类型不适用", "Ineligible")] += 1
            elif not (paper.get("venue") or "").strip():
                skipped[tr("缺少刊名", "Missing journal name")] += 1
            elif paper["impact_factor"] is not None:
                skipped[tr("保留原值", "Kept current")] += 1
            else:
                skipped[tr("刊名未匹配", "No match")] += 1
        self.table.setRowCount(len(changes))
        for row, ((name, old, new), count) in enumerate(changes.items()):
            for column, value in enumerate((name, old, new, count)):
                item = QTableWidgetItem(str(value))
                item.setToolTip(str(value))
                self.table.setItem(row, column, item)
        self.count = sum(changes.values())
        if catalog.source == PACKAGE:
            tip = tr("补空并更新旧指标。默认保留手填值，始终保留较新年度。",
                     "Fills blanks and refreshes older metrics. Manual values are kept by default. Newer years are always kept.")
        elif catalog.source == REFERENCE:
            tip = tr("第三方数据未经官方核实，仅补空。", "Unverified third-party values only fill blanks.")
        else:
            tip = tr("默认补空或更新较旧的导入值，始终保留较新年度。",
                     "Fills blanks and refreshes older imports by default. Newer years are always kept.")
        summary = tr("，", ", ").join(tr(f"{reason} {n} 篇", f"{reason} ({n})") for reason, n in skipped.items())
        self.message.setText(tip + tr("写入前自动备份。", " A backup is created before writing.")
                             + (f"\n{summary}" if summary else ""))
        self.submit.setText(tr(f"一键更新 {self.count} 篇", f"Update papers ({self.count})"))
        self.submit.setEnabled(bool(self.count) and self.job is None)


def update_impact_factors(window, papers=None):
    if window.tab_widget.currentIndex() != 0 or not window.db:
        window.statusBar().showMessage(tr("请切换到论文列表。", "Switch to Papers."))
        return
    panel = window.detail_panel
    if not panel._can_review():
        return
    if not window._list_filter or not window._list_filter.is_current(window.db, 0):
        window.refresh_table()
        window.statusBar().showMessage(tr("论文列表已刷新，请重新选择。", "The list was refreshed. Select papers again."))
        return
    selected = papers if papers is not None else selected_rows(window.paper_table_view)
    rows = selected or (window.paper_model._data if papers is None else [])
    current = panel.current_paper
    dirty = current["id"] if current and panel._form() != panel._baseline else None
    ids = [p["id"] for p in rows if p["id"] != dirty]
    if not ids:
        window.statusBar().showMessage(tr("当前没有可更新的论文，请检查筛选条件或保存修改。", "No eligible papers. Check the filters or save your edits."))
        return
    scope = (tr("已选择", "Selected") if selected else tr("当前筛选", "Filtered")) + tr(f" {len(ids)} 篇", f" ({len(ids)})")
    if len(ids) != len(rows):
        scope += tr("，已跳过未保存的编辑", ", unsaved edits skipped")
    dialog = None
    try:
        batch = prepare_batch(window.db, ids)
        dialog = ImpactDialog(window, batch, scope)
        if dialog.exec() != QDialog.Accepted:
            return
        table = dialog.source.currentData()
        if not table or dialog.job:
            return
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
        window.statusBar().showMessage(tr(f"已更新 {dialog.count} 篇论文。操作前备份已保存到 {backup}",
                                          f"Papers updated ({dialog.count}). Backup saved to {backup}"))
    except (OSError, ValueError, sqlite3.Error) as exc:
        error = tr("请检查数据库及备份目录。", "Check the database and backup folder.")
        QMessageBox.warning(window, tr("更新影响因子", "Update impact factors"),
                            str(exc) if isinstance(exc, ValueError) else error)
    finally:
        if dialog:
            dialog.deleteLater()
