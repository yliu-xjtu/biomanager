"""经扫描入口验证新论文的自动识别。临时库、合成题头和离线服务桩。"""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

from core.import_services import ChangedFile, ImportOptions, ImportSession
from core.scanner import import_paper
from db.database import Database

TITLE = "Daily rainfall predictions across regions"
LEAD = "Alice North"
NAMES = [LEAD, "Bob West", "Carmen Blue"]
BYLINE = "; ".join(NAMES)
DOI = "10.1234/rainfall"
LOCAL = {"title": TITLE, "authors": LEAD, "year": 2024, "venue": "Engineering", "doi": DOI}
OCR = f"{TITLE}\nAlice North¹, Bob West² and Carmen Blue³\nAbstract"
OPTIONS = ImportOptions(ocr=("https://ocr.invalid", "token", "PP-StructureV3"),
                        model={"use_llm": True, "api_key": "test", "api_url": "https://model.invalid"})


class SmartPaperImportTests(unittest.TestCase):
    def setUp(self):
        folder = self.enterContext(TemporaryDirectory())
        self.root = Path(folder)
        self.db = Database(str(self.root / "library.db"))
        self.path = self.root / "article.pdf"
        self.path.write_bytes(b"%PDF-1.7\nsynthetic document")
        self.enterContext(patch("core.import_services.read_preferences", return_value={}))
        network = self.enterContext(patch("requests.sessions.Session.request", side_effect=AssertionError))
        self.addCleanup(network.assert_not_called)
        self.session = ImportSession(self.db, self.root)
        self.session.options = OPTIONS
        text = f"{TITLE}\n{LEAD}\nAbstract\n" + "A local measurement. " * 15
        self.extract = self.enterContext(patch("core.extractor.extract_metadata_from_pdf",
                                               return_value={**LOCAL, "layout": "publisher", "text": text}))
        self.ocr = self.enterContext(patch("core.ocr.ocr_pdf_page", return_value=OCR))
        self.model = self.enterContext(patch("core.model_review.request_json",
                                            return_value={"title": TITLE, "authors": NAMES}))
        self.lookup = self.enterContext(patch("core.online_review.suggest_online"))
        self.resolve = self.enterContext(patch("core.resolver.resolve_doi", return_value=(None, 0, "none", {})))

    def scan(self, path=None):
        path = path or self.path
        return import_paper(self.db, str(path), path.name, session=self.session)

    def assert_no_remote(self):
        self.ocr.assert_not_called()
        self.model.assert_not_called()
        self.lookup.assert_not_called()
        self.resolve.assert_not_called()

    def test_first_import_persists_extended_byline_without_review(self):
        paper = self.db.get_paper_by_id(self.scan())
        self.assertEqual({k: paper[k] for k in LOCAL}, {**LOCAL, "authors": BYLINE})
        self.assertEqual(self.db.get_pdf_by_path(self.path.name)["parse_status"], "success")
        self.assertEqual(self.session.corrected, 1)
        self.assertFalse(self.session.pending)
        self.ocr.assert_called_once_with(str(self.path), cloud_config=OPTIONS.ocr)
        self.model.assert_called_once()
        self.assertIn("Bob West", self.model.call_args.args[0])
        self.assertEqual(self.session.calls, {"PaddleOCR": 1, "大模型": 1, "DOI 补查": 0})

    def test_rescan_and_renamed_copy_reuse_record_and_do_not_repeat_requests(self):
        pid = self.scan()
        copy = self.root / "copy.pdf"
        copy.write_bytes(self.path.read_bytes())
        self.assertIsNone(self.scan())
        self.assertEqual(self.scan(copy), pid)
        self.assertIsNone(self.scan(copy))
        self.assertEqual(len(self.db.get_all_papers()), 1)
        self.assertEqual(self.db.get_paper_by_pdf_path(copy.name)["id"], pid)
        self.extract.assert_called_once()
        self.ocr.assert_called_once()
        self.model.assert_called_once()
        self.assertEqual(self.session.corrected, 1)

    def test_existing_doi_and_changed_attachment_preserve_manual_cataloguing(self):
        pid = self.db.upsert_paper(title=TITLE, authors="Verified Author", doi=DOI, source="manual")
        self.assertEqual(self.scan(), pid)
        self.assertEqual(self.db.get_paper_by_id(pid)["authors"], "Verified Author")
        self.db.update_paper(pid, authors="Verified Author; Extra Author", notes="Keep my notes")
        before = self.db.get_paper_by_id(pid)
        self.path.write_bytes(self.path.read_bytes() + b"\nnew version")
        self.assertEqual(self.scan(), pid)
        self.assertEqual(self.db.get_paper_by_id(pid), before)
        self.assertEqual(before["source"], "manual")
        self.assertFalse(self.session.pending)
        self.assertEqual(self.session.corrected, 0)
        self.assert_no_remote()

    def test_manual_entry_created_while_waiting_for_model_is_not_rewritten_or_counted(self):
        def manual_entry(*args):
            self.db.upsert_paper(title=TITLE, authors="Verified Author", doi=DOI, source="manual")
            return {"title": TITLE, "authors": NAMES}

        self.model.side_effect = manual_entry
        pid = self.scan()
        self.model.assert_called_once()
        row, = self.db.get_all_papers()
        self.assertEqual((row["id"], row["authors"], row["source"]), (pid, "Verified Author", "manual"))
        self.assertFalse(self.session.pending)
        self.assertEqual(self.session.corrected, 0)

    def test_document_replaced_during_ocr_cannot_commit_old_suggestions(self):
        def replace_file(*args, **kwargs):
            self.path.write_bytes(b"A completely different PDF")
            return OCR

        self.ocr.side_effect = replace_file
        with self.assertRaises(ChangedFile):
            self.scan()
        self.model.assert_not_called()
        self.assertFalse(self.db.get_all_papers())
        self.assertIsNone(self.db.get_pdf_by_path(self.path.name))
        self.assertFalse(self.session.pending)
        self.assertEqual(self.session.corrected, 0)

    def test_local_recovery_skips_all_cloud_services(self):
        self.extract.return_value["text"] = OCR
        self.assertEqual(self.db.get_paper_by_id(self.scan())["authors"], BYLINE)
        self.assertEqual(self.session.corrected, 1)
        self.assertFalse(self.session.pending)
        self.assert_no_remote()

    def test_verified_single_author_does_not_prompt_or_run_ocr(self):
        self.session.options = ImportOptions(ocr=OPTIONS.ocr, model=OPTIONS.model, index=True)
        self.lookup.return_value = SimpleNamespace(values=LOCAL.copy())
        self.assertEqual(self.db.get_paper_by_id(self.scan())["authors"], LEAD)
        self.lookup.assert_called_once()
        self.assertFalse(self.session.pending)
        self.assertEqual(self.session.corrected, 0)
        self.ocr.assert_not_called()
        self.model.assert_not_called()

    def test_already_resolved_doi_is_not_queried_again_for_solo_author(self):
        self.extract.return_value["layout"] = None
        self.session.options = ImportOptions(ocr=OPTIONS.ocr, model=OPTIONS.model, index=True)
        self.resolve.return_value = (DOI, 100, "doi_lookup", LOCAL.copy())
        self.assertEqual(self.db.get_paper_by_id(self.scan())["authors"], LEAD)
        self.resolve.assert_called_once()
        self.lookup.assert_not_called()
        self.ocr.assert_not_called()
        self.model.assert_not_called()
        self.assertFalse(self.session.pending)

    def test_conflicting_dois_are_not_used_for_external_queries_or_merging(self):
        self.extract.return_value["doi_uncertain"] = True
        self.session.options = ImportOptions(ocr=OPTIONS.ocr, model=OPTIONS.model, index=True)
        paper = self.db.get_paper_by_id(self.scan())
        self.assertIsNone(paper["doi"])
        self.assertEqual(paper["authors"], LEAD)
        item, = self.session.pending
        self.assertTrue(item.reasons)
        self.assert_no_remote()

    def test_mismatched_first_author_needs_review_without_partial_write(self):
        other = "Different Author; Bob West"
        self.ocr.return_value = f"{TITLE}\n{other}\nAbstract"
        self.model.return_value = {"title": TITLE, "authors": other.split("; ")}
        pid = self.scan()
        self.assertEqual(self.db.get_paper_by_id(pid)["authors"], LEAD)
        item, = self.session.pending
        self.assertEqual((item.kind, item.record["id"], item.path), ("paper", pid, self.path.name))
        self.assertEqual(item.offers, {"authors": other})
        self.assertTrue(item.reasons)
        self.assertEqual(self.session.corrected, 0)

    def test_unconfirmed_ocr_offer_does_not_replace_original(self):
        self.session.options = ImportOptions(ocr=OPTIONS.ocr)
        self.assertEqual(self.db.get_paper_by_id(self.scan())["authors"], LEAD)
        item, = self.session.pending
        self.assertEqual(item.offers, {"authors": BYLINE})
        self.model.assert_not_called()

    def test_cancel_between_services_keeps_local_import_and_skips_model(self):
        def cancel_after_ocr(*args, **kwargs):
            self.session.cancelled = lambda: True
            return OCR

        self.ocr.side_effect = cancel_after_ocr
        self.assertEqual(self.db.get_paper_by_id(self.scan())["authors"], LEAD)
        self.ocr.assert_called_once()
        self.model.assert_not_called()
        self.assertEqual(self.session.corrected, 0)

    def test_cloud_failures_keep_local_metadata_and_do_not_expose_exception_text(self):
        self.ocr.side_effect = TimeoutError("private OCR response")
        self.model.side_effect = ValueError("private model response")
        paper = self.db.get_paper_by_id(self.scan())
        self.assertEqual({k: paper[k] for k in LOCAL}, LOCAL)
        self.ocr.assert_called_once()
        self.model.assert_called_once()
        self.assertEqual(self.session.corrected, 0)
        item, = self.session.pending
        self.assertNotIn("private", str(item.reasons))
        self.assertNotIn("private", str(self.db.get_pdf_by_path(self.path.name)))
        self.assertFalse(item.offers)

    def test_disabled_automatic_recognition_performs_no_new_requests_or_review(self):
        self.session.options = ImportOptions(enabled=False)
        self.assertEqual(self.db.get_paper_by_id(self.scan())["authors"], LEAD)
        self.assertFalse(self.session.pending)
        self.assertEqual(self.session.corrected, 0)
        self.assert_no_remote()
