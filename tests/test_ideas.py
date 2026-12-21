"""研究想法的隔离存储、资料关联、草稿保护和分析交接。"""
import os
import unittest
from pathlib import Path, PurePosixPath, PureWindowsPath
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QLockFile, QMimeData, QPointF, Qt, QUrl
from PySide6.QtGui import QDropEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QFileDialog,
    QInputDialog,
    QMessageBox,
)

from core.folder_mapping import save_mappings
from core.ideas import Idea, IdeaStore, web_link
from db.database import Database
from ui.idea_analysis import IdeaAnalysisDialog
from ui.ideas import IdeasPage


class IdeaTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=str(self.root / "config")))
        self.warning = self.enterContext(patch.object(QMessageBox, "warning"))
        self.file = self.root / "素材 & 说明.pdf"
        self.file.write_bytes(b"original")

    def page(self, db=None):
        page = IdeasPage(db=db)
        self.addCleanup(page.deleteLater)
        self.addCleanup(page.hide)
        page.show()
        self.app.processEvents()
        return page

    def mapped_library(self):
        directory = self.root / "library"
        directory.mkdir()
        db = Database(str(directory / "example.db"))
        folder = self.root / "Local Materials"
        folder.mkdir()
        original = PurePosixPath("/Users/me/work") if os.name == "nt" else PureWindowsPath(r"D:\work")
        return db, folder, original

    def test_mapped_materials_are_local_for_actions_and_shared_on_disk(self):
        db, folder, original = self.mapped_library()
        save_mappings(db, [(str(original), str(folder))])
        paper = folder / "sample.txt"
        paper.write_text("Excerpt", encoding="utf-8")
        url = "https://example.org/work/sample.txt"
        page = self.page(db)
        page._add_sources([str(paper), str(folder), url])
        self.assertTrue(page.reload())
        page._add_sources([str(paper)])
        self.assertEqual(page.materials.count(), 3)
        page.search.setText("Local Materials")
        self.assertEqual(page.list.count(), 1)
        page.materials.setCurrentRow(0)
        self.assertEqual(page.materials.currentItem().text(), str(paper))
        with patch("ui.ideas._launch", return_value=True) as launch:
            page._open()
            launch.assert_called_once_with(str(paper), False)
            page.reveal.click()
            launch.assert_called_with(str(paper), True)
        with patch("ui.idea_excerpt.choose_excerpt", return_value="Excerpt") as excerpt:
            page.excerpt.click()
            excerpt.assert_called_once_with(page, str(paper))
        saved, = IdeaStore(db).entries.values()
        self.assertEqual(saved.sources, (str(original / paper.name), str(original), url))
        self.assertEqual(saved.note, "Excerpt")
        save_mappings(db, [])
        page._show_materials()
        self.assertEqual(page.materials.currentItem().text(), saved.sources[0])
        self.assertFalse(page.excerpt.isEnabled())
        self.assertFalse(page.reveal.isEnabled())
        self.assertEqual(IdeaStore(db).entries[saved.id], saved)

    def test_mapping_only_translates_new_links_and_explicit_relinks(self):
        db, folder, original = self.mapped_library()
        first, second = folder / "original.txt", folder / "replacement.txt"
        first.touch()
        second.touch()
        page = self.page(db)
        page._add_sources([str(first), str(self.file)])
        save_mappings(db, [(str(original), str(folder))])
        page._show_materials()
        page.note.setPlainText("Keep old link")
        self.assertTrue(page.finish_edit())
        page.materials.setCurrentRow(1)
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(second), "")):
            page.relink_file.trigger()
        saved, = IdeaStore(db).entries.values()
        self.assertEqual(saved.sources, (str(first), str(original / second.name)))
        self.assertEqual(page.materials.currentItem().text(), str(second))
        page.materials.setCurrentRow(0)
        with patch.object(QFileDialog, "getOpenFileName", return_value=(str(second), "")):
            page.relink_file.trigger()
        self.warning.assert_called_once()
        self.assertEqual(IdeaStore(db).entries[saved.id], saved)

    def test_fast_capture_autosave_and_switch_before_timer(self):
        page = self.page()
        page.new_button.click()
        page.new_button.click()
        self.assertFalse(page.store.path.exists())
        page.note.setPlainText("速记内容\n第二行")
        page.stage.setCurrentIndex(1)
        QTest.qWait(600)
        self.assertIn("速记内容", page.list.item(0).text())
        first, = IdeaStore().entries.values()
        self.assertEqual((first.title, first.note, first.stage), ("", "速记内容\n第二行", "进行中"))
        if os.name == "posix":
            self.assertEqual(page.store.path.stat().st_mode & 0o077, 0)
        page.new_button.click()
        page.title.setText("下一个想法")
        page.list.setCurrentRow(0)
        self.assertEqual(page.note.toPlainText(), first.note)
        self.assertEqual(page.list.currentItem().data(Qt.UserRole), first.id)
        self.assertEqual(page.list.count(), 2)
        page.title.setText("补上题目")
        page.hide()
        page = self.page()
        self.assertEqual(page.title.text(), "下一个想法")
        page.search.setText("补上 进行中")
        self.assertEqual(page.list.count(), 1)
        self.assertEqual(page.title.text(), "补上题目")
        page.search.setText("无匹配")
        self.assertFalse(page.editor.isEnabled())
        page.reset()
        self.assertEqual(page.list.count(), 2)

    def test_dragged_materials_are_local_copy_only_and_never_deleted(self):
        page = self.page()
        mime = QMimeData()
        src = QUrl.fromLocalFile(str(self.file))
        mime.setUrls([src, src, QUrl.fromLocalFile(str(self.root)), QUrl("file://remote/share/a.pdf"),
                      QUrl("https://example.org/")])

        def drop(actions):
            event = QDropEvent(QPointF(), actions, mime, Qt.LeftButton, Qt.NoModifier)
            page.dropEvent(event)
            return event

        self.assertFalse(drop(Qt.MoveAction).isAccepted())
        event = drop(Qt.CopyAction | Qt.MoveAction)
        self.assertTrue(event.isAccepted())
        self.assertEqual(event.dropAction(), Qt.CopyAction)
        self.assertEqual(page.materials.count(), 2)
        saved, = IdeaStore().entries.values()
        self.assertEqual(saved.sources, (str(self.file), str(self.root)))
        page.materials.setCurrentRow(0)
        with patch("ui.ideas._launch", return_value=True) as launch:
            page.materials.itemDoubleClicked.emit(page.materials.item(0))
            launch.assert_called_with(str(self.file), False)
            page.reveal.click()
            launch.assert_called_with(str(self.file), True)
        page.unlink.click()
        self.assertEqual(IdeaStore().entries[saved.id].sources, (str(self.root),))
        with patch.object(QMessageBox, "question", side_effect=[QMessageBox.No, QMessageBox.Yes]):
            page.delete.click()
            self.assertEqual(page.list.count(), 1)
            page.delete.click()
        self.assertFalse(IdeaStore().entries)
        self.assertEqual(self.file.read_bytes(), b"original")

    def test_links_open_only_on_request_and_search_includes_materials(self):
        page = self.page()
        for value in ("file:///tmp/a", "https://u:pass@example.org", "javascript:alert('x')",
                      "http:", "https://example.org\nmore", "relative", "//evil.net/test"):
            self.assertFalse(web_link(value))
            with self.assertRaises(ValueError):
                Idea(sources=(value,))
        url = "https://example.org/topic?q=1&source=2"
        with patch("ui.ideas.QDesktopServices.openUrl", return_value=True) as browser:
            with patch.object(QInputDialog, "getText", return_value=(url, True)):
                page.add_button.menu().actions()[2].trigger()
            page.reload()
            page.search.setText("EXAMPLE.org")
            self.assertEqual(page.list.count(), 1)
            self.assertEqual(page.materials.item(0).text(), url)
            page.materials.setCurrentRow(0)
            self.assertFalse(page.reveal.isEnabled())
            browser.assert_not_called()
            page.materials.itemDoubleClicked.emit(page.materials.item(0))
            browser.assert_called_once_with(QUrl(url))

    def test_analysis_separate_from_note_and_no_materials_sent(self):
        page = self.page()
        page.title.setText("想法 A")
        page.note.setPlainText("写下摘录")
        page._add_sources([str(self.file)])
        with patch("ui.idea_analysis.analyse_idea", return_value="第一份分析") as analyse:
            page.analyse.click()
            analyse.assert_called_once_with(page, "想法 A", "写下摘录", "")
        page.reload()
        with patch("ui.idea_analysis.analyse_idea", return_value=None) as analyse:
            page.analyse.click()
            analyse.assert_called_once_with(page, "想法 A", "写下摘录", "第一份分析")
        self.assertEqual(page.note.toPlainText(), "写下摘录")
        page.search.setText("第一份分析")
        self.assertEqual(page.list.count(), 1)
        shown = []

        def manual(dialog):
            shown.append(dialog.result_edit.toPlainText())
            dialog.result_edit.setPlainText("新分析")
            return QDialog.Accepted

        with patch("ui.idea_analysis.load_settings", return_value={}), patch.object(IdeaAnalysisDialog, "exec", manual):
            page.analyse.click()
        self.assertEqual(shown, ["第一份分析"])
        saved, = IdeaStore().entries.values()
        self.assertEqual((saved.analysis, saved.note), ("新分析", "写下摘录"))

    def test_conflict_blocks_switching_until_user_can_keep_draft(self):
        page = self.page()
        page.title.setText("第一条")
        page.new_button.click()
        page.title.setText("第二条")
        page.finish_edit()
        other = IdeaStore()
        other.save(Idea(title="其他窗口修改"))
        page.note.setPlainText("不能丢失的草稿")
        page.list.setCurrentRow(1)
        self.assertEqual(page.list.currentRow(), 0)
        self.assertFalse(page.reload())
        self.assertTrue(page.discard.isVisible())
        self.assertEqual(page.note.toPlainText(), "不能丢失的草稿")
        page.search.setText("任意")
        self.assertEqual(page.search.text(), "")
        self.assertEqual(IdeaStore().entries, other.entries)
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            page.discard.click()
        self.assertEqual(page.list.count(), 3)
        self.assertTrue(page.finish_edit())

    def test_failed_replace_and_busy_lock_leave_draft_for_retry(self):
        page = self.page()
        page.title.setText("测试")
        self.assertTrue(page.finish_edit())
        old = page.store.path.read_bytes()
        page.note.setPlainText("草稿")
        lock = QLockFile(str(page.store.path) + ".lock")
        self.assertTrue(lock.tryLock(100))
        try:
            self.assertFalse(page.finish_edit())
        finally:
            lock.unlock()
        with patch("core.settings.os.replace", side_effect=OSError):
            self.assertFalse(page.finish_edit())
        self.assertEqual(page.store.path.read_bytes(), old)
        self.assertTrue(page.finish_edit())
        saved, = IdeaStore().entries.values()
        self.assertEqual(saved.note, "草稿")

    def test_corruption_never_overwritten_and_page_recovers(self):
        store = IdeaStore()
        store.save(Idea(title="示例"))
        saved = store.path.read_bytes()
        store.path.write_bytes(b'{"ideas":[{}]}')
        page = self.page()
        self.assertFalse(page.editor.isEnabled())
        self.assertFalse(page.new_button.isEnabled())
        self.assertEqual(store.path.read_bytes(), b'{"ideas":[{}]}')
        store.path.write_bytes(saved)
        self.assertTrue(page.reload())
        self.assertEqual(page.title.text(), "示例")
        self.assertTrue(page.editor.isEnabled())
