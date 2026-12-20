"""只用本机生成的临时素材验证摘录。"""
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import fitz
from PySide6.QtGui import QTextCursor
from PySide6.QtWidgets import QApplication, QMessageBox

from ui.idea_excerpt import _Excerpt, can_excerpt, choose_excerpt


class IdeaExcerptTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.warning = self.enterContext(patch.object(QMessageBox, "warning"))

    def choose(self, file, edit):
        def run(dialog):
            edit(dialog)
            return dialog.result()
        with patch.object(_Excerpt, "exec", run):
            return choose_excerpt(None, str(file))

    def test_utf8_bom_and_multiline_selection_only(self):
        source = self.root / "笔记.MD"
        source.write_bytes("材料\n这段\n文字\n未选".encode("utf-8-sig"))

        def pick(d):
            self.assertFalse(d.insert.isEnabled())
            self.assertTrue(d.view.isReadOnly())
            self.assertTrue(d.view.find("这段"))
            cursor = d.view.textCursor()
            cursor.setPosition(cursor.position() + 3, QTextCursor.KeepAnchor)
            d.view.setTextCursor(cursor)
            self.assertTrue(d.insert.isEnabled())
            d.insert.click()

        self.assertEqual(self.choose(source, pick), "这段\n文字")
        self.assertIsNone(self.choose(source, lambda d: d.accept()))
        self.assertIsNone(self.choose(source, lambda d: d.reject()))
        self.warning.assert_not_called()

    def test_pdf_page_navigation_never_reuses_stale_selection(self):
        path = self.root / "材料.pdf"
        with fitz.open() as doc:
            doc.new_page().insert_text((36, 36), "First result.")
            doc.new_page()
            doc.new_page().insert_text((36, 36), "Third result.")
            doc.save(path)

        def pick(d):
            self.assertEqual(d.page.value(), 1)
            self.assertTrue(d.view.find("First"))
            self.assertTrue(d.insert.isEnabled())
            d.next_page.click()
            self.assertIn("扫描件", d.hint.text())
            self.assertFalse(d.insert.isEnabled())
            self.assertEqual(d.selected(), "")
            d.next_page.click()
            self.assertTrue(d.view.find("Third"))
            d.insert.click()

        self.assertEqual(self.choose(path, pick), "Third")
        self.warning.assert_not_called()

    def test_local_paths_only_and_no_auto_reading(self):
        with patch.object(Path, "lstat") as stat:
            self.assertTrue(can_excerpt(str(self.root / "资料.Txt")))
            for path in ["relative.pdf", "https://site.invalid/x.pdf", "file:///a.txt", "//host/a.md",
                         str(self.root / "test.png")]:
                self.assertFalse(can_excerpt(path))
                self.assertIsNone(choose_excerpt(None, path))
            stat.assert_not_called()

    def test_invalid_or_oversized_files_do_not_open_viewer(self):
        large = self.root / "large.txt"
        large.write_bytes(b"x" * (512 * 1024 + 1))
        directory = self.root / "directory.md"
        directory.mkdir()
        bad = self.root / "bad.md"
        bad.write_bytes(b"\xff\xff")
        non_pdf = self.root / "broken.pdf"
        non_pdf.write_bytes(b"invalid")
        with patch.object(_Excerpt, "exec") as show:
            for file, message in [(large, "过大"), (directory, "普通文件"), (bad, "UTF-8"),
                                  (non_pdf, "PDF"), (self.root / "missing.pdf", "存在")]:
                self.assertIsNone(choose_excerpt(None, str(file)))
                self.assertIn(message, self.warning.call_args.args[2])
            show.assert_not_called()

    @unittest.skipIf(os.name == "nt", "Windows 创建符号链接需要额外权限")
    def test_symlink_and_fifo_are_rejected(self):
        regular = self.root / "test.txt"
        regular.write_text("x", encoding="utf-8")
        link = self.root / "link.txt"
        link.symlink_to(regular)
        pipe = self.root / "pipe.txt"
        os.mkfifo(pipe)
        with patch("ui.idea_excerpt.os.open") as read:
            for path in [link, pipe]:
                self.assertIsNone(choose_excerpt(None, str(path)))
            read.assert_not_called()
