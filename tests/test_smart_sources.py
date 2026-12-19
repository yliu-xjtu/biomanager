"""智能识别的来源取舍与写入保护。只用临时库、合成题录和本机桩。"""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from core.local_review import exclude_duplicate_dois
from core.metadata import apply_batch, prepare_batch
from core.scanner import get_file_info
from core.smart_review import SmartOptions, issues, suggest_smart
from db.database import Database

HEAD = "Daily rainfall predictions"
TAIL = "Hidden in Concurrent Forecasts"
TITLE = f"{HEAD} {TAIL}"
FIRST = "Alice North"
AUTHORS = f"{FIRST}; Bob West; Carmen Blue"
VENUE = "Journal of Weather"
DOI = "10.1234/rain"
FRONT = f"{HEAD}\n{TAIL}\nAuthors: {AUTHORS}\n{VENUE} 5 (2024) 45\nAbstract"
COMPLETE = {"title": TITLE, "authors": AUTHORS, "year": 2024, "venue": VENUE}
MODEL = {"use_llm": True}
ALL = SmartOptions(online=True, model=MODEL)


class SmartSourcesTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name)
        self.db = Database(str(self.root / "test.db"))
        self.pid = self.db.upsert_paper(title=TITLE, authors=FIRST)
        request = self.enterContext(patch("requests.sessions.Session.request", side_effect=AssertionError))
        self.addCleanup(request.assert_not_called)
        self.extract = self.enterContext(patch("core.extractor.extract_metadata_from_pdf", return_value={}))
        self.ocr = self.enterContext(patch("core.local_ocr.local_ocr_page", return_value=""))
        self.model = self.enterContext(patch("core.model_review.request_json", return_value={}))
        self.crossref = self.enterContext(patch("core.resolver.query_crossref", return_value=[]))
        self.openalex = self.enterContext(patch("core.resolver.query_openalex", return_value=[]))

    def link(self):
        # 让快照检查走实际文件指纹，提取器只返回测试指定的首页内容。
        path = self.root / "sample.pdf"
        path.write_bytes(b"%PDF-1.7\nlocal fixture")
        info = dict(get_file_info(path), path=path.name)
        self.db.link_paper_pdf(self.pid, self.db.upsert_pdf_file(**info))
        return path

    def review(self, options=None, *, cancelled=lambda: False):
        self.batch = prepare_batch(self.db, [self.pid], pdf_rows=self.db.get_all_papers())
        return suggest_smart(self.db, self.batch, self.batch.papers[0], options, cancelled=cancelled)

    def no_services(self):
        for mock in (self.crossref, self.openalex, self.model):
            mock.assert_not_called()

    def test_issues_and_complete_record_need_no_attachment_or_service(self):
        self.assertEqual(set(issues({})), {"authors", "year", "venue", "title"})
        self.assertIn("续行", issues(dict(COMPLETE, authors=TAIL))["authors"])
        for field, value in (("authors", FIRST), ("authors", "Alice North, Member, IEEE"),
                             ("venue", "journal homepage: example"), ("year", 2999),
                             ("title", "A study of"), ("title", "网络首发论文")):
            with self.subTest(field=field, value=value):
                self.assertEqual(set(issues({**COMPLETE, field: value})), {field})
        self.db.update_paper(self.pid, **COMPLETE)
        with patch("core.smart_review.read_front") as read:
            self.assertFalse(self.review(ALL).values)
            read.assert_not_called()
        self.no_services()

    def test_local_front_repairs_split_title_and_expands_byline_without_upload(self):
        self.link()
        self.db.update_paper(self.pid, title=HEAD, authors=TAIL)
        self.extract.return_value = {"title": TITLE, "authors": FIRST, "text": FRONT}
        result = self.review()
        self.assertEqual(result.values, {"title": TITLE, "authors": AUTHORS})
        self.assertFalse(result.defaults)
        self.ocr.assert_not_called()
        self.no_services()

    def test_combine_only_ordered_extensions_never_shorten_or_reorder(self):
        self.link()
        self.db.update_paper(self.pid, authors="North, Alice; Bob West")
        for candidate in (FIRST, "Bob West; Alice North; Carmen Blue", "Alice North; Delta Gray; Bob West"):
            with self.subTest(candidate=candidate):
                self.extract.return_value = {"authors": candidate, "title": HEAD}
                self.assertFalse(self.review().values)
        self.extract.return_value = {"authors": AUTHORS, "title": HEAD}
        self.assertEqual(self.review().values, {"authors": AUTHORS})

    def test_optional_local_ocr_reread_and_cancellation(self):
        path = self.link()
        self.extract.return_value = {"authors": FIRST, "text": ""}
        self.ocr.return_value = FRONT
        self.assertFalse(self.review(SmartOptions(reread=False)).values)
        self.assertFalse(self.review(ALL, cancelled=lambda: True).values)
        self.ocr.assert_not_called()
        result = self.review()
        self.ocr.assert_called_once_with(str(path))
        self.assertEqual(result.values, {"authors": AUTHORS})
        self.assertIn("OCR", result.note)
        self.no_services()

    def test_index_extends_pdf_prefix_and_finishes_before_model(self):
        self.link()
        self.extract.return_value = {"authors": "Alice North; Bob West", "title": HEAD, "text": FRONT}
        self.crossref.return_value = [dict(COMPLETE, doi=DOI)]
        result = self.review(ALL)
        self.assertEqual(result.values, {"authors": AUTHORS, "year": 2024, "venue": VENUE, "doi": DOI})
        self.crossref.assert_called_once_with(TITLE)
        self.openalex.assert_called_once_with(TITLE)
        self.ocr.assert_not_called()
        self.model.assert_not_called()

    def test_model_only_when_needed_and_fields_verified_against_front(self):
        self.link()
        self.extract.return_value = {"text": FRONT, "authors": AUTHORS}
        self.model.return_value = {"venue": VENUE, "year": 2037, "authors": ["Invented Person"]}
        result = self.review(SmartOptions(model=MODEL))
        self.assertEqual(result.values, {"authors": AUTHORS, "venue": VENUE})
        self.assertEqual(self.model.call_count, 1)
        self.assertEqual(self.model.call_args.args[:2], (FRONT, MODEL))
        self.crossref.assert_not_called()
        self.openalex.assert_not_called()

    def test_service_failures_keep_local_evidence_without_echoing_error_details(self):
        self.link()
        self.extract.return_value = {"authors": AUTHORS, "text": FRONT, "year": 2024}
        self.crossref.side_effect = TimeoutError("private error details")
        self.model.side_effect = ValueError("private error details")
        result = self.review(ALL)
        self.assertEqual(result.values, {"authors": AUTHORS, "year": 2024})
        self.crossref.assert_called_once()
        self.model.assert_called_once()
        self.assertNotIn("private error details", result.note)

    def test_conflicting_values_are_withheld_individually(self):
        self.link()
        self.extract.return_value = {"authors": AUTHORS, "year": 2023, "volume": "14"}
        self.crossref.return_value = [dict(COMPLETE, authors="Alice North; Delta Gray", doi=DOI)]
        result = self.review(SmartOptions(online=True))
        self.assertEqual(result.values, {"volume": "14", "venue": VENUE, "doi": DOI})
        self.assertIn("作者", result.note)
        self.assertIn("年份", result.note)

    def test_mismatched_model_title_discards_even_plausible_missing_fields(self):
        self.link()
        self.extract.return_value = {"authors": AUTHORS, "text": FRONT}
        candidate = {"title": "Studying migration patterns in sea turtles", "venue": VENUE, "year": 2024}
        with patch("core.model_review.model_fields", return_value=candidate) as model:
            result = self.review(SmartOptions(model=MODEL))
            model.assert_called_once()
        self.assertEqual(result.values, {"authors": AUTHORS})

    def test_disagreement_between_indexes_does_not_pick_the_first_byline(self):
        self.crossref.return_value = [dict(COMPLETE, doi=DOI)]
        self.openalex.return_value = [dict(COMPLETE, doi=DOI, authors="Alice North; David West")]
        result = self.review(SmartOptions(online=True))
        self.assertNotIn("authors", result.values)
        self.assertIn("顺序不一致", result.note)
        self.assertEqual(result.values["year"], COMPLETE["year"])

    def test_mismatching_ocr_doi_and_future_year_are_not_suggested(self):
        self.link()
        self.extract.return_value = {"authors": FIRST, "doi": DOI, "year": 2999}
        self.ocr.return_value = f"DOI: 10.1234/other\n{FRONT}"
        result = self.review()
        self.assertEqual(result.values, {"doi": DOI})
        self.assertIn("复读", result.note)

    def test_file_changed_during_online_lookup_prevents_subsequent_model_call(self):
        path = self.link()
        self.extract.return_value = {"authors": AUTHORS, "text": FRONT}

        def change_file(title):
            path.write_bytes(b"changed")
            return []

        self.crossref.side_effect = change_file
        with self.assertRaisesRegex(ValueError, "变更"):
            self.review(ALL)
        self.model.assert_not_called()

    def test_pdf_identity_mismatch_or_doi_already_owned_stops_external_queries(self):
        self.link()
        self.db.upsert_paper(title="Another record", doi=DOI.upper())
        for metadata in ({"doi": DOI}, {"title": "Studying migration patterns in sea turtles"}):
            self.extract.return_value = dict(metadata, text=FRONT, authors=AUTHORS)
            self.assertFalse(self.review(ALL).values)
        self.db.update_paper(self.pid, doi="10.1234/stored")
        self.extract.return_value = {"doi": "10.1234/other", "authors": AUTHORS, "text": FRONT}
        self.assertFalse(self.review(ALL).values)
        self.no_services()

    def test_untrusted_doi_and_filename_hints_never_drive_external_query(self):
        self.link()
        for warning in ({"doi_uncertain": True}, {"ocr_fields": ["doi"]}, {"local_ocr": True}):
            with self.subTest(warning=warning):
                self.extract.return_value = dict(warning, authors=AUTHORS, year=2022, venue=VENUE, doi=DOI,
                                                 filename_hints=["year", "venue"])
                result = self.review(SmartOptions(online=True))
                self.assertEqual(result.values, {"authors": AUTHORS})
        self.assertEqual(self.crossref.call_count, 3)
        self.assertTrue(all(call.args == (TITLE,) for call in self.crossref.call_args_list))

    def test_unattached_online_lookup_previews_only_then_backs_up_selected_fields(self):
        original = self.db.get_paper_by_id(self.pid)
        self.crossref.return_value = [dict(COMPLETE, doi=DOI)]
        result = self.review(ALL)
        self.assertEqual(result.values["authors"], AUTHORS)
        self.assertFalse(result.defaults)
        self.extract.assert_not_called()
        self.model.assert_not_called()
        self.assertEqual(self.db.get_paper_by_id(self.pid), original)
        self.assertFalse(list(self.root.glob("*before_metadata*")))
        checked = {"authors": AUTHORS, "year": 2024}
        backup = apply_batch(self.db, self.batch, "smart", {self.pid: checked}, reviewed=[result])
        self.assertEqual(Database(str(backup)).get_paper_by_id(self.pid), original)
        saved = self.db.get_paper_by_id(self.pid)
        self.assertEqual(saved, {**original, **checked, "updated_at": saved["updated_at"]})

    def test_forged_changes_new_attachment_and_changed_bytes_block_write(self):
        self.crossref.return_value = [dict(COMPLETE, doi=DOI)]
        result = self.review(ALL)
        checked = {self.pid: {"authors": AUTHORS}}
        with self.assertRaises(ValueError):
            apply_batch(self.db, self.batch, "smart", {self.pid: {"authors": "Other"}}, reviewed=[result])
        path = self.link()
        with self.assertRaisesRegex(ValueError, "变更"):
            apply_batch(self.db, self.batch, "smart", checked, reviewed=[result])
        self.extract.return_value = {"authors": AUTHORS}
        result = self.review()
        path.write_bytes(b"changed")
        with self.assertRaisesRegex(ValueError, "变更"):
            apply_batch(self.db, self.batch, "smart", checked, reviewed=[result])
        self.assertEqual(self.db.get_paper_by_id(self.pid)["authors"], FIRST)
        self.assertFalse(list(self.root.glob("*before_metadata*")))

    def test_record_changed_before_read_or_after_preview_cannot_be_applied(self):
        self.link()
        self.extract.return_value = {"authors": AUTHORS}
        result = self.review()
        self.db.update_paper(self.pid, authors="Manual Edit")
        stale = suggest_smart(self.db, self.batch, self.batch.papers[0], ALL)
        self.assertFalse(stale.values)
        self.no_services()
        with self.assertRaisesRegex(ValueError, "变更"):
            apply_batch(self.db, self.batch, "smart", {self.pid: result.values}, reviewed=[result])
        self.assertEqual(self.db.get_paper_by_id(self.pid)["authors"], "Manual Edit")
        self.assertFalse(list(self.root.glob("*before_metadata*")))

    def test_same_doi_skips_both_suggestions_and_late_duplicate_aborts_write(self):
        other = self.db.upsert_paper(title=TITLE, authors=FIRST)
        self.crossref.side_effect = [[dict(COMPLETE, doi=d)] for d in (DOI, DOI.upper())]
        batch = prepare_batch(self.db, [self.pid, other], pdf_rows=self.db.get_all_papers())
        results = [suggest_smart(self.db, batch, p, ALL) for p in batch.papers]
        self.assertTrue(all("authors" in r.values and "doi" in r.values for r in results))
        first = results[0]
        exclude_duplicate_dois(results, online=True)
        self.assertTrue(all(not r.values for r in results))
        self.db.upsert_paper(title="New owner", doi=DOI)
        with self.assertRaisesRegex(ValueError, "已关联"):
            apply_batch(self.db, batch, "smart", {self.pid: first.values}, reviewed=[first])
        self.assertEqual(self.db.get_paper_by_id(self.pid)["authors"], FIRST)
        self.assertFalse(list(self.root.glob("*before_metadata*")))

    def test_default_byline_extension_requires_exact_order_and_source_evidence(self):
        self.link()
        self.extract.return_value = dict(COMPLETE, text=FRONT, layout="publisher", doi=DOI)
        result = self.review()
        self.assertEqual(result.defaults, {"authors", "year", "venue"})
        self.assertNotIn("doi", result.defaults)
        self.extract.return_value["local_ocr"] = True
        self.assertFalse(self.review().defaults)
        self.extract.return_value = dict(COMPLETE, layout="publisher", text="Abstract\n" + FRONT)
        self.assertFalse(self.review().defaults)
        self.no_services()

    def test_model_rescues_title_fragment_and_byline_but_never_changes_verified_person(self):
        self.link()
        self.db.update_paper(self.pid, title=HEAD, authors=TAIL)
        self.extract.return_value = {"title": HEAD, "text": FRONT}
        self.model.return_value = {"title": TITLE, "authors": AUTHORS.split("; ")}
        result = self.review(SmartOptions(model=MODEL))
        self.assertEqual(result.defaults, {"title", "authors"})
        self.db.update_paper(self.pid, title=TITLE, authors="Other Person")
        result = self.review(SmartOptions(model=MODEL))
        self.assertNotIn("authors", result.values)
        self.db.update_paper(self.pid, authors=FIRST)
        self.model.return_value = {"title": TITLE, "authors": ["Alice North", "Invented Person"]}
        self.extract.return_value = {"title": TITLE, "text": f"{TITLE}\nAlice North\nAbstract"}
        result = self.review(SmartOptions(model=MODEL))
        self.assertNotIn("authors", result.defaults)

    def test_single_index_cannot_count_twice_and_conflicts_are_not_recommended(self):
        self.crossref.return_value = [dict(COMPLETE, doi=DOI)] * 2
        self.assertFalse(self.review(ALL).defaults)
        self.openalex.return_value = [dict(COMPLETE, doi=DOI, year=2023)]
        result = self.review(ALL)
        self.assertEqual(result.defaults, {"authors", "venue"})
        self.assertNotIn("year", result.values)
        self.assertNotIn("doi", result.defaults)
