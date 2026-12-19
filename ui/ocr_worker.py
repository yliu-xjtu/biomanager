"""三个详情面板共用的 OCR 任务及结果归属检查。"""
from urllib.parse import urlsplit

from PySide6.QtCore import Qt, QThread
from PySide6.QtWidgets import QMessageBox


class OCRThread(QThread):
    def __init__(self, panel, record):
        super().__init__()
        self.db = panel.db
        self.record = record
        self.file_path = record['file_path']
        self.pdf_path = panel.get_abs_path(self.file_path) if panel.get_abs_path else self.file_path
        self.cloud_config = None
        self.result = ''

    def run(self):
        try:
            from core.ocr import ocr_pdf_page
            if self.cloud_config:
                self.result = ocr_pdf_page(self.pdf_path, page_num=0, cloud_config=self.cloud_config)
            else:
                self.result = ocr_pdf_page(self.pdf_path, page_num=0)
        except Exception:
            self.result = "[OCR Error] 识别失败，请检查文件或在扫描设置中测试 OCR。"
        finally:
            self.cloud_config = None


def start_ocr(panel, record):
    from core.ocr import get_ocr_config, is_ocr_configured, ocr_mode

    worker = OCRThread(panel, record)
    if not worker.pdf_path:
        panel.status_label.setText("请先到文献库检查中重新定位附件")
        return
    cloud = ocr_mode() == "cloud"
    if not is_ocr_configured():
        panel.status_label.setText("OCR 暂不可用，请检查扫描设置。")
        message = ("请在“设置 → 扫描设置”填写服务地址和密钥，或切换到本地 OCR。"
                   if cloud else "请在“设置 → 扫描设置”检查中英文语言包目录。桌面版可留空使用内置语言包。")
        QMessageBox.warning(panel, "OCR 暂不可用", message)
        return
    if cloud:
        # 固定用户确认的服务，防止在确认窗口打开或任务排队时切换配置。
        url, key = get_ocr_config()
        try:
            endpoint = urlsplit(url)
            host = endpoint.hostname
            if endpoint.scheme != "https" or not host or endpoint.username is not None or not key:
                raise ValueError
        except ValueError:
            QMessageBox.warning(panel, "OCR 暂不可用", "请在扫描设置中检查 HTTPS 服务地址和 API Key。")
            return
        if QMessageBox.question(
            panel, "使用在线 OCR",
            f"将把当前附件的首页图像发送到 {host} 识别。是否继续？",
            QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
        ) != QMessageBox.Yes:
            return
        worker.cloud_config = (url, key)
    panel.ocr_thread = worker
    panel.ocr_in_progress = True
    panel.ocr_btn.setEnabled(False)
    panel.ocr_btn.setText("识别中...")
    panel.status_label.setText("OCR识别中，请稍候...")
    panel.status_label.setStyleSheet("color: blue;")
    panel.ocr_result.setPlainText("正在使用在线 OCR…" if cloud else "正在本机识别…")
    worker.finished.connect(panel._on_ocr_finished, Qt.QueuedConnection)
    worker.start()


def finish_ocr(panel, current):
    # 使用 QThread 自带的 finished，主线程收到回调后才允许启动下一次识别。
    worker = panel.ocr_thread
    worker.wait()
    panel.ocr_thread = None
    panel.ocr_in_progress = False
    panel.ocr_btn.setEnabled(True)
    panel.ocr_btn.setText("触发OCR")
    # 恢复后的条目可能复用同一主键和文件名，必须仍是发起识别的那个对象。
    if worker.db is not panel.db or worker.record is not current or worker.file_path != current.get('file_path'):
        return None
    return worker.result
