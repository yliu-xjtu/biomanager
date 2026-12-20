"""对已入库 PDF 离线重提题录，保留原始附件、人工修改和撤销入口。"""
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import fitz
from PySide6.QtCore import Qt
from ui.smart_review import SmartReviewDialog
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from core.local_review import exclude_duplicate_dois, suggest_pdf
from core.metadata import apply_batch, prepare_batch
from core.scanner import get_file_info
from db.database import Database
from ui.main_window import MainWindow
from ui.metadata_dialog import MetadataDialog


class LocalReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.db = Database(str(self.root / "测试文献库.db"))
        self.pid = self.db.upsert_paper(title="旧的错误标题", authors="人工作者", bibtex_key="manual")
        self.db.update_paper(self.pid, notes="本地笔记")
        self.db.set_paper_tags(self.pid, ["保留"])
        self.path = self.link(self.pid, "主文.pdf")
        for name in ("question", "information", "warning"):
            popup = patch.object(QMessageBox, name, return_value=QMessageBox.No)
            setattr(self, name, popup.start())
            self.addCleanup(popup.stop)

    def link(self, pid, name):
        path = self.root / name
        with fitz.open() as doc:
            page = doc.new_page()
            page.insert_text((30, 35), "DOI: 10.1234/example")
            page.insert_text((30, 75), "Abstract: " + "Testing local metadata. " * 3)
            for i in range(4):
                page.insert_text((30, 100 + 20 * i), "This test uses a temporary document and no network.")
            doc.set_metadata({"title": "Example of Offline Measurement", "author": "A. Example"})
            doc.save(str(path))
        info = get_file_info(path)
        info["path"] = name
        fid = self.db.upsert_pdf_file(**info, parse_status="needs_review")
        self.db.link_paper_pdf(pid, fid)
        self.db.save_fulltext(fid, "正文索引")
        return path

    def review(self, pid=None):
        batch = prepare_batch(self.db, [pid or self.pid], pdf_rows=self.db.get_all_papers())
        return batch, suggest_pdf(self.db, batch, batch.papers[0])

    def window(self):
        w = MainWindow(self.db, self.db.db_path)
        self.addCleanup(w.deleteLater)
        self.addCleanup(w.close)
        self.addCleanup(w.hide)
        return w

    def finish(self, dialog):
        self.assertTrue(dialog.worker.wait(5000))
        self.app.processEvents()
        self.assertIsNone(dialog.worker)

    def test_offline_fields_and_origin_labels_no_file_import(self):
        self.db.update_paper(self.pid, title="Example of Offline")
        with patch("core.resolver.resolve_doi") as resolver, patch("requests.post") as post:
            batch, result = self.review()
        resolver.assert_not_called()
        post.assert_not_called()
        self.assertEqual(result.defaults, {"doi"})
        self.assertEqual(result.values["title"], "Example of Offline Measurement")
        self.assertEqual(result.values["authors"], "A. Example")
        data = {
            "title": "Example of Offline Extraction", "authors": "作者乙", "year": 2025, "volume": "31", "issue": "5",
            "venue": "示例期刊", "pages": "113-120", "doi": "10.1234/EXAMPLE",
            "filename_hints": ("venue",), "ocr_fields": ("year", "authors"),
        }
        with patch("core.extractor.extract_metadata_from_pdf", return_value=data):
            batch, result = self.review()
        self.assertIn("文件名", result.note)
        self.assertIn("本地 OCR", result.note)
        self.assertEqual(result.defaults, {"volume", "issue", "pages", "doi"})
        original = self.db.get_paper_by_id(self.pid)
        changes = {"title": data["title"], "volume": "31", "doi": data["doi"]}
        backup = apply_batch(self.db, batch, "pdf", {self.pid: changes}, reviewed=[result])
        self.assertEqual(Database(str(backup)).get_paper_by_id(self.pid), original)
        saved = self.db.get_paper_by_id(self.pid)
        self.assertEqual(saved, {**original, **changes, "updated_at": saved["updated_at"]})
        self.assertEqual(self.db.get_paper_tags(self.pid)[0]["name"], "保留")
        self.assertEqual(self.db.get_fulltext(self.db.get_pdf_by_path(self.path.name)["id"]), "正文索引")
        self.assertEqual(self.db.get_all_papers()[0]["file_count"], 1)
        self.assertEqual(len(list(self.root.glob("*before_metadata*"))), 1)

    def test_conflicting_title_requires_manual_choice_even_for_empty_doi_and_authors(self):
        self.db.update_paper(self.pid, title="Hydrodynamic stability of oceangoing vessels", authors=None)
        batch = prepare_batch(self.db, [self.pid], pdf_rows=self.db.get_all_papers())
        dialog = MetadataDialog("pdf", db=self.db, batch=batch)
        self.addCleanup(dialog.deleteLater)
        self.finish(dialog)
        result, = dialog.results
        self.assertTrue({"title", "authors", "doi"} <= result.values.keys())
        self.assertFalse(dialog.updates)
        self.assertFalse(dialog.apply_button.isEnabled())
        self.assertIn("题名", result.note)
        row = list(result.values).index("doi")
        dialog.table.item(row, 0).setCheckState(Qt.Checked)
        self.assertEqual(dialog.updates, {self.pid: {"doi": "10.1234/example"}})
        dialog._defaults()
        self.assertFalse(dialog.updates)
        self.assertIsNone(self.db.get_paper_by_id(self.pid)["doi"])

    def test_missing_shared_or_changed_source_never_substitutes_another_pdf(self):
        pid = self.db.upsert_paper(title="没有附件")
        self.assertFalse(self.review(pid)[1].values)
        self.link(self.pid, "附录.pdf")
        _, result = self.review()
        self.assertIn(self.path.name, result.note)
        self.assertFalse(result.defaults)
        batch = prepare_batch(self.db, [self.pid], pdf_rows=self.db.get_all_papers())
        with patch("core.extractor.extract_metadata_from_pdf") as extract:
            self.path.unlink()
            self.assertFalse(self.review()[1].values)
            self.path.write_bytes(b"changed")
            with self.assertRaisesRegex(ValueError, "已变更"):
                suggest_pdf(self.db, batch, batch.papers[0])
            self.db.link_paper_pdf(pid, self.db.get_pdf_by_path(self.path.name)["id"])
            self.assertIn("共用", self.review()[1].note)
            extract.assert_not_called()

    def test_conflicting_dois_across_library_batch_and_preview(self):
        batch, result = self.review()
        other = self.db.upsert_paper(title="另一条记录")
        self.link(other, "另一篇.pdf")
        reviews = [result, self.review(other)[1]]
        exclude_duplicate_dois(reviews)
        self.assertTrue(all("doi" not in r.values for r in reviews))
        with self.db.connection() as conn:
            conn.execute("UPDATE papers SET doi = ' DOI : 10.1234/EXAMPLE ' WHERE id = ?", (other,))
        self.assertNotIn("doi", self.review()[1].values)
        with self.assertRaisesRegex(ValueError, "已关联"):
            apply_batch(self.db, batch, "pdf", {self.pid: {"doi": result.values["doi"]}}, reviewed=[result])
        self.db.update_paper(self.pid, doi="10.1234/another")
        self.assertIn("不符", self.review()[1].note)
        self.assertFalse(list(self.root.glob("*before_metadata*")))

    def test_stale_selection_file_or_record_prevents_writing(self):
        batch, result = self.review()
        changed = {self.pid: {"title": result.values["title"]}}
        with self.assertRaises(ValueError):
            apply_batch(self.db, batch, "pdf", {self.pid: {"title": "未提取字段"}}, reviewed=[result])
        self.link(self.pid, "新增附件.pdf")
        with self.assertRaisesRegex(ValueError, "变更"):
            apply_batch(self.db, batch, "pdf", changed, reviewed=[result])
        batch, result = self.review()
        self.db.update_paper(self.pid, year=2026)
        with self.assertRaisesRegex(ValueError, "变更"):
            apply_batch(self.db, batch, "pdf", changed, reviewed=[result])
        batch, result = self.review()
        self.path.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "已变更"):
            apply_batch(self.db, batch, "pdf", changed, reviewed=[result])
        self.assertFalse(list(self.root.glob("*before_metadata*")))

    def test_menu_preserves_dirty_form_and_only_updates_chosen_fields(self):
        other = self.db.upsert_paper(title="第二篇")
        self.link(other, "其他.pdf")
        w = self.window()
        w.paper_table_view.selectRow(next(i for i, r in enumerate(w.paper_model._data) if r["id"] == self.pid))
        w.paper_table_view.selectAll()
        w.detail_panel.title_edit.setText("尚未保存的修改")
        self.question.return_value = QMessageBox.Yes
        data = {"title": "建议题名", "volume": "7", "venue": "仅有文件名", "filename_hints": ("venue",)}

        def submit(dialog):
            self.finish(dialog)
            self.assertEqual(dialog.updates, {other: {"volume": "7"}})
            self.assertNotIn(self.pid, [r.paper["id"] for r in dialog.results])
            dialog.table.item(0, 0).setCheckState(Qt.Checked)
            self.assertIn("替换已有值 1", dialog.summary.text())
            dialog.apply_button.click()
            self.assertEqual(dialog.result(), QDialog.Accepted)
            return dialog.result()

        def choose_pdf(review):
            review.method.setCurrentIndex(review.method.findData("pdf"))
            self.assertIn("未保存", review.hint.text())
            self.assertEqual([paper["id"] for paper in review.papers], [other])
            review.start.click()
            return review.result()

        with patch("core.extractor.extract_metadata_from_pdf", return_value=data) as extract, \
                patch.object(SmartReviewDialog, "exec", choose_pdf), patch.object(MetadataDialog, "exec", submit):
            w.smart_action.trigger()
        extract.assert_called_once()
        self.assertEqual(w.detail_panel.title_edit.text(), "尚未保存的修改")
        self.assertIsNone(self.db.get_paper_by_id(self.pid)["volume"])
        saved = self.db.get_paper_by_id(other)
        self.assertEqual((saved["title"], saved["volume"], saved["venue"]), ("建议题名", "7", None))
        self.assertEqual(len(list(self.root.glob("*before_metadata*"))), 1)

    def test_cancel_during_extraction_discards_suggestions(self):
        entered, resume = Event(), Event()

        def slow(path):
            entered.set()
            resume.wait(5)
            return {"volume": "8"}

        with patch("core.extractor.extract_metadata_from_pdf", side_effect=slow):
            dialog = MetadataDialog("pdf", db=self.db, batch=prepare_batch(self.db, [self.pid]))
            self.addCleanup(dialog.deleteLater)
            try:
                self.assertTrue(entered.wait(3))
                dialog.reject()
            finally:
                resume.set()
                self.finish(dialog)
        self.assertFalse(dialog.updates)
        self.assertIsNone(self.db.get_paper_by_id(self.pid)["volume"])
        self.assertFalse(list(self.root.glob("*before_metadata*")))
