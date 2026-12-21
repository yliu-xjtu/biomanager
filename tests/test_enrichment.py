"""验证主动联网、模型辅助核对和并发写入。测试中的服务全部为模拟对象。"""
import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import fitz
from PySide6.QtCore import Qt
from ui.smart_review import SmartReviewDialog
from PySide6.QtWidgets import QApplication, QMessageBox

from core.local_review import exclude_duplicate_dois, suggest_pdf
from core.metadata import apply_batch, prepare_batch
from core.model_review import configuration, model_fields
from core.online_review import OnlineSuggestion
from core.scanner import get_file_info
from db.database import Database
from ui.main_window import MainWindow
from ui.metadata_dialog import MetadataDialog
from ui.table_model import PaperTableModel

CONFIG = dict(use_llm=True, api_url="https://service.invalid/test", api_key="example-value",
              llm_model="example-model")
PAPER = dict(title="Observing the river through winter", authors=["Alex North", "Jane Reed"],
             venue="Journal of Rivers", year=2023)
TEXT = "Journal of Rivers 2023\nObserving the river\nthrough winter\nAlex North, Jane Reed"


class EnrichmentTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name)
        self.db = Database(str(self.folder / "books.db"))
        self.pid = self.db.upsert_paper(title=PAPER["title"])
        self.db.update_paper(self.pid, notes="private draft")
        self.batch = prepare_batch(self.db, [self.pid])
        self.paper = self.batch.papers[0]
        self.path = self.folder / "sample.pdf"

    def link(self):
        with fitz.open() as doc:
            doc.new_page().insert_text((30, 40), TEXT)
            doc.new_page().insert_text((30, 40), "Second page")
            doc.save(str(self.path))
        info = get_file_info(self.path)
        info["path"] = self.path.name
        self.db.link_paper_pdf(self.pid, self.db.upsert_pdf_file(**info))
        self.batch = prepare_batch(self.db, [self.pid], pdf_rows=self.db.get_all_papers())

    def test_models_only_receive_bounded_first_page_text_and_verified_fields(self):
        with patch("requests.post") as post:
            reply = post.return_value
            reply.status_code = 200
            payload = dict(PAPER, doi="10.1234/invented", url="https://example.invalid")
            reply.json.return_value = {"choices": [{"message": {"content": json.dumps(payload)}}]}
            result = model_fields(TEXT + "x" * 3300 + "private draft", CONFIG)
            self.assertEqual(result, {**PAPER, "authors": "Alex North; Jane Reed"})
            options = post.call_args.kwargs
            self.assertEqual(options["json"]["model"], CONFIG["llm_model"])
            self.assertLessEqual(len(options["json"]["messages"][1]["content"]), 3000)
            self.assertNotIn("private draft", str(options["json"]))
            self.assertFalse(options["allow_redirects"])
            reply.json.return_value = {"choices": [{"message": {"content": json.dumps(
                dict(year=2000, authors=["Jane Reed", "Alex North"], venue="Unknown", title="Invented details")
            )}}]}
            self.assertFalse(model_fields(TEXT, CONFIG))
            reply.json.return_value = {"choices": [{"message": {"content": " "}}]}
            self.assertFalse(model_fields(TEXT, CONFIG))

    def test_service_must_be_configured_and_use_https(self):
        with patch("requests.post") as post:
            for url in ("", "https://user@service.invalid", "file:///tmp/test", "http://service.invalid"):
                self.assertFalse(model_fields(TEXT, dict(CONFIG, api_url=url)))
            self.assertFalse(configuration(dict(CONFIG, use_llm=False)))
            post.assert_not_called()

    def test_model_suggestions_are_manual_and_recheck_pdf_before_writing(self):
        self.link()
        with patch("core.model_review.model_fields", return_value={"year": 2023}) as call:
            result = suggest_pdf(self.db, self.batch, self.paper, model_settings=CONFIG)
        self.assertNotIn("Second page", call.call_args.args[0])
        self.assertFalse(result.defaults)
        self.assertEqual(result.values, {"year": 2023})
        self.path.write_bytes(b"new file")
        with self.assertRaises(ValueError):
            apply_batch(self.db, self.batch, "model", {self.pid: result.values}, reviewed=[result])
        self.assertFalse(self.db.get_paper_by_id(self.pid)["year"])

    def test_batch_default_decline_does_not_send_any_queries(self):
        self.link()
        window = MainWindow(self.db, self.db.db_path)
        self.addCleanup(window.close)
        panel = window.detail_panel
        panel.set_selected_papers(self.db.get_all_papers())
        with patch("core.llm_parser.load_settings", return_value=CONFIG), \
                patch.object(QMessageBox, "question", return_value=QMessageBox.No) as question, \
                patch("ui.metadata_dialog.MetadataDialog") as dialog:
            def choose_method(review):
                review.method.setCurrentIndex(review.method.findData(mode))
                self.assertTrue(review.start.isEnabled())
                review.start.click()
                return review.result()

            for mode in ("online", "model"):
                with patch.object(SmartReviewDialog, "exec", choose_method):
                    window.smart_action.trigger()
                self.assertEqual(question.call_args.args[-1], QMessageBox.No)
            self.assertEqual(question.call_count, 2)
            self.assertIn("service.invalid", question.call_args.args[2])
            self.assertNotIn(CONFIG["api_key"], question.call_args.args[2])
            dialog.assert_not_called()

    def test_online_dialog_writes_only_reviewed_rows_and_keeps_backup(self):
        result = OnlineSuggestion(self.paper, {"year": 2023}, "match", False)
        with patch("core.online_review.suggest_online", return_value=result):
            d = MetadataDialog("online", db=self.db, batch=self.batch)
            self.addCleanup(d.deleteLater)
            self.assertTrue(d.worker.wait(5000))
            self.app.processEvents()
            self.assertEqual(d.updates, {self.pid: {"year": 2023}})
            with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
                d._apply()
        self.assertTrue(d.backup.exists())
        self.assertIsNone(Database(str(d.backup)).get_paper_by_id(self.pid)["year"])
        self.assertEqual(self.db.get_paper_by_id(self.pid)["year"], 2023)

    def test_doi_race_and_unreviewed_fields_abort_before_write(self):
        data = {"doi": "10.1234/item"}
        result = OnlineSuggestion(self.paper, data, "match", True)
        for bad in ({"year": 2023}, {"doi": "10.1234/other"}):
            with self.assertRaises(ValueError):
                apply_batch(self.db, self.batch, "online", {self.pid: bad}, reviewed=[result])
        self.db.upsert_paper(title="Another edition", doi="10.1234/ITEM")
        with self.assertRaises(ValueError):
            apply_batch(self.db, self.batch, "online", {self.pid: data}, reviewed=[result])
        self.assertIsNone(self.db.get_paper_by_id(self.pid)["doi"])
        results = [result, OnlineSuggestion({"id": 2}, {**data, "year": 2023}, "match", False)]
        exclude_duplicate_dois(results, online=True)
        self.assertFalse(any(r.values for r in results))

    def test_conflicting_patent_number_rejected_even_after_preview(self):
        pid = self.db.upsert_patent(title="A")
        original = self.db.get_patent_by_id(pid)
        self.db.upsert_patent(title="B", patent_number="ZL 2020 1 0000001.X")
        with self.assertRaises(ValueError):
            self.db.save_certificate_edits("patent", original,
                {"patent_number": "ZL202010000001x", "title": "wrong"})
        self.assertEqual(self.db.get_patent_by_id(pid)["title"], "A")

    def test_unscored_local_extraction_does_not_look_like_zero_quality(self):
        model = PaperTableModel([{"source": "pdf", "confidence": 0}])
        index = model.index(0, 7)
        self.assertEqual(model.data(index), "—")
        self.assertIsNone(model.data(index, Qt.BackgroundRole))
        self.assertIn("匹配分", model.data(index, Qt.ToolTipRole))
