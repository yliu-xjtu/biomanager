"""导入后一次写入多类记录。使用临时文献库、真实附件和数据库备份。"""
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import fitz

from core.import_services import Pending, apply_pending
from core.paper_files import apply_binding, list_paper_files, prepare_binding
from core.scanner import compute_sha256
from db.database import Database
from db.maintenance import library_file


class ImportWriteTests(unittest.TestCase):
    def setUp(self):
        network = self.enterContext(patch("requests.sessions.Session.request", side_effect=AssertionError))
        self.addCleanup(network.assert_not_called)
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = Database(str(self.root / "library.db"))
        article = self.root / "article.pdf"
        self.certificate = self.root / "证书.pdf"
        for path, text in [(article, "Alex Smith, Hannah Lewis"), (self.certificate, "Certificate")]:
            with fitz.open() as document:
                document.new_page().insert_text((20, 100), text)
                document.save(path)
        self.pid = self.db.upsert_paper(title="示例论文", authors="Alex Smith", year=2024)
        apply_binding(self.db, prepare_binding(self.db, list_paper_files(self.db, self.pid), article))
        self.cid = self.db.upsert_patent(title="示例专利", file_path=self.certificate.name)
        paper, patent = self.rows(self.db)
        library = library_file(self.db)
        self.paper = Pending("paper", paper, article.name, compute_sha256(article), ("作者不全",),
                             {"authors": "Alex Smith; Hannah Lewis", "year": 2025}, library=library)
        self.patent = Pending("patent", patent, self.certificate.name, compute_sha256(self.certificate),
                              ("发明人缺失",), {"inventors": "李甲;钱乙"}, library=library)
        self.selected = [(self.paper, {"authors": self.paper.offers["authors"]}),
                         (self.patent, self.patent.offers)]

    def rows(self, db):
        return db.get_paper_by_id(self.pid), db.get_patent_by_id(self.cid)

    def assert_rejected_before_backup(self, selected):
        before = self.rows(self.db)
        with self.assertRaises(ValueError):
            apply_pending(self.db, selected)
        self.assertEqual(self.rows(self.db), before)
        self.assertFalse(list(self.root.glob("*before_import_review*")))

    def test_one_snapshot_and_only_checked_fields_written(self):
        before = self.rows(self.db)
        backup = apply_pending(self.db, self.selected)
        self.assertEqual(list(self.root.glob("*before_import_review*")), [backup])
        self.assertEqual(self.rows(Database(str(backup))), before)
        paper, patent = self.rows(self.db)
        self.assertEqual(paper["authors"], "Alex Smith; Hannah Lewis")
        self.assertEqual(paper["year"], 2024)
        self.assertEqual(patent["inventors"], "李甲;钱乙")

    def test_later_manual_edit_rejects_whole_batch(self):
        self.db.update_patent(self.cid, inventors="人工修正")
        self.assert_rejected_before_backup(self.selected)

    def test_changed_or_missing_attachment_rejects_whole_batch(self):
        self.certificate.write_bytes(b"changed")
        self.assert_rejected_before_backup(self.selected)
        self.certificate.unlink()
        self.assert_rejected_before_backup(self.selected)

    def test_reject_unoffered_disallowed_and_malformed_fields(self):
        for item, values in (
            (self.paper, {"year": 2026}),
            (replace(self.paper, offers={"notes": "覆盖备注"}), {"notes": "覆盖备注"}),
            (replace(self.paper, offers={"year": 99}), {"year": 99}),
        ):
            with self.subTest(values=values):
                self.assert_rejected_before_backup([self.selected[1], (item, values)])

    def test_attachment_change_during_write_rolls_back_both_records(self):
        before = self.rows(self.db)
        update = self.db.update_patent

        def update_and_change_file(*args, **kwargs):
            update(*args, **kwargs)
            self.certificate.write_bytes(b"changed mid-write")

        with patch.object(self.db, "update_patent", side_effect=update_and_change_file) as write:
            with self.assertRaises(ValueError):
                apply_pending(self.db, self.selected)
            write.assert_called_once()
        self.assertEqual(self.rows(self.db), before)
