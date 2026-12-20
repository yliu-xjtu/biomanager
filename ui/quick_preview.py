"""在当前列表中逐份预览本地附件，不触发导入或识别。"""
import math
import sqlite3
from html import escape
from pathlib import Path

import fitz
from PySide6.QtCore import QSignalBlocker, Qt, QTimer
from PySide6.QtGui import QImage, QImageReader, QKeySequence, QPixmap, QShortcut
from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QScrollArea,
    QSizePolicy,
    QSpinBox,
    QStyle,
    QVBoxLayout,
)

from core.attachments import _IMAGE_TYPES, _file_state
from core.i18n import tr
from core.paper_files import list_paper_files
from core.paths import attachment_path
from ui.file_opener import open_local_path
from ui.metadata_dialog import _button

_MAX_EDGE = 4096
_MAX_PIXELS = 8_000_000
_ZOOMS = ("25%", "50%", "75%", "100%", "125%", "150%", "200%", "300%")


def _render(page, view, ratio, mode, bar):
    """在实际光栅化之前限制长边及总像素数。Retina 上使用物理像素绘制。"""
    w, h = page.rect.width, page.rect.height
    if not (0 < w < math.inf and 0 < h < math.inf):
        raise ValueError(tr("无效页面", "Invalid page"))
    width, height = max(1, view.width() - 2), max(1, view.height() - 2)
    if mode == 0:
        scale = min(width / w, height / h)
    elif mode == 1:
        scale = max(1, width - (bar if width * h / w > height else 0)) / w
    else:
        scale = int(_ZOOMS[mode - 2][:-1]) / 100
    edge = max(w, h)
    actual = min(scale * ratio, (_MAX_EDGE - 2) / edge, (math.sqrt(_MAX_PIXELS) - 2) / math.sqrt(w * h))
    pix = page.get_pixmap(matrix=fitz.Matrix(actual, actual), colorspace=fitz.csRGB, alpha=False)
    # 在 PyMuPDF 缓冲区释放前完成像素转换。
    image = QImage(pix.samples_mv, pix.width, pix.height, pix.stride, QImage.Format_RGB888)
    result = QPixmap.fromImage(image)
    if result.isNull():
        raise ValueError(tr("无法生成预览", "Cannot generate preview"))
    result.setDevicePixelRatio(max(1., actual / scale))
    return result, scale


class QuickPreviewDialog(QDialog):
    def __init__(self, parent, db, tab, records, start):
        super().__init__(parent)
        self.db, self.tab = db, tab
        self.records = tuple(records)
        self.root = Path(db.db_path).absolute().parent
        self.setWindowTitle(tr("快速预览", "Quick Preview"))
        available = self.screen().availableGeometry()
        self.resize(min(990, available.width() - 32), min(960, available.height() - 64))
        layout = QVBoxLayout(self)
        self.prev_record = _button(tr("上一条", "Previous"), lambda: self._select(self.index - 1))
        self.next_record = _button(tr("下一条", "Next"), lambda: self._select(self.index + 1))
        self.position = QLabel()
        self.heading = QLabel()
        self.heading.setTextFormat(Qt.PlainText)
        self.heading.setSizePolicy(QSizePolicy.Ignored, QSizePolicy.Preferred)
        self.heading.setStyleSheet("font-weight: bold;")
        top = QHBoxLayout()
        top.addWidget(self.prev_record)
        top.addWidget(self.position)
        top.addWidget(self.next_record)
        top.addSpacing(8)
        top.addWidget(self.heading, 1)
        layout.addLayout(top)

        self.files = QComboBox()
        self.files.setAccessibleName(tr("选择附件", "Select attachment"))
        self.files.setSizeAdjustPolicy(QComboBox.AdjustToMinimumContentsLengthWithIcon)
        self.files.currentIndexChanged.connect(self._file)
        self.open_button = _button(tr("在系统中打开", "Open in default app"), self._open)
        line = QHBoxLayout()
        line.addWidget(self.files, 1)
        line.addWidget(self.open_button)
        layout.addLayout(line)

        self.scroll = QScrollArea()
        self.scroll.setAlignment(Qt.AlignCenter)
        self.canvas = QLabel()
        self.canvas.setTextFormat(Qt.PlainText)
        self.scroll.setWidget(self.canvas)
        layout.addWidget(self.scroll, 1)

        self.prev_page = _button(tr("上一页", "Previous page"), lambda: self.page.stepDown())
        self.next_page = _button(tr("下一页", "Next page"), lambda: self.page.stepUp())
        self.page = QSpinBox()
        self.page.setAccessibleName(tr("跳转页码", "Go to page"))
        self.page.setKeyboardTracking(False)
        self.page.valueChanged.connect(self._draw)
        self.zoom = QComboBox()
        self.zoom.setAccessibleName(tr("缩放", "Zoom"))
        self.zoom.addItems((tr("适合整页", "Fit page"), tr("适合宽度", "Fit width"), *_ZOOMS))
        self.zoom.currentIndexChanged.connect(lambda: self._draw(center=True))
        bottom = QHBoxLayout()
        for widget in (self.prev_page, self.page, self.next_page):
            bottom.addWidget(widget)
        bottom.addStretch()
        bottom.addWidget(self.zoom)
        bottom.addStretch()
        bottom.addWidget(_button(tr("关闭", "Close"), self.reject))
        layout.addLayout(bottom)
        layout.addWidget(
            QLabel(
                tr(
                    "↑ ↓ 切换记录    ← → 翻页    − / + 缩放    空格或 Esc 关闭",
                    "↑ ↓ Records    ← → Pages    − / + Zoom    Space or Esc to close",
                )
            )
        )
        for key, action in (
            ("Space", self.reject), ("Left", self.prev_page.click), ("Right", self.next_page.click),
            ("PgUp", self.prev_page.click), ("PgDown", self.next_page.click),
            ("Up", self.prev_record.click), ("Down", self.next_record.click),
            ("-", lambda: self._zoom(-1)), ("+", lambda: self._zoom(1)), ("=", lambda: self._zoom(1)),
        ):
            QShortcut(QKeySequence(key), self, activated=action)
        self.repaint_timer = QTimer(self, singleShot=True, interval=100)
        self.repaint_timer.timeout.connect(lambda: self._draw(center=True))
        self._select(start)

    def showEvent(self, event):
        super().showEvent(event)
        self._draw()
        self.scroll.setFocus()

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self.heading.setText(self.heading.fontMetrics().elidedText(self.title, Qt.ElideRight, self.heading.width()))
        if self.zoom.currentIndex() < 2 and self.isVisible():
            self.repaint_timer.start()

    def _select(self, index):
        self.index = index
        row = self.records[index]
        self.prev_record.setEnabled(index > 0)
        self.next_record.setEnabled(index < len(self.records) - 1)
        self.position.setText(f"{index + 1} / {len(self.records)}")
        self.title = " ".join(str(row.get("software_name") or row.get("title") or tr("未命名", "Untitled")).split())
        self.heading.setText(self.heading.fontMetrics().elidedText(self.title, Qt.ElideRight, self.heading.width()))
        self.heading.setToolTip(escape(self.title))
        primary = row.get("file_path")
        paths = [primary] if primary else []
        if not self.tab and row.get("file_count", 0) > 1:
            try:
                paths = [file.path for file in list_paper_files(self.db, row["id"]).files]
            except (ValueError, OSError, sqlite3.Error):
                paths = []
        with QSignalBlocker(self.files):
            self.files.clear()
            for i, path in enumerate(paths, 1):
                self.files.addItem(tr(f"附件 {i} / {len(paths)}    {path}", f"Attachment {i} / {len(paths)}    {path}"), path)
            if primary in paths:
                self.files.setCurrentIndex(paths.index(primary))
            self.files.setPlaceholderText(tr("没有可用的附件", "No available attachments"))
            self.files.setEnabled(len(paths) > 1)
        self._file()

    def _file(self):
        self.state = self.path = None
        with QSignalBlocker(self.page):
            self.page.setRange(1, 1)
        raw = self.files.currentData()
        if not isinstance(raw, str) or not raw.strip():
            self._error(tr("此记录没有可用的附件。", "This record has no available attachments."))
            return
        try:
            if raw.startswith(("//", "\\\\")) or "://" in raw:
                raise ValueError()
            target = attachment_path(self.root, raw)
            if not target or not target.is_file():
                self._error(
                    tr(
                        "找不到本地附件。请在“文件 → 文献库维护 → 文献库检查”中重新定位。",
                        "File missing. Relink it under File → Library Maintenance → Check Library.",
                    )
                )
                return
            target = target.resolve(strict=True)
            suffix = target.suffix.lower()
            if suffix != ".pdf":
                if not self.tab or suffix not in _IMAGE_TYPES:
                    raise ValueError()
                reader = QImageReader(str(target), suffix[1:].encode())
                reader.setAutoDetectImageFormat(False)
                size = reader.size()
                if size.isEmpty() or size.width() * size.height() > 40_000_000:
                    self._error(tr("图片无效或尺寸过大，未加载预览。", "The image is invalid or too large to preview."))
                    return
            self.state = _file_state(target)
            self.path = target
        except (ValueError, OSError, RuntimeError):
            self._error(tr("仅支持本机可读取的 PDF 或证书图片。", "Preview supports local PDFs and certificate images."))
            return
        if self.isVisible():
            self._draw()

    def _error(self, message):
        self.repaint_timer.stop()
        self.canvas.setText(message)
        self.canvas.adjustSize()
        self.open_button.setEnabled(False)
        self._controls(0)

    def _controls(self, count):
        self.prev_page.setEnabled(bool(count) and self.page.value() > 1)
        self.next_page.setEnabled(self.page.value() < count)
        self.page.setEnabled(count > 1)
        self.page.setSuffix(f" / {count}" if count else "")
        self.zoom.setEnabled(bool(count))

    def _current(self):
        if self.path is None:
            return False
        try:
            if self.state == _file_state(self.path):
                return True
        except OSError:
            pass
        self._error(tr("附件已移动或变更，请重新打开预览。", "The attachment moved or changed. Reopen the preview."))
        return False

    def _open(self):
        if self._current():
            open_local_path(self, self.path)

    def _zoom(self, direction):
        if self.zoom.isEnabled():
            options = range(len(_ZOOMS))
            for i in options if direction > 0 else reversed(options):
                if (int(_ZOOMS[i][:-1]) / 100 - self.scale) * direction > .001:
                    self.zoom.setCurrentIndex(i + 2)
                    break

    def _draw(self, *_, center=False):
        self.repaint_timer.stop()
        if not self._current():
            return
        try:
            with fitz.open(self.path) as doc:
                if doc.is_pdf != (self.path.suffix.lower() == ".pdf") or not doc.page_count:
                    raise ValueError()
                if doc.needs_pass:
                    self._error(tr("此 PDF 需要密码，请在系统阅读器中打开。", "This PDF is password protected. Open it in your default reader."))
                    self.open_button.setEnabled(True)
                    return
                count = doc.page_count
                size = self.scroll.maximumViewportSize()
                image, self.scale = _render(
                    doc[self.page.value() - 1], size, self.devicePixelRatioF(), self.zoom.currentIndex(),
                    self.style().pixelMetric(QStyle.PM_ScrollBarExtent),
                )
        except (RuntimeError, ValueError, OSError, IndexError, OverflowError, MemoryError, fitz.mupdf.FzErrorBase):
            self._error(tr("无法读取此附件，请检查文件格式或重新定位。", "Cannot read this attachment. Check its format or relink it."))
            return
        if not self._current():
            return
        self.open_button.setEnabled(True)
        self.page.setMaximum(count)
        self._controls(count)
        x, y = self.scroll.horizontalScrollBar(), self.scroll.verticalScrollBar()
        cx = (x.value() + x.pageStep() / 2) / self.canvas.width() if center and x.maximum() else .5
        cy = (y.value() + y.pageStep() / 2) / self.canvas.height() if center and y.maximum() else 0
        self.canvas.setPixmap(image)
        self.canvas.resize(image.deviceIndependentSize().toSize())
        x.setValue(round(cx * self.canvas.width() - x.pageStep() / 2))
        y.setValue(round(cy * self.canvas.height() - y.pageStep() / 2))
