"""
添加论文对话框
支持通过DOI或标题检索论文信息，并可选下载PDF
"""
from PySide6.QtWidgets import (QDialog, QVBoxLayout, QHBoxLayout, QLabel, 
                                QLineEdit, QPushButton, QGroupBox, QFormLayout,
                                QProgressBar, QMessageBox, QCheckBox, QTableWidget, QTableWidgetItem, QHeaderView)
from PySide6.QtCore import QThread, Signal, QTimer
import logging
import os
import re
import requests
from typing import Dict, List, Optional
from core.i18n import tr
from core.doi import valid_doi
from core.names import normalize_authors, normalize_venue

logger = logging.getLogger(__name__)

_DOI_HINT = re.compile(
    r'^(?:doi\s*[:：]|(?:https?://)?(?:dx\.)?doi\.org(?:/|$)|10\.(?:[^\s/]*\s*/|\d{4,}(?:\s|$)))',
    re.I,
)
_DOI_ERROR = tr("DOI 格式不正确，请输入完整的 DOI，例如 10.1109/ABC.2025.1234567。", "Enter a full DOI such as 10.1109/ABC.2025.1234567.")


def _search_doi(query: str, search_type: str = 'auto') -> Optional[str]:
    """标题查询返回 None，显式输入了残缺 DOI 时不发起模糊检索。"""
    if search_type == 'title':
        return None
    doi = valid_doi(query)
    if not doi and (search_type == 'doi' or _DOI_HINT.match(query)):
        raise ValueError(_DOI_ERROR)
    return doi


def _search_results(candidates: List[Dict], target: Optional[str]) -> List[Dict]:
    """按 DOI 检索时，直查和回退结果都必须精确匹配。"""
    results = []
    seen = set()
    target = (target or '').lower()
    for candidate in candidates:
        doi = valid_doi(candidate.get('doi'))
        key = (doi or '').lower()
        if target and key != target:
            continue
        if key:
            if key in seen:
                continue
            seen.add(key)
        paper = dict(candidate)
        if 'doi' in paper:
            paper['doi'] = doi
        results.append(paper)
    return results[:10]


class SearchThread(QThread):
    """检索论文信息的线程"""
    finished = Signal(list)  # 返回检索结果列表
    error = Signal(str)
    progress = Signal(str)
    
    def __init__(self, query: str, search_type: str = 'auto'):
        super().__init__()
        self.query = query.strip()
        self.search_type = search_type  # 'doi', 'title', 'auto'
    
    def run(self):
        try:
            from core.resolver import query_crossref_by_doi, query_crossref, query_openalex
            
            doi = _search_doi(self.query, self.search_type)
            if doi:
                self.progress.emit(tr("正在通过DOI查询...", "Looking up DOI…"))
                result = query_crossref_by_doi(doi)
                if self.isInterruptionRequested():
                    return
                matches = _search_results([result], doi) if result else []
                if matches:
                    self.finished.emit(matches)
                    return

            query = doi or self.query
            self.progress.emit(tr("正在搜索Crossref...", "Searching Crossref…"))
            results = list(query_crossref(title=query))
            if self.isInterruptionRequested():
                return
            self.progress.emit(tr("正在搜索OpenAlex...", "Searching OpenAlex…"))
            results.extend(query_openalex(title=query))
            self.finished.emit(_search_results(results, doi))
            
        except Exception as e:
            logger.error(f"Search error: {e}")
            self.error.emit(str(e))


class DownloadThread(QThread):
    """下载PDF的线程"""
    finished = Signal(str)  # 返回下载的文件路径
    error = Signal(str)
    progress = Signal(int, str)  # 进度百分比, 状态文本
    
    def __init__(self, doi: str, url: str, save_dir: str, filename: str = None, *, db=None):
        super().__init__()
        self.doi = doi
        self.url = url
        self.save_dir = save_dir
        self.db = db
        self.filename = filename
    
    def run(self):
        try:
            from core.proxy import get_proxies
            proxies = get_proxies()
            
            # 尝试多种下载源
            pdf_urls = self._get_pdf_urls()
            
            for i, (source_name, pdf_url) in enumerate(pdf_urls):
                if self.isInterruptionRequested():
                    return
                self.progress.emit(int((i / len(pdf_urls)) * 50), tr("尝试: {0}...", "Trying {0}…").format(source_name))
                
                try:
                    pdf_content = self._try_download(pdf_url, proxies, source_name)
                    
                    if pdf_content and not self.isInterruptionRequested():
                        save_path = self._save_download(pdf_content)
                        self.progress.emit(100, tr("下载完成 ({0})", "Downloaded from {0}").format(source_name))
                        self.finished.emit(save_path)
                        return
                        
                except Exception as e:
                    logger.warning(f"Download failed from {source_name}: {e}")
                    continue
            
            self.error.emit(tr(
                "无法从任何源下载PDF\n\n提示：如果您有机构订阅，请确保：\n1. 已连接校园网或VPN\n2. 在设置中配置了正确的代理",
                "No PDF was available from any source.\n\nIf you have an institutional subscription, check your campus network or VPN connection and the proxy in Settings."))
            
        except Exception as e:
            logger.error(f"Download error: {e}")
            self.error.emit(str(e))
    
    def _save_download(self, content: bytes) -> str:
        """独占创建新文件，重名时保留已有 PDF。"""
        from core.scanner import library_path, registered_paths

        registered = registered_paths(self.db) if self.db else set()
        filename = os.path.basename(self.filename or self._generate_filename())
        stem, ext = os.path.splitext(filename)
        index = 0
        while True:
            path = os.path.join(self.save_dir, filename)
            try:
                if library_path(path, self.save_dir, registered) in registered:
                    raise FileExistsError(path)
                output = open(path, 'xb')
            except FileExistsError:
                index += 1
                filename = f"{stem}_{index}{ext}"
                continue
            try:
                with output:
                    output.write(content)
            except OSError:
                os.remove(path)
                raise
            return path

    def _try_download(self, url: str, proxies: dict, source_name: str) -> Optional[bytes]:
        """尝试从指定URL下载PDF"""
        headers = {
            'User-Agent': 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36',
            'Accept': 'application/pdf,*/*',
            'Accept-Language': 'en-US,en;q=0.9,zh-CN;q=0.8,zh;q=0.7',
        }
        
        # Unpaywall需要特殊处理
        if source_name == 'Unpaywall':
            return self._try_unpaywall(url, proxies, headers)
        
        with requests.get(url, headers=headers, proxies=proxies,
                          timeout=60, stream=True, allow_redirects=True) as response:
            response.raise_for_status()
            total_size = int(response.headers.get('content-length') or 0)
            content = bytearray()
            for chunk in response.iter_content(chunk_size=8192):
                if self.isInterruptionRequested():
                    return None
                content.extend(chunk)
                if total_size > 0:
                    progress = 50 + int((len(content) / total_size) * 50)
                    self.progress.emit(progress, tr("下载中... {0}KB", "Downloading… {0} KB").format(len(content) // 1024))

        # 登录页和错误页可能也带有 application/pdf 响应头。
        return bytes(content) if content.startswith(b'%PDF-') else None

    def _try_unpaywall(self, url: str, proxies: dict, headers: dict) -> Optional[bytes]:
        """通过Unpaywall API获取开放获取PDF"""
        try:
            response = requests.get(url, headers=headers, proxies=proxies, timeout=30)
            if response.status_code == 200:
                data = response.json()
                # 获取最佳开放获取链接
                best_oa = data.get('best_oa_location')
                if best_oa:
                    pdf_url = best_oa.get('url_for_pdf') or best_oa.get('url')
                    if pdf_url:
                        self.progress.emit(60, tr("找到开放获取链接...", "Found an open access link…"))
                        return self._try_download(pdf_url, proxies, "Open Access")
        except Exception as e:
            logger.warning(f"Unpaywall failed: {e}")
        return None
    
    def _get_pdf_urls(self) -> List[tuple]:
        """获取可能的PDF下载链接，返回 (来源名称, URL) 列表"""
        urls = []
        
        if self.doi:
            # 1. 出版商直接链接（需要机构订阅）
            # IEEE
            if '10.1109' in self.doi:
                # IEEE Xplore PDF链接格式
                # 从DOI提取文章ID
                urls.append(("IEEE Xplore", f"https://ieeexplore.ieee.org/stampPDF/getPDF.jsp?tp=&arnumber={self._extract_ieee_id()}&ref="))
                urls.append(("IEEE Direct", f"https://doi.org/{self.doi}"))
            
            # Elsevier (ScienceDirect)
            elif '10.1016' in self.doi:
                urls.append(("ScienceDirect", f"https://doi.org/{self.doi}"))
            
            # Springer
            elif '10.1007' in self.doi:
                urls.append(("Springer", f"https://link.springer.com/content/pdf/{self.doi}.pdf"))
                urls.append(("Springer Direct", f"https://doi.org/{self.doi}"))
            
            # Wiley
            elif '10.1002' in self.doi:
                urls.append(("Wiley", f"https://doi.org/{self.doi}"))
            
            # ACM
            elif '10.1145' in self.doi:
                urls.append(("ACM DL", f"https://dl.acm.org/doi/pdf/{self.doi}"))
            
            # 2. DOI直接解析（通用）
            urls.append(("DOI Resolver", f"https://doi.org/{self.doi}"))
            
            # 3. Unpaywall (合法开放获取)
            urls.append(("Unpaywall", f"https://api.unpaywall.org/v2/{self.doi}?email=biomanager@example.com"))
            
            # 4. arXiv (如果有)
            if 'arxiv' in self.doi.lower():
                arxiv_id = self.doi.split('/')[-1]
                urls.append(("arXiv", f"https://arxiv.org/pdf/{arxiv_id}.pdf"))
        
        # 5. 直接URL
        if self.url:
            urls.append(("Direct URL", self.url))
        
        return urls
    
    def _extract_ieee_id(self) -> str:
        """从IEEE DOI中提取文章ID"""
        # IEEE DOI格式: 10.1109/TIFS.2024.1234567
        # 文章ID通常是最后的数字部分
        if self.doi:
            parts = self.doi.split('.')
            for part in reversed(parts):
                if part.isdigit():
                    return part
            # 尝试从最后一部分提取数字
            last_part = self.doi.split('/')[-1]
            numbers = re.findall(r'\d+', last_part)
            if numbers:
                return numbers[-1]
        return ""
    
    def _generate_filename(self) -> str:
        """生成PDF文件名"""
        if self.doi:
            # 使用DOI生成文件名，替换特殊字符
            safe_doi = re.sub(r'[<>:"/\\|?*]', '_', self.doi)
            return f"{safe_doi}.pdf"
        return "downloaded_paper.pdf"


class AddPaperDialog(QDialog):
    """添加论文对话框"""
    
    paper_added = Signal(dict)  # 论文添加成功信号
    
    def __init__(self, parent=None, db=None, root_dir=None):
        super().__init__(parent)
        self.db = db
        self.root_dir = root_dir
        self.search_results = []
        self.selected_paper = None
        self.search_thread = None
        self.download_thread = None
        self._cancelled = False
        self._download_on_selection = True
        
        self.setWindowTitle(tr("添加论文", "Add paper"))
        self.setMinimumSize(700, 600)
        self._setup_ui()
    
    def reject(self):
        """取消时等待正在进行的请求退出，避免关闭窗口后又写入文献。"""
        self._cancelled = True
        for worker in (self.search_thread, self.download_thread):
            if worker and worker.isRunning():
                worker.requestInterruption()
                self.cancel_btn.setText(tr("正在取消…", "Canceling…"))
                self.cancel_btn.setEnabled(False)
                QTimer.singleShot(50, self.reject)
                return
        super().reject()

    def _setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(15)
        
        # 搜索区域
        search_group = QGroupBox(tr("搜索论文", "Find a paper"))
        search_layout = QVBoxLayout()
        
        hint_label = QLabel(tr("输入 DOI 或标题检索，也可直接在下方填写论文详情。", "Search by DOI or title, or fill in the paper details below."))
        hint_label.setStyleSheet("color: gray; font-size: 11px;")
        search_layout.addWidget(hint_label)
        
        search_input_layout = QHBoxLayout()
        self.search_input = QLineEdit()
        self.search_input.setPlaceholderText(tr("输入DOI或论文标题...", "Enter a DOI or paper title…"))
        self.search_input.returnPressed.connect(self._on_search)
        search_input_layout.addWidget(self.search_input)
        
        self.search_btn = QPushButton(tr("搜索", "Search"))
        self.search_btn.clicked.connect(self._on_search)
        search_input_layout.addWidget(self.search_btn)

        self.manual_btn = QPushButton(tr("清空并手动录入", "Clear and enter manually"))
        self.manual_btn.clicked.connect(self._manual_entry)
        search_input_layout.addWidget(self.manual_btn)
        
        search_layout.addLayout(search_input_layout)
        
        self.search_status = QLabel("")
        self.search_status.setStyleSheet("color: blue;")
        search_layout.addWidget(self.search_status)
        
        search_group.setLayout(search_layout)
        layout.addWidget(search_group)
        
        # 搜索结果表格
        results_group = QGroupBox(tr("搜索结果（点击选择）", "Results (click to select)"))
        results_layout = QVBoxLayout()
        
        self.results_table = QTableWidget()
        self.results_table.setColumnCount(4)
        self.results_table.setHorizontalHeaderLabels([tr("标题", "Title"), tr("作者", "Authors"), tr("年份", "Year"), tr("期刊/会议", "Journal / conference")])
        self.results_table.horizontalHeader().setSectionResizeMode(0, QHeaderView.Stretch)
        self.results_table.horizontalHeader().setSectionResizeMode(1, QHeaderView.ResizeToContents)
        self.results_table.horizontalHeader().setSectionResizeMode(2, QHeaderView.ResizeToContents)
        self.results_table.horizontalHeader().setSectionResizeMode(3, QHeaderView.ResizeToContents)
        self.results_table.setSelectionBehavior(QTableWidget.SelectRows)
        self.results_table.setSelectionMode(QTableWidget.SingleSelection)
        self.results_table.itemSelectionChanged.connect(self._on_result_selected)
        self.results_table.setMaximumHeight(200)
        
        results_layout.addWidget(self.results_table)
        results_group.setLayout(results_layout)
        layout.addWidget(results_group)
        
        # 论文详情（可编辑）
        self.detail_group = QGroupBox(tr("论文详情", "Paper details"))
        detail_layout = QFormLayout()
        detail_layout.setSpacing(8)
        
        self.title_edit = QLineEdit()
        detail_layout.addRow(tr("标题:", "Title"), self.title_edit)
        
        self.authors_edit = QLineEdit()
        self.authors_edit.setPlaceholderText(tr("作者1; 作者2; ...", "Author 1; Author 2; …"))
        detail_layout.addRow(tr("作者:", "Authors"), self.authors_edit)
        
        self.year_edit = QLineEdit()
        self.year_edit.setMaximumWidth(100)
        detail_layout.addRow(tr("年份:", "Year"), self.year_edit)
        
        self.venue_edit = QLineEdit()
        detail_layout.addRow(tr("期刊/会议:", "Journal / conference"), self.venue_edit)
        
        self.doi_edit = QLineEdit()
        detail_layout.addRow("DOI:", self.doi_edit)
        
        self.url_edit = QLineEdit()
        detail_layout.addRow("URL:", self.url_edit)
        
        self.detail_group.setLayout(detail_layout)
        layout.addWidget(self.detail_group)
        
        # PDF下载选项
        download_group = QGroupBox(tr("PDF下载", "PDF download"))
        download_layout = QVBoxLayout()
        
        self.download_check = QCheckBox(tr("尝试下载PDF到文献库根目录", "Try to download the PDF to the library root folder"))
        self.download_check.clicked.connect(self._remember_download_choice)
        download_layout.addWidget(self.download_check)
        
        download_hint = QLabel(tr("注意：PDF下载依赖开放获取源，部分论文可能无法下载", "Some papers may be unavailable from open access sources."))
        download_hint.setStyleSheet("color: gray; font-size: 11px;")
        download_layout.addWidget(download_hint)
        
        self.download_progress = QProgressBar()
        self.download_progress.setVisible(False)
        download_layout.addWidget(self.download_progress)
        
        self.download_status = QLabel("")
        self.download_status.setVisible(False)
        download_layout.addWidget(self.download_status)
        
        download_group.setLayout(download_layout)
        layout.addWidget(download_group)
        
        # 按钮
        btn_layout = QHBoxLayout()
        btn_layout.addStretch()
        
        self.add_btn = QPushButton(tr("添加论文", "Add paper"))
        self.add_btn.setEnabled(False)
        self.add_btn.clicked.connect(self._on_add_paper)
        self.title_edit.textChanged.connect(self._on_identity_changed)
        self.doi_edit.textChanged.connect(self._on_identity_changed)
        btn_layout.addWidget(self.add_btn)
        
        self.cancel_btn = QPushButton(tr("取消", "Cancel"))
        self.cancel_btn.clicked.connect(self.reject)
        btn_layout.addWidget(self.cancel_btn)
        
        layout.addLayout(btn_layout)

        # 搜索框已单独处理回车，其他编辑框的回车不能重复检索或提交。
        for button in (self.search_btn, self.manual_btn, self.add_btn, self.cancel_btn):
            button.setAutoDefault(False)

    def _set_busy(self, busy):
        for widget in (self.search_input, self.search_btn, self.manual_btn, self.results_table,
                       self.detail_group, self.download_check):
            widget.setEnabled(not busy)
        self._update_add_state()

    def _update_add_state(self):
        self.add_btn.setEnabled(self.search_btn.isEnabled() and bool(self.title_edit.text().strip()))

    def _remember_download_choice(self, checked):
        self._download_on_selection = checked

    def _matches_selection(self):
        if not self.selected_paper:
            return False
        doi = valid_doi(self.doi_edit.text()) or ''
        original = valid_doi(self.selected_paper.get('doi')) or ''
        title = self.title_edit.text().casefold().split()
        return (doi.lower() == original.lower() and
                title == (self.selected_paper.get('title') or '').casefold().split())

    def _on_identity_changed(self):
        self._update_add_state()
        if self.selected_paper and not self._matches_selection():
            # 改换论文后需主动选择下载，避免下载原检索结果的 PDF。
            self.download_check.setChecked(False)
            if self.url_edit.text().strip() == (self.selected_paper.get('url') or '').strip():
                self.url_edit.clear()

    def _manual_entry(self):
        self.search_input.clear()
        self.search_status.clear()
        self.results_table.setRowCount(0)
        self.search_results = []
        self._fill_details(None)
        self.title_edit.setFocus()
    
    def _on_search(self):
        """执行搜索"""
        if self._cancelled or not self.search_btn.isEnabled():
            return
        query = self.search_input.text().strip()
        if not query:
            QMessageBox.warning(self, tr("提示", "Note"), tr("请输入DOI或论文标题", "Enter a DOI or paper title."))
            return
        try:
            _search_doi(query)
        except ValueError as exc:
            QMessageBox.warning(self, tr("提示", "Note"), str(exc))
            return
        
        self._set_busy(True)
        if self.selected_paper:
            self._fill_details(None)
        self.search_status.setText(tr("搜索中...", "Searching…"))
        self.search_status.setStyleSheet("color: blue;")
        self.results_table.setRowCount(0)
        self.search_results = []
        
        self.search_thread = SearchThread(query)
        self.search_thread.finished.connect(self._on_search_finished)
        self.search_thread.error.connect(self._on_search_error)
        self.search_thread.progress.connect(lambda msg: self.search_status.setText(msg))
        self.search_thread.start()
    
    def _on_search_finished(self, results: List[Dict]):
        """搜索完成"""
        if self._cancelled:
            return
        self._set_busy(False)
        # 只在回填时规范化在线数据，保留之后手动修订的姓名和刊名。
        self.search_results = [
            dict(p, authors=normalize_authors(p.get('authors') or ''),
                 venue=normalize_venue(p.get('venue') or ''))
            for p in results
        ]
        
        if not results:
            self.search_status.setText(tr("未找到匹配的论文，可在下方手动填写。", "No matches. You can enter the details below."))
            self.search_status.setStyleSheet("color: orange;")
            return
        
        self.search_status.setText(tr("找到 {0} 条结果", "Results found: {0}").format(len(results)))
        self.search_status.setStyleSheet("color: green;")
        
        # 填充表格
        self.results_table.setRowCount(len(results))
        for i, paper in enumerate(self.search_results):
            self.results_table.setItem(i, 0, QTableWidgetItem((paper.get('title') or '')[:80]))
            authors = paper.get('authors') or ''
            if len(authors) > 50:
                authors = authors[:50] + '...'
            self.results_table.setItem(i, 1, QTableWidgetItem(authors))
            self.results_table.setItem(i, 2, QTableWidgetItem(str(paper.get('year') or '')))
            self.results_table.setItem(i, 3, QTableWidgetItem((paper.get('venue') or '')[:30]))
        
        # 自动选择第一条
        if results:
            self.results_table.selectRow(0)
    
    def _on_search_error(self, error: str):
        """搜索出错"""
        if self._cancelled:
            return
        self._set_busy(False)
        self.search_status.setText(tr("搜索失败: {0}", "Search failed: {0}").format(error))
        self.search_status.setStyleSheet("color: red;")
    
    def _on_result_selected(self):
        """选择搜索结果"""
        selected = self.results_table.selectedItems()
        if not selected:
            return
        
        row = selected[0].row()
        if row < len(self.search_results):
            self._fill_details(self.search_results[row])

    def _fill_details(self, paper: Optional[Dict]):
        self.selected_paper = None
        fields = paper or {}
        self.title_edit.setText(fields.get('title') or '')
        self.authors_edit.setText(fields.get('authors') or '')
        self.year_edit.setText(str(fields.get('year') or ''))
        self.venue_edit.setText(fields.get('venue') or '')
        self.doi_edit.setText(fields.get('doi') or '')
        self.url_edit.setText(fields.get('url') or '')
        self.selected_paper = paper
        self.download_check.setChecked(bool(paper and self._download_on_selection))
        self.download_progress.hide()
        self.download_status.hide()
        self._update_add_state()
    
    def _on_add_paper(self):
        """添加论文"""
        if self._cancelled or not self.search_btn.isEnabled():
            return
        if not self.db:
            QMessageBox.warning(self, tr("错误", "Error"), tr("数据库未连接", "Database disconnected"))
            return
        
        title = self.title_edit.text().strip()
        if not title:
            QMessageBox.warning(self, tr("提示", "Note"), tr("请输入论文标题", "Enter the paper title."))
            return
        raw_doi = self.doi_edit.text().strip()
        doi = valid_doi(raw_doi)
        if raw_doi and not doi:
            QMessageBox.warning(self, tr("提示", "Note"), _DOI_ERROR)
            self.doi_edit.setFocus()
            return
        year = self.year_edit.text().strip()
        if year and not re.fullmatch(r"[12][0-9]{3}", year):
            QMessageBox.warning(self, tr("提示", "Note"), tr("年份应为四位数字，也可以留空。", "Enter a four-digit year or leave it blank."))
            self.year_edit.setFocus()
            return
        
        # 收集论文信息
        paper_data = {
            'title': title,
            'authors': self.authors_edit.text().strip(),
            'year': int(year) if year else None,
            'venue': self.venue_edit.text().strip(),
            'doi': doi,
            'url': self.url_edit.text().strip(),
        }
        
        if self._matches_selection():
            for field in ('volume', 'issue', 'pages'):
                paper_data[field] = self.selected_paper.get(field)

        # 检测出版物类型
        from core.resolver import detect_publication_type
        published = None
        if (doi and self._matches_selection()
                and paper_data['venue'] == (self.selected_paper.get('venue') or '')):
            published = {'journal-article': 'journal', 'proceedings-article': 'conference'}.get(
                self.selected_paper.get('type'))
        publication_type = published or detect_publication_type(paper_data['venue'])
        paper_data['publication_type'] = publication_type
        
        # 生成BibTeX key
        from core.extractor import generate_bibtex_key
        paper_data['bibtex_key'] = generate_bibtex_key(paper_data)
        
        # 如果需要下载PDF
        if self.download_check.isChecked() and paper_data.get('doi') and self.root_dir:
            try:
                if not self._already_added(paper_data['doi']):
                    self._start_download(paper_data)
            except Exception as e:
                QMessageBox.critical(self, tr("错误", "Error"), tr("无法添加论文: {0}", "Could not add paper: {0}").format(e))
        else:
            self._save_paper(paper_data)
    
    def _already_added(self, doi: Optional[str]) -> bool:
        if not doi:
            return False
        existing = self.db.get_paper_by_doi(doi)
        if not existing:
            return False
        QMessageBox.information(
            self, tr("文献已存在", "Paper already exists"),
            tr("该 DOI 已收录：{0}\n可在列表中编辑已有条目或右键绑定 PDF。", "This DOI is already in your library: {0}\nEdit the existing entry or right-click it to link a PDF.").format(existing.get('title') or doi)
        )
        return True

    def _start_download(self, paper_data: Dict):
        """开始下载PDF"""
        self._set_busy(True)
        self.download_progress.setVisible(True)
        self.download_progress.setValue(0)
        self.download_status.setVisible(True)
        self.download_status.setText(tr("准备下载...", "Preparing download…"))
        
        self.download_thread = DownloadThread(
            doi=paper_data.get('doi'),
            url=paper_data.get('url'),
            save_dir=self.root_dir, db=self.db
        )
        self.download_thread.finished.connect(lambda path: self._on_download_finished(path, paper_data))
        self.download_thread.error.connect(lambda err: self._on_download_error(err, paper_data))
        self.download_thread.progress.connect(self._on_download_progress)
        self.download_thread.start()
    
    def _on_download_progress(self, percent: int, status: str):
        """下载进度更新"""
        self.download_progress.setValue(percent)
        self.download_status.setText(status)
    
    def _on_download_finished(self, pdf_path: str, paper_data: Dict):
        """下载完成"""
        if self._cancelled:
            return
        self._set_busy(False)
        self.download_status.setText(tr("下载成功: {0}", "Downloaded {0}").format(os.path.basename(pdf_path)))
        self.download_status.setStyleSheet("color: green;")
        
        # 关联PDF文件
        rel_path = os.path.relpath(pdf_path, self.root_dir)
        paper_data['file_path'] = rel_path
        
        self._save_paper(paper_data, pdf_path)
    
    def _on_download_error(self, error: str, paper_data: Dict):
        """下载失败"""
        if self._cancelled:
            return
        self._set_busy(False)
        self.download_status.setText(tr("下载失败: {0}", "Download failed: {0}").format(error))
        self.download_status.setStyleSheet("color: orange;")
        
        # 询问是否仍然添加论文（不带PDF）
        reply = QMessageBox.question(
            self, tr("下载失败", "Download failed"),
            tr("PDF下载失败: {0}\n\n是否仍然添加论文条目（不带PDF文件）？", "PDF download failed: {0}\n\nAdd the paper without a PDF?").format(error),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.Yes
        )
        
        if reply == QMessageBox.Yes:
            self._save_paper(paper_data)
    
    def _save_paper(self, paper_data: Dict, pdf_path: str = None):
        """保存论文到数据库"""
        try:
            # 下载期间后台扫描可能已收录同一 DOI。
            if self._already_added(paper_data.get('doi')):
                return

            pdf = None
            if pdf_path:
                from core.scanner import get_file_info, library_path

                pdf = get_file_info(pdf_path)
                if pdf.get("error"):
                    raise OSError(pdf["error"])
                pdf["path"] = library_path(pdf_path, self.root_dir)
                pdf["parse_status"] = "success"

            fields = {key: paper_data.get(key) for key in (
                "title", "authors", "year", "venue", "doi", "url", "bibtex_key",
                "volume", "issue", "pages"
            )}
            fields.update(
                entry_type='inproceedings' if paper_data.get('publication_type') == 'conference' else 'article',
                publication_type=paper_data.get('publication_type', 'other'),
                confidence=100, source='manual',
            )
            from core.funding_check import read_grants
            hits = read_grants(pdf_path, pdf["sha256"]) if pdf else None
            paper_id = self.db.save_import(pdf, fields=fields, funding_hits=hits)
            paper_data['id'] = paper_id
            self.paper_added.emit(paper_data)
            
            QMessageBox.information(self, tr("成功", "Success"),
                tr("论文已添加: {0}...", "Paper added: {0}…").format(paper_data.get('title', '')[:50]))
            self.accept()
            
        except Exception as e:
            logger.error(f"Failed to save paper: {e}")
            QMessageBox.critical(self, tr("错误", "Error"), tr("保存失败: {0}", "Could not save: {0}").format(e))
            self._update_add_state()
