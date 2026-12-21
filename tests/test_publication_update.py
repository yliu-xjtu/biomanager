"""使用临时库和离线 Crossref 回包检查出版信息更新。"""
import os
import unittest
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import fitz
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from core.metadata import apply_batch, prepare_batch
from core.publication_update import publisher_link, suggest_publication
from db.database import Database
from ui.main_window import MainWindow
from ui.metadata_dialog import MetadataDialog
from ui.publication_update import check_publications


class PublicationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=str(self.root / "config")))
        self.enterContext(patch.object(MainWindow, "_load_theme_setting"))
        self.db = Database(str(self.root / "lib.db"))
        self.pid = self.db.upsert_paper(title="Winter weather over mountain streams", year=2024,
                                        doi="10.1234/weather", authors="J. Doe", bibtex_key="doe2024")
        self.db.update_paper(self.pid, notes="private")
        self.paper = self.db.get_paper_by_id(self.pid)
        self.crossref = {
            "title": [self.paper["title"]], "DOI": "10.1234/WEATHER", "type": "journal-article",
            "volume": "19", "page": "171–182", "published-online": {"date-parts": [[2024]]},
            "journal-issue": {"issue": "2", "published-print": {"date-parts": [[2025]]}},
            "URL": "file:///unexpected",
        }
        self.request = self.enterContext(patch("core.resolver.make_request", return_value={"message": self.crossref}))
        self.confirm = self.enterContext(patch.object(QMessageBox, "question", return_value=QMessageBox.No))
        self.warning = self.enterContext(patch.object(QMessageBox, "warning"))
        self.info = self.enterContext(patch.object(QMessageBox, "information"))

    def window(self):
        w = MainWindow(self.db, self.db.db_path)
        self.addCleanup(w.deleteLater)
        self.addCleanup(w.close)
        return w

    def finish(self, dialog):
        self.assertTrue(dialog.worker.wait(5000))
        self.app.processEvents()
        self.assertIsNone(dialog.worker)

    def test_print_and_online_are_distinct_and_do_not_override_manual_year(self):
        result = suggest_publication(self.paper)
        self.assertEqual(result.status, "已有卷期")
        self.assertIn("在线发表 2024", result.note)
        self.assertIn("印刷出版 2025", result.note)
        self.assertEqual(result.values, {"volume": "19", "issue": "2", "pages": "171–182", "year": 2025})
        self.assertEqual(result.defaults, {"volume", "issue", "pages"})
        self.assertNotIn("private", str(self.request.call_args))
        self.assertNotIn("Winter", str(self.request.call_args))
        self.assertTrue(self.request.call_args.args[0].endswith("10.1234/weather"))
        self.assertEqual(publisher_link(self.paper), "https://doi.org/10.1234/weather")
        self.assertIsNone(publisher_link({"doi": "file:///example"}))
        self.assertEqual(publisher_link({"doi": "10.1234/x#abc"}), "https://doi.org/10.1234/x%23abc")
        self.assertFalse(suggest_publication(dict(self.paper, volume="另一期")).defaults)
        self.assertFalse(suggest_publication(dict(self.paper, **result.values)).values)

    def test_no_implied_formal_date_from_placeholders(self):
        self.crossref.update({"volume": "PP", "issue": "99", "page": "1–1", "journal-issue": {}})
        early = suggest_publication(dict(self.paper, year=None))
        self.assertEqual(early.status, "仅见在线日期")
        self.assertEqual(early.values, {"year": 2024})
        self.assertFalse(early.defaults)
        self.assertFalse(suggest_publication(dict(self.paper, year=2025)).values)
        self.crossref.update({"volume": "16", "issue": None, "article-number": "e100031"})
        volume = suggest_publication(self.paper)
        self.assertEqual(volume.status, "已有卷页")
        self.assertEqual(volume.values["pages"], "e100031")

    def test_early_pdf_needs_both_a_local_marker_and_verified_issue(self):
        path = self.root / "article.pdf"
        with fitz.open() as document:
            document.new_page().insert_text((45, 60), "This article has been accepted for publication in a journal.")
            document.save(path)
        raw = path.read_bytes()
        self.db.link_paper_pdf(self.pid, self.db.upsert_pdf_file(path.name, sha256(raw).hexdigest(), len(raw), 1))

        def review():
            batch = prepare_batch(self.db, [self.pid], pdf_rows=self.db.get_all_papers())
            dialog = MetadataDialog("publication", db=self.db, batch=batch)
            self.addCleanup(dialog.deleteLater)
            self.finish(dialog)
            return dialog.results[0]

        result = review()
        self.assertTrue(result.pdf_update)
        self.assertEqual(result.status, "可查新版 PDF")
        self.assertEqual(result.defaults, {"volume", "issue", "pages"})
        self.assertEqual(path.read_bytes(), raw)
        self.assertNotIn("has been accepted", str(self.request.call_args))
        self.crossref["volume"] = "PP"
        self.assertFalse(review().pdf_update)
        self.crossref["volume"] = "19"
        path.write_bytes(b"different file")
        self.assertFalse(review().pdf_update)

    def test_missing_identity_preprint_or_wrong_doi_skipped(self):
        for changes in ({"title": ""}, {"doi": ""}, {"doi": "not doi"}):
            self.assertFalse(suggest_publication(dict(self.paper, **changes)).values)
        self.request.assert_not_called()
        for changes in ({"type": "posted-content"}, {"title": []},
                        {"title": ["Completely unrelated title"]}, {"DOI": "10.1234/other"}):
            self.request.return_value = {"message": dict(self.crossref, **changes)}
            self.assertFalse(suggest_publication(self.paper).values)

    def test_stale_snapshot_and_unauthorized_values_fail_before_backup(self):
        batch = prepare_batch(self.db, [self.pid])
        result = suggest_publication(batch.papers[0])
        for changes in ({"authors": "Somebody"}, {"year": 2023}):
            with self.assertRaises(ValueError):
                apply_batch(self.db, batch, "publication", {self.pid: changes}, reviewed=[result])
        self.db.update_paper(self.pid, pages="手工录入")
        with self.assertRaisesRegex(ValueError, "已变更"):
            apply_batch(self.db, batch, "publication", {self.pid: result.values}, reviewed=[result])
        self.assertFalse(list(self.root.glob("*before_metadata*")))
        self.assertEqual(self.db.get_paper_by_id(self.pid)["pages"], "手工录入")

    def test_filter_and_selection_scope_decline_and_dirty_edit_never_query(self):
        self.db.upsert_paper(title="Other winter weather", doi="10.1234/winter")
        self.db.upsert_paper(title="Summer weather", doi="10.1234/summer")
        w = self.window()
        w.search_edit.setText("Winter")
        check_publications(w)
        self.assertIn("筛选范围内有 2", self.confirm.call_args.args[2])
        w.paper_table_view.selectRow(0)
        check_publications(w)
        self.assertIn("已选择 1", self.confirm.call_args.args[2])
        w.detail_panel.title_edit.setText("未保存")
        check_publications(w)
        self.info.assert_called_once()
        self.assertEqual(self.confirm.call_count, 2)
        self.request.assert_not_called()

    def test_batch_writes_only_safe_defaults_and_opens_doi_not_remote_url(self):
        w = self.window()
        w.paper_table_view.selectRow(0)
        self.confirm.return_value = QMessageBox.Yes

        def choose(dialog):
            self.finish(dialog)
            self.assertEqual(set(dialog.updates[self.pid]), {"volume", "issue", "pages"})
            with patch("ui.publication_update.QDesktopServices.openUrl", return_value=True) as open_url:
                dialog.publisher.click()
                self.assertEqual(open_url.call_args.args[0].toString(), publisher_link(self.paper))
            dialog.apply_button.click()
            self.assertEqual(dialog.result(), QDialog.Accepted)
            return dialog.result()

        with patch.object(MetadataDialog, "exec", choose):
            check_publications(w)
        self.confirm.assert_called_once()
        self.warning.assert_not_called()
        self.assertEqual(w.detail_panel.volume_edit.text(), "19")
        saved = self.db.get_paper_by_id(self.pid)
        self.assertEqual((saved["year"], saved["notes"], saved["bibtex_key"]), (2024, "private", "doe2024"))
        self.assertEqual(len(list(self.root.glob("*before_metadata*"))), 1)

    def test_explicit_year_change_needs_confirmation(self):
        dlg = MetadataDialog("publication", db=self.db, batch=prepare_batch(self.db, [self.pid]))
        self.addCleanup(dlg.deleteLater)
        self.finish(dlg)
        self.assertEqual(dlg.table.item(0, 0).text(), "年份")
        dlg.table.item(0, 0).setCheckState(Qt.Checked)
        dlg.apply_button.click()
        self.confirm.assert_called_once()
        self.assertEqual(self.db.get_paper_by_id(self.pid)["year"], 2024)
        dlg.reset.click()
        self.assertNotIn("year", dlg.updates[self.pid])
        dlg.table.item(0, 0).setCheckState(Qt.Checked)
        self.confirm.return_value = QMessageBox.Yes
        dlg.apply_button.click()
        self.assertEqual(self.db.get_paper_by_id(self.pid)["year"], 2025)

    def test_library_switch_during_review_writes_neither_library(self):
        parent = QDialog()
        self.addCleanup(parent.deleteLater)
        parent.db = self.db
        dlg = MetadataDialog("publication", parent, db=self.db, batch=prepare_batch(self.db, [self.pid]))
        self.finish(dlg)
        parent.db = Database(str(self.root / "other.db"))
        dlg.apply_button.click()
        self.warning.assert_called_once()
        self.assertFalse(list(self.root.glob("*before_metadata*")))
        self.assertEqual(self.db.get_paper_by_id(self.pid), self.paper)
        self.assertFalse(parent.db.get_all_papers())
