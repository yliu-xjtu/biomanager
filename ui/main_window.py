from PySide6.QtWidgets import (QMainWindow, QWidget, QVBoxLayout, QHBoxLayout,
                                QTableView, QPushButton, QLabel, QLineEdit, 
                                QFileDialog, QProgressBar, QMessageBox, QSplitter, QApplication, QInputDialog, QDialog, QGroupBox, QFormLayout, QComboBox, QHeaderView, QTableWidget, QTableWidgetItem, QTabWidget, QStackedWidget, QFrame, QListWidget, QListWidgetItem, QMenu, QTextEdit, QScrollArea)
from PySide6.QtCore import Qt, QThread, Signal, Slot, QSignalBlocker, QTimer, QItemSelectionModel
from PySide6.QtGui import QAction, QKeySequence, QShortcut, QIcon
from core.paths import attachment_path
from core.import_services import DetectedCertificate, ImportSession, Services
from core.settings import read_preferences, write_preferences
from ui.file_opener import open_local_path
from ui.favorites import FavoritesPage, LABELS as FAVORITE_LABELS, local_paths
from ui.list_filter import ListFilter
from ui.library_view import EMPTY_FILTER, matching, selected_rows, statuses, update_table
from ui.table_layout import TableLayout
from ui.table_model import PaperTableModel
from ui.patent_table_model import PatentTableModel
from ui.software_table_model import SoftwareTableModel
from ui.detail_panel import DetailPanel
from ui.patent_detail_panel import PatentDetailPanel
from ui.software_detail_panel import SoftwareDetailPanel
import os
import sys
import logging
import sqlite3
import re

IS_MACOS = sys.platform == "darwin"


def _key_text(key):
    """Qt 在 macOS 上将 Ctrl 映射为 Command，显示也使用同一键序列。"""
    return QKeySequence(key).toString(QKeySequence.NativeText)


def _move_key(direction):
    # 在 Mac 上保留 Command + 方向键原本的导航用途。
    return ("Ctrl+Alt+" if IS_MACOS else "Ctrl+") + direction


logger = logging.getLogger(__name__)


class _CertificateImports:
    """扫描和拖放共用同一套专利去重与缺号提示。"""

    def __init__(self, db, session):
        self.db, self.session = db, session
        self.missing = set()
        self.duplicates = []

    def linked(self, path):
        row = self.db.get_certificate_by_path(path)
        if row and row["kind"] == "patent" and not (row["patent_number"] or "").strip():
            self.missing.add(path)
        return row is not None

    def duplicate(self, result):
        if result.get("type") == "patent":
            number = self.db.existing_patent_number(result["data"])
            if number:
                self.duplicates.append(number)
                return True
        return False

    def add_patent(self, path, result, actual_path, digest, *, prior_ocr=None):
        from core.import_patent import improve_patent
        from core.smart_review import patent_issues

        if self.duplicate(result):
            return None
        data = result["data"] if result.get("type") == "patent" else {}
        fields = {key: data.get(key) or "" for key in (
            "patent_number", "grant_number", "inventors", "patentee", "application_date", "grant_date"
        )}
        created = {}
        services = Services(self.session, "patent", actual_path, digest, prior_ocr=prior_ocr)
        changes = {}
        if self.session.options.enabled:
            changes = improve_patent(result, services)
            fields.update(changes)
        services.check(self.db)
        new_id, duplicate = self.db.import_patent(
            title=data.get("title") or os.path.basename(path), created=created,
            patent_type=data.get("patent_type") or "发明", file_path=path, **fields
        )
        if duplicate:
            self.duplicates.append(duplicate)
        elif self.session.options.enabled:
            services.finish(created, path, changes, patent_issues(fields))
        elif not fields["patent_number"].strip():
            self.missing.add(path)
        return new_id

    def notice(self):
        lines = []
        if self.duplicates:
            examples = "、".join(self.duplicates[:3])
            lines.append(f"已跳过 {len(self.duplicates)} 份编号重复的证书，请核对库中已有记录（{examples}）。"
                         "原记录和附件均已保留。")
        if self.missing:
            names = "、".join(os.path.basename(p).replace("<", "＜") for p in sorted(self.missing)[:3])
            lines.append(f"{len(self.missing)} 项专利缺少专利号（{names}）。"
                         "请选择对应记录，点击“专利详情 → 补识专利号”，核对后保存。")
        return "\n" + "\n".join(lines) if lines else ""


class ScanThread(QThread):
    finished = Signal(list)
    progress = Signal(int)
    status = Signal(str)
    
    def __init__(self, db, root_dir, *, dropped=None, tab=None):
        super().__init__()
        self.db = db
        self.root_dir = root_dir
        self.library_dir = os.path.dirname(os.path.abspath(db.db_path))
        self.errors = []
        self.dropped, self.tab = dropped, tab
        boundary = self.library_dir if dropped is not None else root_dir
        self.session = ImportSession(db, boundary, cancelled=self.isInterruptionRequested,
                                     status=self.status.emit)
        self.certificates = _CertificateImports(db, self.session)
        self.cancelled = False
        self.skipped = 0

    def run(self):
        from core.scanner import registered_paths, scan_directory

        updated = []
        try:
            files = self.dropped if self.dropped is not None else scan_directory(self.root_dir)
            registered = registered_paths(self.db)
            action = "导入" if self.dropped is not None else "扫描"
            for i, path in enumerate(files, 1):
                if self.isInterruptionRequested():
                    self.cancelled = True
                    break
                filename = os.path.basename(path)
                self.status.emit(f"{action} {i}/{len(files)} · {filename}")
                self.progress.emit(int((i - 1) / len(files) * 100))
                try:
                    item = self._process_file(path, registered)
                    if item:
                        updated.append(item)
                    else:
                        self.skipped += 1
                except Exception as exc:
                    self.errors.append(f"{filename}: {exc}")
                    logger.error("Failed to process %s: %s", filename, exc)
            self.cancelled = self.cancelled or self.isInterruptionRequested()
            if not self.cancelled:
                self.progress.emit(100)
                self.status.emit(f"{action}完成，新增/更新 {len(updated)} 项")
        except Exception as exc:
            self.errors.append(str(exc))
            self.status.emit(f"扫描错误: {exc}")
        finally:
            self.session.cancelled = lambda: True
            self.session.status = lambda msg: None
            self.finished.emit(updated)

    def _process_file(self, path, registered):
        from core.extractor import extract_certificate_info
        from core.scanner import compute_sha256, copy_dropped_pdf, import_paper, library_path

        # 拖入外部专利时，先在本机查重再复制。副本与原件一致后才允许按需联网。
        result = digest = None

        def before_copy(source):
            nonlocal result, digest
            digest = compute_sha256(source)
            result = extract_certificate_info(source)
            return not self.certificates.duplicate(result)

        if self.dropped is not None:
            path = copy_dropped_pdf(path, self.library_dir, self.db, registered=registered,
                                    reuse_paper=self.tab == 0, before_copy=before_copy if self.tab == 1 else None)
            if path is None:
                return None
        relative = library_path(path, self.library_dir, registered)
        registered.add(relative)
        if self.certificates.linked(relative):
            return None
        name = os.path.basename(path).lower()
        certificate = (not name.endswith(".pdf") or
                       ((any(kw in name for kw in ("专利", "软著", "证书", "certificate", "patent"))
                         or re.search(r"\bzl\s*\d{12}", name)) and not self.db.get_pdf_by_path(relative)))
        prior_ocr = detected = None
        if self.tab == 0 or (self.tab is None and not certificate):
            try:
                pid = import_paper(self.db, path, relative, session=self.session)
                return {"path": relative, "type": "paper", "id": pid} if pid is not None else None
            except DetectedCertificate as page:
                detected, digest, prior_ocr = page.kind, page.digest, page.text
        if self.db.get_paper_by_pdf_path(relative):
            return None
        if result is None:
            digest = digest or compute_sha256(path)
            result = extract_certificate_info(path)
        kind = detected or {1: "patent", 2: "software"}.get(self.tab, result.get("type"))
        if kind == "patent":
            pid = self.certificates.add_patent(relative, result, path, digest, prior_ocr=prior_ocr)
        elif kind == "software":
            data = result["data"] if result.get("type") == kind else {}
            pid = self.db.upsert_software(
                software_name=data.get("software_name") or "",
                title=data.get("software_name") or os.path.basename(path),
                version=data.get("version") or "",
                registration_number=data.get("registration_number") or "",
                copyright_holder=data.get("copyright_holder") or "",
                development_date=data.get("development_date") or "",
                file_path=relative
            )
        else:
            return None
        return {"path": relative, "type": kind, "id": pid} if pid is not None else None


def get_resource_path(relative_path):
    """获取资源文件的绝对路径，兼容打包后的环境"""
    import sys
    if hasattr(sys, '_MEIPASS'):
        return os.path.join(sys._MEIPASS, relative_path)
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), relative_path)


def _save_preferences(parent, settings):
    try:
        write_preferences(settings)
    except (OSError, ValueError) as exc:
        QMessageBox.warning(parent, "设置未保存", f"无法写入偏好设置，请检查配置文件和目录权限。\n{exc}")
        return False
    return True


class MainWindow(QMainWindow):
    def __init__(self, db, db_path):
        super().__init__()
        self.db = db
        self.db_path = db_path
        self.root_dir = os.path.dirname(os.path.abspath(db_path))
        
        # 设置窗口图标（兼容打包后环境）
        icon_path = get_resource_path("resources/icons/app.png")
        if os.path.exists(icon_path):
            self.setWindowIcon(QIcon(icon_path))
        
        # 启用拖放
        self.setAcceptDrops(True)
        
        self.scan_thread = None
        self._list_filter = None
        self._filters = {}
        self._favorite_pages = {}
        self.project_page = None
        self.directions_page = None
        self.ideas_page = None
        self._details_collapsed = False
        self._setup_ui()
        self._setup_menu()
        self._connect_signals()
        self._load_theme_setting()
        self.refresh_table()
    
    def _get_abs_path(self, rel_path):
        if not rel_path:
            return None
        path = attachment_path(self.root_dir, rel_path)
        return str(path) if path else None
    
    def _setup_ui(self):
        db_name = os.path.basename(self.db_path)
        self.setWindowTitle(f"本地 PDF 文献管理器 - {db_name}")
        # 使用逻辑像素和当前屏幕可用区域，给标题栏、菜单栏和 Dock 留出空间。
        available = self.screen().availableGeometry()
        self.resize(min(1400, available.width() - 32), min(900, available.height() - 64))
        self.move(available.center() - self.rect().center())
        
        central = QWidget()
        self.setCentralWidget(central)
        layout = QVBoxLayout(central)
        
        toolbar = QHBoxLayout()
        toolbar.setSpacing(4)
        self.btn_scan = QPushButton("扫描文件夹")
        toolbar.addWidget(self.btn_scan)
        self.btn_stop_scan = QPushButton("停止扫描")
        self.btn_stop_scan.setToolTip("处理完当前文件后停止，保留已导入内容")
        self.btn_stop_scan.clicked.connect(self._stop_scan)
        self.btn_stop_scan.hide()
        toolbar.addWidget(self.btn_stop_scan)
        self.btn_smart = QPushButton("智能识别")
        self.btn_smart.clicked.connect(self._smart_review)
        toolbar.addWidget(self.btn_smart)
        
        self.search_edit = QLineEdit()
        self.search_edit.setPlaceholderText("搜索论文、DOI、引用键或文件名…")
        self.search_edit.setClearButtonEnabled(True)
        self.search_edit.setMinimumWidth(96)
        self.search_edit.setToolTip('空格组合关键词，例如“作者 2025 刊名”。用双引号匹配连续短语。')
        toolbar.addWidget(self.search_edit, 1)
        
        self.tag_filter = QComboBox()
        self.tag_filter.addItem("全部标签")
        self.tag_filter.setMaximumWidth(180)
        self.tag_filter.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        toolbar.addWidget(self.tag_filter)
        
        # 年份筛选
        self.year_filter = QComboBox()
        self.year_filter.addItem("全部年份")
        self.year_filter.setToolTip("按年份筛选")
        toolbar.addWidget(self.year_filter)
        
        self.state_filter = QComboBox()
        self.state_filter.addItem("全部状态")
        for box, label in ((self.tag_filter, "全部标签"), (self.year_filter, "全部年份"),
                           (self.state_filter, "未关联附件")):
            width = self.fontMetrics().horizontalAdvance(label) + 19
            box.setStyleSheet(f"QComboBox {{ min-width: {width}px; padding-right: 8px; }}")
        self.state_filter.setToolTip("筛选星标、作者身份、待核对或信息不全的记录")
        toolbar.addWidget(self.state_filter)
        self.btn_reset = QPushButton("重置")
        self.btn_reset.setToolTip("清空本页所有筛选条件")
        self.btn_reset.clicked.connect(self._reset_filters)
        toolbar.addWidget(self.btn_reset)
        self.btn_details = QPushButton("收起详情")
        self.btn_details.clicked.connect(self._toggle_detail)
        toolbar.addWidget(self.btn_details)

        # 排序按钮
        self.btn_move_up = QPushButton("上移")
        self.btn_move_up.setFixedWidth(50)
        self.btn_move_up.setToolTip(f"将选中项上移 ({_key_text(_move_key('Up'))})")
        self.btn_move_up.clicked.connect(self._move_item_up)
        
        self.btn_move_down = QPushButton("下移")
        self.btn_move_down.setFixedWidth(50)
        self.btn_move_down.setToolTip(f"将选中项下移 ({_key_text(_move_key('Down'))})")
        self.btn_move_down.clicked.connect(self._move_item_down)
        
        self.progress_bar = QProgressBar()
        self.progress_bar.setFixedWidth(120)
        self.progress_bar.setVisible(False)
        self.statusBar().addPermanentWidget(self.progress_bar)
        self._import_pending = {}
        self.btn_import_review = QPushButton()
        self.btn_import_review.hide()
        self.btn_import_review.clicked.connect(self._review_import)
        self.statusBar().addPermanentWidget(self.btn_import_review)
        self.deadline_button = QPushButton()
        self.deadline_button.hide()
        self.deadline_button.setToolTip("查看已逾期和从今天起 7 天内到期的待办")
        self.deadline_button.clicked.connect(self._show_deadlines)
        self.statusBar().addPermanentWidget(self.deadline_button)
        
        self.library_toolbar = QWidget()
        toolbar.setContentsMargins(0, 0, 0, 0)
        self.library_toolbar.setLayout(toolbar)
        layout.addWidget(self.library_toolbar)
        
        splitter = QSplitter(Qt.Horizontal)
        splitter.setHandleWidth(6)
        
        self.paper_model = PaperTableModel()
        self.patent_model = PatentTableModel()
        self.software_model = SoftwareTableModel()
        self.tables = self.paper_table_view, self.patent_table_view, self.software_table_view = (
            QTableView(), QTableView(), QTableView()
        )
        self.table_layouts = []
        for tab, (table, model, kind, open_row) in enumerate(zip(
                self.tables, (self.paper_model, self.patent_model, self.software_model),
                ("paper", "patent", "software"),
                (self._on_double_click, self._on_patent_double_click, self._on_software_double_click))):
            table.setModel(model)
            table.setSelectionBehavior(QTableView.SelectRows)
            table.setSelectionMode(QTableView.ExtendedSelection)
            table.setWordWrap(False)
            table.setAlternatingRowColors(True)
            table.horizontalHeader().setFixedHeight(30)
            table.verticalHeader().setDefaultSectionSize(24)
            table.verticalHeader().setVisible(False)
            table.setSortingEnabled(True)
            table.sortByColumn(-1, Qt.AscendingOrder)
            table.doubleClicked.connect(open_row)
            table.setContextMenuPolicy(Qt.CustomContextMenu)
            table.customContextMenuRequested.connect(lambda pos, k=kind: self._show_context_menu(pos, k))
            for col, width in enumerate(model.widths):
                table.setColumnWidth(col, width)
                if model.fields[col] in model.optional_fields:
                    table.setColumnHidden(col, True)
            self.table_layouts.append(TableLayout(table, tab))

        self.detail_panel = DetailPanel()
        self.detail_panel.set_database(self.db, self._get_abs_path)
        
        self.patent_detail_panel = PatentDetailPanel()
        self.patent_detail_panel.set_database(self.db, self._get_abs_path, self.patent_model)
        
        self.software_detail_panel = SoftwareDetailPanel()
        self.software_detail_panel.set_database(self.db, self._get_abs_path, self.software_model)
        
        paper_container = QWidget()
        paper_layout = QVBoxLayout(paper_container)
        paper_layout.addWidget(self.paper_table_view)
        
        patent_container = QWidget()
        patent_layout = QVBoxLayout(patent_container)
        patent_layout.addWidget(self.patent_table_view)
        
        software_container = QWidget()
        software_layout = QVBoxLayout(software_container)
        software_layout.addWidget(self.software_table_view)
        
        self.tab_widget = QTabWidget()
        self.tab_widget.addTab(paper_container, "论文")
        self.tab_widget.addTab(patent_container, "专利")
        self.tab_widget.addTab(software_container, "软著")
        
        self.stacked_detail = QStackedWidget()
        self.stacked_detail.addWidget(self.detail_panel)
        self.stacked_detail.addWidget(self.patent_detail_panel)
        self.stacked_detail.addWidget(self.software_detail_panel)
        
        # 窗口较矮时单独滚动详情面板，保证保存按钮始终可达。
        self.detail_scroll = QScrollArea()
        self.detail_scroll.setFrameShape(QFrame.NoFrame)
        self.detail_scroll.setWidgetResizable(True)
        self.detail_scroll.setWidget(self.stacked_detail)
        self.stacked_detail.setAutoFillBackground(False)
        self.detail_scroll.setMinimumWidth(330)
        self.detail_scroll.setMinimumHeight(240)
        left = QWidget()
        listing = QVBoxLayout(left)
        listing.setContentsMargins(0, 0, 0, 0)
        listing.addWidget(self.tab_widget, 1)
        actions = QHBoxLayout()
        actions.setSpacing(5)
        self.list_count = QLabel()
        self.statusBar().addPermanentWidget(self.list_count)
        self.btn_preview = QPushButton("预览")
        self.btn_preview.setToolTip("按空格快速预览附件")
        self.btn_preview.clicked.connect(self._preview)
        self.btn_star = QPushButton("☆ 星标")
        self.btn_star.clicked.connect(self._toggle_star)
        self.btn_tags = QPushButton("批量标签")
        self.btn_tags.clicked.connect(self._batch_tags)
        self.btn_report = QPushButton("成果清单…")
        self.btn_report.setToolTip("按年份和类别统计，导出 Excel")
        self.btn_report.clicked.connect(self._report)
        for button in (self.btn_preview, self.btn_star, self.btn_tags, self.btn_move_up, self.btn_move_down,
                       self.btn_report):
            actions.addWidget(button)
        actions.setContentsMargins(0, 0, 0, 0)
        self.library_actions = QWidget()
        self.library_actions.setLayout(actions)
        listing.addWidget(self.library_actions)
        splitter.addWidget(left)
        splitter.addWidget(self.detail_scroll)
        splitter.setCollapsible(1, False)
        splitter.setStretchFactor(0, 1)
        splitter.setStretchFactor(1, 0)
        splitter.setSizes([max(300, self.width() - 480), 460])
        
        layout.addWidget(splitter)
    
    def _setup_menu(self):
        menubar = self.menuBar()
        
        file_menu = menubar.addMenu("文件")
        
        open_db_action = QAction("打开数据库...", self)
        open_db_action.setShortcut(QKeySequence("Ctrl+O"))
        open_db_action.triggered.connect(self._open_database)
        file_menu.addAction(open_db_action)
        
        new_db_action = QAction("新建数据库...", self)
        new_db_action.setShortcut(QKeySequence("Ctrl+N"))
        new_db_action.triggered.connect(self._new_database)
        file_menu.addAction(new_db_action)
        
        close_db_action = QAction("关闭当前数据库", self)
        close_db_action.setShortcut(QKeySequence("Ctrl+W"))
        close_db_action.triggered.connect(self._close_database)
        file_menu.addAction(close_db_action)
        
        refresh_db_action = QAction("刷新数据库", self)
        refresh_db_action.setShortcuts([QKeySequence("Ctrl+R"), QKeySequence("F5")]
                                       if IS_MACOS else [QKeySequence("F5")])
        self.refresh_action = refresh_db_action
        refresh_db_action.triggered.connect(self._refresh_current_page)
        file_menu.addAction(refresh_db_action)
        
        rebuild_db_action = QAction("重建数据库", self)
        rebuild_db_action.triggered.connect(self._rebuild_database)
        file_menu.addAction(rebuild_db_action)
        
        file_menu.addSeparator()
        
        backup_db_action = QAction("备份数据库...", self)
        backup_db_action.triggered.connect(self._backup_database)
        file_menu.addAction(backup_db_action)
        
        restore_db_action = QAction("恢复数据库...", self)
        restore_db_action.triggered.connect(self._restore_database)
        file_menu.addAction(restore_db_action)
        
        open_db_folder_action = QAction("打开数据库所在文件夹", self)
        open_db_folder_action.triggered.connect(self._open_database_folder)
        file_menu.addAction(open_db_folder_action)
        
        file_menu.addSeparator()
        
        add_paper_action = QAction("添加论文...", self)
        add_paper_action.setShortcut(QKeySequence("Ctrl+P"))
        add_paper_action.triggered.connect(self._show_add_paper_dialog)
        file_menu.addAction(add_paper_action)
        
        delete_action = QAction("删除选中项目", self)
        delete_action.triggered.connect(self._delete_selected_items)
        file_menu.addAction(delete_action)
        
        tools_menu = menubar.addMenu("工具")
        self.preview_action = tools_menu.addAction("快速预览附件", self._preview)
        self.tags_action = tools_menu.addAction("批量标签…", self._batch_tags)
        self.tags_action.setShortcut(QKeySequence("Ctrl+Shift+T"))
        tools_menu.addSeparator()
        self.smart_action = QAction("智能识别…", self)
        self.smart_action.triggered.connect(self._smart_review)
        tools_menu.addAction(self.smart_action)
        check_action = QAction("文献库检查…", self)
        check_action.triggered.connect(self._show_library_maintenance)
        tools_menu.addAction(check_action)
        self.publication_action = tools_menu.addAction("检查出版信息更新…", self._check_publications)
        extract_action = QAction("从 PDF 重新提取题录…", self)
        extract_action.triggered.connect(self._review_pdf_metadata)
        tools_menu.addAction(extract_action)
        for title, mode in (("联网核对论文题录…", "online"), ("用大模型核对论文题录…", "model")):
            action = QAction(title, self)
            action.triggered.connect(lambda checked=False, key=mode: self._review_pdf_metadata(key))
            tools_menu.addAction(action)
        format_action = QAction("规范作者和出版物…", self)
        format_action.triggered.connect(self._review_paper_names)
        tools_menu.addAction(format_action)
        
        view_menu = tools_menu.addMenu("查看")
        
        journal_if_action = QAction("期刊影响因子...", self)
        journal_if_action.triggered.connect(self._show_journal_impact_factors)
        view_menu.addAction(journal_if_action)
        
        paper_detail_action = QAction("论文详情...", self)
        paper_detail_action.triggered.connect(self._show_paper_detail_view)
        view_menu.addAction(paper_detail_action)
        
        stats_menu = tools_menu.addMenu("统计报表")
        
        yearly_stats_action = QAction("年度发文统计...", self)
        yearly_stats_action.triggered.connect(self._show_yearly_stats)
        stats_menu.addAction(yearly_stats_action)
        
        journal_dist_action = QAction("期刊分布统计...", self)
        journal_dist_action.triggered.connect(self._show_journal_distribution)
        stats_menu.addAction(journal_dist_action)
        
        type_dist_action = QAction("类型分布统计...", self)
        type_dist_action.triggered.connect(self._show_type_distribution)
        stats_menu.addAction(type_dist_action)
        
        tools_menu.addSeparator()
        
        fulltext_search_action = QAction("全文搜索...", self)
        fulltext_search_action.setShortcut("Ctrl+Shift+F")
        fulltext_search_action.triggered.connect(self._show_fulltext_search)
        tools_menu.addAction(fulltext_search_action)
        
        build_index_action = QAction("建立全文索引...", self)
        build_index_action.triggered.connect(self._build_fulltext_index)
        tools_menu.addAction(build_index_action)
        
        settings_menu = menubar.addMenu("设置")
        settings_menu.addAction("本人署名与通讯作者…", self._authorship)
        
        scan_prefs_action = QAction("扫描设置...", self)
        if IS_MACOS:
            scan_prefs_action.setShortcut(QKeySequence("Ctrl+,"))
        scan_prefs_action.triggered.connect(self._show_preferences)
        settings_menu.addAction(scan_prefs_action)
        
        literature_prefs_action = QAction("文献设置...", self)
        literature_prefs_action.triggered.connect(self._show_literature_settings)
        settings_menu.addAction(literature_prefs_action)
        
        proxy_action = QAction("代理设置...", self)
        proxy_action.triggered.connect(self._show_proxy_settings)
        settings_menu.addAction(proxy_action)

        advanced = settings_menu.addMenu("高级功能")
        self.favorite_actions = {}
        prefs = read_preferences()
        for number, (kind, label) in enumerate(FAVORITE_LABELS.items(), start=4):
            action = advanced.addAction(label)
            action.setCheckable(True)
            action.setChecked(prefs.get("show_" + kind) is True)
            self.favorite_actions[kind] = action
            action.triggered.connect(lambda enabled, key=kind: self._set_favorite_tab(key, enabled))
            if action.isChecked():
                self._set_favorite_tab(kind, True, persist=False)
            QShortcut(QKeySequence(f"Ctrl+{number}"), self, lambda key=kind: self._focus_favorites(key))
        self.projects_action = advanced.addAction("项目台账")
        self.projects_action.setCheckable(True)
        self.projects_action.setChecked(prefs.get("show_projects") is True)
        self.projects_action.triggered.connect(self._set_projects)
        if self.projects_action.isChecked():
            self._set_projects(True, persist=False)
        QShortcut(QKeySequence("Ctrl+6"), self, self._show_projects)
        self.directions_action = advanced.addAction("研究方向")
        self.directions_action.setCheckable(True)
        self.directions_action.setChecked(prefs.get("show_directions") is True)
        self.directions_action.triggered.connect(self._set_directions)
        if self.directions_action.isChecked():
            self._set_directions(True, persist=False)
        QShortcut(QKeySequence("Ctrl+7"), self, self._show_directions)
        self.ideas_action = advanced.addAction("研究想法")
        self.ideas_action.setCheckable(True)
        self.ideas_action.setChecked(prefs.get("show_ideas") is True)
        self.ideas_action.triggered.connect(self._set_ideas)
        if self.ideas_action.isChecked():
            self._set_ideas(True, persist=False)
        QShortcut(QKeySequence("Ctrl+8"), self, self._show_ideas)
        
        settings_menu.addSeparator()
        
        self.dark_mode_action = QAction("深色模式", self)
        self.dark_mode_action.setCheckable(True)
        self.dark_mode_action.triggered.connect(self._toggle_dark_mode)
        settings_menu.addAction(self.dark_mode_action)
        
        file_menu.addSeparator()
        
        report = file_menu.addAction("成果清单与年度汇总…", self._report)
        report.setShortcut(QKeySequence("Ctrl+Shift+E"))
        export_bibtex = QAction("导出 BibTeX", self)
        export_bibtex.triggered.connect(lambda: self._export('bibtex'))
        file_menu.addAction(export_bibtex)
        
        export_ris = QAction("导出 RIS (EndNote/Zotero)", self)
        export_ris.triggered.connect(lambda: self._export('ris'))
        file_menu.addAction(export_ris)
        
        export_gbt = QAction("导出 GB/T 7714", self)
        export_gbt.triggered.connect(lambda: self._export('gbt'))
        file_menu.addAction(export_gbt)
        
        copy_gbt = QAction("复制 GB/T 7714", self)
        copy_gbt.triggered.connect(lambda: self._export('gbt_copy'))
        file_menu.addAction(copy_gbt)
        
        file_menu.addSeparator()
        
        export_patents_csv = QAction("导出专利 CSV", self)
        export_patents_csv.triggered.connect(lambda: self._export('patents_csv'))
        file_menu.addAction(export_patents_csv)
        
        export_softwares_csv = QAction("导出软著 CSV", self)
        export_softwares_csv.triggered.connect(lambda: self._export('softwares_csv'))
        file_menu.addAction(export_softwares_csv)
        self.record_actions = (delete_action, report, export_bibtex, export_ris, export_gbt, copy_gbt,
                               export_patents_csv, export_softwares_csv, extract_action, format_action)
        
        file_menu.addSeparator()
        
        exit_action = QAction("退出", self)
        exit_action.setMenuRole(QAction.QuitRole)
        exit_action.setShortcut(QKeySequence("Ctrl+Q"))
        exit_action.triggered.connect(self.close)
        file_menu.addAction(exit_action)
        
        help_menu = menubar.addMenu("帮助")
        
        shortcuts_action = QAction("快捷键列表...", self)
        shortcuts_action.triggered.connect(self._show_shortcuts)
        help_menu.addAction(shortcuts_action)
    
    def _show_shortcuts(self):
        shortcuts = [
            ("Ctrl+O", "打开数据库"),
            ("Ctrl+N", "新建数据库"),
            ("Ctrl+W", "关闭数据库"),
            ("Ctrl+P", "添加论文"),
            ("F5", "刷新数据库"),
            ("Ctrl+F", "搜索框聚焦"),
            ("Ctrl+Shift+F", "全文搜索"),
            ("Space", "快速预览附件，再按空格关闭"),
            ("Ctrl+Shift+T", "批量标签"),
            ("Ctrl+Shift+E", "成果清单与年度汇总"),
            ("Ctrl+Shift+R", "清空本页所有筛选"),
            ("Ctrl+I", "收起或显示详情"),
            ("Return", "打开 PDF 或证书（也可双击）"),
            ("Ctrl+E", "打开附件所在文件夹"),
            ("Delete", "在列表中删除选中项目"),
            ("Ctrl+C", "按列表顺序复制选中项的引用"),
            ("Ctrl+Shift+C", "按列表顺序复制选中项名称"),
            ("Esc", "清空搜索框"),
            ("Ctrl+S", "保存当前详情"),
            (_move_key("Up"), "上移选中项"),
            (_move_key("Down"), "下移选中项"),
            ("Ctrl+Q", "退出程序"),
        ]
        if IS_MACOS:
            shortcuts.extend([("Ctrl+R", "刷新数据库"), ("Ctrl+,", "打开扫描设置"),
                              ("Ctrl+Backspace", "在列表中删除选中项目")])
        lines = [f"{_key_text(key)}    {desc}" for key, desc in shortcuts]
        lines.append(" / ".join(_key_text(f"Ctrl+{i}") for i in (1, 2, 3)) + "    切换论文、专利、软著")
        if self._favorite_pages:
            for i, key in enumerate(FAVORITE_LABELS, 4):
                if key in self._favorite_pages:
                    lines.append(f"{_key_text(f'Ctrl+{i}')}    {FAVORITE_LABELS[key]}")
            lines.append(f"常用页    {_key_text('Ctrl+C')} 复制路径，{_key_text('Ctrl+E')} 定位，F2 编辑")
        if self.project_page:
            lines.append(f"{_key_text('Ctrl+6')}    项目台账")
        if self.directions_page:
            lines.append(f"{_key_text('Ctrl+7')}    研究方向")
        if self.ideas_page:
            lines.append(f"{_key_text('Ctrl+8')}    研究想法")
        QMessageBox.information(self, "快捷键", "\n".join(lines))

    def _connect_signals(self):
        self.btn_scan.clicked.connect(self._start_scan)
        self.search_edit.textChanged.connect(self._on_filter_changed)
        self.tag_filter.currentIndexChanged.connect(self._on_filter_changed)
        self.year_filter.currentIndexChanged.connect(self._on_filter_changed)
        self.state_filter.currentIndexChanged.connect(self._on_filter_changed)
        QShortcut(QKeySequence("Ctrl+Shift+R"), self, self._reset_filters)
        QShortcut(QKeySequence("Ctrl+I"), self, self._toggle_detail)
        self.detail_panel.data_changed.connect(lambda p: self.refresh_table())
        self.detail_panel.manage_files.connect(self._manage_paper_files)
        self.patent_detail_panel.data_changed.connect(lambda p: self.refresh_patents())
        self.software_detail_panel.data_changed.connect(lambda p: self.refresh_softwares())
        for tab, table in enumerate((self.paper_table_view, self.patent_table_view, self.software_table_view)):
            table.selectionModel().selectionChanged.connect(self._selection_status)
            table.selectionModel().currentChanged.connect(
                lambda index, previous, page=tab: self._on_current_changed(page, index)
            )
        self.paper_table_view.selectionModel().selectionChanged.connect(self._on_paper_selection_changed)
        # Qt 重置模型时会清空选区，但不触发 selectionChanged。
        self.paper_model.modelReset.connect(lambda: self.detail_panel.set_selected_papers([]))
        self.tab_widget.currentChanged.connect(self._on_tab_changed)
        self._update_scan_button_state()
        
        # 快捷键（菜单中已定义的快捷键不需要重复定义）
        QShortcut(QKeySequence("Ctrl+F"), self, self._focus_search)
        QShortcut(QKeySequence("Ctrl+1"), self, lambda: self.tab_widget.setCurrentIndex(0))
        QShortcut(QKeySequence("Ctrl+2"), self, lambda: self.tab_widget.setCurrentIndex(1))
        QShortcut(QKeySequence("Ctrl+3"), self, lambda: self.tab_widget.setCurrentIndex(2))
        table_keys = [
            ("Space", self._preview),
            ("Ctrl+C", self._copy_selected_citation),
            ("Ctrl+Shift+C", self._copy_titles),
            ("Return", self._open_selected_file),
            ("Enter", self._open_selected_file),
            ("Delete", self._delete_selected_items),
            (_move_key("Up"), self._move_item_up),
            (_move_key("Down"), self._move_item_down),
            ("Ctrl+E", self._open_selected_folder),
        ]
        if IS_MACOS:
            # Mac 笔记本的 Delete 键在 Qt 中是 Backspace。仅列表聚焦时接受组合键。
            table_keys.append(("Ctrl+Backspace", self._delete_selected_items))
        for table in (self.paper_table_view, self.patent_table_view, self.software_table_view):
            for key, handler in table_keys:
                shortcut = QShortcut(QKeySequence(key), table, handler)
                shortcut.setContext(Qt.WidgetShortcut)
        QShortcut(QKeySequence("Ctrl+S"), self, self._save_current_detail)
        self.clear_search_shortcut = QShortcut(QKeySequence("Escape"), self, self._clear_search)

    def _favorites(self):
        page = self.tab_widget.currentWidget()
        return page if isinstance(page, FavoritesPage) else None

    def _tool_page(self):
        return self.tab_widget.currentWidget() if self.tab_widget.currentIndex() >= 3 else None

    def _set_ideas(self, enabled, *, persist=True):
        from ui.ideas import IdeasPage
        if not enabled and self.ideas_page and not self.ideas_page.finish_edit():
            self.ideas_action.setChecked(True)
            return
        if persist and not _save_preferences(self, {"show_ideas": enabled}):
            self.ideas_action.setChecked(not enabled)
            return
        if enabled:
            if self.ideas_page is None:
                self.ideas_page = IdeasPage(self.tab_widget)
                self.tab_widget.addTab(self.ideas_page, "研究想法")
            if persist:
                self._show_ideas()
        elif self.ideas_page:
            page = self.ideas_page
            self.tab_widget.removeTab(self.tab_widget.indexOf(page))
            self.ideas_page = None
            page.deleteLater()

    def _show_ideas(self):
        if self.ideas_page:
            self.tab_widget.setCurrentWidget(self.ideas_page)
            if not self.ideas_page.title.text() and not self.ideas_page.note.toPlainText():
                self.ideas_page.title.setFocus()

    def _set_directions(self, enabled, *, persist=True):
        from ui.directions import DirectionsPage
        if persist and not _save_preferences(self, {"show_directions": enabled}):
            self.directions_action.setChecked(not enabled)
            return
        if enabled:
            if self.directions_page is None:
                self.directions_page = DirectionsPage(self.tab_widget)
                index = self.tab_widget.indexOf(self.ideas_page) if self.ideas_page else -1
                self.tab_widget.insertTab(index, self.directions_page, "研究方向")
            if persist:
                self._show_directions()
        elif self.directions_page:
            page = self.directions_page
            page.finish_edit()
            self.tab_widget.removeTab(self.tab_widget.indexOf(page))
            self.directions_page = None
            page.deleteLater()

    def _show_directions(self):
        if self.directions_page:
            self.tab_widget.setCurrentWidget(self.directions_page)
            self.directions_page.tree.setFocus()

    def _set_projects(self, enabled, *, persist=True):
        from ui.project_page import ProjectPage
        if persist and not _save_preferences(self, {"show_projects": enabled}):
            self.projects_action.setChecked(not enabled)
            return
        if enabled and self.project_page is None:
            page = self.project_page = ProjectPage(self.tab_widget)
            page.deadlines.connect(self._update_deadlines)
            page.report_requested.connect(lambda project: self._report(project=project))
            after = self.directions_page or self.ideas_page
            index = self.tab_widget.indexOf(after) if after else -1
            self.tab_widget.insertTab(index, page, "项目台账")
            page.bind(self.db)
            if persist:
                self._show_projects()
        elif not enabled and self.project_page:
            page = self.project_page
            self.project_page = None
            self.deadline_button.hide()
            self.tab_widget.removeTab(self.tab_widget.indexOf(page))
            page.deleteLater()
        if "folders" in self._favorite_pages:
            self._favorite_pages["folders"].allow_projects = enabled

    def _show_projects(self):
        if self.project_page:
            self.tab_widget.setCurrentWidget(self.project_page)

    def _project_from_folder(self, entry):
        if self.project_page:
            self._show_projects()
            self.project_page.project_editor(name=entry.name, folder=entry.path)

    def _show_deadlines(self):
        if self.project_page:
            self._show_projects()
            self.project_page.show_deadlines()

    def _update_deadlines(self, overdue, week):
        self.deadline_button.setText(f"全部项目  ·  逾期 {overdue}  ·  7 日内到期 {week}")
        self.deadline_button.setVisible(self.project_page is not None and overdue + week > 0)

    def _set_favorite_tab(self, kind, enabled, *, persist=True):
        action = self.favorite_actions[kind]
        if persist and not _save_preferences(self, {"show_" + kind: enabled}):
            action.setChecked(not enabled)
            return
        if enabled:
            if kind not in self._favorite_pages:
                page = FavoritesPage(kind, self.tab_widget)
                self._favorite_pages[kind] = page
                if kind == "folders":
                    page.allow_projects = self.project_page is not None
                    page.project_requested.connect(self._project_from_folder)
                index = 3 + int(kind == "files" and "folders" in self._favorite_pages)
                self.tab_widget.insertTab(index, page, FAVORITE_LABELS[kind])
            if persist:
                self._focus_favorites(kind)
        elif kind in self._favorite_pages:
            page = self._favorite_pages.pop(kind)
            self.tab_widget.removeTab(self.tab_widget.indexOf(page))
            page.deleteLater()

    def _focus_favorites(self, kind):
        page = self._favorite_pages.get(kind)
        if page is not None:
            self.tab_widget.setCurrentWidget(page)
            (page.table if page.rows else page.add_button).setFocus()

    def _accept_drop(self, event):
        # Finder 可能建议移动原件。所有页签仅接受本机路径，明确要求源端保留原件。
        if self._tool_page() and not self._favorites():
            event.ignore()
            return []
        if event.possibleActions() & Qt.CopyAction:
            paths = local_paths(event.mimeData())
            if not self._favorites():
                paths = [p for p in paths if p.lower().endswith(".pdf")]
            if paths:
                event.setDropAction(Qt.CopyAction)
                event.accept()
                return paths
        event.ignore()
        return []

    def dragEnterEvent(self, event):
        self._accept_drop(event)

    def dragMoveEvent(self, event):
        self._accept_drop(event)

    def dropEvent(self, event):
        paths = self._accept_drop(event)
        if not paths:
            return
        page = self._favorites()
        if page:
            page.add_paths(paths)
        elif not self.db or not self.root_dir:
            event.ignore()
            QMessageBox.warning(self, "警告", "请先打开或创建数据库")
        else:
            self._process_dropped_files(paths)

    def _process_dropped_files(self, pdf_files):
        """扫描和拖入走同一后台任务，固定拖入时所在的分类。"""
        self._scan_directory(self.root_dir, dropped=list(pdf_files), tab=self.tab_widget.currentIndex())

    def _focus_search(self):
        page = self._tool_page()
        if page and page is self.directions_page:
            return
        search = page.search if page else self.search_edit
        search.setFocus()
        search.selectAll()
    
    def _clear_search(self):
        page = self._tool_page()
        if page and page is self.directions_page:
            return
        (page.search if page else self.search_edit).clear()
    
    def _save_current_detail(self):
        """Ctrl+S: 保存当前详情面板的修改"""
        current_tab = self.tab_widget.currentIndex()
        if current_tab == 0:
            self.detail_panel._save_changes()
        elif current_tab == 1:
            self.patent_detail_panel._save()
        elif current_tab == 2:
            self.software_detail_panel._save()
    
    def _move_item_up(self):
        self._move_item(-1)

    def _move_item_down(self):
        self._move_item(1)

    def _move_item(self, offset):
        if not self.db or self._library_busy():
            return
        tab = self.tab_widget.currentIndex()
        table = (self.paper_table_view, self.patent_table_view, self.software_table_view)[tab]
        model = table.model()
        if not model.is_manual_order():
            self.statusBar().showMessage("请先点击“序号”列恢复手动顺序")
            return
        selected = table.selectionModel().selectedRows()
        if len(selected) != 1:
            self.statusBar().showMessage("请选择一条记录移动")
            return
        row = selected[0].row()
        if not 0 <= row + offset < model.rowCount():
            return
        if not self._list_filter.is_current(self.db, tab):
            self._refresh_list(tab)
            self.statusBar().showMessage("列表已更新，请重新选择要移动的记录")
            return
        item_id = model._data[row]["id"]
        move = self.db.move_item_up if offset < 0 else self.db.move_item_down
        try:
            moved = move(("papers", "patents", "softwares")[tab], item_id, model._data)
        except Exception as exc:
            QMessageBox.warning(self, "无法移动", str(exc))
            return
        self._refresh_list(tab)
        if moved:
            for row, item in enumerate(model._data):
                if item["id"] == item_id:
                    table.selectRow(row)
                    self.statusBar().showMessage("已上移" if offset < 0 else "已下移", 2000)
                    break

    def _open_attachment(self, record, *, folder=False):
        if record is not None:
            open_local_path(self, self._get_abs_path(record.get('file_path')), containing_folder=folder)

    def _open_selected_file(self, *, folder=False):
        tables = (self.paper_table_view, self.patent_table_view, self.software_table_view)
        table = tables[self.tab_widget.currentIndex()]
        selection = table.selectionModel()
        index = table.currentIndex()
        if not selection.isSelected(index):
            selected = selection.selectedRows()
            if not selected:
                return
            index = selected[0]
        self._open_attachment(table.model()._data[index.row()], folder=folder)

    def _open_selected_folder(self):
        self._open_selected_file(folder=True)

    def _copy_selected_citation(self):
        tab = self.tab_widget.currentIndex()
        if self.tables[tab].selectionModel().hasSelection():
            self._export("gbt_copy")

    def _copy_titles(self):
        tab = self.tab_widget.currentIndex()
        view = self.tables[tab]
        self._context_copy_title(view, view.model(), ("paper", "patent", "software")[tab])

    def _update_scan_button_state(self):
        self.btn_scan.setEnabled(self.db is not None and self.scan_thread is None)
        self.btn_scan.setVisible(self.scan_thread is None)
        self.btn_stop_scan.setVisible(self.scan_thread is not None)
        self.btn_stop_scan.setEnabled(self.scan_thread is not None)
        self.btn_scan.setToolTip("扫描文件夹，跳过已导入的文件" if self.db else "请先打开或创建数据库")

    def _scan_in_progress(self):
        if getattr(self, "index_dialog", None) is not None:
            self.statusBar().showMessage("正在建立全文索引，请等待完成或取消后再操作")
            return True
        if self.scan_thread is not None:
            self.statusBar().showMessage("正在扫描，请等待扫描完成后再操作")
            return True
        return False

    def _library_busy(self):
        if self._scan_in_progress():
            return True
        for panel in (self.detail_panel, self.patent_detail_panel, self.software_detail_panel):
            thread = getattr(panel, "ocr_thread", None)
            if getattr(panel, "ocr_in_progress", False) or (thread is not None and thread.isRunning()):
                self.statusBar().showMessage("正在识别，请等待识别完成后再操作")
                return True
        return False

    def closeEvent(self, event):
        if self.ideas_page and not self.ideas_page.finish_edit():
            self._show_ideas()
            event.ignore()
            return
        if self.directions_page:
            self.directions_page.finish_edit()
        if self._library_busy() or (self.isVisible() and not self._confirm_discard()):
            event.ignore()
            return
        for layout in self.table_layouts:
            layout.flush()
        super().closeEvent(event)

    @Slot()
    def refresh_table(self):
        self._refresh_list(0)

    def refresh_patents(self):
        self._refresh_list(1)

    def refresh_softwares(self):
        self._refresh_list(2)

    def _on_tab_changed(self, index):
        library = index in range(3)
        projects = self.project_page and self.tab_widget.currentWidget() is self.project_page
        directions = self.directions_page is not None and self.tab_widget.currentWidget() is self.directions_page
        ideas = self.ideas_page is not None and self.tab_widget.currentWidget() is self.ideas_page
        self.publication_action.setEnabled(index == 0)
        self.clear_search_shortcut.setEnabled(not directions)
        label = self.tab_widget.tabText(index) if projects or directions or ideas else "数据库" if library else "常用项"
        self.refresh_action.setText("刷新" + label)
        for widget in (self.library_toolbar, self.library_actions, self.list_count):
            widget.setVisible(library)
        self.detail_scroll.setVisible(library and not self._details_collapsed)
        for action in self.record_actions:
            action.setEnabled(library)
        if not library:
            if projects:
                self.project_page.reload()
            for action in (self.smart_action, self.preview_action, self.tags_action):
                action.setEnabled(False)
            if self.scan_thread is None:
                self.statusBar().clearMessage()
            return
        self.stacked_detail.setCurrentIndex(index)
        self.detail_scroll.verticalScrollBar().setValue(0)
        placeholders = ["搜索论文、DOI、引用键或文件名…", "搜索专利、发明人或专利号…", "搜索软著、权利人或登记号…"]
        self.search_edit.setPlaceholderText(placeholders[index])
        self._refresh_list(index, restore_filters=True)

    def _editor(self, tab):
        panel = self.stacked_detail.widget(tab)
        if tab == 0:
            return panel, panel.current_paper, panel.load_paper
        if tab == 1:
            return panel, panel.current_patent, panel.load_patent
        return panel, panel.current_software, panel.load_software

    def _confirm_discard(self, tabs=range(3)):
        edited = []
        for tab in tabs:
            panel, record, _ = self._editor(tab)
            if record and panel._form() != panel._baseline:
                edited.append(f"{self.tab_widget.tabText(tab)} #{record['id']}")
        if not edited:
            return True
        return QMessageBox.question(
            self, "有未保存的修改",
            f"{'、'.join(edited)} 的修改尚未保存。要放弃修改并继续吗？\n"
            f"取消后可返回详情，按 {_key_text('Ctrl+S')} 保存。",
            QMessageBox.Discard | QMessageBox.Cancel, QMessageBox.Cancel,
        ) == QMessageBox.Discard

    def _on_current_changed(self, tab, index):
        if not index.isValid():
            return
        panel, current, load = self._editor(tab)
        view = (self.paper_table_view, self.patent_table_view, self.software_table_view)[tab]
        items = view.model()._data
        target = items[index.row()]
        if current and panel._form() != panel._baseline:
            if target["id"] == current["id"]:
                return
            if not self._confirm_discard((tab,)):
                # Qt 在 currentChanged 返回后才完成选区更新，等本轮事件结束再定位。
                def restore_selection():
                    if self._editor(tab)[1] is current:
                        for row, item in enumerate(view.model()._data):
                            if item["id"] == current["id"]:
                                # 直接按索引恢复，避免未展示或重排后的表格按过时的屏幕坐标选择相邻行。
                                view.selectionModel().setCurrentIndex(
                                    view.model().index(row, 0),
                                    QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows,
                                )
                                break

                QTimer.singleShot(0, view, restore_selection)
                return
            if items is not view.model()._data:
                return
        load(target)

    def _on_paper_selection_changed(self, selected, deselected):
        """当论文选择变化时，更新detail_panel的选中论文列表"""
        indexes = self.paper_table_view.selectionModel().selectedRows()
        selected_papers = []
        for index in indexes:
            row = index.row()
            paper = self.paper_model.get_paper_at(row)
            if paper:
                selected_papers.append(paper)
        self.detail_panel.set_selected_papers(selected_papers)
    
    def _on_patent_double_click(self, index):
        self._open_attachment(self.patent_model.get_patent_at(index.row()))

    def _on_software_double_click(self, index):
        self._open_attachment(self.software_model.get_software_at(index.row()))

    def _set_filters(self, values, *, reload_options=False):
        text, tag, year, state = values
        source = self._list_filter
        with QSignalBlocker(self.search_edit):
            self.search_edit.setText(text)
        for combo, value, default in ((self.tag_filter, tag, "全部标签"),
                                      (self.year_filter, year, "全部年份"),
                                      (self.state_filter, state, "全部状态")):
            with QSignalBlocker(combo):
                if reload_options:
                    combo.clear()
                    combo.addItem(default)
                    if combo is self.tag_filter:
                        combo.addItems(sorted(source.tags))
                    elif combo is self.year_filter:
                        combo.addItems(sorted(set(source.years) - {None}, reverse=True))
                    else:
                        combo.addItems(statuses(source.tab))
                combo.setCurrentIndex(max(0, combo.findText(value)) if value else 0)

    def _filter_values(self):
        return (self.search_edit.text(), *(box.currentText() if box.currentIndex() > 0 else None
                                         for box in (self.tag_filter, self.year_filter, self.state_filter)))

    def _reset_filters(self):
        page = self._tool_page()
        if page and page is self.directions_page:
            return
        if page:
            page.reset()
            return
        self._set_filters(EMPTY_FILTER)
        self._on_filter_changed()

    @Slot()
    def _on_filter_changed(self):
        self._refresh_list(self.tab_widget.currentIndex(), update_options=False)

    def _refresh_list(self, tab, *, update_options=True, restore_filters=False):
        """每类独立记住搜索状态。筛选时只读当前页缓存，不重查整库。"""
        if not self.db or tab not in range(3):
            return
        table = self.tables[tab]
        if tab != self.tab_widget.currentIndex():
            getter = (self.db.get_all_papers, self.db.get_all_patents, self.db.get_all_softwares)[tab]
            rows = getter()
            if tab == 0:
                from core.authorship import authorship_map
                self.paper_model.authorship = authorship_map(self.db.db_path, rows)
            update_table(table, rows, keep_selection=True)
            return
        reload_rows = update_options or not self._list_filter or not self._list_filter.is_current(self.db, tab)
        if reload_rows:
            self._list_filter = ListFilter(self.db, tab)
            table.model().tag_names = self._list_filter.tag_names
            if tab == 0:
                self.paper_model.authorship = self._list_filter.authorship
            values = self._filters.get(tab, EMPTY_FILTER) if restore_filters else self._filter_values()
            self._set_filters(values, reload_options=True)
        filters = self._filter_values()
        items = matching(self._list_filter, filters)
        panel, current, load = self._editor(tab)
        if current:
            visible = next((row for row in items if row["id"] == current["id"]), None)
            edited = panel._form() != panel._baseline
            has_ocr = bool(panel.ocr_result.toPlainText().strip())
            # 自动识别的原文不阻塞主动筛选。刷新列表时仍保留原文，手动粘贴的草稿也不丢。
            if not visible and (edited or (has_ocr and (reload_rows or panel.ocr_result.document().isModified()))):
                filters = self._filters.get(tab, EMPTY_FILTER) if not reload_rows else EMPTY_FILTER
                self._set_filters(filters)
                if not reload_rows:
                    message = (f"筛选将隐藏正在编辑的记录，请先按 {_key_text('Ctrl+S')} 保存或撤销修改"
                               if edited else "筛选将隐藏手动编辑的 OCR 文本，请先复制或应用内容，再清空文本框。")
                    self.statusBar().showMessage(message)
                    return
                items = self._list_filter.items
                visible = next((row for row in items if row["id"] == current["id"]), None)
            if not visible:
                load(None)
            elif reload_rows:
                # 只同步真正变化的字段。刷新、批量标签或调整顺序时保留未应用的 OCR 文字。
                if not (edited or has_ocr) and any(
                        current.get(k) != visible.get(k) for k in panel._baseline if k != "tags"):
                    load(visible)
                elif tab == 0:
                    panel.sync_attachment(visible)
                names = self._list_filter.tag_names.get(current["id"], [])
                if panel.tag_edit.text() == panel._baseline["tags"] and sorted(panel._tags) != names:
                    panel._tags = list(names)
                    panel.tag_edit.setText("; ".join(names))
                    panel._baseline["tags"] = panel.tag_edit.text()
        self._filters[tab] = filters
        self.btn_reset.setEnabled(any(filters))
        self.tag_filter.setToolTip(self.tag_filter.currentText())
        update_table(table, items, keep_selection=True)
        self.btn_smart.setVisible(tab != 2)
        self.smart_action.setEnabled(tab != 2)
        if tab != 2:
            reasons = self._list_filter.review_reasons()
            count = sum(row["id"] in reasons for row in items)
            self.btn_smart.setText(f"智能识别 ({count})")
            self.btn_smart.setToolTip("核对作者、题名、年份或期刊存在疑点的论文"
                                      if tab == 0 else "批量补齐证书中可核实的发明人和专利号")
        unit = ("篇", "项", "个")[tab]
        self._selection_status()
        if filters[3] in ("第一作者", "通讯作者") and not items:
            self.statusBar().showMessage("暂无匹配。可在“设置 → 本人署名与通讯作者”填写署名或检查首页。", 8000)
        else:
            self.statusBar().showMessage(f"筛选结果: {len(items)} / {len(self._list_filter.items)} {unit}", 4000)

    @Slot()
    def _start_scan(self):
        if self._scan_in_progress() or not self.db:
            return
        directory = QFileDialog.getExistingDirectory(self, "选择包含 PDF 的文件夹", self.root_dir)
        if directory:
            self._scan_directory(directory)

    def _refresh_current_page(self):
        page = self._tool_page()
        if page:
            page.reload()
        else:
            self._refresh_database()

    def _refresh_database(self):
        if self.db and self.root_dir:
            self._scan_directory(self.root_dir)

    def _scan_directory(self, directory, *, dropped=None, tab=None):
        if self._scan_in_progress():
            return
        self.progress_bar.setVisible(True)
        self.progress_bar.setValue(0)
        self.statusBar().showMessage("扫描中...")
        self.scan_thread = ScanThread(self.db, directory, dropped=dropped, tab=tab)
        self._update_scan_button_state()
        self.scan_thread.progress.connect(self.progress_bar.setValue)
        self.scan_thread.status.connect(self.statusBar().showMessage)
        self.scan_thread.finished.connect(self._on_scan_finished)
        self.scan_thread.start()

    def _stop_scan(self):
        if self.scan_thread is not None:
            self.scan_thread.requestInterruption()
            self.btn_stop_scan.setEnabled(False)
            self.statusBar().showMessage("正在停止，当前文件处理完成后将保留已导入内容")

    def _rebuild_database(self):
        from db.backup import reset_database

        if not self.db or self._library_busy():
            return
        reply = QMessageBox.question(
            self, "重建数据库",
            "将先在原目录自动备份，再清空当前库并重新扫描。\n项目、任务、手工修改、标签、笔记和无附件条目需要从备份恢复。\n确定继续吗？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if reply != QMessageBox.Yes or not self._confirm_discard():
            return
        try:
            previous = reset_database(self.db)
            self._reload_library()
            QMessageBox.information(self, "重建数据库", f"原库已备份到：\n{previous}\n即将开始重新扫描。")
            self._refresh_database()
        except Exception as e:
            QMessageBox.critical(self, "错误", f"重建数据库失败：\n{e}")

    @Slot(list)
    def _on_scan_finished(self, updated):
        # ScanThread 的自定义 finished 在 run() 返回前发出，不提前释放正在运行的线程。
        worker = self.scan_thread
        worker.wait()
        self.scan_thread = None
        self._update_scan_button_state()
        self.progress_bar.setVisible(False)
        self.refresh_table()
        self.refresh_patents()
        self.refresh_softwares()
        counts = [sum(u.get("type") == kind for u in updated) for kind in ("paper", "patent", "software")]
        action = "扫描" if worker.dropped is None else "导入"
        state = action + ("已停止" if worker.cancelled else "完成")
        msg = f"{state}，新增或更新 {counts[0]} 个论文附件、{counts[1]} 项专利、{counts[2]} 项软著"
        if worker.skipped:
            msg += f"，跳过 {worker.skipped} 项"
        session = worker.session
        if session.options.enabled and (any(counts[:2]) or any(session.calls.values())):
            msg += "  ·  " + session.summary()
        batch = {(it.kind, it.record["id"]): it for it in session.pending}
        self._import_pending.update(batch)
        self._update_import_review()
        self.statusBar().showMessage(msg)
        if worker.errors:
            msg += f"，失败 {len(worker.errors)} 项\n" + "\n".join(worker.errors[:5])
        notice = worker.certificates.notice()
        msg += notice
        if worker.errors or worker.certificates.duplicates:
            QMessageBox.warning(self, action + "结果", msg)
        elif notice and not worker.cancelled:
            QMessageBox.information(self, "完成", msg)
        elif batch and not worker.cancelled and (session.options.model or session.options.ocr or session.options.index):
            self._review_import(batch=batch, summary=msg)

    def _update_import_review(self):
        self.btn_import_review.setText(f"导入待核对 ({len(self._import_pending)})")
        self.btn_import_review.setVisible(bool(self._import_pending))

    def _review_import(self, *, batch=None, summary=""):
        from ui.import_review import ImportReviewDialog
        if self._scan_in_progress():
            return
        dirty = set()
        for tab, kind in enumerate(("paper", "patent")):
            panel, current, _ = self._editor(tab)
            if current and panel._form() != panel._baseline:
                dirty.add((kind, current["id"]))
        items = []
        for key, item in list((batch or self._import_pending).items()):
            get = self.db.get_paper_by_id if item.kind == "paper" else self.db.get_patent_by_id
            if get(key[1]) != item.record:
                self._import_pending.pop(key, None)
            elif key not in dirty:
                items.append(item)
        self._update_import_review()
        if not items:
            self.statusBar().showMessage("请先保存或撤销当前修改。" if self._import_pending else "记录已有变化，已清除旧建议。")
            return
        dialog = ImportReviewDialog(self, self.db, items, summary or f"有 {len(items)} 项导入结果待核对")
        try:
            dialog.exec()
            if dialog.updated:
                for key in dialog.updated:
                    self._import_pending.pop(key, None)
                self._update_import_review()
                self.refresh_table()
                self.refresh_patents()
                for tab, kind in enumerate(("paper", "patent")):
                    _, current, load = self._editor(tab)
                    if current and (kind, current["id"]) in dialog.updated:
                        model = (self.paper_model, self.patent_model)[tab]
                        load(next((r for r in model._data if r["id"] == current["id"]), None))
                self.statusBar().showMessage(f"已备份并更新 {len(dialog.updated)} 项。")
            if dialog.review_item:
                self._open_import_item(dialog.review_item)
        finally:
            dialog.deleteLater()

    def _open_import_item(self, item):
        tab = 0 if item.kind == "paper" else 1
        panel, current, _ = self._editor(tab)
        if current and panel._form() != panel._baseline:
            self.statusBar().showMessage("请先保存或撤销当前修改，再打开详情。")
            return
        self._filters.pop(tab, None)
        if self.tab_widget.currentIndex() == tab:
            self._on_tab_changed(tab)
        else:
            self.tab_widget.setCurrentIndex(tab)
        if self.detail_scroll.isHidden():
            self._toggle_detail()
        table = self.tables[tab]
        for i, row in enumerate(table.model()._data):
            if row["id"] == item.record["id"]:
                table.selectRow(i)
                break

    def _backup_database(self):
        from datetime import datetime
        from db.backup import save_backup

        if not self.db or self._scan_in_progress():
            return
        default_name = datetime.now().strftime("literature_backup_%Y%m%d_%H%M%S")
        path, selected = QFileDialog.getSaveFileName(
            self, "备份数据库", os.path.join(self.root_dir, default_name),
            "SQLite 备份 (*.db);;SQL 备份 (*.sql)",
        )
        if not path:
            return
        if not os.path.splitext(path)[1]:
            path += ".sql" if "*.sql" in selected else ".db"
        try:
            save_backup(self.db, path)
            QMessageBox.information(self, "备份完成", f"数据库已备份到：\n{path}\n请另行备份 PDF 和证书原件。")
        except Exception as e:
            QMessageBox.critical(self, "错误", f"备份失败：\n{e}")

    def _restore_database(self):
        from db.backup import restore_backup

        if not self.db or self._library_busy():
            return
        path, _ = QFileDialog.getOpenFileName(
            self, "恢复数据库", self.root_dir, "BioManager 备份 (*.db *.sql)"
        )
        if not path:
            return
        reply = QMessageBox.question(
            self, "确认恢复",
            f"将从以下文件恢复数据库：\n{path}\n\n校验通过后会自动备份当前库并替换数据，原始附件不受影响。确定继续吗？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if reply != QMessageBox.Yes or not self._confirm_discard():
            return
        try:
            def confirm_cleanup(count):
                return QMessageBox.question(
                    self, "备份中存在失效关联",
                    f"旧库中有 {count} 条关联或全文索引找不到对应记录。\n"
                    "是否仅在恢复副本中跳过这些无效行？原备份将保持不变。",
                    QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
                ) == QMessageBox.Yes

            previous = restore_backup(self.db, path, confirm_cleanup=confirm_cleanup)
            self._reload_library()
            QMessageBox.information(self, "恢复完成", f"数据库已恢复。恢复前的副本保存在：\n{previous}")
        except Exception as e:
            QMessageBox.critical(self, "错误", f"恢复失败：\n{e}")

    def _open_database_folder(self):
        """打开数据库所在文件夹"""
        if not self.db:
            QMessageBox.warning(self, "警告", "请先打开或创建数据库")
            return
        
        open_local_path(self, self.db.db_path, containing_folder=True)

    @Slot()
    def _on_double_click(self, index):
        self._open_attachment(self.paper_model.get_paper_at(index.row()))

    @Slot()
    def _review_paper_names(self):
        if self.tab_widget.currentIndex() != 0:
            self.statusBar().showMessage("请在论文列表中选择需要规范的条目")
            return
        self.detail_panel._review_selected("format")

    @Slot()
    def _smart_review(self):
        tab = self.tab_widget.currentIndex()
        if tab not in (0, 1) or not self.db or self._library_busy():
            return
        if not self._list_filter or not self._list_filter.is_current(self.db, tab):
            self._refresh_list(tab)
            self.statusBar().showMessage("文献库已变更，已刷新列表。请重新选择核对范围。")
            return
        reasons = self._list_filter.review_reasons()
        rows = (self.paper_model if tab == 0 else self.patent_model)._data
        if not any(row["id"] in reasons for row in rows):
            QMessageBox.information(self, "智能识别", "当前筛选范围未发现明显疑点。仍可在详情中手动核对。")
            return
        if tab == 1:
            self._smart_patent(rows, reasons)
            return
        from ui.smart_review import SmartReviewDialog

        panel = self.detail_panel
        selected = {row["id"] for row in panel.selected_papers}
        dirty = panel.current_paper["id"] if panel.current_paper and panel._form() != panel._baseline else None
        dialog = SmartReviewDialog(self, rows, reasons, selected, dirty)
        try:
            if dialog.exec() == QDialog.Accepted and dialog.papers:
                panel._review_selected("smart", papers=dialog.papers, smart_options=dialog.options)
        finally:
            dialog.deleteLater()

    def _smart_patent(self, rows, reasons):
        panel = self.patent_detail_panel
        from ui.patent_batch import PatentBatchDialog

        current = panel.current_patent
        dirty = current["id"] if current and panel._form() != panel._baseline else None
        candidates = [row for row in rows if row["id"] in reasons and row["id"] != dirty]
        if not candidates:
            self.statusBar().showMessage("请先保存或撤销当前修改，再核对证书。")
            return
        dialog = PatentBatchDialog(self, self.db, candidates)
        try:
            dialog.exec()
            if dialog.updated_ids:
                if current and current["id"] in dialog.updated_ids and current is panel.current_patent:
                    panel.load_patent(self.db.get_patent_by_id(current["id"]))
                self.refresh_patents()
                self.statusBar().showMessage(f"已备份并更新 {len(dialog.updated_ids)} 项专利。")
            if dialog.review_id is not None:
                for index, row in enumerate(self.patent_model._data):
                    if row["id"] == dialog.review_id:
                        self.patent_table_view.selectRow(index)
                        if panel.current_patent and panel.current_patent["id"] == dialog.review_id:
                            panel.review_inventors()
                        break
        finally:
            dialog.deleteLater()

    @Slot()
    def _review_pdf_metadata(self, mode="pdf"):
        if not self.db or self._library_busy():
            return
        if self.tab_widget.currentIndex() != 0 or not self.detail_panel.selected_papers:
            self.statusBar().showMessage("请在论文列表中选择一篇或多篇论文，再重新提取题录。")
            return
        self.detail_panel._review_selected(mode or "pdf")

    @Slot()
    def _show_library_maintenance(self, *, missing_path=None):
        if not self.db or self._library_busy():
            return
        from ui.library_maintenance import LibraryMaintenanceDialog

        editors = (
            ("paper", self.detail_panel.current_paper, self.detail_panel.load_paper),
            ("patent", self.patent_detail_panel.current_patent, self.patent_detail_panel.load_patent),
            ("software", self.software_detail_panel.current_software, self.software_detail_panel.load_software),
        )
        displayed = {kind: record["id"] for kind, record, _ in editors if record}
        dirty = ("paper" in displayed and self.detail_panel._form() != self.detail_panel._baseline)
        dialog = LibraryMaintenanceDialog(self.db, self, open_records=displayed,
                                          dirty_paper=displayed["paper"] if dirty else None)
        if missing_path:
            dialog.tabs.setCurrentIndex(1)
            dialog.search.setText(missing_path)
        dialog.exec()
        changed = dialog.changed
        dialog.deleteLater()
        # 仅清空已被修改的编辑对象。其他未保存的编辑和列表筛选继续保留。
        for tab, (kind, record, load) in enumerate(editors):
            if record and (kind, record["id"]) in changed:
                load(None)
            if any(changed_kind == kind for changed_kind, _ in changed):
                self._refresh_list(tab)

    def _reload_library(self):
        if self.project_page:
            self.project_page.bind(self.db)
        self._filters.clear()
        for table in self.tables:
            table.selectionModel().clear()
            table.model().tag_names = {}
        self._set_filters(EMPTY_FILTER)
        self._import_pending.clear()
        self._update_import_review()
        # 两个库中可能存在相同 ID，必须同时清空详情和批量编辑对象。
        self.detail_panel.set_selected_papers([])
        self.detail_panel.load_paper(None)
        self.patent_detail_panel.load_patent(None)
        self.software_detail_panel.load_software(None)
        with QSignalBlocker(self.search_edit), QSignalBlocker(self.tag_filter), QSignalBlocker(self.year_filter):
            self.search_edit.clear()
            self.tag_filter.setCurrentIndex(0)
            self.year_filter.setCurrentIndex(0)
        self.refresh_table()
        self.refresh_patents()
        self.refresh_softwares()

    def _switch_database(self, path, *, create=False):
        from db.database import Database
        from startup_dialog import save_last_db_path

        if self._library_busy() or not self._confirm_discard():
            return
        try:
            if not create and not os.path.isfile(path):
                raise FileNotFoundError(path)
            db = Database(path)
            self.db = db
            self.db_path = path
            self.root_dir = os.path.dirname(os.path.abspath(path))
            self.setWindowTitle(f"本地 PDF 文献管理器 - {os.path.basename(path)}")
            self.detail_panel.set_database(db, self._get_abs_path)
            self.patent_detail_panel.set_database(db, self._get_abs_path, self.patent_model)
            self.software_detail_panel.set_database(db, self._get_abs_path, self.software_model)
            self._update_scan_button_state()
            self._reload_library()
            save_last_db_path(path)
            self.statusBar().showMessage(f"已打开：{path}")
            if create:
                self._refresh_database()
        except Exception as e:
            QMessageBox.critical(self, "错误", f"无法打开数据库：\n{e}")

    def _open_database(self):
        if self._library_busy():
            return
        path, _ = QFileDialog.getOpenFileName(
            self, "选择数据库文件", self.root_dir, "SQLite Database (*.db);;All Files (*)"
        )
        if path:
            self._switch_database(path)

    def _new_database(self):
        from startup_dialog import DEFAULT_DB_NAME, confirm_open_existing

        if self._library_busy():
            return
        directory = QFileDialog.getExistingDirectory(self, "选择文献文件夹（将创建新数据库）", self.root_dir)
        if not directory:
            return
        path = os.path.join(directory, DEFAULT_DB_NAME)
        exists = os.path.exists(path)
        if exists and not confirm_open_existing(self, path):
            return
        self._switch_database(path, create=not exists)

    def _close_database(self):
        from startup_dialog import StartupDialog, save_last_db_path

        if self._library_busy():
            return
        reply = QMessageBox.question(
            self, "关闭数据库", "是否关闭当前数据库？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            return
        dialog = StartupDialog()
        if dialog.exec() == QDialog.Accepted and dialog.result_path:
            self._switch_database(dialog.result_path, create=dialog.is_new_db)
        else:
            if self.close():
                save_last_db_path(None)

    def _delete_selected_items(self):
        from ui.delete_dialog import confirm_delete

        tab = self.tab_widget.currentIndex()
        if tab not in range(3):
            return
        table, view = (
            ("papers", self.paper_table_view),
            ("patents", self.patent_table_view),
            ("softwares", self.software_table_view),
        )[tab]

        def selection():
            if self.tab_widget.currentIndex() != tab:
                return []
            return [view.model()._data[i.row()] for i in view.selectionModel().selectedRows()]

        message = confirm_delete(self, table, selection)
        if message:
            self._refresh_list(tab)
            self.statusBar().showMessage(message)

    @Slot()
    def _selection_status(self):
        tab = self.tab_widget.currentIndex()
        if tab not in range(3):
            return
        table = self.tables[tab]
        selection = selected_rows(table)
        n = len(selection)
        starred = bool(n) and all(row.get("starred") for row in selection)
        self.btn_star.setEnabled(bool(n))
        self.btn_star.setText("★ 取消星标" if starred else "☆ 星标")
        self.btn_star.setToolTip("取消所选成果的星标" if starred else "将所选成果标为星标，可从“全部状态”筛选")
        count = table.model().rowCount()
        text = f"已选 {n} / {count} 项" if n else f"共 {count} 项"
        self.list_count.setText(text)
        self.list_count.setToolTip(text)
        for widget in (self.btn_preview, self.btn_tags, self.preview_action, self.tags_action):
            widget.setEnabled(n > 0)

    def _toggle_star(self):
        from db.stars import set_starred
        tab = self.tab_widget.currentIndex()
        if tab not in range(3) or not self.db or self._library_busy():
            return
        rows = selected_rows(self.tables[tab])
        if not rows:
            return
        enabled = not all(r.get("starred") for r in rows)
        try:
            count = set_starred(self.db, tab, rows, enabled)
        except (ValueError, OSError, sqlite3.Error) as exc:
            QMessageBox.warning(self, "星标未保存", str(exc))
            return
        self._refresh_list(tab)
        self.statusBar().showMessage(f"已为 {count} 项成果{'添加' if enabled else '取消'}星标", 3000)

    def _authorship(self):
        from core.authorship import Profile
        from ui.authorship import AuthorshipDialog
        if self._library_busy():
            return
        configured = bool(Profile.load().aliases)
        rows = []
        if self.db and self.tab_widget.currentIndex() == 0:
            rows = selected_rows(self.paper_table_view) or self.paper_model._data
        dialog = AuthorshipDialog(self, self.db_path, rows)
        dialog.exec()
        if dialog.changed:
            if not configured and Profile.load().aliases:
                self.table_layouts[0].show_authorship()
            self.refresh_table()
        dialog.deleteLater()

    def _check_publications(self):
        from ui.publication_update import check_publications
        if self.tab_widget.currentIndex() == 0 and self.db and not self._library_busy():
            check_publications(self)

    def _toggle_detail(self):
        if self._tool_page():
            return
        visible = self.detail_scroll.isHidden()
        self._details_collapsed = not visible
        self.detail_scroll.setVisible(visible)
        self.btn_details.setText("收起详情" if visible else "显示详情")

    @Slot()
    def _preview(self, *, row=None):
        from ui.quick_preview import QuickPreviewDialog
        tab = self.tab_widget.currentIndex()
        if tab not in range(3):
            return
        table = self.tables[tab]
        if row is None:
            rows = table.selectionModel().selectedRows()
            if not rows:
                self.statusBar().showMessage("请先选择一条记录")
                return
            current = table.currentIndex().row()
            row = current if any(i.row() == current for i in rows) else rows[0].row()
        records = table.model()._data
        if 0 <= row < len(records):
            dialog = QuickPreviewDialog(self, self.db, tab, records, row)
            try:
                dialog.exec()
            finally:
                dialog.deleteLater()

    @Slot()
    def _batch_tags(self, *, project=None):
        from ui.batch_tags import BatchTagsDialog
        if self._tool_page() or self._library_busy():
            return
        tab = self.tab_widget.currentIndex()
        records = selected_rows(self.tables[tab])
        if not records:
            return
        panel, current, _ = self._editor(tab)
        if (current and panel._form() != panel._baseline
                and any(r["id"] == current["id"] for r in records)):
            self.statusBar().showMessage("当前记录有草稿，请先保存或撤销修改。")
            return
        dialog = BatchTagsDialog(self, self.db, tab, records)
        try:
            if project:
                dialog.link_project(project)
            dialog.exec()
            if dialog.changed_ids:
                self._refresh_list(tab)
                backup = f"  ·  备份 {dialog.backup.name}" if dialog.backup else ""
                self.statusBar().showMessage(f"已更新 {len(dialog.changed_ids)} 项标签" + backup)
        finally:
            dialog.deleteLater()

    @Slot()
    def _report(self, *, project=None):
        from ui.achievement_report import AchievementReport
        if self._library_busy():
            return
        tab = self.tab_widget.currentIndex()
        if not project and tab not in range(3):
            return
        if not project and not self._list_filter.is_current(self.db, tab):
            self._refresh_list(tab)
            self.statusBar().showMessage("列表已变化，请核对导出范围后重试。")
            return
        dirty = any(row and panel._form() != panel._baseline
                    for panel, row, _ in (self._editor(i) for i in range(3)))
        try:
            if project:
                dialog = AchievementReport.for_project(self, self.db, project.name, project.tag, dirty,
                                                       project_id=project.id)
            else:
                table = self.tables[tab]
                dialog = AchievementReport(self, self.db, tab, table.model()._data, selected_rows(table), dirty)
        except (KeyError, OSError, sqlite3.Error, ValueError):
            QMessageBox.warning(self, "无法生成清单", "文献库已变化或暂时无法读取，请刷新列表后重试。")
            return
        try:
            dialog.exec()
            if dialog.output:
                self.statusBar().showMessage(f"已导出 {dialog.total} 项成果到 {dialog.output}")
        finally:
            dialog.deleteLater()

    def _export(self, mode):
        from ui.reference_export import export_references
        tab = self.tab_widget.currentIndex()
        if tab not in range(3):
            return
        table = self.tables[tab]
        export_references(self, mode, tab, selected_rows(table) or table.model()._data)

    def _show_add_paper_dialog(self):
        """显示添加论文对话框"""
        if self._scan_in_progress():
            return
        if not self.db:
            QMessageBox.warning(self, "警告", "请先打开或创建数据库")
            return
        
        from ui.add_paper_dialog import AddPaperDialog
        dialog = AddPaperDialog(self, db=self.db, root_dir=self.root_dir)
        dialog.paper_added.connect(self._on_paper_added)
        dialog.exec()
    
    def _on_paper_added(self, paper_data):
        """论文添加成功回调"""
        self.refresh_table()
        self.statusBar().showMessage(f"已添加论文: {paper_data.get('title', '')[:50]}...")
    
    def _show_preferences(self):
        if self.scan_thread is not None:
            self.statusBar().showMessage("请先停止当前导入或等待完成，再更改识别设置。")
            return
        dialog = PreferencesDialog(self)
        dialog.exec()
    
    def _show_literature_settings(self):
        dialog = LiteratureSettingsDialog(self)
        dialog.exec()
    
    def _show_proxy_settings(self):
        dialog = ProxySettingsDialog(self)
        dialog.exec()
    
    def _toggle_dark_mode(self):
        from ui.theme import get_theme
        is_dark = self.dark_mode_action.isChecked()
        if not _save_preferences(self, {"dark_mode": is_dark}):
            self.dark_mode_action.setChecked(not is_dark)
            return
        QApplication.instance().setStyleSheet(get_theme(is_dark))
    
    def _load_theme_setting(self):
        settings = read_preferences()
        is_dark = bool(settings.get('dark_mode', True))
        self.dark_mode_action.setChecked(is_dark)
        from ui.theme import get_theme
        QApplication.instance().setStyleSheet(get_theme(is_dark))
    
    def _show_context_menu(self, pos, item_type):
        """显示右键菜单"""
        if item_type == 'paper':
            table_view = self.paper_table_view
            model = self.paper_model
        elif item_type == 'patent':
            table_view = self.patent_table_view
            model = self.patent_model
        else:
            table_view = self.software_table_view
            model = self.software_model
        
        index = table_view.indexAt(pos)
        if not index.isValid():
            return
        
        record = model._data[index.row()]
        if not table_view.selectionModel().isRowSelected(index.row()):
            table_view.selectRow(index.row())
            current = self._editor(self.tab_widget.currentIndex())[1]
            if current and current["id"] != record["id"]:
                return  # 用户保留了另一条记录的草稿
        menu = QMenu(self)
        menu.addAction("打开文件", lambda: self._open_attachment(record))
        menu.addAction("打开所在文件夹", lambda: self._open_attachment(record, folder=True))
        menu.addAction("快速预览", lambda: self._preview(row=index.row()))
        if self.ideas_page:
            menu.addAction("关联附件到研究想法…", lambda: self._link_idea_materials(table_view))
        if self._favorite_pages and record.get("file_path"):
            path = self._get_abs_path(record["file_path"])
            if path:
                for kind, destination in (("files", path), ("folders", os.path.dirname(path))):
                    page = self._favorite_pages.get(kind)
                    if page:
                        menu.addAction("加入" + FAVORITE_LABELS[kind],
                                       lambda checked=False, p=page, value=destination: self._pin_path(p, value))
        menu.addSeparator()
        menu.addAction("取消星标" if all(r.get("starred") for r in selected_rows(table_view)) else "添加星标",
                       self._toggle_star)
        menu.addAction("复制标题", self._copy_titles)
        menu.addAction("复制引用 (GB/T 7714)", self._copy_selected_citation)
        if item_type == "paper":
            copies = menu.addMenu("更多复制")
            for label, mode in (("IEEE 引用", "ieee_copy"), ("BibTeX 条目", "bibtex_copy"),
                                (r"LaTeX \cite{}", "cite_copy"), ("DOI 链接", "doi_copy"),
                                ("PDF 文件", "pdf_copy")):
                copies.addAction(label, lambda checked=False, key=mode: self._export(key))
        menu.addAction("批量标签…", self._batch_tags)
        if self.project_page:
            projects = [p for p in self.project_page.projects.values() if p.tag and not p.archived]
            if projects:
                link = menu.addMenu("关联项目成果")
                for project in sorted(projects, key=lambda p: p.name.casefold()):
                    link.addAction(project.name.replace("&", "&&"),
                                   lambda checked=False, p=project: self._batch_tags(project=p))
        menu.addAction("成果清单…", self._report)
        if item_type == "paper":
            menu.addSeparator()
            menu.addAction("本人署名与通讯作者…", self._authorship)
            menu.addAction("检查出版信息更新…", self._check_publications)
            menu.addAction("管理 PDF 附件…", lambda: self._manage_paper_files(record["id"]))
            menu.addAction("添加 PDF 附件…", lambda: self._context_bind_pdf(table_view, model, paper=record))
            menu.addAction("重命名当前 PDF…", lambda: self._context_rename_pdf(table_view, model, paper=record))
            tags = menu.addMenu("快速添加标签")
            tags.addAction("新标签…", lambda: self._context_add_tag(table_view, model))
            for tag in self.db.get_all_tags()[:10]:
                action = tags.addAction(tag["name"].replace("&", "&&"))
                action.triggered.connect(lambda checked, t=tag: self._context_add_tag(table_view, model, t))
        menu.addSeparator()
        menu.addAction("删除", self._delete_selected_items)
        # 右键菜单运行在嵌套事件循环中。数据重置后不沿用旧行号。
        model.modelAboutToBeReset.connect(menu.close)
        try:
            menu.exec(table_view.viewport().mapToGlobal(pos))
        finally:
            menu.deleteLater()

    def _link_idea_materials(self, table):
        if not self.ideas_page:
            return
        paths = {}
        for row in selected_rows(table):
            raw = row.get("file_path")
            if not raw or raw.startswith(("//", "\\\\")) or "://" in raw:
                continue
            try:
                path = attachment_path(self.root_dir, raw)
                if path and path.is_file():
                    paths[str(path)] = None
            except (OSError, ValueError):
                continue
        if not paths:
            self.statusBar().showMessage("请先选择有可用本地附件的成果。", 4000)
        elif self.ideas_page.add_from_library(list(paths)):
            self._show_ideas()

    def _pin_path(self, page, path):
        self.tab_widget.setCurrentWidget(page)
        page.reset()
        page.add_paths([path])

    def _context_copy_title(self, table_view, model, item_type):
        titles = [(r.get("software_name") if item_type == "software" else None) or r.get("title")
                  for r in selected_rows(table_view)]
        if titles:
            QApplication.clipboard().setText("\n".join(t or "" for t in titles))
            self.statusBar().showMessage(f"已复制 {len(titles)} 项名称")

    def _context_copy_citation(self, table_view, model):
        self._copy_selected_citation()

    @Slot(object)
    def _manage_paper_files(self, paper_id):
        if not self.db or self._library_busy():
            return
        from ui.paper_files_dialog import PaperFilesDialog

        try:
            dialog = PaperFilesDialog(self.db, paper_id, self, keyword=self.search_edit.text())
        except Exception as exc:
            QMessageBox.warning(self, "无法打开 PDF 附件", str(exc))
            return
        dialog.exec()
        if dialog.changed:
            self.refresh_table()
        locate = dialog.locate_path
        dialog.deleteLater()
        if locate:
            self._show_library_maintenance(missing_path=locate)

    def _context_bind_pdf(self, table_view, model, *, paper=None):
        """右键添加 PDF 不再隐含替换。指定关联的替换操作位于附件管理器。"""
        if not self.db or self._library_busy():
            return
        from core.paper_files import list_paper_files
        from ui.paper_files_dialog import bind_file

        if paper is None:
            indexes = table_view.selectionModel().selectedRows()
            if len(indexes) != 1:
                return
            paper = model._data[indexes[0].row()]
        try:
            snapshot = list_paper_files(self.db, paper["id"])
        except Exception as exc:
            QMessageBox.warning(self, "无法读取 PDF 附件", str(exc))
            return
        path = bind_file(self, self.db, snapshot)
        if path:
            self.refresh_table()
            self.statusBar().showMessage(f"已添加 PDF 附件：{path}")

    def _context_rename_pdf(self, table_view, model, *, paper=None):
        """右键菜单始终操作用户实际点击的论文。"""
        if self._library_busy():
            return
        if paper is None:
            indexes = table_view.selectionModel().selectedRows()
            if len(indexes) != 1:
                return
            paper = model._data[indexes[0].row()]

        # 获取当前PDF路径
        rel_path = paper.get('file_path') or paper.get('rel_path')
        if not rel_path:
            QMessageBox.warning(self, "提示", "该论文没有关联的PDF文件")
            return
        
        abs_path = self._get_abs_path(rel_path)
        if not abs_path or not os.path.exists(abs_path):
            QMessageBox.warning(self, "错误", f"PDF文件不存在:\n{rel_path}")
            return
        
        # 获取当前文件名
        current_filename = os.path.basename(abs_path)
        current_name, ext = os.path.splitext(current_filename)
        
        # 弹出重命名对话框
        new_name, ok = QInputDialog.getText(
            self, "重命名PDF文件",
            "输入新的文件名（不含扩展名）:",
            text=current_name
        )
        
        if not ok or not new_name.strip():
            return
        
        new_name = new_name.strip()
        # 清理非法字符
        new_name = re.sub(r'[<>:"/\\|?*]', '_', new_name)
        new_filename = f"{new_name}{ext}"
        
        if new_filename == current_filename:
            return
        
        # 构建新路径
        dir_path = os.path.dirname(abs_path)
        new_abs_path = os.path.join(dir_path, new_filename)
        
        # 检查新文件名是否已存在
        if os.path.exists(new_abs_path):
            QMessageBox.warning(self, "错误", f"文件已存在:\n{new_filename}")
            return
        
        try:
            from core.scanner import library_path, registered_paths

            registered = registered_paths(self.db)
            new_rel_path = library_path(new_abs_path, self.root_dir, registered)
            if new_rel_path in registered:
                QMessageBox.warning(self, "无法重命名", "新路径已登记为其他附件，请换一个文件名。")
                return
            os.rename(abs_path, new_abs_path)
            try:
                self.db.update_pdf_path(rel_path, new_rel_path, new_filename)
            except Exception:
                os.rename(new_abs_path, abs_path)
                raise
            
            # 刷新表格
            self.refresh_table()
            
            self.statusBar().showMessage(f"已重命名: {new_filename}")
            
        except Exception as e:
            logger.error(f"Failed to rename PDF: {e}")
            QMessageBox.critical(self, "错误", f"重命名失败: {e}")
    
    def _refresh_paper_tags(self):
        self.refresh_table()
        self.detail_panel.refresh_tags()

    def _context_add_tag(self, table_view, model, tag=None):
        from db.batch_tags import apply_tags, prepare_tags
        records = selected_rows(table_view)
        if not records or self._library_busy():
            return
        panel = self.detail_panel
        if (panel.current_paper and panel.tag_edit.text() != panel._baseline["tags"]
                and any(r["id"] == panel.current_paper["id"] for r in records)):
            self.statusBar().showMessage("标签有未保存的修改，请先保存或撤销。")
            return
        try:
            selection = prepare_tags(self.db, 0, records)
            if tag is None:
                name, ok = QInputDialog.getText(self, "添加标签", "输入标签名称")
                if not ok or not name.strip():
                    return
                name = name.strip()
            else:
                name = tag["name"]
                if selection.tags.get(name) != tag["id"]:
                    raise ValueError("标签已变化，请重新选择。")
            if {r["id"] for r in selected_rows(table_view)} != selection.records.keys():
                raise ValueError("选中范围已变化，请重新选择。")
            changed, backup = apply_tags(self.db, selection, [name])
        except (ValueError, OSError, sqlite3.Error) as exc:
            QMessageBox.warning(self, "未添加标签", str(exc))
            return
        self._refresh_paper_tags()
        note = f"  ·  备份 {backup.name}" if backup else ""
        self.statusBar().showMessage(f"已更新 {len(changed)} 项标签" + note)

    def _show_journal_impact_factors(self):
        dialog = JournalImpactDialog(self)
        dialog.exec()
    
    def _show_paper_detail_view(self):
        """显示论文详情对话框"""
        if not self.db:
            QMessageBox.warning(self, "警告", "请先打开数据库")
            return
        
        papers = self.paper_model._data
        if not papers:
            QMessageBox.information(self, "提示", "没有论文数据")
            return
        
        dialog = PaperDetailViewDialog(self.db, papers, self.root_dir, self)
        dialog.exec()
        
        # 刷新表格以显示更新后的数据
        self.refresh_table()
    
    def _show_yearly_stats(self):
        dialog = YearlyStatsDialog(self)
        dialog.exec()
    
    def _show_journal_distribution(self):
        dialog = JournalDistributionDialog(self)
        dialog.exec()
    
    def _show_type_distribution(self):
        self.refresh_patents()
        self.refresh_softwares()
        dialog = TypeDistributionDialog(self)
        dialog.exec()
    
    def _show_fulltext_search(self):
        dialog = FulltextSearchDialog(self.db, self.root_dir, self)
        dialog.exec()
    
    def _build_fulltext_index(self):
        from ui.index_worker import IndexDialog

        if not self.db or self._library_busy():
            return
        self.index_dialog = IndexDialog(self.db, self.root_dir, self)
        try:
            self.index_dialog.run()
        finally:
            self.index_dialog.deleteLater()
            self.index_dialog = None


class _ConfigurationDialog(QDialog):
    """仅跟踪需要一起校验、一起保存的配置，立即生效的选项不参与比较。"""

    def _add_config_actions(self, layout, notice, fields):
        self._saved_config = self._configuration()
        self.config_notice = QLabel(notice)
        self.config_notice.setWordWrap(True)
        self.save_btn = QPushButton("保存配置")
        self.save_btn.clicked.connect(self._save_settings)
        self.cancel_btn = QPushButton("关闭")
        self.cancel_btn.setAutoDefault(False)
        # 用户明确选择“放弃更改”时直接关闭，不再二次确认。
        self.cancel_btn.clicked.connect(lambda: self.done(QDialog.Rejected))

        actions = QHBoxLayout()
        actions.addWidget(self.config_notice, 1)
        actions.addStretch()
        actions.addWidget(self.save_btn)
        actions.addWidget(self.cancel_btn)
        layout.addLayout(actions)
        for field in fields:
            signal = field.currentIndexChanged if isinstance(field, QComboBox) else field.textChanged
            signal.connect(self._update_config_actions)
        self._update_config_actions()

    def _update_config_actions(self):
        changed = self._configuration() != self._saved_config
        self.config_notice.setVisible(changed)
        self.save_btn.setVisible(changed)
        self.cancel_btn.setText("放弃更改" if changed else "关闭")

    def reject(self):
        # Esc 和标题栏关闭都经过此处。关闭按钮则已明确显示执行的操作。
        if self._configuration() != self._saved_config:
            action = QMessageBox.question(
                self, "保存配置", self.config_notice.text() + "关闭前要保存吗？",
                QMessageBox.Save | QMessageBox.Discard | QMessageBox.Cancel, QMessageBox.Cancel,
            )
            if action == QMessageBox.Save:
                self._save_settings()
                return
            if action != QMessageBox.Discard:
                return
        super().reject()


class PreferencesDialog(_ConfigurationDialog):
    ocr_tested = Signal(bool, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("扫描设置")
        self.ocr_tested.connect(self._ocr_test_result, Qt.QueuedConnection)
        self._setup_ui()
        self._load_settings()
        fields = (
            self.ocr_mode_combo, self.data_dir, self.ocr_model_combo, self.ocr_url_edit, self.ocr_key_edit,
            self.parse_method_combo, self.api_url_edit, self.model_name, self.api_key_edit,
        )
        for field in fields:
            signal = field.currentIndexChanged if isinstance(field, QComboBox) else field.textChanged
            signal.connect(self._refresh_import_services)
        self._add_config_actions(self.layout(), "识别配置尚未保存。", fields)
        self.smart_import.toggled.connect(self._refresh_import_services)
        for option in (self.smart_import, self.import_ocr, self.import_model, self.import_index):
            option.toggled.connect(self._update_config_actions)
    
    def _setup_ui(self):
        outer = QVBoxLayout(self)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.NoFrame)
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setSpacing(8)
        layout.setContentsMargins(0, 0, 0, 0)
        scroll.setWidget(content)
        # setWidget 会强制用系统窗口色填充，覆盖应用自己选择的深浅主题。
        content.setAutoFillBackground(False)
        outer.addWidget(scroll)
        layout.addWidget(self._import_settings())

        self.ocr_group = QGroupBox("OCR 文字识别")
        ocr_layout = self.ocr_layout = QFormLayout(self.ocr_group)
        # macOS 表单默认只给输入框建议宽度，长地址在宽窗口下也会被截断。
        ocr_layout.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)
        ocr_layout.setSpacing(6)
        self.ocr_mode_combo = QComboBox()
        self.ocr_mode_combo.addItem("本地 OCR（无需密钥）", "local")
        self.ocr_mode_combo.addItem("在线 PaddleOCR", "cloud")
        ocr_layout.addRow("手动识别方式", self.ocr_mode_combo)
        self.ocr_hint = QLabel()
        self.ocr_hint.setWordWrap(True)
        ocr_layout.addRow(self.ocr_hint)

        self.data_dir = QLineEdit()
        self.data_dir.setPlaceholderText("可选，留空使用内置中英文语言包")
        self.data_dir.setClearButtonEnabled(True)
        self.data_dir.setToolTip("选择包含 chi_sim.traineddata 和 eng.traineddata 的文件夹")
        self.data_dir_row = QHBoxLayout()
        self.data_dir_row.addWidget(self.data_dir)
        browse = QPushButton("选择…")
        browse.clicked.connect(self._select_ocr_directory)
        self.data_dir_row.addWidget(browse)
        ocr_layout.addRow("语言包目录", self.data_dir_row)

        from core.ocr import JOB_MODELS
        self.ocr_model_combo = QComboBox()
        for model in JOB_MODELS:
            self.ocr_model_combo.addItem(model, model)
        self.ocr_model_combo.setPlaceholderText("请选择 OCR 模型")
        ocr_layout.addRow("OCR 模型", self.ocr_model_combo)
        self.ocr_url_edit = QLineEdit()
        ocr_layout.addRow("API_URL", self.ocr_url_edit)
        
        self.ocr_key_edit = QLineEdit()
        self.ocr_key_edit.setEchoMode(QLineEdit.Password)
        ocr_layout.addRow("TOKEN", self.ocr_key_edit)

        self.ocr_defaults = ()
        self.ocr_drafts = {}
        self.ocr_mode_combo.currentIndexChanged.connect(self._show_ocr_mode)
        self.ocr_url_edit.textChanged.connect(self._show_ocr_mode)
        self.ocr_url_edit.editingFinished.connect(self._normalize_job_url)
        # 手工改地址时不要将原服务的密钥发给新主机。
        self.ocr_url_edit.textEdited.connect(self.ocr_key_edit.clear)
        self.ocr_test_btn = QPushButton("测试 OCR")
        self.ocr_test_btn.clicked.connect(self._test_ocr)
        self.ocr_examples_btn = QPushButton("获取令牌 ↗")
        self.ocr_examples_btn.clicked.connect(self._open_paddle_examples)
        self.ocr_switch_btn = QPushButton()
        self.ocr_switch_btn.clicked.connect(self._switch_ocr_api)
        ocr_actions = QHBoxLayout()
        ocr_actions.addWidget(self.ocr_test_btn)
        ocr_actions.addWidget(self.ocr_examples_btn)
        ocr_actions.addWidget(self.ocr_switch_btn)
        ocr_actions.addStretch()
        ocr_layout.addRow("", ocr_actions)
        layout.addWidget(self.ocr_group)
        
        llm_group = QGroupBox("大模型解析")
        llm_layout = QVBoxLayout()
        llm_layout.setSpacing(6)
        
        method_row = QHBoxLayout()
        method_row.addWidget(QLabel("解析方式:"))
        self.parse_method_combo = QComboBox()
        self.parse_method_combo.addItems(["程序解析", "大模型解析"])
        self.parse_method_combo.currentIndexChanged.connect(self._on_method_changed)
        method_row.addWidget(self.parse_method_combo)
        method_row.addStretch()
        llm_layout.addLayout(method_row)
        
        self.llm_settings = QWidget()
        llm_form = QFormLayout()
        llm_form.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)
        llm_form.setSpacing(6)
        model_hint = QLabel("可在“工具”中核对论文题录，或在专利详情中核对 OCR 文字。"
                            "如需导入时自动调用，请在上方勾选大模型。")
        model_hint.setWordWrap(True)
        llm_form.addRow(model_hint)
        
        self.api_url_edit = QLineEdit()
        from core.model_review import DEFAULT_MODEL, DEFAULT_URL
        self.api_url_edit.setPlaceholderText(DEFAULT_URL)
        self.model_name = QLineEdit()
        self.model_name.setPlaceholderText(DEFAULT_MODEL)
        llm_form.addRow("模型名称", self.model_name)
        llm_form.addRow("API URL:", self.api_url_edit)
        
        self.api_key_edit = QLineEdit()
        self.api_key_edit.setPlaceholderText("sk-...")
        self.api_key_edit.setEchoMode(QLineEdit.Password)
        llm_form.addRow("API Key:", self.api_key_edit)
        
        self.test_btn = QPushButton("测试")
        self.test_btn.setFixedWidth(60)
        self.test_btn.clicked.connect(self._test_api)
        llm_form.addRow("", self.test_btn)
        
        self.llm_settings.setLayout(llm_form)
        llm_layout.addWidget(self.llm_settings)
        
        llm_group.setLayout(llm_layout)
        layout.addWidget(llm_group)
        
        # 扫描排除文件夹设置
        exclude_group = QGroupBox("扫描排除文件夹")
        exclude_layout = QVBoxLayout()
        exclude_layout.setSpacing(4)
        self.exclude_notice = QLabel("添加或移除后立即保存，下次扫描生效。")
        self.exclude_notice.setWordWrap(True)
        exclude_layout.addWidget(self.exclude_notice)
        
        self.exclude_list = QListWidget()
        self.exclude_list.setMaximumHeight(60)
        self.exclude_list.setSelectionMode(QListWidget.SingleSelection)
        exclude_layout.addWidget(self.exclude_list)
        
        exclude_btn_layout = QHBoxLayout()
        self.add_exclude_btn = QPushButton("添加")
        self.add_exclude_btn.setFixedWidth(60)
        self.add_exclude_btn.clicked.connect(self._add_exclude_folder)
        exclude_btn_layout.addWidget(self.add_exclude_btn)
        
        self.remove_exclude_btn = QPushButton("移除")
        self.remove_exclude_btn.setFixedWidth(60)
        self.remove_exclude_btn.setEnabled(False)
        self.exclude_list.currentRowChanged.connect(lambda row: self.remove_exclude_btn.setEnabled(row >= 0))
        self.remove_exclude_btn.clicked.connect(self._remove_exclude_folder)
        exclude_btn_layout.addWidget(self.remove_exclude_btn)
        
        exclude_btn_layout.addStretch()
        exclude_layout.addLayout(exclude_btn_layout)
        
        exclude_group.setLayout(exclude_layout)
        layout.addWidget(exclude_group)
        layout.addStretch()
        
        area = self.screen().availableGeometry()
        self.setMinimumWidth(min(480, area.width() - 32))
        self.resize(min(640, area.width() - 32), min(680, area.height() - 64))
        self._on_method_changed(0)

    def _import_settings(self):
        from PySide6.QtWidgets import QCheckBox
        from core.model_review import LIMIT

        group = QGroupBox("导入时智能识别")
        form = QFormLayout(group)
        form.setFieldGrowthPolicy(QFormLayout.ExpandingFieldsGrow)
        form.setSpacing(6)
        self.smart_import = QCheckBox("扫描或拖入新论文、专利时自动纠错，只提示疑点")
        form.addRow(self.smart_import)
        self.import_ocr = QCheckBox("PaddleOCR · 发送首页图片")
        self.import_model = QCheckBox("大模型 · 发送首页或 OCR 文字")
        self.ocr_target, self.model_target = QLabel(), QLabel()
        for option, target in ((self.import_ocr, self.ocr_target), (self.import_model, self.model_target)):
            target.setTextFormat(Qt.PlainText)
            target.setWordWrap(True)
            form.addRow(option, target)
        self.import_index = QCheckBox("用 DOI 补查 Crossref / OpenAlex（仅发送 DOI）")
        form.addRow(self.import_index)
        notice = QLabel("优先在本机识别，原有扫描的题录检索范围不变。勾选服务并保存后，导入时会按需自动发送，"
                        f"取消勾选可关闭。图片或文字（最多 {LIMIT} 字符）可能含姓名、邮箱和摘要，服务可能收费。")
        notice.setWordWrap(True)
        form.addRow(notice)
        self._import_targets = {}
        return group

    @Slot()
    def _refresh_import_services(self):
        """自动发送的授权绑定到当前完整地址。切换服务、关闭或清空配置后须重新勾选。"""
        from urllib.parse import urlsplit
        from core.import_services import target_id
        from core.model_review import configuration
        from core.ocr import cloud_config_error

        enabled = self.smart_import.isChecked()
        self.import_index.setEnabled(enabled)
        if not enabled:
            self.import_index.setChecked(False)
        ocr = self._cloud_settings()
        ocr_ready = self.ocr_mode_combo.currentData() == "cloud" and not cloud_config_error(*ocr)
        model = configuration({
            "use_llm": self.parse_method_combo.currentIndex() == 1, "api_url": self.api_url_edit.text(),
            "api_key": self.api_key_edit.text(), "llm_model": self.model_name.text().strip(),
        })
        for key, option, label, url, missing in (
            ("ocr", self.import_ocr, self.ocr_target, ocr[0] if ocr_ready else "", "请先配置在线 PaddleOCR"),
            ("model", self.import_model, self.model_target, model["api_url"] if model else "", "请先配置大模型"),
        ):
            identity = target_id(url) if enabled and url else ""
            if not identity or self._import_targets.get(key) != identity:
                option.setChecked(False)
            self._import_targets[key] = identity
            option.setEnabled(bool(identity))
            label.setText(urlsplit(url).netloc if url else missing)
            option.setAccessibleDescription(label.text())

    def _select_ocr_directory(self):
        path = QFileDialog.getExistingDirectory(self, "选择中英文语言包目录", self.data_dir.text())
        if path:
            self.data_dir.setText(path)

    def _open_paddle_examples(self):
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices
        QDesktopServices.openUrl(QUrl("https://aistudio.baidu.com/paddleocr/task"))

    def _normalize_job_url(self):
        from core.ocr import JOB_URL, is_job_url

        if is_job_url(self.ocr_url_edit.text().strip()):
            self.ocr_url_edit.setText(JOB_URL)
            self.ocr_url_edit.setCursorPosition(0)

    def _switch_ocr_api(self):
        from core.ocr import JOB_URL

        # 两个服务的草稿彼此隔离。只保存用户最后选中的配置。
        jobs = len(self._cloud_settings()) == 3
        self.ocr_drafts[jobs] = (self.ocr_url_edit.text(), self.ocr_key_edit.text(), self.ocr_defaults)
        url, key, self.ocr_defaults = self.ocr_drafts.get(not jobs, ("" if jobs else JOB_URL, "", ()))
        self.ocr_key_edit.setText(key)
        self.ocr_url_edit.setText(url)
        self.ocr_url_edit.setCursorPosition(0)
        self._show_ocr_mode()
        self._refresh_import_services()
        self._update_config_actions()

    def _show_ocr_mode(self):
        from core.ocr import JOB_URL

        cloud = self.ocr_mode_combo.currentData() == "cloud"
        jobs = len(self._cloud_settings()) == 3
        self.ocr_layout.setRowVisible(self.data_dir_row, not cloud)
        self.ocr_layout.setRowVisible(self.ocr_model_combo, cloud and jobs)
        self.ocr_layout.setRowVisible(self.ocr_url_edit, cloud)
        self.ocr_layout.labelForField(self.ocr_url_edit).setText("JOB_URL" if jobs else "API_URL")
        self.ocr_url_edit.setReadOnly(self.ocr_url_edit.text() == JOB_URL)
        self.ocr_layout.setRowVisible(self.ocr_key_edit, cloud)
        if self.ocr_defaults and not self.ocr_url_edit.text():
            self.ocr_url_edit.setPlaceholderText("留空沿用 config.py 中的地址和密钥")
            self.ocr_key_edit.setPlaceholderText("已在 config.py 中配置")
        else:
            self.ocr_url_edit.setPlaceholderText("复制完整 API_URL，结尾为 /ocr 或 /layout-parsing")
            self.ocr_key_edit.setPlaceholderText(
                "AI Studio TOKEN，无需输入 bearer 前缀" if jobs else "与该地址配套的 TOKEN，无需输入 token 前缀"
            )
        self.ocr_examples_btn.setVisible(cloud)
        self.ocr_switch_btn.setVisible(cloud)
        self.ocr_switch_btn.setText("改用同步接口" if jobs else "改用百度异步接口")
        if not cloud:
            self.ocr_hint.setText("在本机识别中文和英文，OCR 不上传页面。自动导入扫描件也会使用本地 OCR。")
            return
        hint = ("复杂版面可选 PaddleOCR-VL，证书文字可选 PP-OCRv6，分栏文档可选 PP-StructureV3。"
                if jobs else "同步接口的模型由服务端指定。点击“改用百度异步接口”可选模型。")
        self.ocr_hint.setText(
            hint + "\n测试只发送示例图。手动识别需确认发送首页。导入时自动发送需在上方单独勾选。"
        )
    
    def _on_method_changed(self, index):
        self.llm_settings.setVisible(index == 1)

    def _exclusions(self):
        return [self.exclude_list.item(i).text() for i in range(self.exclude_list.count())]

    def _save_exclusions(self, names):
        # 写入失败时列表和当前选择都保持不变。独立保存，不带上正在输入的密钥。
        if not _save_preferences(self, {"excluded_folders": names}):
            self.exclude_notice.setText("保存失败，排除列表保持不变。")
            return False
        self._saved_exclusions = names
        self.exclude_notice.setText("排除列表已保存，下次扫描生效。")
        return True
    
    def _add_exclude_folder(self):
        """添加排除文件夹"""
        folder, ok = QInputDialog.getText(
            self, "添加排除文件夹", "请输入相对于根目录的文件夹路径，例如 archive 或 backup/old。"
        )
        if ok and folder.strip():
            folder = folder.strip().replace('\\', '/')
            names = self._exclusions()
            if folder in names:
                self.exclude_list.setCurrentRow(names.index(folder))
                return
            if self._save_exclusions([*names, folder]):
                self.exclude_list.addItem(folder)
                self.exclude_list.setCurrentRow(len(names))
    
    def _remove_exclude_folder(self):
        """从扫描排除列表中移除选中项。"""
        current_row = self.exclude_list.currentRow()
        if current_row >= 0:
            names = self._exclusions()
            del names[current_row]
            if self._save_exclusions(names):
                self.exclude_list.takeItem(current_row)
    
    def _load_settings(self):
        from core.ocr import JOB_URL, get_cloud_config, ocr_mode

        settings = read_preferences()

        engines = settings.get("ocr_engines")
        self.engines = engines if isinstance(engines, dict) else {}
        cloud = self.engines.get("current")
        local = self.engines.get("tesseract")
        if isinstance(cloud, dict):
            if isinstance(cloud.get("url"), str):
                self.ocr_url_edit.setText(cloud["url"])
            if isinstance(cloud.get("key"), str):
                self.ocr_key_edit.setText(cloud["key"])
        if isinstance(local, dict) and isinstance(local.get("data_dir"), str):
            self.data_dir.setText(local["data_dir"])
        if not (self.ocr_url_edit.text() or self.ocr_key_edit.text()):
            # 旧版可能只在 config.py 中配置过。避免将其中的密钥复制到 preferences.json。
            defaults = get_cloud_config()[:2]
            if all(defaults):
                self.ocr_defaults = defaults
            else:
                self.ocr_url_edit.setText(JOB_URL)
        self._normalize_job_url()
        if len(self._cloud_settings()) == 3 and isinstance(cloud, dict) and cloud.get("model") is not None:
            self.ocr_model_combo.setCurrentIndex(self.ocr_model_combo.findData(cloud["model"]))
        self.ocr_mode_combo.setCurrentIndex(1 if ocr_mode() == "cloud" else 0)
        self._show_ocr_mode()
        
        self.parse_method_combo.setCurrentIndex(1 if settings.get('use_llm', False) else 0)
        from core.model_review import DEFAULT_MODEL, DEFAULT_URL
        self.api_url_edit.setText(settings.get('api_url') or DEFAULT_URL)
        self.model_name.setText(settings.get('llm_model') or DEFAULT_MODEL)
        self.api_key_edit.setText(settings.get('api_key', ''))
        
        # 加载排除文件夹列表
        self.exclude_list.clear()
        excluded_folders = settings.get('excluded_folders', [])
        if isinstance(excluded_folders, list):
            self.exclude_list.addItems([name for name in excluded_folders if isinstance(name, str)])
        self._saved_exclusions = self._exclusions()
        
        self._on_method_changed(self.parse_method_combo.currentIndex())
        saved = settings.get("smart_import")
        saved = saved if isinstance(saved, dict) else {}
        self.smart_import.setChecked(saved.get("enabled", True) is True)
        self._refresh_import_services()
        self.import_index.setChecked(self.smart_import.isChecked() and saved.get("index") is True)
        for key, option in (("ocr", self.import_ocr), ("model", self.import_model)):
            option.setChecked(bool(self._import_targets[key]) and self._import_targets[key] == saved.get(key))
    
    def _test_api(self):
        import requests
        
        api_url = self.api_url_edit.text().strip()
        api_key = self.api_key_edit.text().strip()
        
        from core.model_review import configuration
        config = configuration(dict(use_llm=True, api_url=api_url, api_key=api_key,
                                    llm_model=self.model_name.text().strip()))
        if not config or not api_url:
            QMessageBox.warning(self, "警告", "请填写有效的 HTTPS 服务地址和 Key")
            return
        
        test_prompt = "Hello"
        
        headers = {
            "Content-Type": "application/json",
            "Authorization": f"Bearer {api_key}"
        }
        data = {
            "model": config["llm_model"],
            "messages": [{"role": "user", "content": test_prompt}],
            "max_tokens": 10
        }
        
        try:
            from core.proxy import get_proxies
            proxies = get_proxies()
            response = requests.post(api_url, headers=headers, json=data, timeout=30, proxies=proxies,
                                     allow_redirects=False)
            if response.status_code == 200:
                QMessageBox.information(self, "成功", "大模型服务连接成功。")
            else:
                QMessageBox.critical(self, "错误", f"大模型服务返回 HTTP {response.status_code}，请核对配置。")
        except Exception:
            QMessageBox.critical(self, "错误", "无法连接大模型服务，请核对配置和网络。")

    def _cloud_settings(self):
        from core.ocr import JOB_URL, is_job_url

        url = self.ocr_url_edit.text().strip()
        key = self.ocr_key_edit.text().strip()
        if not url and not key and self.ocr_defaults:
            url, key = self.ocr_defaults
        if is_job_url(url):
            return JOB_URL, key, self.ocr_model_combo.currentData() or ""
        return url, key

    def _test_ocr(self):
        from PySide6.QtCore import QThreadPool
        from core.ocr import cloud_config_error, safe_test_failure

        cloud = self.ocr_mode_combo.currentData() == "cloud"
        config = self._cloud_settings() if cloud else ()
        preferred = self.data_dir.text().strip()
        error = cloud_config_error(*config) if cloud else ""
        if error:
            QMessageBox.warning(self, "无法测试", error)
            return

        def test():
            message = ""
            try:
                if cloud:
                    import fitz
                    from core.ocr import cloud_ocr

                    # 只用生成的测试图走真实接口，避免发送用户的附件或回显响应内容。
                    with fitz.open() as doc:
                        page = doc.new_page(width=300, height=100)
                        page.insert_text((28, 60), "BioManager OCR", fontsize=24)
                        image = page.get_pixmap(dpi=144).tobytes("png")
                    text = cloud_ocr(image, *config).strip()
                    ok = bool(text) and not text.startswith("[OCR ")
                    if ok and len(config) == 3:
                        message = f"{config[2]} 已完成异步任务并返回示例图文字。"
                    elif not ok:
                        message = safe_test_failure(text)
                else:
                    from core.local_ocr import find_tessdata, test_engine

                    directory = find_tessdata(preferred)
                    ok = bool(directory and test_engine(directory))
            except Exception:
                ok = False
            try:
                self.ocr_tested.emit(ok, message)
            except RuntimeError:
                pass  # 关闭主窗口后 Qt 可能已经销毁了对话框。

        self.ocr_group.setEnabled(False)
        self.ocr_test_btn.setText("等待任务…" if len(config) == 3 else "测试中…")
        QThreadPool.globalInstance().start(test)

    @Slot(bool, str)
    def _ocr_test_result(self, ok, reason):
        self.ocr_group.setEnabled(True)
        self.ocr_test_btn.setText("测试 OCR")
        if not self.isVisible():
            return
        cloud = self.ocr_mode_combo.currentData() == "cloud"
        if ok:
            message = "在线 OCR 已识别示例图片。" if cloud else "本地 OCR 测试通过，可离线识别中英文。"
            QMessageBox.information(self, "测试通过", reason or message)
        elif cloud:
            QMessageBox.warning(self, "在线测试失败", reason or "请检查服务地址、TOKEN 和网络连接。")
        else:
            QMessageBox.warning(self, "本地测试失败", "请检查语言包目录，或清空目录后使用内置语言包。")

    def _configuration(self):
        engines = dict(self.engines)
        engines["mode"] = self.ocr_mode_combo.currentData()
        for name, fields in (
            ("current", {"url": self.ocr_url_edit.text().strip(), "key": self.ocr_key_edit.text().strip()}),
            ("tesseract", {"data_dir": self.data_dir.text().strip()}),
        ):
            previous = engines.get(name)
            engines[name] = {**(previous if isinstance(previous, dict) else {}), **fields}
        config = self._cloud_settings()
        if len(config) == 3 and config[2]:
            engines["current"]["model"] = config[2]
        return {
            'ocr_engines': engines,
            'smart_import': {
                'enabled': self.smart_import.isChecked(),
                'index': self.import_index.isChecked(),
                'ocr': self._import_targets['ocr'] if self.import_ocr.isChecked() else '',
                'model': self._import_targets['model'] if self.import_model.isChecked() else '',
            },
            'use_llm': self.parse_method_combo.currentIndex() == 1,
            'llm_model': self.model_name.text().strip(),
            'api_url': self.api_url_edit.text().strip(),
            'api_key': self.api_key_edit.text().strip(),
        }

    def _save_settings(self):
        self._normalize_job_url()
        settings = self._configuration()
        if settings["ocr_engines"]["mode"] == "cloud":
            from core.ocr import cloud_config_error
            error = cloud_config_error(*self._cloud_settings())
            if error:
                QMessageBox.warning(self, "设置未保存", error)
                return
        # 兼容直接填充列表的调用方。正常按钮已单独保存，不覆盖其他窗口的排除设置。
        if self._exclusions() != self._saved_exclusions:
            settings["excluded_folders"] = self._exclusions()
        if not _save_preferences(self, settings):
            return
        self._saved_config = self._configuration()
        self.accept()


class LiteratureSettingsDialog(QDialog):
    """文献设置对话框"""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("文献设置")
        self.setMinimumWidth(min(400, self.screen().availableGeometry().width() - 32))
        self._setup_ui()
        self._load_settings()
        self.bibkey_mode_combo.currentIndexChanged.connect(self._save_settings)
    
    def _setup_ui(self):
        layout = QVBoxLayout()
        layout.setSpacing(15)
        
        # BibKey生成模式设置
        bibkey_group = QGroupBox("BibKey 生成设置")
        bibkey_layout = QFormLayout()
        bibkey_layout.setSpacing(10)
        
        self.bibkey_mode_combo = QComboBox()
        self.bibkey_mode_combo.addItem("简短（作者、年份）", "short")
        self.bibkey_mode_combo.addItem("中等（作者、年份、首个关键词）", "medium")
        self.bibkey_mode_combo.addItem("完整（作者、年份、前三个关键词）", "long")
        bibkey_layout.addRow("生成模式", self.bibkey_mode_combo)
        
        bibkey_group.setLayout(bibkey_layout)
        layout.addWidget(bibkey_group)
        
        btn_layout = QHBoxLayout()
        self.bibkey_status = QLabel("更改后自动保存。")
        self.bibkey_status.setWordWrap(True)
        btn_layout.addWidget(self.bibkey_status, 1)
        self.close_btn = QPushButton("关闭")
        self.close_btn.clicked.connect(self.accept)
        btn_layout.addWidget(self.close_btn)
        
        layout.addLayout(btn_layout)
        self.setLayout(layout)
    
    def _load_settings(self):
        settings = read_preferences()
        bibkey_mode = settings.get('bibkey_mode', 'medium')
        idx = self.bibkey_mode_combo.findData(bibkey_mode)
        self._saved_mode_index = idx if idx >= 0 else self.bibkey_mode_combo.findData("medium")
        with QSignalBlocker(self.bibkey_mode_combo):
            self.bibkey_mode_combo.setCurrentIndex(self._saved_mode_index)
    
    def _save_settings(self):
        bibkey_mode = self.bibkey_mode_combo.currentData()
        if not _save_preferences(self, {"bibkey_mode": bibkey_mode}):
            with QSignalBlocker(self.bibkey_mode_combo):
                self.bibkey_mode_combo.setCurrentIndex(self._saved_mode_index)
            self.bibkey_status.setText("未保存，已恢复原选项。")
            return
        
        # 应用BibKey模式到全局
        from core.extractor import set_bibkey_mode
        set_bibkey_mode(bibkey_mode)
        self._saved_mode_index = self.bibkey_mode_combo.currentIndex()
        self.bibkey_status.setText("已保存。")


class ProxySettingsDialog(_ConfigurationDialog):
    """代理设置对话框"""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("代理设置")
        self.setMinimumWidth(min(400, self.screen().availableGeometry().width() - 32))
        self._setup_ui()
        self._load_settings()
        self._add_config_actions(self.layout(), "代理配置尚未保存。", (
            self.proxy_enabled, self.proxy_host_edit, self.proxy_port_edit, self.proxy_type_combo,
        ))
    
    def _setup_ui(self):
        layout = QVBoxLayout()
        layout.setSpacing(15)
        
        # 代理模式选择
        mode_layout = QHBoxLayout()
        mode_layout.addWidget(QLabel("代理模式:"))
        self.proxy_enabled = QComboBox()
        self.proxy_enabled.addItems(["不使用代理", "使用代理"])
        self.proxy_enabled.currentIndexChanged.connect(self._on_proxy_changed)
        mode_layout.addWidget(self.proxy_enabled)
        mode_layout.addStretch()
        layout.addLayout(mode_layout)
        
        # 代理详细设置
        self.proxy_settings = QGroupBox("代理配置")
        proxy_form = QFormLayout()
        proxy_form.setSpacing(10)
        
        self.proxy_host_edit = QLineEdit()
        self.proxy_host_edit.setPlaceholderText("127.0.0.1")
        proxy_form.addRow("代理地址:", self.proxy_host_edit)
        
        self.proxy_port_edit = QLineEdit()
        self.proxy_port_edit.setPlaceholderText("1080")
        self.proxy_port_edit.setFixedWidth(100)
        proxy_form.addRow("代理端口:", self.proxy_port_edit)
        
        self.proxy_type_combo = QComboBox()
        self.proxy_type_combo.addItems(["SOCKS5", "SOCKS4", "HTTP"])
        proxy_form.addRow("代理类型:", self.proxy_type_combo)
        
        self.proxy_test_btn = QPushButton("测试代理连接")
        self.proxy_test_btn.clicked.connect(self._test_proxy)
        proxy_form.addRow("", self.proxy_test_btn)
        
        self.proxy_settings.setLayout(proxy_form)
        layout.addWidget(self.proxy_settings)
        
        self.setLayout(layout)
    
    def _on_proxy_changed(self, index):
        self.proxy_settings.setEnabled(index == 1)
    
    def _load_settings(self):
        settings = read_preferences()
        self.proxy_enabled.setCurrentIndex(1 if settings.get('proxy_enabled', False) else 0)
        self.proxy_host_edit.setText(settings.get('proxy_host', '127.0.0.1'))
        self.proxy_port_edit.setText(str(settings.get('proxy_port', '1080')))
        proxy_type = settings.get('proxy_type', 'SOCKS5')
        idx = self.proxy_type_combo.findText(proxy_type)
        if idx >= 0:
            self.proxy_type_combo.setCurrentIndex(idx)
        self._on_proxy_changed(self.proxy_enabled.currentIndex())

    def _valid_port(self):
        port = self.proxy_port_edit.text().strip()
        if re.fullmatch(r"[0-9]{1,5}", port) and 1 <= int(port) <= 65535:
            return True
        QMessageBox.warning(self, "端口无效", "请输入 1 至 65535 之间的整数。")
        self.proxy_port_edit.setFocus()
        self.proxy_port_edit.selectAll()
        return False
    
    def _test_proxy(self):
        """测试代理连接"""
        import requests

        if not self._valid_port():
            return
        settings = self._configuration()
        url = f"{settings['proxy_type'].lower()}://{settings['proxy_host']}:{settings['proxy_port']}"
        proxies = {"http": url, "https": url}
        
        try:
            self.proxy_test_btn.setEnabled(False)
            self.proxy_test_btn.setText("测试中...")
            QApplication.processEvents()
            
            response = requests.get('https://httpbin.org/ip', proxies=proxies, timeout=10)
            if response.status_code == 200:
                ip_info = response.json()
                QMessageBox.information(self, "成功", f"代理连接成功！\n出口IP: {ip_info.get('origin', 'unknown')}")
            else:
                QMessageBox.warning(self, "警告", f"代理响应异常: {response.status_code}")
        except Exception as e:
            QMessageBox.critical(self, "错误", f"代理连接失败:\n{e}")
        finally:
            self.proxy_test_btn.setEnabled(True)
            self.proxy_test_btn.setText("测试代理连接")
    
    def _configuration(self):
        return {
            'proxy_enabled': self.proxy_enabled.currentIndex() == 1,
            'proxy_host': self.proxy_host_edit.text().strip() or '127.0.0.1',
            'proxy_port': self.proxy_port_edit.text().strip(),
            'proxy_type': self.proxy_type_combo.currentText()
        }

    def _save_settings(self):
        settings = self._configuration()
        if settings["proxy_enabled"] and not self._valid_port():
            return
        if not _save_preferences(self, settings):
            return
        
        # 应用代理设置到全局
        from core.proxy import apply_proxy_settings
        apply_proxy_settings(settings)
        self._saved_config = settings
        self.accept()


class JournalImpactDialog(QDialog):
    """期刊影响因子对话框"""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("期刊影响因子")
        self.setMinimumWidth(500)
        self.setMinimumHeight(400)
        self._setup_ui()
        self._load_data()
    
    def _setup_ui(self):
        layout = QVBoxLayout()
        layout.setSpacing(10)
        
        self.stats_label = QLabel("")
        self.stats_label.setStyleSheet("color: gray; font-size: 12px;")
        layout.addWidget(self.stats_label)
        
        self.table = QTableWidget()
        self.table.setColumnCount(3)
        self.table.setHorizontalHeaderLabels(["期刊名称", "影响因子", "文献数量"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.table.setAlternatingRowColors(True)
        layout.addWidget(self.table)
        
        btn_layout = QHBoxLayout()
        btn_layout.addStretch()
        
        self.close_btn = QPushButton("关闭")
        self.close_btn.clicked.connect(self.accept)
        btn_layout.addWidget(self.close_btn)
        
        layout.addLayout(btn_layout)
        self.setLayout(layout)
    
    def _load_data(self):
        main_window = self.parent()
        if not main_window or not main_window.db:
            return
        
        try:
            papers = main_window.paper_model._data
            if not papers:
                self.stats_label.setText("没有文献数据")
                return
            
            journal_stats = {}
            for paper in papers:
                venue = (paper.get('venue') or '').strip()
                if venue:
                    if venue not in journal_stats:
                        journal_stats[venue] = {'count': 0, 'if_list': []}
                    journal_stats[venue]['count'] += 1
                    if paper.get('impact_factor'):
                        journal_stats[venue]['if_list'].append(paper['impact_factor'])
            
            sorted_journals = sorted(
                journal_stats.items(),
                key=lambda x: max(x[1]['if_list']) if x[1]['if_list'] else 0,
                reverse=True
            )
            
            self.table.setRowCount(len(sorted_journals))
            for row, (venue, stats) in enumerate(sorted_journals):
                self.table.setItem(row, 0, QTableWidgetItem(venue))
                if stats['if_list']:
                    max_if = max(stats['if_list'])
                    self.table.setItem(row, 1, QTableWidgetItem(f"{max_if:.2f}"))
                else:
                    self.table.setItem(row, 1, QTableWidgetItem("-"))
                self.table.setItem(row, 2, QTableWidgetItem(str(stats['count'])))
            
            total_journals = len(journal_stats)
            total_papers = len(papers)
            if_journals = sum(1 for v in journal_stats.values() if v['if_list'])
            self.stats_label.setText(f"共 {total_journals} 种期刊，{total_papers} 篇文献，其中 {if_journals} 种期刊有影响因子")
            
        except Exception as e:
            self.stats_label.setText(f"加载失败: {e}")


class YearlyStatsDialog(QDialog):
    """年度发文统计对话框"""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("年度发文统计")
        self.setMinimumWidth(600)
        self.setMinimumHeight(400)
        self._setup_ui()
        self._load_data()
    
    def _setup_ui(self):
        layout = QVBoxLayout()
        layout.setSpacing(10)
        
        self.stats_label = QLabel("")
        self.stats_label.setStyleSheet("color: gray; font-size: 12px;")
        layout.addWidget(self.stats_label)
        
        self.table = QTableWidget()
        self.table.setColumnCount(3)
        self.table.setHorizontalHeaderLabels(["年份", "论文数", "占比"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.Stretch)
        self.table.setAlternatingRowColors(True)
        layout.addWidget(self.table)
        
        btn_layout = QHBoxLayout()
        btn_layout.addStretch()
        
        self.export_btn = QPushButton("导出Markdown")
        self.export_btn.clicked.connect(self._export_markdown)
        btn_layout.addWidget(self.export_btn)
        
        self.close_btn = QPushButton("关闭")
        self.close_btn.clicked.connect(self.accept)
        btn_layout.addWidget(self.close_btn)
        
        layout.addLayout(btn_layout)
        self.setLayout(layout)
    
    def _load_data(self):
        main_window = self.parent()
        if not main_window or not main_window.db:
            return
        
        try:
            papers = main_window.paper_model._data
            if not papers:
                self.stats_label.setText("没有文献数据")
                return
            
            yearly_stats = {}
            for paper in papers:
                year = paper.get('year')
                if year:
                    if year not in yearly_stats:
                        yearly_stats[year] = 0
                    yearly_stats[year] += 1
            
            sorted_years = sorted(yearly_stats.items(), key=lambda x: x[0], reverse=True)
            total = sum(yearly_stats.values())
            
            self.table.setRowCount(len(sorted_years))
            for row, (year, count) in enumerate(sorted_years):
                self.table.setItem(row, 0, QTableWidgetItem(str(year)))
                self.table.setItem(row, 1, QTableWidgetItem(str(count)))
                percentage = count / total * 100 if total > 0 else 0
                self.table.setItem(row, 2, QTableWidgetItem(f"{percentage:.1f}%"))
            
            self.stats_label.setText(f"共 {total} 篇文献，涵盖 {len(sorted_years)} 个年份")
            self.yearly_data = sorted_years
            self.total = total
        
        except Exception as e:
            self.stats_label.setText(f"加载失败: {e}")
    
    def _export_markdown(self):
        if not hasattr(self, 'yearly_data'):
            return
        
        lines = ["# 年度发文统计\n", f"总计: {self.total} 篇文献\n\n", "| 年份 | 论文数 | 占比 |", "|-----|-------|-----|"]
        for year, count in self.yearly_data:
            percentage = count / self.total * 100 if self.total > 0 else 0
            lines.append(f"| {year} | {count} | {percentage:.1f}% |")
        
        content = "\n".join(lines)
        path, _ = QFileDialog.getSaveFileName(self, "保存Markdown", "yearly_stats.md", "Markdown Files (*.md)")
        if path:
            with open(path, 'w', encoding='utf-8') as f:
                f.write(content)
            QMessageBox.information(self, "完成", "Markdown 已导出")


class JournalDistributionDialog(QDialog):
    """期刊分布统计对话框"""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("期刊分布统计")
        self.setMinimumWidth(600)
        self.setMinimumHeight(400)
        self._setup_ui()
        self._load_data()
    
    def _setup_ui(self):
        layout = QVBoxLayout()
        layout.setSpacing(10)
        
        self.stats_label = QLabel("")
        self.stats_label.setStyleSheet("color: gray; font-size: 12px;")
        layout.addWidget(self.stats_label)
        
        self.table = QTableWidget()
        self.table.setColumnCount(4)
        self.table.setHorizontalHeaderLabels(["期刊名称", "论文数", "占比", "平均IF"])
        self.table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self.table.setAlternatingRowColors(True)
        layout.addWidget(self.table)
        
        btn_layout = QHBoxLayout()
        btn_layout.addStretch()
        
        self.export_btn = QPushButton("导出Markdown")
        self.export_btn.clicked.connect(self._export_markdown)
        btn_layout.addWidget(self.export_btn)
        
        self.close_btn = QPushButton("关闭")
        self.close_btn.clicked.connect(self.accept)
        btn_layout.addWidget(self.close_btn)
        
        layout.addLayout(btn_layout)
        self.setLayout(layout)
    
    def _load_data(self):
        main_window = self.parent()
        if not main_window or not main_window.db:
            return
        
        try:
            papers = main_window.paper_model._data
            if not papers:
                self.stats_label.setText("没有文献数据")
                return
            
            journal_stats = {}
            for paper in papers:
                venue = (paper.get('venue') or '').strip()
                if venue:
                    if venue not in journal_stats:
                        journal_stats[venue] = {'count': 0, 'if_sum': 0, 'if_count': 0}
                    journal_stats[venue]['count'] += 1
                    if paper.get('impact_factor'):
                        journal_stats[venue]['if_sum'] += paper['impact_factor']
                        journal_stats[venue]['if_count'] += 1
            
            sorted_journals = sorted(journal_stats.items(), key=lambda x: x[1]['count'], reverse=True)
            total = len(papers)
            
            self.table.setRowCount(len(sorted_journals))
            for row, (venue, stats) in enumerate(sorted_journals):
                self.table.setItem(row, 0, QTableWidgetItem(venue))
                self.table.setItem(row, 1, QTableWidgetItem(str(stats['count'])))
                percentage = stats['count'] / total * 100 if total > 0 else 0
                self.table.setItem(row, 2, QTableWidgetItem(f"{percentage:.1f}%"))
                avg_if = stats['if_sum'] / stats['if_count'] if stats['if_count'] > 0 else 0
                self.table.setItem(row, 3, QTableWidgetItem(f"{avg_if:.2f}" if avg_if > 0 else "-"))
            
            self.stats_label.setText(f"共 {len(journal_stats)} 种期刊，{total} 篇文献")
            self.journal_data = sorted_journals
            self.total = total
        
        except Exception as e:
            self.stats_label.setText(f"加载失败: {e}")
    
    def _export_markdown(self):
        if not hasattr(self, 'journal_data'):
            return
        
        lines = ["# 期刊分布统计\n", f"总计: {self.total} 篇文献\n\n", "| 期刊 | 论文数 | 占比 | 平均IF |", "|-----|-------|-----|-----|"]
        for venue, stats in self.journal_data:
            percentage = stats['count'] / self.total * 100 if self.total > 0 else 0
            avg_if = stats['if_sum'] / stats['if_count'] if stats['if_count'] > 0 else 0
            if_str = f"{avg_if:.2f}" if avg_if > 0 else "-"
            lines.append(f"| {venue} | {stats['count']} | {percentage:.1f}% | {if_str} |")
        
        content = "\n".join(lines)
        path, _ = QFileDialog.getSaveFileName(self, "保存Markdown", "journal_distribution.md", "Markdown Files (*.md)")
        if path:
            with open(path, 'w', encoding='utf-8') as f:
                f.write(content)
            QMessageBox.information(self, "完成", "Markdown 已导出")


class TypeDistributionDialog(QDialog):
    """类型分布统计对话框"""
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle("类型分布统计")
        self.setMinimumWidth(600)
        self.setMinimumHeight(450)
        self._setup_ui()
        self._load_data()
    
    def _setup_ui(self):
        layout = QVBoxLayout()
        layout.setSpacing(10)
        
        self.stats_label = QLabel("")
        self.stats_label.setStyleSheet("font-size: 16px; font-weight: bold;")
        layout.addWidget(self.stats_label)
        
        self.chart_frame = QFrame()
        self.chart_frame.setMinimumHeight(320)
        self.chart_frame.setFrameShape(QFrame.StyledPanel)
        layout.addWidget(self.chart_frame)
        
        btn_layout = QHBoxLayout()
        btn_layout.addStretch()
        
        self.export_btn = QPushButton("导出Markdown")
        self.export_btn.clicked.connect(self._export_markdown)
        btn_layout.addWidget(self.export_btn)
        
        self.close_btn = QPushButton("关闭")
        self.close_btn.clicked.connect(self.accept)
        btn_layout.addWidget(self.close_btn)
        
        layout.addLayout(btn_layout)
        self.setLayout(layout)
    
    def _load_data(self):
        main_window = self.parent()
        if not main_window or not main_window.db:
            return
        
        try:
            papers = main_window.paper_model._data
            patents = main_window.patent_model._data
            softwares = main_window.software_model._data
            
            self.paper_count = len(papers)
            self.patent_count = len(patents)
            self.software_count = len(softwares)
            
            self.stats_label.setText(f"论文: {self.paper_count} 篇 | 专利: {self.patent_count} 项 | 软著: {self.software_count} 个")
            
            self._draw_pie_chart()
        
        except Exception as e:
            import traceback
            traceback.print_exc()
            self.stats_label.setText(f"加载失败: {e}")
    
    def _draw_pie_chart(self):
        from ui.type_chart import TypeChart

        counts = [self.paper_count, self.patent_count, self.software_count]
        chart = TypeChart(counts)
        layout = QVBoxLayout(self.chart_frame)
        layout.addWidget(chart)
        layout.setContentsMargins(0, 0, 0, 0)

    def _export_markdown(self):
        total = self.paper_count + self.patent_count + self.software_count
        
        lines = ["# 类型分布统计\n\n"]
        if total > 0:
            lines.append(f"- 论文: {self.paper_count} 篇 ({self.paper_count/total*100:.1f}%)")
            lines.append(f"- 专利: {self.patent_count} 项 ({self.patent_count/total*100:.1f}%)")
            lines.append(f"- 软著: {self.software_count} 个 ({self.software_count/total*100:.1f}%)")
            lines.append(f"\n总计: {total}")
        else:
            lines.append("- 论文: 0 篇")
            lines.append("- 专利: 0 项")
            lines.append("- 软著: 0 个")
        
        content = "\n".join(lines)
        path, _ = QFileDialog.getSaveFileName(self, "保存Markdown", "type_distribution.md", "Markdown Files (*.md)")
        if path:
            with open(path, 'w', encoding='utf-8') as f:
                f.write(content)
            QMessageBox.information(self, "完成", "Markdown 已导出")


class FulltextSearchDialog(QDialog):
    """全文搜索对话框"""
    def __init__(self, db, root_dir, parent=None):
        super().__init__(parent)
        self.db = db
        self.root_dir = root_dir
        self.setWindowTitle("全文搜索")
        self.setMinimumWidth(800)
        self.setMinimumHeight(500)
        self._setup_ui()
        self._update_stats()
    
    def _setup_ui(self):
        layout = QVBoxLayout()
        layout.setSpacing(10)
        
        search_layout = QHBoxLayout()
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText("输入搜索关键词...")
        self.search_input.returnPressed.connect(self._do_search)
        search_layout.addWidget(self.search_input)
        
        self.search_btn = QPushButton("搜索")
        self.search_btn.clicked.connect(self._do_search)
        search_layout.addWidget(self.search_btn)
        
        layout.addLayout(search_layout)
        
        self.stats_label = QLabel("")
        self.stats_label.setStyleSheet("color: gray; font-size: 11px;")
        layout.addWidget(self.stats_label)
        
        self.result_table = QTableWidget()
        self.result_table.setColumnCount(5)
        self.result_table.setHorizontalHeaderLabels(["标题", "作者", "年份", "PDF 附件", "匹配内容"])
        self.result_table.horizontalHeader().setStretchLastSection(True)
        self.result_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.result_table.setEditTriggers(QTableWidget.NoEditTriggers)
        self.result_table.doubleClicked.connect(self._open_file)
        self.result_table.setColumnWidth(0, 250)
        self.result_table.setColumnWidth(1, 150)
        self.result_table.setColumnWidth(2, 50)
        self.result_table.setColumnWidth(3, 156)
        layout.addWidget(self.result_table)
        
        btn_layout = QHBoxLayout()
        btn_layout.addStretch()
        
        self.close_btn = QPushButton("关闭")
        self.close_btn.clicked.connect(self.accept)
        btn_layout.addWidget(self.close_btn)
        
        layout.addLayout(btn_layout)
        self.setLayout(layout)
    
    def _update_stats(self):
        stats = self.db.get_fulltext_stats()
        self.stats_label.setText(f"全文索引: {stats['indexed']}/{stats['total']} 个文件")
    
    def _do_search(self):
        keyword = self.search_input.text().strip()
        if not keyword:
            return
        
        self.search_btn.setText("搜索中...")
        self.search_btn.setEnabled(False)
        QApplication.processEvents()
        
        try:
            results = self.db.search_fulltext(keyword)
            self.result_table.setRowCount(len(results))
            
            for i, r in enumerate(results):
                title_item = QTableWidgetItem((r.get("title") or "无标题") if r.get("id") is not None else "未关联论文")
                self.result_table.setItem(i, 0, title_item)
                
                authors_item = QTableWidgetItem(r.get('authors') or '')
                self.result_table.setItem(i, 1, authors_item)
                
                year_item = QTableWidgetItem(str(r.get('year') or ''))
                self.result_table.setItem(i, 2, year_item)
                
                content = r.get('content') or ''
                match_pos = r.get('match_pos', 0)
                if match_pos > 0:
                    start = max(0, match_pos - 50)
                    end = min(len(content), match_pos + len(keyword) + 50)
                    snippet = '...' + content[start:end].replace('\n', ' ') + '...'
                else:
                    idx = content.lower().find(keyword.lower())
                    if idx >= 0:
                        start = max(0, idx - 50)
                        end = min(len(content), idx + len(keyword) + 50)
                        snippet = '...' + content[start:end].replace('\n', ' ') + '...'
                    else:
                        snippet = content[:100].replace('\n', ' ') + '...'
                
                path = r.get("rel_path") or ""
                file_item = QTableWidgetItem(r.get("filename") or path.replace("\\", "/").rsplit("/", 1)[-1])
                file_item.setToolTip(path)
                self.result_table.setItem(i, 3, file_item)
                snippet_item = QTableWidgetItem(snippet)
                self.result_table.setItem(i, 4, snippet_item)
                
                self.result_table.item(i, 0).setData(Qt.UserRole, r.get('rel_path'))
            
            self.stats_label.setText(f"找到 {len(results)} 个结果")
        finally:
            self.search_btn.setText("搜索")
            self.search_btn.setEnabled(True)
    
    def _open_file(self, index):
        row = index.row()
        rel_path = self.result_table.item(row, 0).data(Qt.UserRole)
        open_local_path(self, attachment_path(self.root_dir, rel_path) if rel_path else None)


class PaperDetailViewDialog(QDialog):
    """论文详情查看对话框"""
    def __init__(self, db, papers, root_dir, parent=None):
        super().__init__(parent)
        from db.maintenance import library_file

        self.db = db
        try:
            self.library = library_file(db)
        except OSError:
            self.library = None
        self.papers = [dict(paper) for paper in papers]
        self.root_dir = root_dir
        self.current_paper = None
        self._row = -1
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setInterval(700)
        self._timer.timeout.connect(self._save_current)
        self.setWindowTitle("论文详情")
        self.setMinimumWidth(900)
        self.setMinimumHeight(600)
        self._setup_ui()
        for editor in (self.abstract_edit, self.notes_edit):
            editor.setAcceptRichText(False)
            editor.textChanged.connect(self._schedule_save)
            editor.setEnabled(bool(self.papers))
        self._load_papers()
        
        # Ctrl+S 保存快捷键
        QShortcut(QKeySequence("Ctrl+S"), self, self._save_current)
    
    def _setup_ui(self):
        layout = QHBoxLayout()
        layout.setSpacing(10)
        
        # 左侧：论文列表
        left_panel = QWidget()
        left_layout = QVBoxLayout(left_panel)
        left_layout.setContentsMargins(0, 0, 0, 0)
        
        left_layout.addWidget(QLabel("论文列表:"))
        
        self.paper_list = QListWidget()
        self.paper_list.setMinimumWidth(300)
        self.paper_list.currentRowChanged.connect(self._on_paper_selected)
        self.paper_list.itemDoubleClicked.connect(self._open_paper_pdf)
        left_layout.addWidget(self.paper_list)
        
        layout.addWidget(left_panel)
        
        # 右侧：详情面板
        right_panel = QWidget()
        right_layout = QVBoxLayout(right_panel)
        right_layout.setContentsMargins(0, 0, 0, 0)
        right_layout.setSpacing(10)
        
        # 摘要区域
        abstract_group = QGroupBox("摘要")
        abstract_layout = QVBoxLayout()
        
        abstract_btn_layout = QHBoxLayout()
        self.extract_abstract_btn = QPushButton("从PDF提取")
        self.extract_abstract_btn.setAutoDefault(False)
        self.extract_abstract_btn.clicked.connect(self._extract_abstract)
        abstract_btn_layout.addWidget(self.extract_abstract_btn)
        abstract_btn_layout.addStretch()
        abstract_layout.addLayout(abstract_btn_layout)
        
        self.abstract_edit = QTextEdit()
        self.abstract_edit.setPlaceholderText("论文摘要（可从PDF提取或手动编辑）")
        self.abstract_edit.setMinimumHeight(150)
        abstract_layout.addWidget(self.abstract_edit)
        
        abstract_group.setLayout(abstract_layout)
        right_layout.addWidget(abstract_group)
        
        # 笔记区域
        notes_group = QGroupBox("笔记")
        notes_layout = QVBoxLayout()
        
        self.notes_edit = QTextEdit()
        self.notes_edit.setPlaceholderText("在此添加您的笔记...")
        self.notes_edit.setMinimumHeight(150)
        notes_layout.addWidget(self.notes_edit)
        
        notes_group.setLayout(notes_layout)
        right_layout.addWidget(notes_group)
        
        # 按钮区域
        btn_layout = QHBoxLayout()
        btn_layout.addStretch()
        
        self.discard_btn = QPushButton("放弃未保存的修改并关闭…")
        self.discard_btn.setAutoDefault(False)
        self.discard_btn.clicked.connect(self._discard_and_close)
        self.discard_btn.hide()
        btn_layout.addWidget(self.discard_btn)

        self.save_btn = QPushButton(f"重试保存 ({_key_text('Ctrl+S')})")
        self.save_btn.clicked.connect(self._save_current)
        self.save_btn.hide()
        btn_layout.addWidget(self.save_btn)
        
        self.close_btn = QPushButton("关闭")
        self.close_btn.clicked.connect(self.accept)
        btn_layout.addWidget(self.close_btn)
        
        right_layout.addLayout(btn_layout)
        
        # 状态标签
        self.status_label = QLabel("")
        self.status_label.setWordWrap(True)
        self.status_label.setTextFormat(Qt.PlainText)
        right_layout.addWidget(self.status_label)
        
        layout.addWidget(right_panel, 1)
        self.setLayout(layout)
    
    def _load_papers(self):
        self.paper_list.clear()
        for i, paper in enumerate(self.papers):
            title = paper.get('title') or '(无标题)'
            authors = paper.get('authors') or '(无作者)'
            # 截断过长的标题和作者
            if len(title) > 50:
                title = title[:47] + '...'
            if len(authors) > 30:
                authors = authors[:27] + '...'
            
            item_text = f"{i+1}. {title}\n   {authors}"
            item = QListWidgetItem(item_text)
            item.setData(Qt.UserRole, i)
            # 增加行高，使不同论文之间更容易区分
            from PySide6.QtCore import QSize
            item.setSizeHint(QSize(0, 55))
            self.paper_list.addItem(item)
        
        if self.papers:
            self.paper_list.setCurrentRow(0)
    
    def _on_paper_selected(self, row):
        if row < 0 or row >= len(self.papers):
            return
        if not self._save_current():
            with QSignalBlocker(self.paper_list):
                self.paper_list.setCurrentRow(self._row)
            return

        self._row = row
        self.current_paper = self.papers[row]
        with QSignalBlocker(self.abstract_edit), QSignalBlocker(self.notes_edit):
            self.abstract_edit.setPlainText(self.current_paper.get('abstract') or '')
            self.notes_edit.setPlainText(self.current_paper.get('notes') or '')
        self._baseline = self._values()
        self.status_label.setStyleSheet("")
        self.status_label.setText("摘要和笔记会自动保存")
    
    def _open_paper_pdf(self, item):
        """双击打开论文PDF"""
        row = item.data(Qt.UserRole)
        if row is None or row < 0 or row >= len(self.papers) or row != self._row:
            return
        
        paper = self.papers[row]
        file_path = paper.get('file_path')
        if not file_path:
            self.status_label.setText("无PDF文件")
            self.status_label.setStyleSheet("color: orange;")
            return
        
        open_local_path(self, attachment_path(self.root_dir, file_path))

    def _extract_abstract(self):
        if not self.current_paper:
            return
        
        file_path = self.current_paper.get('file_path')
        if not file_path:
            self.status_label.setText("无PDF文件")
            self.status_label.setStyleSheet("color: orange;")
            return
        
        target = attachment_path(self.root_dir, file_path)
        if target is None:
            self.status_label.setText("请先到文献库检查中重新定位附件")
            return
        abs_path = str(target)
        if not os.path.exists(abs_path):
            self.status_label.setText(f"文件不存在: {abs_path}")
            self.status_label.setStyleSheet("color: red;")
            return
        
        self.extract_abstract_btn.setEnabled(False)
        self.extract_abstract_btn.setText("提取中...")
        self.extract_abstract_btn.repaint()
        
        try:
            import fitz
            abstract = None
            with fitz.open(abs_path) as doc:
                full_text = "".join(doc[i].get_text() + "\n" for i in range(min(3, len(doc))))
            
            # 尝试找到Abstract部分
            import re
            
            # 改进的摘要提取模式
            abstract_patterns = [
                # Elsevier style: a b s t r a c t (with spaces)
                r'(?i)a\s*b\s*s\s*t\s*r\s*a\s*c\s*t\s*\n(.*?)(?=\n\s*(?:\d+\.\s*Introduction|1\.\s*Introduction))',
                # IEEE style with Manuscript received ending
                r'(?i)Abstract[\u2014\u2013\-:;\s]+(.*?)(?=\n\s*(?:Manuscript\s*received|Note\s*to\s*Practitioners|Index\s*Terms|Keywords?|Key\s*Words?|I\.\s*INTRODUCTION|1\s*[\.\)]\s*Introduction))',
                # Standard: Abstract followed by text
                r'(?i)Abstract[:\s]*\n(.*?)(?=\n\s*(?:Keywords?|Key\s*Words?|Introduction|1\s*[\.\)]|I\s*[\.\)]|Index\s*Terms?|CCS))',
                # Abstract with double newline ending
                r'(?i)Abstract[\u2014\u2013\-:;\s]+(.*?)(?=\n\s*\n\s*(?:I\.|1\.|Keywords|Index|Note\s*to|Manuscript))',
                # Chinese: 摘要
                r'(?:\u6458\s*\u8981|\u6458\u8981)[\uff1a:\s]*(.*?)(?=\n\s*(?:\u5173\u952e\u8bcd|\u5173\s*\u952e\s*\u8bcd|\u5f15\u8a00|1\s*[\.\)]|\u4e00\u3001|0\s*\u5f15\u8a00))',
                r'(?:\u6458\s*\u8981|\u6458\u8981)[\uff1a:\s]*(.*?)(?=\n\s*\n)',
                # Fallback: Abstract to double newline
                r'(?i)Abstract[\u2014\u2013\-:;\s]+(.*?)(?=\n\n)',
            ]
            
            for pattern in abstract_patterns:
                match = re.search(pattern, full_text, re.DOTALL | re.MULTILINE)
                if match:
                    abstract = match.group(1).strip()
                    # 清理多余空白
                    abstract = re.sub(r'\s+', ' ', abstract)
                    # 移除开头的特殊字符
                    abstract = re.sub(r'^[\u2014\u2013\-\s]+', '', abstract)
                    if 50 < len(abstract) < 3000:  # 确保摘要有足够内容且不过长
                        break
                    else:
                        abstract = None
            
            if not abstract:
                self.status_label.setText("未找到明确摘要，原内容已保留。")
                return
            existing = self.abstract_edit.toPlainText()
            if existing == abstract:
                return
            if existing and QMessageBox.question(
                self, "替换摘要", "是否用从 PDF 提取的摘要替换现有内容？替换后将自动保存。",
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No
            ) != QMessageBox.Yes:
                return
            self.abstract_edit.selectAll()
            self.abstract_edit.insertPlainText(abstract)
        
        except Exception as e:
            self.status_label.setText(f"提取失败: {e}")
            self.status_label.setStyleSheet("color: red;")
        finally:
            self.extract_abstract_btn.setEnabled(True)
            self.extract_abstract_btn.setText("从PDF提取")
    
    def _values(self):
        return {"abstract": self.abstract_edit.toPlainText(), "notes": self.notes_edit.toPlainText()}

    def _schedule_save(self):
        self._timer.start()
        self.status_label.setStyleSheet("")
        self.status_label.setText("正在编辑，稍后自动保存")

    def _save_current(self):
        from db.paper_notes import save_paper_notes

        self._timer.stop()
        if self.current_paper is None:
            return True
        values = self._values()
        changes = {k: v or None for k, v in values.items() if v != self._baseline[k]}
        try:
            if changes:
                if getattr(self.parentWidget(), "db", self.db) is not self.db:
                    raise ValueError("文献库已切换，请重新打开论文详情。")
                save_paper_notes(self.db, self.library, self.current_paper, changes)
        except (OSError, sqlite3.Error, ValueError) as exc:
            self.status_label.setText(f"未保存，草稿仍在编辑框中。{exc} 请重试或先复制草稿再关闭。")
            self.save_btn.show()
            self.discard_btn.show()
            return False
        self.current_paper.update(changes)
        self._baseline = values
        self.status_label.setText("已保存")
        self.save_btn.hide()
        self.discard_btn.hide()
        return True

    def done(self, result):
        if self._save_current():
            super().done(result)

    def _discard_and_close(self):
        pending = self._timer.isActive()
        self._timer.stop()
        if QMessageBox.question(
            self, "放弃修改", "未保存的摘要或笔记会丢失，确定放弃并关闭吗？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No
        ) == QMessageBox.Yes:
            super().done(QDialog.Rejected)
        elif pending:
            self._timer.start()
