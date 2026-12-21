from PySide6.QtWidgets import (QWidget, QVBoxLayout, QFormLayout, QLineEdit, 
                                QTextEdit, QLabel, QPushButton, QComboBox, 
                                QHBoxLayout, QMessageBox, QGroupBox, QListWidget,
                                QListWidgetItem, QDialog, QInputDialog, QDialogButtonBox,
                                QStyle)
from PySide6.QtCore import Qt, Signal, Slot
from PySide6.QtGui import QPainter
from PySide6.QtWidgets import QSizePolicy
from typing import Dict

from core.i18n import label as ui_label, tr
from core.paper_kind import ENTRY_LABELS, impact_tooltip, paper_entry, publication_type
from ui.file_opener import open_local_path
from ui.table_model import format_confidence
from ui.ocr_worker import finish_ocr, install_ocr_action, start_ocr

class AuthorsDialog(QDialog):
    def __init__(self, parent=None, authors_text=""):
        super().__init__(parent)
        self.setWindowTitle(tr("调整作者顺序", "Reorder authors"))
        self.setMinimumWidth(500)
        self.setMinimumHeight(400)
        self.authors = []
        self._init_ui(authors_text)
    
    def _init_ui(self, authors_text):
        layout = QVBoxLayout(self)
        
        hint = QLabel(tr("提示：双击作者可编辑，拖拽可调整顺序", "Double-click a name to edit it. Drag to reorder."))
        hint.setStyleSheet("color: gray; font-size: 12px;")
        layout.addWidget(hint)
        
        self.authors_list = QListWidget()
        self.authors_list.setSelectionMode(QListWidget.SingleSelection)
        self.authors_list.setDragDropMode(QListWidget.InternalMove)
        self.authors_list.setDefaultDropAction(Qt.MoveAction)
        self.authors_list.itemDoubleClicked.connect(self._edit_author)
        layout.addWidget(self.authors_list)
        
        if authors_text:
            authors = [a.strip() for a in authors_text.split(';') if a.strip()]
            for author in authors:
                item = QListWidgetItem(author)
                item.setFlags(item.flags() | Qt.ItemIsEditable)
                self.authors_list.addItem(item)
        
        btn_layout = QHBoxLayout()
        
        self.add_btn = QPushButton(tr("+ 添加", "+ Add"))
        self.add_btn.clicked.connect(self._add_author)
        btn_layout.addWidget(self.add_btn)
        
        self.up_btn = QPushButton(tr("上移", "Move up"))
        self.up_btn.clicked.connect(self._move_up)
        btn_layout.addWidget(self.up_btn)
        
        self.down_btn = QPushButton(tr("下移", "Move down"))
        self.down_btn.clicked.connect(self._move_down)
        btn_layout.addWidget(self.down_btn)
        
        self.edit_btn = QPushButton(tr("编辑", "Edit"))
        self.edit_btn.clicked.connect(self._edit_selected)
        btn_layout.addWidget(self.edit_btn)
        
        self.delete_btn = QPushButton(tr("删除", "Delete"))
        self.delete_btn.clicked.connect(self._delete)
        btn_layout.addWidget(self.delete_btn)
        
        layout.addLayout(btn_layout)
        
        self.button_box = QDialogButtonBox(QDialogButtonBox.Ok | QDialogButtonBox.Cancel)
        self.button_box.accepted.connect(self._save)
        self.button_box.rejected.connect(self.reject)
        layout.addWidget(self.button_box)
    
    def _move_up(self):
        current_row = self.authors_list.currentRow()
        if current_row > 0:
            item = self.authors_list.takeItem(current_row)
            self.authors_list.insertItem(current_row - 1, item)
            self.authors_list.setCurrentRow(current_row - 1)
    
    def _move_down(self):
        current_row = self.authors_list.currentRow()
        if current_row < self.authors_list.count() - 1:
            item = self.authors_list.takeItem(current_row)
            self.authors_list.insertItem(current_row + 1, item)
            self.authors_list.setCurrentRow(current_row + 1)
    
    def _edit_author(self, item):
        new_text, ok = QInputDialog.getText(self, tr("编辑作者", "Edit author"), tr("请输入新的作者姓名:", "Enter the updated author name"),
                                            text=item.text())
        if ok and new_text.strip():
            item.setText(new_text.strip())
    
    def _edit_selected(self):
        current_row = self.authors_list.currentRow()
        if current_row >= 0:
            self._edit_author(self.authors_list.currentItem())
    
    def _add_author(self):
        new_text, ok = QInputDialog.getText(self, tr("添加作者", "Add author"), tr("请输入新作者姓名:", "Enter the new author’s name"))
        if ok and new_text.strip():
            item = QListWidgetItem(new_text.strip())
            item.setFlags(item.flags() | Qt.ItemIsEditable)
            self.authors_list.addItem(item)
            self.authors_list.setCurrentRow(self.authors_list.count() - 1)
    
    def _delete(self):
        current_row = self.authors_list.currentRow()
        if current_row >= 0:
            self.authors_list.takeItem(current_row)
    
    def _save(self):
        self.authors = []
        for i in range(self.authors_list.count()):
            author = self.authors_list.item(i).text().strip()
            if author:
                self.authors.append(author)
        self.accept()
    
    def get_authors_text(self):
        return '; '.join(self.authors)


class AttachmentLabel(QLabel):
    """在有限的单行内保留文件名和目录开头，悬停可以查看完整路径。"""

    def __init__(self):
        super().__init__()
        self.setTextFormat(Qt.PlainText)
        self.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)

    def setText(self, text):
        super().setText(text)
        self.setToolTip(text)

    def paintEvent(self, event):
        text = self.fontMetrics().elidedText(self.text(), Qt.ElideMiddle, self.width())
        with QPainter(self) as painter:
            painter.setPen(self.palette().windowText().color())
            painter.drawText(self.rect(), Qt.AlignLeft | Qt.AlignVCenter, text)


class DetailPanel(QWidget):
    data_changed = Signal(dict)
    # SQLite 主键可达 64 位，不能由 Qt 的 32 位 int 截断。
    manage_files = Signal(object)
    
    def __init__(self, parent=None):
        super().__init__(parent)
        self.current_paper = None
        self.db = None
        self.parsed_data = None
        self.ocr_in_progress = False
        self.get_abs_path = None
        self.selected_papers = []  # 选中的论文列表
        self._setup_ui()
    
    def _setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(8)
        layout.setContentsMargins(10, 10, 10, 10)
        
        file_info = QHBoxLayout()
        
        self.open_btn = QPushButton()
        self.open_btn.setIcon(self.style().standardIcon(QStyle.SP_FileIcon))
        self.open_btn.setToolTip(tr("打开PDF", "Open PDF"))
        self.open_btn.setFixedSize(28, 28)
        self.open_btn.clicked.connect(self._open_pdf)
        file_info.addWidget(self.open_btn)
        
        self.filepath_label = AttachmentLabel()
        self.filepath_label.setStyleSheet("font-size: 12px;")
        file_info.addWidget(self.filepath_label, 1)
        self.files_button = QPushButton(tr("PDF 附件", "PDF files"))
        self.files_button.setToolTip(tr("查看全部附件，添加 PDF 或替换所选关联", "View all files, add a PDF or replace a link"))
        self.files_button.setEnabled(False)
        self.files_button.clicked.connect(self._show_files)
        file_info.addWidget(self.files_button)
        
        layout.addLayout(file_info)
        
        info_group = QGroupBox(tr("文献信息", "Paper details"))
        info_group.setStyleSheet("QGroupBox { font-weight: bold; }")
        form = QFormLayout()
        form.setVerticalSpacing(6)
        form.setHorizontalSpacing(10)
        
        self.title_edit = QLineEdit()
        self.title_edit.setPlaceholderText(tr("论文标题", "Paper title"))
        self.title_edit.setMinimumHeight(24)
        form.addRow(tr("标题:", "Title"), self.title_edit)
        
        authors_layout = QHBoxLayout()
        authors_layout.setSpacing(4)
        self.authors_edit = QLineEdit()
        self.authors_edit.setPlaceholderText(tr("作者1; 作者2; ...", "Author 1; Author 2; …"))
        self.authors_edit.setMinimumHeight(24)
        authors_layout.addWidget(self.authors_edit, 1)
        
        self.authors_btn = QPushButton(tr("顺序", "Order"))
        self.authors_btn.setMinimumWidth(50)
        self.authors_btn.setMinimumHeight(24)
        self.authors_btn.clicked.connect(self._open_authors_dialog)
        authors_layout.addWidget(self.authors_btn)
        
        form.addRow(tr("作者:", "Authors"), authors_layout)
        
        row2 = QHBoxLayout()
        row2.setSpacing(8)
        self.year_edit = QLineEdit()
        self.year_edit.setPlaceholderText(tr("年份", "Year"))
        self.year_edit.setFixedWidth(60)
        self.year_edit.setMinimumHeight(24)
        row2.addWidget(self.year_edit)
        
        self.venue_edit = QLineEdit()
        self.venue_edit.setPlaceholderText(tr("期刊/会议", "Journal / conference"))
        self.venue_edit.setMinimumHeight(24)
        row2.addWidget(self.venue_edit, 1)
        
        self.impact_factor_edit = QLineEdit()
        self.impact_factor_edit.setPlaceholderText("IF")
        self.impact_factor_edit.setFixedWidth(60)
        self.impact_factor_edit.setMinimumHeight(24)
        row2.addWidget(self.impact_factor_edit)
        
        self.if_btn = QPushButton(tr("查询", "Find"))
        self.if_btn.setMinimumWidth(50)
        self.if_btn.setMinimumHeight(24)
        self.if_btn.clicked.connect(self._query_impact_factor)
        row2.addWidget(self.if_btn)
        
        form.addRow(tr("年份/刊会/IF:", "Year / venue / IF"), row2)
        
        doi_layout = QHBoxLayout()
        doi_layout.setSpacing(4)
        self.doi_edit = QLineEdit()
        self.doi_edit.setPlaceholderText("DOI")
        self.doi_edit.setMinimumHeight(24)
        doi_layout.addWidget(self.doi_edit, 1)
        
        self.doi_query_btn = QPushButton(tr("查询", "Find"))
        self.doi_query_btn.setToolTip(tr("按 DOI 查询 Crossref，必要时再查 OpenAlex", "Look up the DOI in Crossref, then OpenAlex if needed"))
        self.doi_query_btn.setMinimumWidth(50)
        self.doi_query_btn.setMinimumHeight(24)
        self.doi_query_btn.clicked.connect(self._query_by_doi)
        doi_layout.addWidget(self.doi_query_btn)
        
        form.addRow("DOI:", doi_layout)
        
        self.url_edit = QLineEdit()
        self.url_edit.setPlaceholderText("URL")
        self.url_edit.setMinimumHeight(24)
        form.addRow("URL:", self.url_edit)
        
        volume_layout = QHBoxLayout()
        volume_layout.setSpacing(8)
        self.volume_edit = QLineEdit()
        self.volume_edit.setPlaceholderText(tr("卷", "Vol."))
        self.volume_edit.setFixedWidth(60)
        self.volume_edit.setMinimumHeight(24)
        volume_layout.addWidget(self.volume_edit)
        
        self.issue_edit = QLineEdit()
        self.issue_edit.setPlaceholderText(tr("期", "No."))
        self.issue_edit.setFixedWidth(40)
        self.issue_edit.setMinimumHeight(24)
        volume_layout.addWidget(self.issue_edit)
        
        self.pages_edit = QLineEdit()
        self.pages_edit.setPlaceholderText(tr("页码", "Pages"))
        self.pages_edit.setMinimumHeight(24)
        volume_layout.addWidget(self.pages_edit, 1)
        
        form.addRow(tr("卷/期/页:", "Vol. / issue / pages"), volume_layout)
        
        entry_layout = QHBoxLayout()
        entry_layout.setSpacing(8)
        self.entry_type_combo = QComboBox()
        for entry, label in ENTRY_LABELS.items():
            self.entry_type_combo.addItem(ui_label(label), entry)
            index = self.entry_type_combo.count() - 1
            self.entry_type_combo.setItemData(index, entry or tr("类型待确认", "Unconfirmed"), Qt.ToolTipRole)
        self.entry_type_combo.setMinimumHeight(24)
        self.entry_type_combo.setToolTip(tr("选择论文类型，保存时同步更新 BibTeX 条目类型。会议论文不使用期刊影响因子。", "Saving updates the BibTeX entry type. Journal impact factors do not apply to conference papers."))
        self.entry_type_combo.currentIndexChanged.connect(self._type_changed)
        entry_layout.addWidget(self.entry_type_combo)
        
        self.bibtex_key_edit = QLineEdit()
        self.bibtex_key_edit.setPlaceholderText(tr("BibTeX Key", "Key"))
        self.bibtex_key_edit.setMinimumHeight(24)
        entry_layout.addWidget(self.bibtex_key_edit, 1)
        
        self.bibtex_key_btn = QPushButton(tr("重新生成", "Regenerate"))
        self.bibtex_key_btn.setMinimumWidth(70)
        self.bibtex_key_btn.setMinimumHeight(24)
        self.bibtex_key_btn.clicked.connect(self._regenerate_bibtex_key)
        entry_layout.addWidget(self.bibtex_key_btn)
        
        form.addRow(tr("类型/引用键:", "Type / cite key"), entry_layout)
        
        # 标签行
        tag_layout = QHBoxLayout()
        tag_layout.setSpacing(4)
        self.tag_edit = QLineEdit()
        self.tag_edit.setPlaceholderText(tr("标签1; 标签2; ...", "Tag 1; Tag 2; …"))
        self.tag_edit.setMinimumHeight(24)
        tag_layout.addWidget(self.tag_edit, 1)
        form.addRow(tr("标签:", "Tags"), tag_layout)
        
        meta_layout = QHBoxLayout()
        meta_layout.setSpacing(15)
        self.confidence_edit = QLineEdit()
        self.confidence_edit.setPlaceholderText(tr("置信度", "Confidence"))
        self.confidence_edit.setReadOnly(True)
        self.confidence_edit.setFixedWidth(80)
        self.confidence_edit.setMinimumHeight(24)
        meta_layout.addWidget(self.confidence_edit)
        
        self.source_edit = QLineEdit()
        self.source_edit.setPlaceholderText(tr("来源", "Source"))
        self.source_edit.setReadOnly(True)
        self.source_edit.setMinimumHeight(24)
        meta_layout.addWidget(self.source_edit, 1)
        
        self.auto_tag_btn = QPushButton(tr("自动标签", "Auto-tag"))
        self.auto_tag_btn.setMinimumWidth(70)
        self.auto_tag_btn.setMinimumHeight(24)
        self.auto_tag_btn.setToolTip(tr("自动添加标签：期刊/会议、中文/英文", "Add tags by publication type and language"))
        self.auto_tag_btn.clicked.connect(self._auto_tag_selected)
        meta_layout.addWidget(self.auto_tag_btn)
        
        form.addRow(tr("元数据:", "Metadata"), meta_layout)
        
        info_group.setLayout(form)
        layout.addWidget(info_group)
        
        ocr_group = QGroupBox(tr("OCR / 文本解析", "OCR / text parsing"))
        ocr_group.setStyleSheet("QGroupBox { font-weight: bold; }")
        ocr_layout = QVBoxLayout()
        ocr_layout.setSpacing(6)
        
        self.ocr_result = QTextEdit()
        self.ocr_result.setAcceptRichText(False)
        self.ocr_result.setPlaceholderText(tr("点击 OCR 按钮识别首页，或粘贴文本后点击“解析并应用”", "Run OCR on the first page or paste text and click Parse and apply."))
        self.ocr_result.setMaximumHeight(100)
        ocr_layout.addWidget(self.ocr_result)
        
        ocr_btn_layout = QHBoxLayout()
        ocr_btn_layout.setSpacing(8)
        self.ocr_btn = QPushButton()
        self.ocr_btn.setMinimumHeight(24)
        self.ocr_btn.clicked.connect(self._trigger_ocr)
        ocr_btn_layout.addWidget(self.ocr_btn)
        
        self.parse_btn = QPushButton(tr("解析并应用", "Parse and apply"))
        self.parse_btn.setMinimumHeight(24)
        self.parse_btn.clicked.connect(self._parse_manual_text)
        self.parse_btn.setToolTip(tr("只自动补充空白字段，已有内容可在“核对识别结果”中选择替换", "Fills blank fields only. Use Review results to replace existing values."))
        ocr_btn_layout.addWidget(self.parse_btn)
        self.ocr_review_btn = QPushButton(tr("核对识别结果…", "Review results…"))
        self.ocr_review_btn.setToolTip(tr("比较当前值和识别结果，逐项勾选要采用的字段。不会再次联网。", "Compare and select changes to apply. No further network requests."))
        self.ocr_review_btn.setEnabled(False)
        self.ocr_review_btn.clicked.connect(self._review_ocr_result)
        ocr_btn_layout.addWidget(self.ocr_review_btn)
        ocr_btn_layout.addStretch(1)
        ocr_layout.addLayout(ocr_btn_layout)
        install_ocr_action(self, ocr_layout)
        self.ocr_hint = QLabel()
        self.ocr_hint.setTextFormat(Qt.PlainText)
        self.ocr_hint.setWordWrap(True)
        self.ocr_hint.hide()
        ocr_layout.addWidget(self.ocr_hint)
        self.ocr_result.textChanged.connect(self._ocr_text_changed)
        ocr_group.setLayout(ocr_layout)
        layout.addWidget(ocr_group)
        
        action_layout = QHBoxLayout()
        action_layout.setSpacing(10)
        
        self.save_btn = QPushButton(tr("保存", "Save"))
        self.save_btn.setMinimumHeight(28)
        self.save_btn.clicked.connect(self._save_changes)
        action_layout.addWidget(self.save_btn)
        
        self.doi_btn = QPushButton(tr("查找 DOI", "Find DOI"))
        self.doi_btn.setToolTip(tr("向 Crossref 和 OpenAlex 查询 DOI 或题名。作者和年份只在本机比对", "Search Crossref and OpenAlex by DOI or title. Authors and years are compared locally."))
        self.doi_btn.setMinimumHeight(28)
        self.doi_btn.clicked.connect(self._resolve_doi)
        action_layout.addWidget(self.doi_btn)
        
        self.if_update_btn = QPushButton(tr("更新IF", "Update IF"))
        self.if_update_btn.setMinimumHeight(28)
        self.if_update_btn.setToolTip(tr("查看或更新选中论文的影响因子，未选中时使用当前筛选结果",
                                         "Review or update impact factors for selected papers, or all filtered papers when none are selected"))
        self.if_update_btn.clicked.connect(self._update_selected_impact_factors)
        action_layout.addWidget(self.if_update_btn)
        
        self.doi_update_all_btn = QPushButton(tr("按DOI更新", "Update by DOI"))
        self.doi_update_all_btn.setMinimumHeight(28)
        self.doi_update_all_btn.setToolTip(tr("按所选论文的 DOI 查询 Crossref，必要时再查 OpenAlex，预览后写入", "Check selected DOIs with Crossref and, if needed, OpenAlex. Preview changes before applying."))
        self.doi_update_all_btn.clicked.connect(self._update_selected_by_doi)
        action_layout.addWidget(self.doi_update_all_btn)
        
        self.bibkey_update_btn = QPushButton(tr("更新BibKey", "Update BibKey"))
        self.bibkey_update_btn.setMinimumHeight(28)
        self.bibkey_update_btn.setToolTip(tr("重新生成选中文献的BibTeX Key", "Regenerate BibTeX keys for selected papers"))
        self.bibkey_update_btn.clicked.connect(self._update_selected_bibkeys)
        action_layout.addWidget(self.bibkey_update_btn)
        
        action_layout.addStretch(1)
        layout.addLayout(action_layout)
        
        self.status_label = QLabel("")
        self.status_label.setTextFormat(Qt.PlainText)
        self.status_label.setWordWrap(True)
        self.status_label.setStyleSheet("font-size: 12px;")
        layout.addWidget(self.status_label)
    
    def set_database(self, db, get_abs_path=None):
        self.db = db
        self.get_abs_path = get_abs_path
    
    def set_selected_papers(self, papers: list):
        """设置选中的论文列表"""
        self.selected_papers = papers or []
    
    def load_paper(self, paper: Dict):
        self.current_paper = paper
        self._original = dict(paper or {})
        self.status_label.clear()
        if not paper:
            self._clear_fields()
            return
        
        self._display_files(paper)
        
        self.title_edit.setText(paper.get('title', '') or '')
        self.authors_edit.setText(paper.get('authors', '') or '')
        self.year_edit.setText(str(paper.get('year') or ''))
        self.venue_edit.setText(paper.get('venue', '') or '')
        self.doi_edit.setText(paper.get('doi', '') or '')
        self.url_edit.setText(paper.get('url', '') or '')
        self.volume_edit.setText(paper.get('volume', '') or '')
        self.issue_edit.setText(paper.get('issue', '') or '')
        self.pages_edit.setText(paper.get('pages', '') or '')
        self.entry_type_combo.setCurrentIndex(self.entry_type_combo.findData(paper_entry(paper)))
        
        self.bibtex_key_edit.setText(paper.get('bibtex_key', '') or '')
        self.confidence_edit.setText(format_confidence(paper.get('confidence'), paper.get('source')))
        
        self._show_impact(paper)
        
        source_map = {
            'pdf': tr("PDF元数据", "PDF metadata"),
            'doi_lookup': tr("DOI查询", "DOI lookup"),
            'auto': tr("自动匹配", "Auto-match"),
            'review': tr("待审核", "Needs review"),
            'none': tr("无", "None")
        }
        self.source_edit.setText(source_map.get(paper.get('source', ''), paper.get('source', '')))
        
        self._load_tags()
        self._baseline = self._form()
        self.ocr_result.clear()
        self.parsed_data = None
    
    def _display_files(self, paper):
        path = paper.get("file_path") or ""
        self.filepath_label.setText(path)
        count = paper.get("file_count", int(bool(path)))
        self.files_button.setEnabled(bool(paper))
        self.files_button.setText(tr("PDF 附件（{0}）", "PDF files ({0})").format(count) if paper else tr("PDF 附件", "PDF files"))

    def _show_files(self):
        if self.current_paper:
            self.manage_files.emit(self.current_paper["id"])

    def sync_attachment(self, row):
        """绑定或重命名附件后只更新文件信息，不重载用户正在编辑的题录。"""
        keys = ("file_path", "file_name", "sha256", "parse_status")
        if not self.current_paper or self.current_paper["id"] != row["id"]:
            return
        if any(self.current_paper.get(k) != row.get(k) for k in keys):
            # 更新对象身份，旧附件尚未返回的 OCR 结果不能套用到新附件上。
            self.current_paper = {**self.current_paper, **{k: row.get(k) for k in keys}}
            self.ocr_result.clear()
            self.parsed_data = None
        # 添加或替换次要附件不会改变当前 OCR 的来源，保留识别草稿及进行中的任务。
        self.current_paper.update(file_count=row["file_count"], file_names=row["file_names"])
        self._display_files(row)

    def _clear_fields(self):
        self._display_files({})
        for edit in [self.title_edit, self.authors_edit, self.year_edit, 
                     self.venue_edit, self.doi_edit, self.url_edit,
                     self.volume_edit, self.issue_edit, self.pages_edit,
                     self.bibtex_key_edit, self.confidence_edit, self.source_edit,
                     self.impact_factor_edit, self.tag_edit]:
            edit.clear()
        self.entry_type_combo.setCurrentIndex(0)
        self.ocr_result.clear()
        self.parsed_data = None
    
    def _open_authors_dialog(self):
        authors_text = self.authors_edit.text()
        dialog = AuthorsDialog(self, authors_text)
        if dialog.exec() == QDialog.Accepted:
            new_authors = dialog.get_authors_text()
            if new_authors != authors_text:
                self.authors_edit.setText(new_authors)
                self.status_label.setText(tr("作者顺序已更新，请保存", "Author order updated. Save to keep the changes."))
                self.status_label.setStyleSheet("color: green;")
    
    def _open_pdf(self):
        if not self.current_paper:
            return
        file_path = self.current_paper.get('file_path')
        abs_path = self.get_abs_path(file_path) if self.get_abs_path else file_path
        open_local_path(self, abs_path)

    def _trigger_ocr(self):
        if not self.current_paper:
            return
        
        if self.ocr_in_progress:
            self.status_label.setText(tr("OCR 正在进行中，请稍候...", "OCR in progress. Please wait…"))
            self.status_label.setStyleSheet("color: orange;")
            return
        
        file_path = self.current_paper.get('file_path')
        if not file_path:
            self.status_label.setText(tr("无PDF文件路径", "No PDF path"))
            self.status_label.setStyleSheet("color: red;")
            return
        
        start_ocr(self, self.current_paper)
        if self.ocr_in_progress:
            self._ocr_revision = self.ocr_result.document().revision()

    def _ocr_text_changed(self):
        # 任何编辑都会使已解析的作者等候选失效。核对时只在本机重读新文本。
        self.parsed_data = None
        self.ocr_hint.hide()
        text = self.ocr_result.toPlainText().strip()
        self.ocr_review_btn.setEnabled(bool(
            self.current_paper and not self.ocr_in_progress and text and not text.startswith("[OCR ")
        ))

    @Slot()
    def _on_ocr_finished(self):
        result = finish_ocr(self, self.current_paper)
        if result is None:
            self._ocr_text_changed()
            return
        if self.ocr_result.document().revision() != self._ocr_revision:
            self._ocr_text_changed()
            self.status_label.setText(tr("识别期间文本已编辑，保留当前输入。", "Text was edited during recognition. Your input was kept."))
            return
        self.ocr_result.setPlainText(result)
        
        if result.startswith("[OCR Error]"):
            self.status_label.setText(tr("OCR失败", "OCR failed"))
            self.status_label.setStyleSheet("color: red;")
        elif result.startswith("[OCR Warning]") or result.startswith("[OCR Result]") or len(result.strip()) < 10:
            self.status_label.setText(tr("未识别到有效文本", "No readable text found"))
            self.status_label.setStyleSheet("color: orange;")
        else:
            char_count = len(result)
            self.status_label.setText(tr("OCR成功，识别 {0} 字符", "OCR complete. Characters recognized: {0}").format(char_count))
            self.status_label.setStyleSheet("color: green;")
            # 自动回填始终在本机解析，旧版启用大模型的配置也不能触发文字上传。
            self._parse_ocr_text()
    
    def _parse_manual_text(self):
        self._parse_ocr_text(manual=True)

    def _confirm_llm(self):
        from core.llm_parser import load_settings

        from core.model_review import configuration
        confirmed = configuration(load_settings())
        if not confirmed:
            return None
        host = confirmed["host"]
        if QMessageBox.question(
            self, tr("使用大模型解析", "Parse with AI"),
            tr("是否将文本框中的前 3000 个字符发送到 {0} 解析？选择“否”将仅在本机解析。", "Send the first 3,000 characters to {0} for parsing? Choose No to parse locally.").format(host),
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) == QMessageBox.Yes:
            return confirmed
        return None

    def _parse_ocr_text(self, *, manual=False):
        if self.ocr_in_progress or not self.current_paper:
            return
        text = self.ocr_result.toPlainText().strip()
        if not text or text.startswith("[OCR "):
            self.status_label.setText(tr("请先在文本框中输入或粘贴内容", "Enter or paste some text first."))
            self.status_label.setStyleSheet("color: orange;")
            return
        
        target, db = self.current_paper, self.db
        revision = self.ocr_result.document().revision()

        def unchanged():
            return (target is self.current_paper and db is self.db
                    and revision == self.ocr_result.document().revision())

        settings = self._confirm_llm() if manual else None
        if not unchanged():
            return
        parsed = self._extract_from_ocr(text, llm_settings=settings)
        if not unchanged():
            return
        self.parsed_data = parsed
        
        if self.current_paper and self.parsed_data and any(self.parsed_data.values()):
            # 自动应用解析结果
            self._apply_ocr_result()
        else:
            self.status_label.setText(tr("未能从文本中解析出有效信息", "Could not extract any usable information from this text."))
            self.status_label.setStyleSheet("color: orange;")
    
    def _regenerate_bibtex_key(self):
        if not self.current_paper:
            return
        from core.extractor import generate_bibtex_key
        paper = {
            'authors': self.authors_edit.text(),
            'year': int(self.year_edit.text()) if self.year_edit.text().isdigit() else None,
            'title': self.title_edit.text()
        }
        new_key = generate_bibtex_key(paper)
        self.bibtex_key_edit.setText(new_key)
        self.status_label.setText(tr("BibTeX Key 已更新: {0}", "BibTeX key updated: {0}").format(new_key))
        self.status_label.setStyleSheet("color: green;")
    
    def _ocr_changes(self, form):
        """自动补空和手动核对走相同的身份检查，当前表单优先于已保存的显示值。"""
        from core.doi import valid_doi
        from core.metadata import clean_fields
        from core.resolver import titles_conflict

        values = clean_fields(self.parsed_data or {}, ("authors", "title", "year", "venue", "doi", "url"))
        doi = values.get("doi")
        if doi:
            for origin in (form, self._baseline):
                if origin["doi"].strip() and (valid_doi(origin["doi"]) or "").casefold() != doi.casefold():
                    raise ValueError(tr("识别的 DOI 与当前论文不符，请检查原文。", "The detected DOI differs from this paper’s DOI. Check the original."))
            if self.db:
                other = self.db.get_paper_by_doi(doi)
                if other and other["id"] != self.current_paper["id"]:
                    raise ValueError(tr("识别的 DOI 已属于论文 #{0}，请先核实附件。", "This DOI belongs to paper #{0}. Check the attachment first.").format(other['id']))
            if form["doi"].strip():
                values.pop("doi")
        if titles_conflict(form["title"], values.get("title")):
            raise ValueError(tr("识别的标题与当前论文不符，请检查原文。", "The detected title differs from this paper’s title. Check the original."))
        from core.names import same_authors
        if "authors" in values and same_authors(form["authors"], values["authors"]):
            del values["authors"]
        return {key: str(value) for key, value in values.items() if form[key].strip() != str(value)}

    def _apply_ocr_result(self):
        """OCR 自动回填仅限空白字段，不替换人工输入或已录入 DOI。"""
        form = self._form()
        self.ocr_hint.hide()
        try:
            values = self._ocr_changes(form)
        except Exception as exc:
            self.status_label.setText(str(exc) if isinstance(exc, ValueError) else tr("无法核对论文，未自动填入。", "Could not verify this paper. No fields were filled."))
            self.status_label.setStyleSheet("color: orange;")
            return
        applied = 0
        pending = {}
        for key, value in values.items():
            if not form[key].strip() and form[key] == self._baseline[key]:
                getattr(self, f"{key}_edit").setText(value)
                applied += 1
            else:
                pending[key] = value
        if pending:
            message = tr("另有 {0} 项与表单不同。", "Additional fields that differ: {0}.").format(len(pending)) if applied else tr("有 {0} 项与表单不同。", "Fields that differ: {0}.").format(len(pending))
            if "authors" in pending:
                from core.names import normalize_authors
                old = normalize_authors(form["authors"])
                old_count = old.count(";") + 1 if old else 0
                count = pending["authors"].count(";") + 1
                message = (tr("识别到 {0} 位作者，表单中有 {1} 位。", "Authors found: {0}. Authors on the form: {1}.").format(count, old_count)
                           if count != old_count else tr("识别的作者与表单不同。", "The authors differ from those on the form."))
            self.ocr_hint.setText(message + tr("点击“核对识别结果…”选择要替换的字段。", " Use Review results… to choose fields to replace."))
            self.ocr_hint.show()
        status = tr("已有值和手动清空的字段已保留。", "Existing values and fields you cleared were kept.") if pending else tr("没有可更新的识别字段。", "No recognized fields to update.")
        self.status_label.setText(tr("已补充 {0} 项，请核对后保存", "Fields filled: {0}. Review and save.").format(applied) if applied else status)
        self.status_label.setStyleSheet("color: green;" if applied else "")

    def _review_ocr_result(self):
        """仅比较当前文字与表单。重用已有结果，编辑过的文字仅在本机重算。"""
        from core.metadata import Suggestion
        from ui.metadata_dialog import MetadataDialog

        if not self.current_paper or not self._can_review():
            return
        target, db, form = self.current_paper, self.db, self._form()
        revision = self.ocr_result.document().revision()
        text = self.ocr_result.toPlainText().strip()
        if not text or text.startswith("[OCR "):
            return
        try:
            if self.parsed_data is None:
                self.parsed_data = self._extract_from_ocr(text)
            changes = self._ocr_changes(form)
            if not changes:
                self.ocr_hint.hide()
                self.status_label.setText(tr("没有可更新的识别字段，请检查原文。", "No recognized fields to update. Check the original."))
                return
            paper = {"id": target["id"], **form}
            note = tr("勾选作者将替换整个作者列表，请核对姓名、人数和顺序。", "Selecting authors replaces the entire list. Check the names, count and order.") if "authors" in changes else ""
            dialog = MetadataDialog("ocr", self, form=paper, suggestion=Suggestion(paper, changes, note))
            try:
                if dialog.exec() != QDialog.Accepted:
                    return
                selected = dialog.updates.get(target["id"], {})
            finally:
                dialog.deleteLater()
            if (self.current_paper is not target or self.db is not db or form != self._form()
                    or revision != self.ocr_result.document().revision()
                    or not selected.items() <= self._ocr_changes(form).items()):
                raise ValueError(tr("论文、表单或识别文字已变更，请重新核对。", "The paper, form or recognized text changed. Review again."))
            for key, value in selected.items():
                getattr(self, f"{key}_edit").setText(value)
            self.ocr_hint.hide()
            self.status_label.setText(tr("已应用 {0} 项到表单，请核对后保存。", "Changes applied to the form: {0}. Review and save.").format(len(selected)))
            self.status_label.setStyleSheet("")
        except Exception as exc:
            self.status_label.setText(str(exc) if isinstance(exc, ValueError) else tr("无法核对识别结果，请重试。", "Could not compare the results. Try again."))
            self.status_label.setStyleSheet("color: orange;")

    def _extract_from_ocr(self, text: str, *, llm_settings=None) -> Dict:
        from core.extractor import (
            extract_doi_from_text, extract_year_from_text, 
            extract_title_from_ocr, extract_authors_from_ocr,
            extract_emails_from_ocr, extract_venue_from_text, correct_ocr_text
        )
        
        text = correct_ocr_text(text)
        # 文本中的 DOI 是身份校验依据，不能因模型只返回题名和作者就绕过核对。
        doi = extract_doi_from_text(text)
        result = {
            "doi": doi, "url": f"https://doi.org/{doi}" if doi else None,
            "title": extract_title_from_ocr(text), "authors": extract_authors_from_ocr(text),
            "year": extract_year_from_text(text), "venue": extract_venue_from_text(text),
            "emails": extract_emails_from_ocr(text),
        }
        if llm_settings:
            from core.llm_parser import parse_with_llm
            from core.metadata import clean_fields
            from core.names import author_key

            # 模型只返回部分字段时保留本机结果，不用一个首作者覆盖完整署名。
            extra = clean_fields(parse_with_llm(text, settings=llm_settings) or {},
                                 ("title", "authors", "year", "venue"))
            if result["authors"] and "authors" in extra:
                local = [author_key(n) for n in result["authors"].split(";")]
                model = [author_key(n) for n in extra["authors"].split(";")]
                if len(local) > len(model) and local[:len(model)] == model:
                    extra.pop("authors")
            result.update(extra)
        return result
    
    def _type_changed(self):
        enabled = publication_type(self.entry_type_combo.currentData()) not in ("conference", "book")
        self.impact_factor_edit.setEnabled(enabled)
        self.if_btn.setEnabled(enabled)
        self.impact_factor_edit.setPlaceholderText("IF" if enabled else "—")

    def _show_impact(self, paper):
        value = paper.get("impact_factor")
        if publication_type(paper_entry(paper)) in ("conference", "book"):
            value = None
        self.impact_factor_edit.setText(str(value) if value is not None else "")
        self.impact_factor_edit.setToolTip(impact_tooltip(paper))

    def _form(self):
        from core.metadata import LABELS
        return {**{key: getattr(self, f"{key}_edit").text() for key in LABELS},
                "entry_type": self.entry_type_combo.currentData(), "tags": self.tag_edit.text()}

    def _save_changes(self):
        if not self.current_paper or not self.db:
            return
        from math import isfinite
        from core.doi import valid_doi

        try:
            form = self._form()
            updates = {k: v.strip() or None for k, v in form.items() if v != self._baseline[k]}
            if not updates:
                self.status_label.setText(tr("没有待保存的修改", "No changes to save"))
                return
            if updates.get("year"):
                year = updates["year"]
                if not (len(year) == 4 and year.isascii() and year.isdigit() and 1000 <= int(year) <= 2999):
                    raise ValueError(tr("年份应为四位数字。", "Enter a four-digit year."))
                updates["year"] = int(year)
            if updates.get("doi"):
                doi = valid_doi(updates["doi"])
                if not doi:
                    raise ValueError(tr("DOI 格式有误，请检查后保存。", "Check the DOI format before saving."))
                updates["doi"] = doi
            if updates.get("impact_factor"):
                factor = float(updates["impact_factor"])
                if not isfinite(factor) or factor < 0:
                    raise ValueError(tr("影响因子应为非负数。", "The impact factor must be zero or greater."))
                updates["impact_factor"] = factor
            if "entry_type" in updates:
                updates["publication_type"] = publication_type(updates["entry_type"])
                updates["entry_type"] = updates["entry_type"] or "article"
                if updates["publication_type"] in ("conference", "book"):
                    updates["impact_factor"] = None
            if ({"title", "authors", "year"} & updates.keys()
                    and "bibtex_key" not in updates and not self._baseline["bibtex_key"]):
                from core.extractor import generate_bibtex_key
                updates["bibtex_key"] = generate_bibtex_key({**self._original, **updates})
            tags = None
            if "tags" in updates:
                tags = [t.strip() for t in (updates.pop("tags") or "").split(";") if t.strip()]

            saved = self.db.save_paper_edits(self._original, updates, tags=tags, original_tags=self._tags)
            self.current_paper.update(saved)
            self._original = saved
            self._show_impact(saved)
            for key in ("doi", "bibtex_key"):
                if key in updates:
                    getattr(self, f"{key}_edit").setText(saved[key] or "")
            self._load_tags()
            self._baseline = self._form()
            self.status_label.setText(tr("已保存", "Saved"))
            self.status_label.setStyleSheet("color: green; font-weight: bold;")
            self.data_changed.emit(self.current_paper)
        except Exception as exc:
            self.status_label.setText(tr("保存失败: {0}", "Could not save: {0}").format(exc))
            self.status_label.setStyleSheet("color: red;")

    def _load_tags(self):
        tags = self.db.get_paper_tags(self.current_paper["id"]) if self.db else []
        self._tags = [t["name"] for t in tags]
        self.tag_edit.setText("; ".join(self._tags))

    def refresh_tags(self):
        if self.current_paper and self.tag_edit.text() == self._baseline["tags"]:
            self._load_tags()
            self._baseline["tags"] = self.tag_edit.text()

    def _can_review(self):
        window = self.window()
        if self.ocr_in_progress or (hasattr(window, "_library_busy") and window._library_busy()):
            self.status_label.setText(tr("请等待扫描或识别完成后再核对", "Wait for scanning or recognition to finish before reviewing."))
            return False
        return True

    def _query_one(self, mode):
        if not self._can_review() or not self.current_paper:
            return
        from ui.metadata_dialog import MetadataDialog

        # 包括还没保存的手动输入。只向表单应用勾选项，不直接更新库。
        target = self.current_paper
        form = self._form()
        dialog = MetadataDialog(mode, self, form={"id": target["id"], **form})
        try:
            if dialog.exec() != QDialog.Accepted:
                return
            if target is not self.current_paper or form != self._form():
                self.status_label.setText(tr("当前论文或输入已经改变，请重新查询", "The current paper or input changed. Search again."))
                return
            updates = dialog.updates[target["id"]]
            if updates.get("doi") and self.db:
                other = self.db.get_paper_by_doi(updates["doi"])
                if other and other["id"] != target["id"]:
                    self.status_label.setText(tr("该 DOI 已属于记录 #{0}，请在文献库检查中核对", "This DOI belongs to record #{0}. Check it in Library check.").format(other['id']))
                    return
            for key, value in updates.items():
                getattr(self, f"{key}_edit").setText(str(value))
            self.status_label.setText(tr("已填入 {0} 项，请核实后保存", "Fields filled: {0}. Review and save.").format(len(updates)))
            self.status_label.setStyleSheet("color: green;")
        finally:
            dialog.deleteLater()

    def _review_selected(self, mode, *, papers=None, smart_options=None):
        if not self.db or not self._can_review():
            return
        from core.metadata import prepare_batch
        from ui.metadata_dialog import MetadataDialog

        current = self.current_paper
        if papers is None:
            papers = self.selected_papers or ([current] if current else [])
        if not papers:
            self.status_label.setText(tr("请先选择论文", "Select a paper first."))
            return
        dirty = current["id"] if current and self._form() != self._baseline else None
        try:
            batch = prepare_batch(self.db, (p["id"] for p in papers),
                                  pdf_rows=papers if mode in ("pdf", "model", "smart", "publication") else None)
        except Exception as exc:
            QMessageBox.warning(self, tr("无法读取论文", "Could not read the paper"), str(exc))
            return
        options = {}
        if mode in ("smart", "publication"):
            if any(old.get(key) != new.get(key) for old, new in zip(papers, batch.papers)
                   for key in ("id", "title", "authors", "year", "venue", "doi")):
                QMessageBox.warning(self, tr("题录已变化", "Metadata changed"), tr("请刷新后重新选择核对范围。未联网。", "Refresh and select the scope again. No network requests were made."))
                return
            options["smart_options"] = smart_options
        if mode in ("online", "model"):
            count = sum(p["id"] != dirty for p in batch.papers)
            if not count:
                self.status_label.setText(tr("请先保存当前修改，再核对题录。", "Save your changes before reviewing metadata."))
                return
            if mode == "model":
                from core.llm_parser import load_settings
                from core.model_review import LIMIT, configuration
                config = configuration(load_settings())
                if not config:
                    QMessageBox.information(self, tr("大模型未配置", "AI model not configured"),
                        tr("请到“设置 → 扫描设置”启用大模型解析，并填写 HTTPS 服务地址、模型名称和密钥。", "Enable AI parsing in Settings → Scan settings and enter the HTTPS endpoint, model name and key."))
                    return
                prompt = (tr(
                    "将最多 {0} 篇论文首份 PDF 首页的前 {1} 个字符发送到 {2}。文字可能包含姓名、邮箱和摘要，服务可能计费。不会发送原文件。是否继续？",
                    "Send the first {1} characters of page one of the first PDF for up to {0} papers to {2}? Text may include names, emails and abstracts. Charges may apply. No files will be sent.").format(count, LIMIT, config['host']))
                options["model_settings"] = config
            else:
                prompt = (tr(
                    "将向 Crossref 和 OpenAlex 查询至多 {0} 篇论文的 DOI 或题名。不会上传附件或笔记。是否继续？",
                    "Look up DOIs or titles for up to {0} papers on Crossref and OpenAlex? No attachments or notes will be uploaded.").format(count))
            if QMessageBox.question(self, tr("确认联网核对", "Confirm online check"), prompt, QMessageBox.Yes | QMessageBox.No,
                                    QMessageBox.No) != QMessageBox.Yes:
                return
        dialog = MetadataDialog(mode, self, db=self.db, batch=batch, dirty=dirty, **options)
        try:
            if dialog.exec() != QDialog.Accepted:
                return
            if current and current["id"] in dialog.updates and self.current_paper is current:
                # 保留附件路径与 OCR 草稿，重新加载包括更新时间在内的实际数据库值。
                saved = self.db.get_paper_by_id(current["id"])
                if saved:
                    ocr, parsed = self.ocr_result.toPlainText(), self.parsed_data
                    self.load_paper({**current, **saved})
                    self.ocr_result.setPlainText(ocr)
                    self.parsed_data = parsed
                else:
                    self.load_paper(None)
            self.data_changed.emit({"action": "refresh"})
            self.status_label.setText(tr("已更新 {0} 篇论文", "Papers updated: {0}").format(len(dialog.updates)))
            if mode in ("smart", "publication") and hasattr(self.window(), "statusBar"):
                self.window().statusBar().showMessage(
                    tr("已更新 {0} 篇论文。操作前的备份位于 {1}", "Papers updated: {0}. Backup before changes: {1}").format(len(dialog.updates), dialog.backup))
            else:
                QMessageBox.information(self, tr("题录已更新", "Metadata updated"), tr("操作前的数据库备份已保存到\n{0}", "A database backup was saved before changes to\n{0}").format(dialog.backup))
        finally:
            dialog.deleteLater()

    def _resolve_doi(self):
        self._query_one("find")

    def _query_by_doi(self):
        self._query_one("doi")

    def _query_impact_factor(self):
        if self.current_paper and self._can_review():
            self.window()._update_impact(papers=[self.current_paper])

    def _update_selected_by_doi(self):
        self._review_selected("doi")

    def _update_selected_impact_factors(self):
        if self._can_review():
            self.window()._update_impact()

    def _update_selected_bibkeys(self):
        self._review_selected("bibkey")

    def _auto_tag_selected(self):
        """根据类型自动为选中文献添加期刊/会议/中文/英文标签"""
        if not self.db:
            return
        
        papers = self.selected_papers if self.selected_papers else ([self.current_paper] if self.current_paper else [])
        if not papers:
            self.status_label.setText(tr("请先选择要标记的文献", "Select papers to tag first."))
            self.status_label.setStyleSheet("color: orange;")
            return
        
        self.status_label.setText(tr("正在为 {0} 篇文献添加标签...", "Adding tags to {0} papers…").format(len(papers)))
        self.status_label.setStyleSheet("color: blue;")
        self.auto_tag_btn.setEnabled(False)
        self.status_label.repaint()
        
        try:
            tagged = 0
            
            for paper in papers:
                entry_type = paper.get('entry_type')
                publication_type = paper.get('publication_type')
                title = paper.get('title')
                
                # 调用数据库方法自动添加标签（期刊/会议 + 中文/英文）
                self.db.auto_tag_paper_by_type(
                    paper['id'],
                    entry_type=entry_type,
                    publication_type=publication_type,
                    title=title
                )
                tagged += 1
            
            self.status_label.setText(tr("标签添加完成，处理了 {0} 篇文献", "Tagging complete. Papers processed: {0}").format(tagged))
            self.status_label.setStyleSheet("color: green;")
            
            # 刷新当前论文的标签显示
            self.refresh_tags()
            
            self.data_changed.emit({'action': 'refresh'})
            
        except Exception as e:
            self.status_label.setText(tr("标签添加失败: {0}", "Could not add tags: {0}").format(e))
            self.status_label.setStyleSheet("color: red;")
        finally:
            self.auto_tag_btn.setEnabled(True)
