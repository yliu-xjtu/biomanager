"""三个详情面板共用的 OCR 任务及结果归属检查。"""
from urllib.parse import urlsplit

from PySide6.QtCore import Qt, QThread
from PySide6.QtWidgets import QLabel, QMessageBox

from core.i18n import tr
from core.import_services import target_id


def install_ocr_action(panel, layout):
    """把上传范围和目的地放在按钮旁，不用用户每次关闭同一个弹窗。"""
    panel.ocr_notice = QLabel()
    panel.ocr_notice.setTextFormat(Qt.PlainText)
    panel.ocr_notice.setWordWrap(True)
    layout.insertWidget(layout.count() - 1, panel.ocr_notice)
    refresh_ocr_action(panel)


def show_certificate_result(panel, applied, skipped, missing, hint=""):
    """补空后在当前面板反馈。只显示字段名称，不展示证件原文或覆盖已有值。"""
    messages = []
    if applied:
        messages.append(tr("已补充 {0} 项，请核对后保存。", "Fields filled: {0}. Review and save.").format(len(applied)))
    if skipped:
        messages.append(tr("{0} 项已有内容，已保留。", "Existing fields kept: {0}.").format(len(skipped)))
    if not messages:
        messages.append(tr("未能识别有效字段，请核对证书原文。", "No usable fields found. Check the original certificate."))
    panel.status_label.setText(tr("", " ").join(messages + ([hint] if hint else [])))
    panel.status_label.setStyleSheet("color: green;" if applied else "color: orange;")
    panel.status_label.setToolTip("\n".join(
        label + "　" + tr("、", ", ").join(fields)
        for label, fields in ((tr("已补充", "Filled"), applied), (tr("已保留", "Kept"), skipped), (tr("未识别", "Not recognized"), missing)) if fields
    ))


def _destination(config):
    host = urlsplit(config[0]).netloc
    model = config[2] if len(config) == 3 else tr("同步接口", "Synchronous API")
    return tr("仅发送首页图片至 {0} · {1}，可能消耗额度。", "Sends only the first page image to {0} · {1}. Charges may apply.").format(host, model)


def refresh_ocr_action(panel):
    from core.ocr import cloud_config_error, get_cloud_config, ocr_mode

    if panel.ocr_in_progress:
        return
    cloud = ocr_mode() == "cloud"
    panel.ocr_btn.setText(tr("在线 OCR", "Online OCR") if cloud else tr("本地 OCR", "Local OCR"))
    panel.ocr_target = None
    text = tr("仅在本机识别附件首页，不上传。", "Recognize the first page locally. Nothing is uploaded.")
    if cloud:
        config = get_cloud_config()
        error = cloud_config_error(*config)
        text = error or _destination(config)
        if not error:
            panel.ocr_target = (target_id(config[0]), config[2:])
    panel.ocr_notice.setText(text)
    panel.ocr_notice.setVisible(cloud)
    panel.ocr_btn.setAccessibleDescription(text)
    panel.ocr_btn.setToolTip(text)


def _direct_click(panel, config):
    # 仅对用户主动点击、展示内容与本次请求一致的在线按钮省略重复确认。
    return (panel.sender() is panel.ocr_btn and panel.ocr_btn.isVisible()
            and panel.ocr_btn.text() == tr("在线 OCR", "Online OCR") and panel.ocr_notice.isVisible()
            and panel.ocr_notice.text() == _destination(config)
            and panel.ocr_target == (target_id(config[0]), config[2:]))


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
            self.result = tr("[OCR Error] 识别失败，请检查文件或在扫描设置中测试 OCR。", "[OCR Error] Recognition failed. Check the file or test OCR in Scan settings.")
        finally:
            self.cloud_config = None


def start_ocr(panel, record):
    from core.ocr import (
        cloud_config_error,
        get_cloud_config,
        is_ocr_configured,
        ocr_mode,
    )

    worker = OCRThread(panel, record)
    if not worker.pdf_path:
        panel.status_label.setText(tr("请先到文献库检查中重新定位附件", "Relocate the attachment in Library check first."))
        return
    cloud = ocr_mode() == "cloud"
    if not is_ocr_configured():
        panel.status_label.setText(tr("OCR 暂不可用，请检查扫描设置。", "OCR unavailable. Check Scan settings."))
        message = (tr("请在“设置 → 扫描设置”填写服务地址和密钥，或切换到本地 OCR。", "Enter the endpoint and key in Settings → Scan settings or switch to local OCR.")
                   if cloud else tr("请在“设置 → 扫描设置”检查中英文语言包目录。桌面版可留空使用内置语言包。", "Check the Chinese and English language pack folder in Settings → Scan settings. Leave blank to use built-in desktop languages."))
        QMessageBox.warning(panel, tr("OCR 暂不可用", "OCR unavailable"), message)
        return
    # 固定用户确认的服务，防止在确认窗口打开或任务排队时切换配置。
    config = get_cloud_config() if cloud else ()
    if cloud:
        error = cloud_config_error(*config)
        if error:
            QMessageBox.warning(panel, tr("OCR 暂不可用", "OCR unavailable"), error)
            return
        if not _direct_click(panel, config):
            refresh_ocr_action(panel)
            if QMessageBox.question(
                panel, tr("使用在线 OCR", "Use online OCR"), _destination(config) + tr("是否继续？", " Continue?"),
                QMessageBox.Yes | QMessageBox.No, QMessageBox.No,
            ) != QMessageBox.Yes:
                return
        worker.cloud_config = config
    panel.ocr_thread = worker
    panel.ocr_in_progress = True
    panel.ocr_btn.setEnabled(False)
    panel.ocr_btn.setText(tr("识别中...", "Recognizing…"))
    hint = tr("正在等待 {0} 返回识别结果…", "Waiting for {0}…").format(config[2]) if len(config) == 3 else tr("OCR 识别中，请稍候…", "OCR in progress. Please wait…")
    panel.status_label.setText(hint)
    panel.status_label.setStyleSheet("")
    panel.ocr_result.setPlainText(tr("正在使用在线 OCR…", "Running online OCR…") if cloud else tr("正在本机识别…", "Running local OCR…"))
    worker.finished.connect(panel._on_ocr_finished, Qt.QueuedConnection)
    worker.start()


def finish_ocr(panel, current):
    # 使用 QThread 自带的 finished，主线程收到回调后才允许启动下一次识别。
    worker = panel.ocr_thread
    worker.wait()
    panel.ocr_thread = None
    panel.ocr_in_progress = False
    panel.ocr_btn.setEnabled(True)
    refresh_ocr_action(panel)
    # 恢复后的条目可能复用同一主键和文件名，必须仍是发起识别的那个对象。
    if worker.db is not panel.db or worker.record is not current or worker.file_path != current.get('file_path'):
        return None
    return worker.result
