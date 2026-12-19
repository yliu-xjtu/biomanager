from PySide6.QtWidgets import (QWidget, QHBoxLayout, QFormLayout, QLineEdit,
                                QTextEdit, QPushButton, QLabel, QFileDialog, QMessageBox,
                                QGroupBox, QComboBox, QFrame, QVBoxLayout)
from PySide6.QtCore import Qt, Signal, Slot
from PySide6.QtGui import QPainter, QPen, QBrush
from typing import Dict, Any, Callable, Optional
import os

from ui.file_opener import open_local_path
from ui.ocr_worker import finish_ocr, start_ocr
from ui.patent_review import CertificateLookup, InventorReviewDialog, PatentReviewDialog, check_numbers


class PatentValidationIndicator(QFrame):
    def __init__(self, parent=None):
        super().__init__(parent)
        self.setFixedSize(24, 24)
        self.validation_state = None
        self._update_visual()
    
    def set_valid(self, is_valid: bool, message: str = ""):
        self.validation_state = is_valid
        self.setToolTip(message or ("专利号校验通过" if is_valid else "专利号格式错误"))
        self._update_visual()
        self.update()
    
    def clear(self):
        self.validation_state = None
        self.setToolTip("")
        self._update_visual()
        self.update()
    
    def _update_visual(self):
        if self.validation_state is None:
            self.setStyleSheet("background-color: transparent; border: none;")
        elif self.validation_state:
            self.setStyleSheet("""
                QFrame {
                    background-color: #4CAF50;
                    border-radius: 12px;
                    border: 2px solid #388E3C;
                }
            """)
        else:
            self.setStyleSheet("""
                QFrame {
                    background-color: #f44336;
                    border-radius: 12px;
                    border: 2px solid #D32F2F;
                }
            """)
    
    def paintEvent(self, event):
        super().paintEvent(event)
        if self.validation_state is None:
            return
        
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        
        if self.validation_state:
            painter.setPen(QPen(Qt.white, 2, Qt.SolidLine))
            painter.setBrush(QBrush(Qt.white, Qt.SolidPattern))
            painter.drawLine(7, 12, 10, 15)
            painter.drawLine(10, 15, 17, 8)
        else:
            painter.setPen(QPen(Qt.white, 2, Qt.SolidLine))
            painter.setBrush(QBrush(Qt.white, Qt.SolidPattern))
            painter.drawLine(8, 8, 16, 16)
            painter.drawLine(16, 8, 8, 16)


class PatentDetailPanel(QWidget):
    data_changed = Signal(int)
    
    def __init__(self, parent=None):
        super().__init__(parent)
        self.db = None
        self.current_patent = None
        self.get_abs_path = None
        self.ocr_in_progress = False
        self.parsed_data = None
        self._setup_ui()
        self.load_patent(None)
    
    def set_database(self, db, get_abs_path: Callable, patent_model=None):
        self.db = db
        self.get_abs_path = get_abs_path
        self.patent_model = patent_model
    
    def _setup_ui(self):
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        
        # 表单布局
        form_layout = QFormLayout()
        form_layout.setSpacing(8)
        
        # 发明名称
        self.title_edit = QLineEdit()
        self.title_edit.setPlaceholderText("发明名称")
        form_layout.addRow("发明名称:", self.title_edit)
        
        # 专利类型
        self.patent_type_combo = QComboBox()
        self.patent_type_combo.addItems(["发明", "实用新型", "外观设计"])
        form_layout.addRow("专利类型:", self.patent_type_combo)
        
        # 专利号
        patent_number_layout = QHBoxLayout()
        self.patent_number_edit = QLineEdit()
        self.patent_number_edit.setPlaceholderText("如: ZL202211551727.X")
        self.patent_number_edit.textChanged.connect(self._on_patent_number_changed)
        patent_number_layout.addWidget(self.patent_number_edit)
        
        self.patent_validation = PatentValidationIndicator()
        patent_number_layout.addWidget(self.patent_validation)
        self.number_btn = QPushButton("补识专利号")
        self.number_btn.setToolTip("在本机重新读取证书，校验后只填入缺失的专利号")
        self.number_btn.clicked.connect(lambda: self._review_certificate(number_only=True))
        patent_number_layout.addWidget(self.number_btn)
        
        form_layout.addRow("专利号:", patent_number_layout)
        
        # 授权公告号
        self.grant_number_edit = QLineEdit()
        self.grant_number_edit.setPlaceholderText("如: CN116055099B")
        form_layout.addRow("授权公告号:", self.grant_number_edit)
        
        # 发明人
        inventors_layout = QHBoxLayout()
        self.inventors_edit = QLineEdit()
        self.inventors_edit.setPlaceholderText("多个发明人用分号分隔")
        inventors_layout.addWidget(self.inventors_edit, 1)
        self.inventors_btn = QPushButton("补识发明人")
        self.inventors_btn.setToolTip("在本机对照证书首页与 OCR 文本，比较、修改并确认发明人名单")
        self.inventors_btn.clicked.connect(self.review_inventors)
        self.inventors_edit.textChanged.connect(self._sync_review_buttons)
        inventors_layout.addWidget(self.inventors_btn)
        form_layout.addRow("发明人:", inventors_layout)
        
        # 专利权人
        self.patentee_edit = QLineEdit()
        self.patentee_edit.setPlaceholderText("专利权人")
        form_layout.addRow("权利人:", self.patentee_edit)
        
        # 申请日期
        self.application_date_edit = QLineEdit()
        self.application_date_edit.setPlaceholderText("YYYY-MM-DD")
        form_layout.addRow("申请日期:", self.application_date_edit)
        
        # 授权日期
        self.grant_date_edit = QLineEdit()
        self.grant_date_edit.setPlaceholderText("YYYY-MM-DD")
        form_layout.addRow("授权日期:", self.grant_date_edit)
        
        # 官方链接 - 隐藏
        self.url_edit = QLineEdit()
        self.url_edit.setVisible(False)
        
        layout.addLayout(form_layout)
        
        # OCR识别区域（替代原来的摘要框）
        ocr_group = QGroupBox("OCR识别")
        ocr_layout = QVBoxLayout()
        
        # 状态标签
        self.status_label = QLabel("点击'触发OCR'识别证书内容")
        self.status_label.setStyleSheet("color: gray; font-size: 12px;")
        self.status_label.setWordWrap(True)
        self.status_label.setTextFormat(Qt.PlainText)
        ocr_layout.addWidget(self.status_label)
        
        # OCR结果显示框
        self.ocr_result = QTextEdit()
        self.ocr_result.setMaximumHeight(150)
        self.ocr_result.setPlaceholderText("OCR识别结果将显示在这里，也可手动粘贴文本进行解析")
        ocr_layout.addWidget(self.ocr_result)
        
        # OCR按钮组
        ocr_btn_layout = QHBoxLayout()
        
        self.ocr_btn = QPushButton("触发OCR")
        self.ocr_btn.clicked.connect(self._trigger_ocr)
        ocr_btn_layout.addWidget(self.ocr_btn)
        
        self.parse_btn = QPushButton("解析并应用")
        self.parse_btn.clicked.connect(self._parse_ocr_text)
        self.parse_btn.setToolTip("解析文本并自动应用到表单字段")
        ocr_btn_layout.addWidget(self.parse_btn)
        
        self.review_btn = QPushButton("从证书核对…")
        self.review_btn.setToolTip("在本机读取关联证书，逐项选择要补充或更正的信息")
        self.review_btn.clicked.connect(self._review_certificate)
        ocr_btn_layout.addWidget(self.review_btn)
        ocr_layout.addLayout(ocr_btn_layout)
        self.model_btn = QPushButton("用大模型核对文字…")
        self.model_btn.setToolTip("先触发 OCR 或粘贴文字，再核对发明名称、发明人分隔和权利人")
        self.model_btn.clicked.connect(self._review_text)
        ocr_layout.addWidget(self.model_btn)
        ocr_group.setLayout(ocr_layout)
        layout.addWidget(ocr_group)
        
        # 标签编辑
        tag_layout = QHBoxLayout()
        tag_layout.addWidget(QLabel("标签:"))
        self.tag_edit = QLineEdit()
        self.tag_edit.setPlaceholderText("标签1; 标签2; ...")
        tag_layout.addWidget(self.tag_edit, 1)
        layout.addLayout(tag_layout)
        
        # 证书文件组 - 暂时隐藏
        # file_group = QGroupBox("证书文件")
        # file_layout = QVBoxLayout()
        # 
        # file_btn_layout = QHBoxLayout()
        # self.file_path_edit = QLineEdit()
        # self.file_path_edit.setReadOnly(True)
        # file_btn_layout.addWidget(self.file_path_edit)
        # 
        # self.file_btn = QPushButton("选择文件")
        # self.file_btn.clicked.connect(self._select_file)
        # file_btn_layout.addWidget(self.file_btn)
        # file_layout.addLayout(file_btn_layout)
        # 
        # open_btn_layout = QHBoxLayout()
        # self.open_file_btn = QPushButton("打开证书")
        # self.open_file_btn.clicked.connect(self._open_file)
        # self.open_file_btn.setEnabled(False)
        # open_btn_layout.addWidget(self.open_file_btn)
        # open_btn_layout.addStretch()
        # file_layout.addLayout(open_btn_layout)
        # 
        # file_group.setLayout(file_layout)
        # layout.addWidget(file_group)
        
        # 保留file_path_edit但隐藏
        self.file_path_edit = QLineEdit()
        self.file_path_edit.setVisible(False)
        self.open_file_btn = QPushButton()
        self.open_file_btn.setVisible(False)
        
        layout.addStretch()
        
        # 保存和删除按钮
        btn_layout = QHBoxLayout()
        
        self.save_btn = QPushButton("保存")
        self.save_btn.clicked.connect(self._save)
        btn_layout.addWidget(self.save_btn)
        
        self.delete_btn = QPushButton("删除")
        self.delete_btn.clicked.connect(self._delete)
        btn_layout.addWidget(self.delete_btn)
        
        layout.addLayout(btn_layout)
    
    def _on_patent_number_changed(self, text: str):
        """专利号输入变化时实时验证"""
        from core.extractor import validate_patent_number
        from core.patent_fields import checked_number
        self._sync_review_buttons()
        if not text or not text.strip():
            self.patent_validation.clear()
            return
        
        is_valid, message = validate_patent_number(text)
        if is_valid and not checked_number(text):
            is_valid, message = False, "专利号校验位不符，请对照证书。"
        self.patent_validation.set_valid(is_valid, message)

    def _sync_review_buttons(self):
        attached = bool(self.current_patent and self.current_patent.get("file_path"))
        self.review_btn.setEnabled(attached and not self.ocr_in_progress)
        self.inventors_btn.setText("核对发明人" if self.inventors_edit.text().strip() else "补识发明人")
        self.inventors_btn.setEnabled(attached and not self.ocr_in_progress)
        self.number_btn.setVisible(attached and not (self.current_patent.get("patent_number") or "").strip()
                                   and not self.patent_number_edit.text().strip())
        self.number_btn.setEnabled(not self.ocr_in_progress)
        self.model_btn.setEnabled(bool(self.current_patent) and not self.ocr_in_progress)
    
    def load_patent(self, patent: Optional[Dict[str, Any]]):
        self.current_patent = patent
        self._sync_review_buttons()
        self.ocr_result.clear()
        self.parsed_data = None
        self.status_label.setText("点击'触发OCR'识别证书内容")
        self.status_label.setStyleSheet("color: gray;")
        
        if not patent:
            self.title_edit.clear()
            self.patent_type_combo.setCurrentIndex(0)
            self.patent_number_edit.clear()
            self.patent_validation.clear()
            self.grant_number_edit.clear()
            self.inventors_edit.clear()
            self.patentee_edit.clear()
            self.application_date_edit.clear()
            self.grant_date_edit.clear()
            self.url_edit.clear()
            self.file_path_edit.clear()
            self.tag_edit.clear()
            self.open_file_btn.setEnabled(False)
            self.save_btn.setEnabled(False)
            self.delete_btn.setEnabled(False)
            self._original = {}
            self._tags = []
            self._baseline = self._form()
            return

        try:
            tags = self.db.get_patent_tags(patent["id"]) if self.db else []
        except Exception as exc:
            self.load_patent(None)
            self.status_label.setText(f"无法加载证书标签：{exc}")
            self.status_label.setStyleSheet("color: red;")
            return
        self._fill_fields(patent, [t["name"] for t in tags])
        if not self.patent_number_edit.text().strip() and patent.get("file_path"):
            self.status_label.setText("专利号为空。点击“补识专利号”在本机核对，确认后保存。")
            self.status_label.setStyleSheet("")
        elif not self.inventors_edit.text().strip() and patent.get("file_path"):
            self.status_label.setText("发明人为空。点击“补识发明人”对照证书原图核对。")
            self.status_label.setStyleSheet("")

    def _fill_fields(self, patent, tag_names):
        self._original = dict(patent)
        self._tags = tag_names
        self.save_btn.setEnabled(True)
        self.delete_btn.setEnabled(True)
        
        self.title_edit.setText(patent.get('title', ''))
        
        patent_type = patent.get('patent_type') or '发明'
        if self.patent_type_combo.findText(patent_type) < 0:
            self.patent_type_combo.addItem(patent_type)
        self.patent_type_combo.setCurrentText(patent_type)
        
        self.patent_number_edit.setText(patent.get('patent_number', ''))
        if patent.get('patent_number'):
            self._on_patent_number_changed(patent.get('patent_number', ''))
        else:
            self.patent_validation.clear()
        
        self.grant_number_edit.setText(patent.get('grant_number', ''))
        self.inventors_edit.setText(patent.get('inventors', ''))
        self.patentee_edit.setText(patent.get('patentee', ''))
        self.application_date_edit.setText(patent.get('application_date', ''))
        self.grant_date_edit.setText(patent.get('grant_date', ''))
        self.url_edit.setText(patent.get('url', ''))
        
        file_path = patent.get('file_path', '')
        self.file_path_edit.setText(file_path)
        self.open_file_btn.setEnabled(bool(file_path))
        
        self.tag_edit.setText("; ".join(tag_names))
        self._baseline = self._form()

    def _review_text(self):
        from core.llm_parser import load_settings
        from core.model_review import LIMIT, configuration

        if self.ocr_in_progress or not self.current_patent:
            return
        raw = self.ocr_result.toPlainText()
        text = raw[:LIMIT].strip()
        if not text or text.startswith("[OCR "):
            self.status_label.setText("请先触发 OCR 或在文字框中粘贴证书内容。")
            return
        settings = configuration(load_settings())
        if not settings:
            self.status_label.setText("请在“设置 → 扫描设置 → 大模型解析”开启并配置服务。")
            return
        worker = CertificateLookup(self, model_settings=settings, text=raw)
        try:
            check_numbers(self.db, self.current_patent, worker.form, self._extract_from_ocr(text))
        except Exception as exc:
            self.status_label.setText(str(exc) if isinstance(exc, ValueError) else "无法核对记录，未发送文字。")
            worker.deleteLater()
            return
        answer = QMessageBox.question(
            self, "用大模型核对专利文字",
            f"将文字框前 {len(text)} 个字符发送到 {settings['host']}，可能包含姓名、地址和编号，并消耗额度。"
            "可取消后先删去敏感内容。仅核对名称、发明人和权利人。是否继续？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        )
        if (answer != QMessageBox.Yes or self.current_patent is not worker.record or self.db is not worker.db
                or self.ocr_result.toPlainText() != raw or self._form() != worker.form or self.ocr_in_progress):
            worker.deleteLater()
            return
        self._start_review(worker)

    @Slot()
    def review_inventors(self):
        self._review_certificate(inventors_only=True)

    def _review_certificate(self, *, number_only=False, inventors_only=False):
        if self.ocr_in_progress or not self.current_patent:
            return
        source = self.current_patent.get("file_path")
        path = self.get_abs_path(source) if source and self.get_abs_path else source
        if not path:
            self.status_label.setText("请先在文献库检查中重新定位证书。")
            return
        self._start_review(CertificateLookup(self, path, number_only=number_only, inventors_only=inventors_only))

    def _start_review(self, worker):
        self.ocr_thread = worker
        self.ocr_in_progress = True
        self._sync_review_buttons()
        self.ocr_btn.setEnabled(False)
        self.status_label.setText("正在核对文字…" if worker.model else "正在本机读取证书…")
        self.status_label.setStyleSheet("color: gray;")
        self.ocr_thread.finished.connect(self._on_review_finished, Qt.QueuedConnection)
        self.ocr_thread.start()

    @Slot()
    def _on_review_finished(self):
        worker = self.ocr_thread
        worker.wait()
        self.ocr_thread = None
        self.ocr_in_progress = False
        self.ocr_btn.setEnabled(True)
        self._sync_review_buttons()
        worker.deleteLater()
        if self.db is not worker.db or self.current_patent is not worker.record:
            return
        try:
            if worker.error:
                raise ValueError(worker.error)
            worker.check(self)
            if worker.number_only:
                from core.patent_fields import checked_number
                number = checked_number(worker.values.get("patent_number"))
                if not number:
                    raise ValueError("缺少可校验的专利号或不同读数有冲突。请对照原件，或用在线 OCR 复核。")
                if not worker.form["patent_number"].strip():
                    self.patent_number_edit.setText(number)
                    self.status_label.setText("专利号校验通过，已填入表单。请对照原件并点击“保存”。")
                    self.status_label.setStyleSheet("")
                return
            changes = {k: v for k, v in worker.values.items() if v != worker.form[k].strip()}
            if worker.inventors_only:
                dialog = InventorReviewDialog(self, worker)
            elif not changes:
                message = "没有可更新的字段。" if worker.values else "未能提取有效的专利信息。"
                self.status_label.setText(worker.warning or message)
                return
            else:
                dialog = PatentReviewDialog(self, worker, changes)
            accepted = dialog.exec()
            dialog.deleteLater()
            if self.db is not worker.db or self.current_patent is not worker.record:
                return
            if not accepted:
                self.status_label.setText("已取消核对，未修改表单。")
                return
            worker.check(self)
            selected = dialog.selected()
            for key, value in selected.items():
                if key == "patent_type":
                    self.patent_type_combo.setCurrentText(value)
                else:
                    getattr(self, f"{key}_edit").setText(value)
            self.status_label.setText(f"已应用 {len(selected)} 项，请核对后保存。" + worker.warning)
            self.status_label.setStyleSheet("color: green;")
        except ValueError as exc:
            self.status_label.setText(str(exc))
            self.status_label.setStyleSheet("color: orange;")
        except Exception:
            self.status_label.setText("证书或记录不可用，请刷新后重试。")
            self.status_label.setStyleSheet("color: red;")

    def _trigger_ocr(self):
        """触发OCR识别"""
        if not self.current_patent:
            self.status_label.setText("请先选择一个专利")
            self.status_label.setStyleSheet("color: orange;")
            return
        
        if self.ocr_in_progress:
            self.status_label.setText("OCR正在进行中，请稍候...")
            self.status_label.setStyleSheet("color: orange;")
            return
        
        file_path = self.current_patent.get('file_path')
        if not file_path:
            self.status_label.setText("无证书文件路径")
            self.status_label.setStyleSheet("color: red;")
            return
        
        start_ocr(self, self.current_patent)
        self._sync_review_buttons()

    @Slot()
    def _on_ocr_finished(self):
        result = finish_ocr(self, self.current_patent)
        self._sync_review_buttons()
        if result is None:
            return
        self.ocr_result.setPlainText(result)
        
        if result.startswith("[OCR Error]"):
            self.status_label.setText("OCR失败")
            self.status_label.setStyleSheet("color: red;")
        elif result.startswith("[OCR Warning]") or len(result.strip()) < 10:
            self.status_label.setText("未识别到有效文本")
            self.status_label.setStyleSheet("color: orange;")
        else:
            char_count = len(result)
            self.status_label.setText(f"OCR成功，识别 {char_count} 字符，点击'解析文本'")
            self.status_label.setStyleSheet("color: green;")
            # 自动解析
            self._parse_ocr_text()
    
    def _parse_ocr_text(self):
        """解析OCR文本并自动应用到表单"""
        text = self.ocr_result.toPlainText().strip()
        if not text:
            self.status_label.setText("请先在文本框中输入或粘贴内容")
            self.status_label.setStyleSheet("color: orange;")
            return
        
        try:
            self.parsed_data = self._extract_from_ocr(text)
        except ValueError as exc:
            self.parsed_data = None
            self.status_label.setText(str(exc))
            self.status_label.setStyleSheet("color: orange;")
            return
        
        if self.parsed_data and any(self.parsed_data.values()):
            # 自动应用解析结果
            self._apply_ocr_result()
        else:
            self.status_label.setText("未能从文本中解析出有效信息")
            self.status_label.setStyleSheet("color: orange;")
    
    def _extract_from_ocr(self, text: str) -> Dict:
        """从OCR文本中提取专利信息"""
        from core.patent_fields import has_conflicting_numbers, ocr_number, parse

        # 与本地复读使用同一解析器，保留 HTML 表格单元格中的姓名边界。
        if has_conflicting_numbers(text):
            raise ValueError("OCR 文字含多个不同编号，请仅保留当前证书的文字。")
        fields = parse(text)
        fields["patent_number"] = ocr_number(text)
        return fields

    def _apply_ocr_result(self):
        """将OCR解析结果应用到表单"""
        from core.patent_fields import uncertain_names

        if not self.parsed_data:
            self.status_label.setText("无解析结果，请先触发OCR或解析文本")
            self.status_label.setStyleSheet("color: orange;")
            return
        
        extracted = self.parsed_data
        if not self.current_patent:
            self.status_label.setText("请先选择一个专利")
            return
        try:
            check_numbers(self.db, self.current_patent, self._form(), extracted)
        except ValueError as exc:
            self.status_label.setText(str(exc))
            self.status_label.setStyleSheet("color: orange;")
            return
        except Exception:
            self.status_label.setText("无法核对专利编号，未自动填入。")
            return
        applied = []
        skipped = []
        not_found = []
        
        # 字段映射：提取的key -> (表单控件, 显示名称)
        field_mapping = [
            ('title', self.title_edit, "发明名称"),
            ('patent_number', self.patent_number_edit, "专利号"),
            ('grant_number', self.grant_number_edit, "授权公告号"),
            ('inventors', self.inventors_edit, "发明人"),
            ('patentee', self.patentee_edit, "权利人"),
            ('application_date', self.application_date_edit, "申请日期"),
            ('grant_date', self.grant_date_edit, "授权日期"),
        ]
        
        for key, edit_field, display_name in field_mapping:
            extracted_value = extracted.get(key) or ''
            if isinstance(extracted_value, str):
                extracted_value = extracted_value.strip()
            else:
                extracted_value = str(extracted_value) if extracted_value else ''
            current_value = edit_field.text().strip()
            
            if not extracted_value:
                not_found.append(display_name)
            elif key == "inventors" and uncertain_names(extracted_value):
                not_found.append("发明人（姓名分隔不清）")
            elif current_value or edit_field.text() != self._baseline[key]:
                # 字段已有值，不覆盖
                skipped.append(f"{display_name}(已有: {current_value[:20]}...)")
            else:
                # 字段为空，应用新值
                edit_field.setText(extracted_value)
                applied.append(display_name)
        
        # 对专利号进行验证
        if self.patent_number_edit.text().strip():
            self._on_patent_number_changed(self.patent_number_edit.text())
        
        # 构建详细的反馈信息
        messages = []
        if applied:
            messages.append(f"✓ 已填充: {', '.join(applied)}")
        if skipped:
            messages.append(f"⊘ 已跳过(有值): {', '.join(skipped)}")
        if not_found:
            messages.append(f"✗ 未识别: {', '.join(not_found)}")
        
        hint = ""
        if self.current_patent.get("file_path") and extracted.get("inventors") != self.inventors_edit.text().strip():
            hint = f"可点击“{self.inventors_btn.text()}”对照原图和 OCR 文字，编辑后确认。"
            messages.append(hint)
        if applied:
            self.status_label.setText(f"已应用 {len(applied)} 个字段，请确认后保存。" + hint)
            self.status_label.setStyleSheet("color: green;")
            QMessageBox.information(self, "应用结果", "\n".join(messages))
        elif skipped:
            self.status_label.setText(f"{len(skipped)} 个字段已有值未覆盖。" + hint)
            self.status_label.setStyleSheet("color: orange;")
            QMessageBox.warning(self, "应用结果", "\n".join(messages))
        else:
            self.status_label.setText("未能从 OCR 文本中识别出字段信息。" + hint)
            self.status_label.setStyleSheet("color: red;")
            QMessageBox.warning(self, "应用结果", "\n".join(messages) + "\n\n请检查OCR结果是否正确识别了证书内容")
    
    def _select_file(self):
        if not self.current_patent:
            QMessageBox.warning(self, "警告", "请先选择一个专利")
            return
        
        path, _ = QFileDialog.getOpenFileName(
            self, "选择证书PDF",
            self.get_abs_path('') if self.get_abs_path else '.',
            "PDF Files (*.pdf);;All Files (*)")
        if path:
            if self.get_abs_path:
                rel_path = os.path.relpath(path, self.get_abs_path(''))
                self.file_path_edit.setText(rel_path)
            else:
                self.file_path_edit.setText(path)
            self.open_file_btn.setEnabled(True)
    
    def _open_file(self):
        file_path = self.file_path_edit.text()
        if not file_path:
            return
        
        abs_path = self.get_abs_path(file_path) if self.get_abs_path else file_path
        open_local_path(self, abs_path)

    def _form(self):
        return {
            "title": self.title_edit.text(),
            "patent_type": self.patent_type_combo.currentText(),
            "patent_number": self.patent_number_edit.text(),
            "grant_number": self.grant_number_edit.text(),
            "inventors": self.inventors_edit.text(),
            "patentee": self.patentee_edit.text(),
            "application_date": self.application_date_edit.text(),
            "grant_date": self.grant_date_edit.text(),
            "tags": self.tag_edit.text(),
        }

    def _save(self):
        if not self.db or not self.current_patent:
            return
        try:
            updates = {k: v.strip() for k, v in self._form().items() if v != self._baseline[k]}
            if not updates:
                self.status_label.setText("没有待保存的修改")
                return
            tags = None
            if "tags" in updates:
                tags = [t.strip() for t in updates.pop("tags").split(";") if t.strip()]
            saved, tag_names = self.db.save_certificate_edits(
                "patent", self._original, updates, tags=tags, original_tags=self._tags
            )
            self.current_patent.update(saved)
            self._fill_fields(saved, tag_names)
            self.status_label.setText("专利信息已保存")
            self.status_label.setStyleSheet("color: green;")
            self.data_changed.emit(saved["id"])
        except Exception as e:
            self.status_label.setText(f"保存失败: {e}")
            self.status_label.setStyleSheet("color: red;")

    def _delete(self):
        from ui.delete_dialog import confirm_delete

        def selection():
            return [self.current_patent] if self.current_patent else []

        if self.current_patent and confirm_delete(self, "patents", selection):
            self.load_patent(None)
            self.data_changed.emit(-1)
