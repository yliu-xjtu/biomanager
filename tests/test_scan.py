import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

import fitz

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication

from db.database import Database
from ui.main_window import MainWindow, ScanThread


def create_pdf(path, title, text=""):
    path.parent.mkdir(parents=True, exist_ok=True)
    with fitz.open() as doc:
        page = doc.new_page()
        if text:
            page.insert_textbox(page.rect, text)
        doc.set_metadata({"title": title, "author": "Local Author"})
        path.write_bytes(doc.tobytes())


class ScanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "library"
        self.root.mkdir()
        self.db = Database(str(self.root / "library.db"))
        self.resolve = self.enter_patch("core.resolver.resolve_doi")
        self.resolve.return_value = (None, 0, "none", {})
        self.enter_patch("core.ocr.ocr_pdf_page").side_effect = AssertionError("unexpected OCR")
        self.enter_patch("core.scanner.get_excluded_folders").return_value = []

    def enter_patch(self, target):
        patcher = patch(target)
        self.addCleanup(patcher.stop)
        return patcher.start()

    def drop(self, window, files):
        window._process_dropped_files(files)
        self.assertTrue(window.scan_thread.wait(5000))
        QApplication.processEvents()
        self.assertIsNone(window.scan_thread)

    def scan(self, directory=None):
        worker = ScanThread(self.db, str(directory or self.root))
        finished = Mock()
        worker.finished.connect(finished)
        worker.run()
        finished.assert_called_once()
        return finished.call_args.args[0]

    def test_subdirectory_scan_and_refresh_use_the_same_path(self):
        child = self.root / "sub"
        create_pdf(child / "one.PDF", "First")
        self.assertEqual(len(self.scan(child)), 1)
        self.assertEqual(self.db.get_all_papers()[0]["file_path"], os.path.join("sub", "one.PDF"))
        self.assertEqual(self.scan(), [])
        self.assertEqual(len(self.db.get_all_papers()), 1)

    def test_other_platform_paths_survive_refresh_and_content_updates(self):
        path = self.root / "sub" / "article.pdf"
        create_pdf(path, "Original")
        paper_id = self.scan()[0]["id"]
        separator = "/" if os.sep == "\\" else "\\"
        legacy = f"sub{separator}article.pdf"
        self.db.update_pdf_path(str(path.relative_to(self.root)), legacy)
        create_pdf(path.with_name("a.pdf"), "Patent")
        create_pdf(path.with_name("b.pdf"), "Software")
        self.db.upsert_patent(title="Patent", file_path=f"sub{separator}a.pdf")
        self.db.upsert_software(title="Software", file_path=f"sub{separator}b.pdf")
        self.assertEqual(self.scan(), [])
        create_pdf(path, "New content")
        self.assertEqual(self.scan(path.parent), [{"path": legacy, "type": "paper", "id": paper_id}])
        self.assertEqual(self.db.get_all_papers()[0]["title"], "Original")
        with self.db.connection() as conn:
            self.assertEqual(conn.execute("SELECT path FROM pdf_files").fetchall(), [(legacy,)])

    @patch("ui.main_window.QMessageBox")
    def test_drag_recognizes_legacy_windows_paths_and_reuses_the_existing_copy(self, message):
        path = self.root / "sub" / "article.pdf"
        create_pdf(path, "Original")
        self.scan()
        legacy = r"sub\article.pdf"
        self.db.update_pdf_path(str(path.relative_to(self.root)), legacy)
        cert = path.with_name("cert.pdf")
        create_pdf(cert, "Existing patent")
        self.db.upsert_patent(title="Patent", file_path=r"sub\cert.pdf")
        incoming = self.root.parent / "external.pdf"
        incoming.write_bytes(path.read_bytes())
        with patch.object(MainWindow, "_load_theme_setting"):
            window = MainWindow(self.db, self.db.db_path)
        self.addCleanup(window.deleteLater)
        self.addCleanup(window.close)
        self.drop(window, [str(path), str(incoming), str(cert)])
        window.tab_widget.setCurrentIndex(1)
        with patch("core.extractor.extract_certificate_info") as add:
            self.drop(window, [str(cert), str(path)])
            add.assert_not_called()
        self.assertFalse((self.root / incoming.name).exists())
        with self.db.connection() as conn:
            self.assertEqual(conn.execute("SELECT path FROM pdf_files").fetchall(), [(legacy,)])
        message.warning.assert_not_called()

    @unittest.skipIf(os.name == "nt", "Windows 文件名不能含反斜杠")
    def test_native_backslash_filename_and_hardlinked_nested_path_stay_distinct(self):
        literal = self.root / r"sub\paper.pdf"
        create_pdf(literal, "Original")
        self.scan()
        nested = self.root / "sub" / "paper.pdf"
        nested.parent.mkdir()
        os.link(literal, nested)
        self.assertEqual(len(self.scan()), 1)
        with self.db.connection() as conn:
            paths = {r[0] for r in conn.execute("SELECT path FROM pdf_files")}
        self.assertEqual(paths, {literal.name, "sub/paper.pdf"})

    @patch("ui.main_window.QMessageBox")
    def test_drops_cannot_occupy_missing_certificate_or_paper_paths(self, message):
        self.db.upsert_software(title="旧证书", file_path="incoming.pdf")
        paper = self.db.upsert_paper(title="旧论文")
        self.db.link_paper_pdf(paper, self.db.upsert_pdf_file("patent.pdf", "old", 1, 1, "success"))
        with patch.object(MainWindow, "_load_theme_setting"):
            window = MainWindow(self.db, self.db.db_path)
        self.addCleanup(window.deleteLater)
        self.addCleanup(window.close)
        with patch("core.extractor.extract_certificate_info", return_value={"type": "unknown"}):
            for tab, name in enumerate(("incoming", "patent")):
                incoming = self.root.parent / f"{name}.pdf"
                create_pdf(incoming, "New")
                window.tab_widget.setCurrentIndex(tab)
                self.drop(window, [str(incoming)])
                self.assertFalse((self.root / incoming.name).exists())
                self.assertEqual((self.root / f"{name}_1.pdf").read_bytes(), incoming.read_bytes())
        self.assertEqual(self.db.get_all_patents()[0]["file_path"], "patent_1.pdf")
        self.assertEqual(self.db.get_paper_by_pdf_path("patent.pdf")["id"], paper)
        self.assertEqual(self.db.get_all_softwares()[0]["file_path"], "incoming.pdf")
        message.warning.assert_not_called()

    def test_no_doi_and_changed_file_keep_manual_edits_and_links(self):
        first = self.root / "a.pdf"
        create_pdf(first, "First")
        create_pdf(self.root / "b.pdf", "Second")
        self.assertEqual(len(self.scan()), 2)
        papers = {p["file_path"]: p for p in self.db.get_all_papers()}
        self.assertEqual(set(papers), {"a.pdf", "b.pdf"})
        paper_id = papers["a.pdf"]["id"]
        self.db.update_paper(paper_id, title="Edited", notes="Notes", bibtex_key="mykey")
        self.db.set_paper_tags(paper_id, ["tag"])
        pdf_id = self.db.get_pdf_by_path("a.pdf")["id"]
        self.db.save_fulltext(pdf_id, "old content")
        create_pdf(first, "New title", "Readable text. " * 25)
        self.assertEqual(self.scan(), [{"path": "a.pdf", "type": "paper", "id": paper_id}])
        self.assertEqual(self.scan(), [])
        self.assertEqual(len(self.db.get_all_papers()), 2)
        saved = self.db.get_paper_by_id(paper_id)
        self.assertEqual((saved["title"], saved["notes"], saved["bibtex_key"]),
                         ("Edited", "Notes", "mykey"))
        self.assertEqual(self.db.get_paper_tags(paper_id)[0]["name"], "tag")
        self.assertEqual(self.db.get_pdf_by_path("a.pdf")["id"], pdf_id)
        self.assertIsNone(self.db.get_fulltext(pdf_id))
        self.resolve.assert_not_called()

    def test_changed_attachment_conflict_cannot_capture_other_copies(self):
        original = self.root / "a.pdf"
        create_pdf(original, "Measuring Solar Activity in Winter")
        paper_id = self.scan()[0]["id"]
        create_pdf(original, "Exploring Maritime Shipping Routes")
        self.assertEqual(self.scan()[0]["id"], paper_id)
        file = self.db.get_pdf_by_path("a.pdf")
        self.assertEqual(file["parse_status"], "needs_review")
        self.assertTrue(file["parse_error"])
        self.assertIsNone(self.db.get_paper_by_pdf_sha256(file["sha256"]))
        (self.root / "b.pdf").write_bytes(original.read_bytes())
        second_id = self.scan()[0]["id"]
        self.assertNotEqual(paper_id, second_id)
        self.assertEqual(self.db.get_paper_by_pdf_sha256(file["sha256"])["id"], second_id)
        self.assertEqual(self.scan(), [])

    def test_doi_match_links_to_existing_manual_entry(self):
        paper_id = self.db.upsert_paper(title="Edited", doi="10.1234/example", source="manual")
        create_pdf(self.root / "paper.pdf", "From PDF", "Readable text. " * 25)
        self.resolve.return_value = ("https://doi.org/10.1234/EXAMPLE", 95, "auto", {"title": "Online"})
        self.assertEqual(self.scan()[0]["id"], paper_id)
        self.assertEqual(self.scan(), [])
        paper, = self.db.get_all_papers()
        self.assertEqual((paper["title"], paper["source"], paper["file_path"]),
                         ("Edited", "manual", "paper.pdf"))
        self.resolve.assert_called_once()

    def test_offline_import_keeps_doi_and_readable_status(self):
        text = "10.1234/example\n" + "Readable text. " * 25
        create_pdf(self.root / "paper.pdf", "Local", text)
        self.resolve.side_effect = ConnectionError("offline")
        self.assertEqual(len(self.scan()), 1)
        paper, = self.db.get_all_papers()
        self.assertEqual((paper["doi"], paper["title"], paper["parse_status"]),
                         ("10.1234/example", "Local", "needs_review"))

    def test_identical_files_share_one_paper_with_both_paths(self):
        first = self.root / "first.pdf"
        create_pdf(first, "Shared", "Readable text. " * 25)
        (self.root / "second.pdf").write_bytes(first.read_bytes())
        self.scan()
        paper, = self.db.get_all_papers()
        for filename in ("first.pdf", "second.pdf"):
            self.assertEqual(self.db.get_paper_by_pdf_path(filename)["id"], paper["id"])
        self.assertEqual(self.scan(), [])
        self.resolve.assert_called_once()

    def test_external_rename_preserves_metadata_and_shows_working_path(self):
        original = self.root / "before.pdf"
        create_pdf(original, "Original")
        paper_id = self.scan()[0]["id"]
        self.db.update_paper(paper_id, title="Edited")
        original.rename(self.root / "after.pdf")
        self.scan()
        paper, = self.db.get_all_papers()
        self.assertEqual((paper["id"], paper["title"], paper["file_path"]),
                         (paper_id, "Edited", "after.pdf"))
        self.assertEqual(self.scan(), [])

    def test_legacy_zero_id_link_does_not_block_rescan(self):
        from core.scanner import get_file_info

        path = self.root / "legacy.pdf"
        create_pdf(path, "Legacy")
        info = get_file_info(str(path))
        info["path"] = path.name
        pdf_id = self.db.upsert_pdf_file(**info, parse_status="success")
        with self.db.connection() as conn:
            # 模拟早期版本在 ON CONFLICT 后误用 lastrowid 的历史关联。
            conn.execute("PRAGMA foreign_keys = OFF")
            conn.execute("INSERT INTO paper_files VALUES (0, ?)", (pdf_id,))

        self.assertEqual(len(self.scan()), 1)
        paper, = self.db.get_all_papers()
        self.assertEqual((paper["title"], paper["file_path"]), ("Legacy", path.name))
        self.assertEqual(self.scan(), [])

    def test_low_confidence_candidate_does_not_replace_local_metadata(self):
        create_pdf(self.root / "paper.pdf", "Local title", "Readable text. " * 25)
        self.resolve.return_value = (None, 55, "review", {"title": "Other title", "year": 1999})
        self.scan()
        paper, = self.db.get_all_papers()
        self.assertEqual((paper["title"], paper["year"], paper["parse_status"]),
                         ("Local title", None, "needs_review"))

    def test_corrupt_file_does_not_hide_other_files_and_can_be_retried(self):
        bad = self.root / "bad.pdf"
        bad.write_bytes(b"not a pdf")
        create_pdf(self.root / "ok.pdf", "Good")
        self.assertEqual(len(self.scan()), 1)
        self.assertEqual(self.db.get_pdf_by_path("bad.pdf")["parse_status"], "failed")
        create_pdf(bad, "Recovered")
        self.assertEqual(len(self.scan()), 1)
        self.assertEqual(self.scan(), [])
        self.assertEqual({p["title"] for p in self.db.get_all_papers()}, {"Good", "Recovered"})

    def test_certificate_bound_by_user_is_not_rescanned_as_paper(self):
        create_pdf(self.root / "plain.pdf", "Scanned certificate")
        self.db.upsert_patent(title="Patent", file_path="plain.pdf")
        self.assertEqual(self.scan(), [])
        self.assertEqual(self.db.get_all_papers(), [])

    def test_drop_does_not_replace_a_missing_unrelated_attachment(self):
        from core.scanner import copy_dropped_pdf

        original = self.root / "paper.pdf"
        create_pdf(original, "Original")
        self.scan()
        original.unlink()
        incoming = self.root.parent / "paper.pdf"
        create_pdf(incoming, "Different")
        saved = copy_dropped_pdf(str(incoming), str(self.root), self.db)
        self.assertEqual(Path(saved).name, "paper_1.pdf")
        self.scan()
        self.assertEqual({p["title"] for p in self.db.get_all_papers()}, {"Original", "Different"})

    @patch("ui.main_window.QMessageBox")
    def test_dropping_twice_preserves_existing_files_and_data(self, message):
        incoming = self.root.parent / "paper.pdf"
        create_pdf(incoming, "New")
        other = self.root / "paper.pdf"
        create_pdf(other, "Existing")
        before = other.read_bytes()
        with patch.object(MainWindow, "_load_theme_setting"):
            window = MainWindow(self.db, self.db.db_path)
        self.addCleanup(window.deleteLater)
        self.addCleanup(window.close)
        self.drop(window, [str(incoming), str(incoming)])
        self.assertEqual(other.read_bytes(), before)
        self.assertEqual(sorted(p.name for p in self.root.glob("*.pdf")), ["paper.pdf", "paper_1.pdf"])
        self.assertEqual(len(self.db.get_all_papers()), 1)
        incoming = incoming.rename(incoming.with_name("renamed.pdf"))
        self.drop(window, [str(incoming)])
        self.assertFalse((self.root / "renamed.pdf").exists())
        self.assertEqual(len(self.scan()), 1)
        self.assertEqual(self.scan(), [])
        self.assertEqual(len(self.db.get_all_papers()), 2)
        message.warning.assert_not_called()
