"""On-demand official JIF lookup. Only the parent preview can update papers."""
from datetime import date
from threading import Event

from PySide6.QtCore import QObject, Qt, QThreadPool, Signal, Slot
from PySide6.QtWidgets import (
    QDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
)

from core.i18n import tr
from core.jcr import JcrLookupError, lookup


class _Query(QObject):
    completed = Signal(dict, str)
    progress = Signal(int)

    def __init__(self, names, year, key):
        super().__init__()
        self.names, self.year, self.key = names, year, key
        self.cancelled = Event()

    def run(self):
        result, error = {}, ""
        try:
            result = lookup(self.names, self.year, self.key, self.cancelled, self.progress.emit)
        except JcrLookupError as exc:
            error = str(exc)
        except (OSError, TypeError, ValueError, RuntimeError):
            # Exceptions from the HTTP layer may contain credentials or user data.
            error = tr("查询失败，请稍后重试。", "Query failed. Please try again later.")
        finally:
            self.key = ""
        if not self.cancelled.is_set():
            self.completed.emit(result, error)


class JcrDialog(QDialog):
    def __init__(self, parent, names):
        super().__init__(parent)
        self.job = None
        self.names = names
        self.values = {}
        self.setWindowTitle(tr("查询 Clarivate 影响因子", "Look up Clarivate JIFs"))
        self.resize(520, 410)
        layout = QVBoxLayout(self)
        description = QLabel(tr(
            "需要付费的 Web of Science Journals API 权限。仅向 api.clarivate.com 发送下列刊名和指标年度。"
            "密钥仅限本次查询。结果会缓存在本机，预览后再更新论文。",
            "Requires a paid Web of Science Journals API subscription. Only these journal names "
            "and the JIF year go to api.clarivate.com. The key is used once. Results are cached "
            "locally for review before updating papers."))
        description.setWordWrap(True)
        layout.addWidget(description)
        preview = QPlainTextEdit()
        preview.setReadOnly(True)
        preview.setPlainText("\n".join(names))
        layout.addWidget(preview)
        form = QFormLayout()
        self.year = QSpinBox()
        today = date.today()
        self.year.setRange(1997, today.year - 1)
        self.year.setValue(today.year - (1 if today.month >= 7 else 2))
        form.addRow(tr("JIF 指标年度", "JIF year"), self.year)
        self.key = QLineEdit()
        self.key.setEchoMode(QLineEdit.Password)
        form.addRow("Journals API Key", self.key)
        layout.addLayout(form)
        self.progress = QProgressBar()
        self.progress.setRange(0, len(names))
        self.progress.hide()
        layout.addWidget(self.progress)
        self.status = QLabel()
        self.status.setWordWrap(True)
        layout.addWidget(self.status)
        actions = QHBoxLayout()
        actions.addStretch()
        cancel = QPushButton(tr("取消", "Cancel"))
        cancel.clicked.connect(self.reject)
        actions.addWidget(cancel)
        self.submit = QPushButton(tr(f"查询 {len(names)} 种期刊", f"Look up journals ({len(names)})"))
        self.submit.clicked.connect(self._start)
        self.submit.setEnabled(False)
        self.key.textChanged.connect(lambda text: self.submit.setEnabled(bool(text.strip()) and self.job is None))
        actions.addWidget(self.submit)
        layout.addLayout(actions)

    def _start(self):
        if self.job is not None or not self.key.text().strip():
            return
        self.job = _Query(self.names, self.year.value(), self.key.text().strip())
        self.key.clear()
        self.key.setEnabled(False)
        self.year.setEnabled(False)
        self.progress.setValue(0)
        self.progress.show()
        self.status.clear()
        self.job.progress.connect(self.progress.setValue, Qt.QueuedConnection)
        self.job.completed.connect(self._finish, Qt.QueuedConnection)
        QThreadPool.globalInstance().start(self.job.run)

    @Slot(dict, str)
    def _finish(self, values, error):
        if self.job is None:
            return
        self.job = None
        if values:
            self.values = values
            self.accept()
            return
        self.status.setText((error or tr("该年度没有精确匹配的 JIF。", "No exact JIF matches for this year."))
                            + tr("本机缓存未更改。", " Local cache unchanged."))
        self.progress.hide()
        self.key.setEnabled(True)
        self.year.setEnabled(True)

    def reject(self):
        if self.job:
            self.job.cancelled.set()
            self.job = None
        self.key.clear()
        super().reject()
