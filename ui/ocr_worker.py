"""三个详情面板共用的 OCR 任务及结果归属检查。"""
from PySide6.QtCore import Qt, QThread


class OCRThread(QThread):
    def __init__(self, panel, record):
        super().__init__()
        self.db = panel.db
        self.record = record
        self.file_path = record['file_path']
        self.pdf_path = panel.get_abs_path(self.file_path) if panel.get_abs_path else self.file_path
        self.result = ''

    def run(self):
        try:
            from core.ocr import ocr_pdf_page
            self.result = ocr_pdf_page(self.pdf_path, page_num=0)
        except Exception as exc:
            self.result = f"[OCR Error] {exc}"


def start_ocr(panel, record):
    worker = OCRThread(panel, record)
    if not worker.pdf_path:
        panel.status_label.setText("请先到文献库检查中重新定位附件")
        return
    panel.ocr_thread = worker
    panel.ocr_in_progress = True
    panel.ocr_btn.setEnabled(False)
    panel.ocr_btn.setText("识别中...")
    panel.status_label.setText("OCR识别中，请稍候...")
    panel.status_label.setStyleSheet("color: blue;")
    panel.ocr_result.setPlainText("正在调用OCR服务...")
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
