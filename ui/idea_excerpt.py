"""仅读取用户点选的本机素材，摘录当前页的选区。"""
import os
import stat
from pathlib import Path

import fitz
from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSpinBox,
    QVBoxLayout,
)

from core.i18n import tr
from core.ideas import local_path


def can_excerpt(source: str) -> bool:
    """用于按钮可用状态，选中素材时不访问磁盘。"""
    return local_path(source) and Path(source).suffix.lower() in (".pdf", ".txt", ".md")


class _SourceError(ValueError):
    pass


def _read(path, pdf):
    limit = 32 * 1024 * 1024 if pdf else 512 * 1024
    maximum = "32 MiB" if pdf else "512 KiB"
    data = path.lstat()
    if not stat.S_ISREG(data.st_mode):
        raise _SourceError(tr("请选择本机普通文件，无法摘录文件夹、链接或设备。",
                              "Choose a regular local file. Folders, links and devices are unsupported."))
    if data.st_size > limit:
        raise _SourceError(tr(f"素材过大，请选择不超过 {maximum} 的文件。",
                              f"This file is too large. Choose one no larger than {maximum}."))
    flags = os.O_RDONLY | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        opened = os.fstat(stream.fileno())
        if not stat.S_ISREG(opened.st_mode) or not os.path.samestat(data, opened):
            raise _SourceError(tr("文件已更换，请重新选择素材。", "The file has changed. Select it again."))
        raw = stream.read(limit + 1)
    if len(raw) > limit:
        raise _SourceError(tr(f"素材过大，请选择不超过 {maximum} 的文件。",
                              f"This file is too large. Choose one no larger than {maximum}."))
    if not raw:
        raise _SourceError(tr("素材为空，没有可以摘录的文字。", "This file is empty."))
    if pdf:
        return raw
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise _SourceError(tr("请将文本素材另存为 UTF-8 编码后重试。", "Save the text as UTF-8 and try again.")) from exc
    if "\0" in text or not text.strip():
        raise _SourceError(tr("没有有效文字，请选择 UTF-8 编码的纯文本文件。",
                              "No valid text found. Choose a UTF-8 plain text file."))
    return text


def _button(text, action):
    button = QPushButton(text)
    button.setAutoDefault(False)
    button.clicked.connect(action)
    return button


class _Excerpt(QDialog):
    def __init__(self, parent, name, *, document=None, text=""):
        super().__init__(parent)
        self.document = document
        self.setWindowTitle(tr(f"摘录素材 · {name}", f"Excerpt · {name}"))
        area = self.screen().availableGeometry()
        self.resize(min(760, area.width() - 32), min(580, area.height() - 64))
        layout = QVBoxLayout(self)
        self.view = QPlainTextEdit()
        self.view.setReadOnly(True)
        self.view.setAccessibleName(tr("素材文字", "Source text"))
        self.hint = QLabel(tr("请选择要插入笔记的文字。", "Select text to insert into your note."))
        self.hint.setTextFormat(Qt.PlainText)
        self.hint.setWordWrap(True)
        if document is not None:
            nav = QHBoxLayout()
            self.page = QSpinBox()
            self.page.setAccessibleName(tr("页码", "Page"))
            self.page.setKeyboardTracking(False)
            self.page.setRange(1, document.page_count)
            self.page.setSuffix(f" / {document.page_count}")
            self.prev_page = _button(tr("上一页", "Previous"), self.page.stepDown)
            self.next_page = _button(tr("下一页", "Next"), self.page.stepUp)
            nav.addStretch()
            for part in (self.prev_page, self.page, self.next_page):
                nav.addWidget(part)
            layout.addLayout(nav)
            self.page.valueChanged.connect(self._show_page)
            self._show_page(1)
        else:
            self.view.setPlainText(text)
        layout.addWidget(self.view, 1)
        footer = QHBoxLayout()
        footer.addWidget(self.hint, 1)
        footer.addWidget(_button(tr("取消", "Cancel"), self.reject))
        self.insert = _button(tr("插入选中文字", "Insert selection"), self.accept)
        self.insert.setEnabled(False)
        self.view.selectionChanged.connect(lambda: self.insert.setEnabled(bool(self.selected().strip())))
        footer.addWidget(self.insert)
        layout.addLayout(footer)

    def selected(self):
        return self.view.textCursor().selectedText().replace("\u2029", "\n")

    def _show_page(self, number):
        self.prev_page.setEnabled(number > 1)
        self.next_page.setEnabled(number < self.document.page_count)
        self.view.clear()
        try:
            page = self.document[number - 1].get_text("text", sort=True)
        except (RuntimeError, ValueError, IndexError, OSError):
            self.hint.setText(tr("无法读取本页文字，请尝试其他页。", "Could not read the text. Try another page."))
            return
        if not page.strip():
            self.hint.setText(tr("本页没有可提取文字，可能是扫描件。请尝试其他页。",
                                 "No text found. This may be a scan. Try another page."))
        elif "\0" in page or len(page) > 200_000:
            self.hint.setText(tr("本页内容异常或文字过多，请尝试其他页。", "The text is invalid or too long. Try another page."))
        else:
            self.view.setPlainText(page)
            self.hint.setText(tr("请在当前页选择要插入笔记的文字。", "Select text on this page to insert into your note."))

    def choose(self):
        try:
            if self.exec() == QDialog.Accepted:
                text = self.selected()
                if text.strip():
                    return text
            return None
        finally:
            self.deleteLater()


def choose_excerpt(parent, source: str) -> str | None:
    try:
        if not can_excerpt(source):
            raise _SourceError(tr("请选择本机 PDF、TXT 或 Markdown 文件。", "Choose a local PDF, TXT or Markdown file."))
        path = Path(source)
        pdf = path.suffix.lower() == ".pdf"
        contents = _read(path, pdf)
        if not pdf:
            return _Excerpt(parent, path.name, text=contents).choose()
        with fitz.open(stream=contents, filetype="pdf") as document:
            if not document.is_pdf or not document.page_count:
                raise _SourceError(tr("请选择包含页面的有效 PDF。", "Choose a valid PDF with at least one page."))
            if document.needs_pass or not document.permissions & fitz.PDF_PERM_COPY:
                raise _SourceError(tr("PDF 需要密码或限制文字复制，无法摘录。",
                                      "The PDF requires a password or restricts copying."))
            return _Excerpt(parent, path.name, document=document).choose()
    except _SourceError as exc:
        message = str(exc)
    except OSError:
        message = tr("无法打开本机素材，请检查文件是否存在和读取权限。", "Check that the local file exists and you can read it.")
    except (RuntimeError, ValueError, IndexError):
        message = tr("无法读取 PDF，请检查文件是否完整。", "Could not read the PDF. Check that the file is complete.")
    QMessageBox.warning(parent, tr("无法摘录", "Could not extract text"), message)
    return None
