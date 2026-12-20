"""在工作线程中逐页读取 PDF。只有完整读取的文件才会提交索引。"""
import logging
from threading import Event
from time import monotonic

import fitz
from PySide6.QtCore import Qt, QThread, Signal, Slot
from PySide6.QtWidgets import (
    QDialog,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
)

from core.i18n import tr
from core.paths import attachment_path
from core.scanner import compute_sha256
from db.maintenance import library_file

logger = logging.getLogger(__name__)


class IndexWorker(QThread):
    prepared = Signal(int, int, int)
    progress = Signal(int, str)

    def __init__(self, db, root_dir, parent=None):
        super().__init__(parent)
        self.db = db
        self.root_dir = root_dir
        self.decision = Event()
        self.next_update = 0
        self.indexed = self.failed = 0
        self.errors = []
        self.error = None
        self.stats = None

    def stop(self):
        self.requestInterruption()
        self.decision.set()  # 关闭窗口时也要唤醒等待用户确认的线程。

    def run(self):
        try:
            library = library_file(self.db)
            self.stats = self.db.get_fulltext_stats()
            if self.isInterruptionRequested():
                return
            files = self.db.get_unindexed_pdfs()
            if not files or self.isInterruptionRequested():
                return
            self.prepared.emit(self.stats["indexed"], self.stats["total"], len(files))
            self.decision.wait()
            if self.isInterruptionRequested():
                return
            if library_file(self.db) != library:
                raise ValueError(tr("文献库已切换，请重新建立索引。", "The library changed. Restart indexing."))
            with self.db.connection() as conn:
                for i, pdf in enumerate(files):
                    if self.isInterruptionRequested():
                        return
                    name = pdf["filename"] or pdf["path"]
                    self._progress(i, name)
                    try:
                        content = self._read_pdf(pdf, i, name)
                    except Exception as exc:
                        self._failed(name, str(exc))
                        continue
                    if self.isInterruptionRequested():
                        return
                    if library_file(self.db) != library:
                        raise ValueError(tr("文献库已切换，请重新建立索引。", "The library changed. Restart indexing."))
                    # 每个文件独立提交。提取期间不持有写锁，不覆盖并发生成的索引。
                    with conn:
                        saved = conn.execute("""
                            INSERT INTO pdf_fulltext (pdf_file_id, content)
                            SELECT id, ? FROM pdf_files
                            WHERE id = ? AND path = ? AND sha256 = ?
                              AND parse_status IN ('success', 'needs_review')
                            ON CONFLICT(pdf_file_id) DO NOTHING
                        """, (content, pdf["id"], pdf["path"], pdf["sha256"])).rowcount
                        if self.isInterruptionRequested():
                            conn.rollback()
                            return
                    if saved:
                        self.indexed += 1
                    else:
                        self._failed(name, tr("附件记录已变更或已有索引", "The attachment changed or was already indexed"))
            self.progress.emit(len(files), tr("处理完成", "Done"))
        except Exception as exc:
            self.error = str(exc) or type(exc).__name__
            logger.exception("建立全文索引失败")

    def _progress(self, index, text):
        # 大批量短文档或失效路径也不能用每个文件的信号挤满事件队列。
        now = monotonic()
        if now >= self.next_update:
            self.progress.emit(index, text)
            self.next_update = now + 0.1

    def _failed(self, name, reason):
        self.failed += 1
        if len(self.errors) < 5:
            self.errors.append(f"{name}：{reason}")
        logger.warning("索引失败 %s: %s", name, reason)

    def _read_pdf(self, pdf, index, name):
        path = attachment_path(self.root_dir, pdf["path"])
        if path is None:
            raise ValueError(tr("其他系统的绝对路径，请重新定位附件", "This path belongs to another system. Relink the attachment."))
        before = path.stat()
        # 复制或还原文件可能保留原有的时间戳和大小。仅为待建索引的附件复核内容。
        if len(pdf["sha256"]) == 64 and compute_sha256(path) != pdf["sha256"].lower():
            raise ValueError(tr("文件内容已变更，请重新扫描", "File contents changed. Scan again."))
        pages = []
        with fitz.open(path) as doc:
            total = len(doc)
            for i in range(total):
                if self.isInterruptionRequested():
                    return None
                self._progress(index, tr(f"第 {i + 1} / {total} 页  ·  {name}", f"Page {i + 1} / {total}  ·  {name}"))
                pages.append(doc[i].get_text())
        after = path.stat()
        if (before.st_ino, before.st_size, before.st_mtime_ns) != (after.st_ino, after.st_size, after.st_mtime_ns):
            raise ValueError(tr("文件在读取期间已变更，请重新扫描", "The file changed while being read. Scan again."))
        content = "\n".join(pages)
        if not content.strip():
            raise ValueError(tr("未提取到文字", "No text found"))
        return content


class IndexDialog(QDialog):
    def __init__(self, db, root_dir, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("建立全文索引", "Build Full-Text Index"))
        self.setMinimumWidth(440)
        layout = QVBoxLayout(self)
        self.status = QLabel(tr("正在检查待索引文件…", "Checking files to index…"))
        self.status.setTextFormat(Qt.PlainText)
        layout.addWidget(self.status)
        self.bar = QProgressBar()
        self.bar.setRange(0, 0)
        layout.addWidget(self.bar)
        note = QLabel(tr("取消后保留已完成的索引，下次从剩余文件继续。", "Cancel anytime. Indexing will resume with the remaining files."))
        note.setWordWrap(True)
        layout.addWidget(note)
        self.cancel = QPushButton(tr("取消", "Cancel"))
        self.cancel.clicked.connect(self.reject)
        layout.addWidget(self.cancel, alignment=Qt.AlignRight)
        self.stopping = self.declined = False
        self.worker = IndexWorker(db, root_dir, self)
        self.worker.prepared.connect(self._confirm)
        self.worker.progress.connect(self._progress)
        self.worker.finished.connect(self.accept)

    def run(self):
        self.worker.start()
        try:
            result = self.exec()
        finally:
            # 应用退出可能提前结束模态事件循环，销毁窗口之前必须收回线程。
            self.worker.stop()
            self.worker.wait()
        if result == QDialog.Accepted and not self.declined:
            self._report()

    @Slot(int, int, int)
    def _confirm(self, indexed, total, remaining):
        if self.stopping:
            return
        self.bar.setRange(0, remaining)
        self.bar.setFormat(tr("已处理 %v / %m 个文件", "Processed %v / %m files"))
        self.bar.setValue(0)
        reply = QMessageBox.question(
            self,
            tr("建立全文索引", "Build Full-Text Index"),
            tr(
                f"已索引 {indexed} / {total} 个文件。\n是否为剩余 {remaining} 个文件建立索引？",
                f"Indexed {indexed} / {total} files.\nIndex the remaining files ({remaining})?",
            ),
            QMessageBox.Yes | QMessageBox.No,
            QMessageBox.No,
        )
        if reply != QMessageBox.Yes:
            self.declined = True
            self.reject()
            return
        self.worker.decision.set()

    @Slot(int, str)
    def _progress(self, completed, text):
        if not self.stopping:
            self.bar.setValue(completed)
            self.status.setText(self.status.fontMetrics().elidedText(text, Qt.ElideMiddle, self.status.width()))

    def reject(self):
        self.stopping = True
        self.cancel.setEnabled(False)
        self.status.setText(tr("正在停止，等待当前操作结束…", "Stopping after this operation…"))
        self.worker.stop()

    def _report(self):
        worker = self.worker
        message = tr(
            f"新增索引 {worker.indexed} 个文件，失败 {worker.failed} 个文件。",
            f"Newly indexed · {worker.indexed}    Failed · {worker.failed}",
        )
        if worker.error:
            message += f"\n{worker.error}"
        if worker.errors:
            message += "\n" + "\n".join(worker.errors)
        title = tr("索引已停止", "Indexing Stopped") if self.stopping or worker.error else tr("索引完成", "Indexing Complete")
        if worker.failed or worker.error:
            QMessageBox.warning(self.parent(), title, message)
        else:
            if not self.stopping and not worker.indexed:
                message = tr(
                    f"全文索引已完成，已索引 {worker.stats['indexed']} / {worker.stats['total']} 个文件。",
                    f"Full-text index complete. Indexed {worker.stats['indexed']} / {worker.stats['total']} files.",
                )
            QMessageBox.information(self.parent(), title, message)
