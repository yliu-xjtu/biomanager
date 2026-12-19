"""让已有作者的论文也能核对识别结果，字段写入仍由用户选择和保存。"""
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QDialog

from db.database import Database
from ui.detail_panel import DetailPanel
from ui.metadata_dialog import MetadataDialog

TITLE = "Seasonal forecasts for large metropolitan regions"
AUTHORS = "Alice North; Bob West; Carmen Blue"
TEXT = f"{TITLE}\nAuthors: {AUTHORS}\nAbstract"


class OCRReviewTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        storage = TemporaryDirectory()
        self.addCleanup(storage.cleanup)
        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=storage.name))
        for method in ("get", "post"):
            request = self.enterContext(patch("requests." + method, side_effect=AssertionError("network")))
            self.addCleanup(request.assert_not_called)
        self.db = Database(str(Path(storage.name) / "test.db"))
        self.pid = self.db.upsert_paper(title=TITLE, authors="Alice North", year=2024)
        self.paper = dict(self.db.get_paper_by_id(self.pid), file_path="example.pdf")
        self.panel = DetailPanel()
        self.addCleanup(self.panel.deleteLater)
        self.panel.set_database(self.db)
        self.panel.load_paper(self.paper.copy())

    def preview(self, *keys, during=None, cancel=False):
        shown = []

        def review(dialog):
            table = dialog.table
            fields = {table.item(i, 0).data(Qt.UserRole): i for i in range(table.rowCount())}
            shown.append((dialog.mode, dialog.worker, dialog.apply_button.isEnabled(),
                          dialog.results[0].paper["authors"], dialog.results[0].values))
            for key in keys:
                table.item(fields[key], 0).setCheckState(Qt.Checked)
            if during:
                during()
            if cancel:
                return QDialog.Rejected
            dialog.apply_button.click()
            return dialog.result()

        with patch.object(MetadataDialog, "exec", review):
            self.panel.ocr_review_btn.click()
        self.assertEqual(len(shown), 1)
        self.assertEqual(shown[0][:3], ("ocr", None, False))
        return shown[0][3:]

    def test_ocr_offers_full_byline_without_overwriting_or_saving(self):
        panel = self.panel
        panel.venue_edit.setText("手工输入的期刊")
        panel.year_edit.clear()
        with patch("core.ocr.is_ocr_configured", return_value=True), \
                patch("core.ocr.ocr_pdf_page", return_value=TEXT), \
                patch.object(panel, "_confirm_llm") as llm:
            panel.ocr_btn.click()
            self.assertTrue(panel.ocr_thread.wait(5000))
            self.app.processEvents()
            self.assertEqual(panel.authors_edit.text(), "Alice North")
            self.assertFalse(panel.ocr_hint.isHidden())
            self.assertIn("3 位作者", panel.ocr_hint.text())
            old, new = self.preview("authors")
            llm.assert_not_called()
        self.assertEqual((old, new["authors"]), ("Alice North", AUTHORS))
        self.assertEqual(panel.authors_edit.text(), AUTHORS)
        self.assertFalse(panel.year_edit.text())
        self.assertEqual(panel.venue_edit.text(), "手工输入的期刊")
        self.assertEqual(self.db.get_paper_by_id(self.pid)["authors"], "Alice North")
        panel.save_btn.click()
        self.assertEqual(self.db.get_paper_by_id(self.pid)["authors"], AUTHORS)

    def test_title_continuation_and_partial_model_result_do_not_hide_local_authors(self):
        p = self.panel
        title, continuation = "Seasonal forecasts", "for large metropolitan regions"
        p.load_paper(dict(self.paper, title=title, authors=continuation))
        p.ocr_result.setPlainText(TEXT.replace(TITLE, title + "\n" + continuation))
        with patch.object(p, "_confirm_llm", return_value={"use_llm": True}), \
                patch("core.llm_parser.parse_with_llm", return_value={"authors": "North, Alice", "year": 2025}) as model:
            p.parse_btn.click()
            self.assertEqual(p.authors_edit.text(), continuation)
            self.assertEqual(p.title_edit.text(), title)
            self.preview("authors", "title", cancel=True)
            self.assertEqual(p.authors_edit.text(), continuation)
            self.preview("authors", "title")
            model.assert_called_once()
        self.assertEqual((p.title_edit.text(), p.authors_edit.text()), (TITLE, AUTHORS))
        self.assertEqual(p.year_edit.text(), "2024")

    def test_edited_ocr_text_replaces_stale_suggestions_without_upload(self):
        p = self.panel
        p.ocr_result.setPlainText(TEXT)
        p._parse_ocr_text()
        self.assertEqual(p.parsed_data["authors"], AUTHORS)
        new = "Alice North; Lisa Green"
        p.ocr_result.setPlainText(TEXT.replace(AUTHORS, new))
        self.assertIsNone(p.parsed_data)
        with patch.object(p, "_confirm_llm") as question:
            self.preview("authors")
            question.assert_not_called()
        self.assertEqual(p.authors_edit.text(), new)

    def test_changes_during_preview_discard_old_suggestions(self):
        p = self.panel
        for change in (lambda: p.load_paper(self.paper.copy()), lambda: p.year_edit.setText("2022"),
                       lambda: p.ocr_result.setPlainText("other text")):
            p.load_paper(self.paper.copy())
            p.ocr_result.setPlainText(TEXT)
            self.preview("authors", during=change)
            self.assertEqual(p.authors_edit.text(), "Alice North")
            self.assertIn("变更", p.status_label.text())

    def test_changed_identity_or_duplicate_doi_cannot_replace_authors(self):
        p = self.panel
        duplicate = "10.1234/other"
        self.db.upsert_paper(title="An unrelated report", doi=duplicate)
        for doi, text in (("10.1234/local", "DOI: 10.1234/wrong\n" + TEXT),
                          ("", "DOI: " + duplicate + "\n" + TEXT),
                          ("", TEXT.replace(TITLE, "Mapping tropical ocean diversity"))):
            p.load_paper(dict(self.paper, doi=doi))
            p.ocr_result.setPlainText(text)
            p._parse_ocr_text()
            with patch.object(MetadataDialog, "exec") as preview:
                p.ocr_review_btn.click()
                preview.assert_not_called()
            self.assertEqual(p.authors_edit.text(), "Alice North")
            self.assertEqual(p.doi_edit.text(), doi)

    def test_user_typing_during_ocr_keeps_current_draft(self):
        p = self.panel
        with patch("core.ocr.is_ocr_configured", return_value=True), \
                patch("core.ocr.ocr_pdf_page", return_value=TEXT):
            p.ocr_btn.click()
            self.assertTrue(p.ocr_thread.wait(5000))
            p.ocr_result.setPlainText("我的新草稿")
            self.app.processEvents()
        self.assertEqual(p.ocr_result.toPlainText(), "我的新草稿")
        self.assertEqual(p.authors_edit.text(), "Alice North")
        self.assertIsNone(p.parsed_data)

    def test_switch_during_model_confirmation_or_request_discards_result(self):
        p = self.panel

        def change_paper(*args, **kwargs):
            p.load_paper(dict(self.paper, id=self.pid + 1, authors=""))
            return {"authors": AUTHORS}

        p.ocr_result.setPlainText(TEXT)
        with patch.object(p, "_confirm_llm", side_effect=change_paper), \
                patch("core.llm_parser.parse_with_llm") as model:
            p.parse_btn.click()
            model.assert_not_called()

        p.load_paper(self.paper)
        p.ocr_result.setPlainText(TEXT)
        with patch.object(p, "_confirm_llm", return_value={"use_llm": True}), \
                patch("core.llm_parser.parse_with_llm", side_effect=change_paper) as model:
            p.parse_btn.click()
            model.assert_called_once()
        self.assertFalse(p.authors_edit.text())
        self.assertIsNone(p.parsed_data)

    def test_jobs_output_flows_from_actual_ocr_button_to_review_for_all_models(self):
        import json
        from unittest.mock import Mock

        import fitz
        from PySide6.QtWidgets import QMessageBox

        from core.ocr import JOB_MODELS, JOB_URL

        path = Path(self.db.db_path).parent / "example.pdf"
        with fitz.open() as doc:
            doc.new_page(width=256, height=160)
            doc.save(path)
        self.panel.set_database(self.db, lambda name: str(path))
        job = Mock(status_code=200)
        job.json.return_value = {"data": {"jobId": "job-1"}}
        done = Mock(status_code=200)
        done.json.return_value = {"data": {"state": "done", "resultUrl": {"jsonUrl": "https://s.bcebos.com/t"}}}
        for model in JOB_MODELS:
            with self.subTest(model=model):
                self.panel.load_paper(self.paper.copy())
                result = {"layoutParsingResults": [{"markdown": {"text": "# " + TEXT}}]}
                if model == "PP-OCRv6":
                    result = {"ocrResults": [{"prunedResult": {"rec_texts": TEXT.splitlines()}}]}
                download = Mock(status_code=200)
                download.iter_content.return_value = [json.dumps({"result": result}).encode()]
                with (patch("core.ocr.ocr_mode", return_value="cloud"),
                      patch("core.ocr.get_cloud_config", return_value=(JOB_URL, "test-only", model)),
                      patch.object(QMessageBox, "question", return_value=QMessageBox.Yes) as consent,
                      patch("requests.post", return_value=job) as post,
                      patch("requests.get", side_effect=[done, download]) as get):
                    self.panel.ocr_btn.click()
                    self.assertTrue(self.panel.ocr_thread.wait(5000))
                    self.app.processEvents()
                    self.assertIn(model, consent.call_args.args[2])
                    self.assertEqual(post.call_args.kwargs["data"]["model"], model)
                    self.assertEqual(get.call_count, 2)
                    self.assertIn("3 位作者", self.panel.ocr_hint.text())
                    self.preview("authors")
                    self.assertEqual(self.panel.authors_edit.text(), AUTHORS)
                    self.assertEqual(self.db.get_paper_by_id(self.pid)["authors"], "Alice North")
