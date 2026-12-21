"""批量检查在后台逐篇提交，可随时停止。查索引仅发送当前范围内的 DOI。"""
import sqlite3

from PySide6.QtCore import QThread, Signal
from PySide6.QtWidgets import QDialog, QLabel, QProgressBar, QPushButton, QVBoxLayout

from core.doi import valid_doi
from core.funding_check import check_file, unchecked_files
from core.funding_online import lookup_grants
from core.i18n import tr
from db.funding import check_index
from db.maintenance import library_file


class FundingWorker(QThread):
    progress = Signal(int, int)

    def __init__(self, parent, db, records, online):
        super().__init__(parent)
        self.db, self.records, self.online = db, records, online
        self.checked = self.failed = self.empty = 0
        self.error = self.stopped = False

    def run(self):
        try:
            before = self.records[0]
            jobs = ([r for r in self.records if valid_doi(r.identifier)] if self.online
                    else list(unchecked_files(self.db, self.records).items()))
            for i, job in enumerate(jobs):
                if self.isInterruptionRequested():
                    self.stopped = True
                    break
                if (library_file(self.db) != before.library
                        or getattr(self.db, "_restore_count", 0) != before.generation):
                    raise ValueError
                self.progress.emit(i, len(jobs))
                if self.online:
                    try:
                        hits = lookup_grants(job.identifier, job.title)
                    except ValueError:
                        self.failed += 1
                        continue
                    if hits:
                        check_index(self.db, job, hits)
                    else:
                        self.empty += 1
                else:
                    (pid, digest), paths = job
                    if not check_file(self.db, before.library, pid, digest, paths):
                        self.failed += 1
                        continue
                self.checked += 1
        except (ValueError, OSError, RuntimeError, sqlite3.Error):
            self.error = True


class FundingProgress(QDialog):
    def __init__(self, parent, db, records, online):
        super().__init__(parent)
        self.setWindowTitle(tr("检查论文资助号", "Check paper funding"))
        box = QVBoxLayout(self)
        box.addWidget(QLabel(tr("正在核对 Crossref 资助记录…", "Checking Crossref funding…") if online else
                             tr("正在检查本地 PDF 文字层…", "Checking local PDF text…")))
        self.bar = QProgressBar()
        self.bar.setRange(0, 0)
        box.addWidget(self.bar)
        self.stop = QPushButton(tr("停止并保留已完成的结果", "Stop and keep completed results"))
        self.stop.clicked.connect(self.reject)
        box.addWidget(self.stop)
        self.worker = FundingWorker(self, db, records, online)
        self.worker.progress.connect(self._progress)
        self.worker.finished.connect(self.accept)

    def _progress(self, current, total):
        self.bar.setMaximum(total)
        self.bar.setValue(current)
        self.bar.setFormat(f"{current + 1} / {total}")

    def reject(self):
        self.stop.setEnabled(False)
        self.stop.setText(tr("将在当前操作结束后停止…", "Stopping after this operation…"))
        self.worker.requestInterruption()

    def run(self):
        worker = self.worker
        worker.start()
        try:
            self.exec()
        finally:
            worker.requestInterruption()
            worker.wait()
            self.deleteLater()
        if worker.error:
            return tr("检查中断，请核对当前库和附件。", "Check interrupted. Verify the library and files.")
        if worker.stopped:
            return tr(f"已停止。已查 {worker.checked}，无法核对 {worker.failed}。",
                      f"Stopped. Checked {worker.checked}, unavailable {worker.failed}.")
        if not worker.checked and not worker.failed:
            return tr("没有待检查的附件。请先扫描新增或修改的 PDF。", "No unchecked files. Scan new or changed PDFs first.")
        text = tr(f"已查 {worker.checked}，无法核对 {worker.failed}。", f"Checked {worker.checked}, unavailable {worker.failed}.")
        if worker.empty:
            text += tr(f"其中 {worker.empty} 篇索引未提供编号。", f" No numbers on file for {worker.empty} papers.")
        return text
