import os
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import fitz

from core.paper_files import apply_binding, list_paper_files, prepare_binding
from core.scanner import compute_sha256
from db.backup import save_backup
from db.database import Database


def make_pdf(path, text="First version"):
    path.parent.mkdir(parents=True, exist_ok=True)
    with fitz.open() as doc:
        doc.new_page().insert_text((30, 40), text)
        path.write_bytes(doc.tobytes())
    return path


class PaperFileTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "文献库 #1"
        self.root.mkdir()
        self.db = Database(str(self.root / "library.db"))
        self.paper = self.db.upsert_paper(title="论文")
        self.other = self.db.upsert_paper(title="另一篇")
        self.original = make_pdf(self.root / "初稿.pdf")
        self.extra = make_pdf(self.root / "材料" / "补充.PDF", "Supplement")

    def snapshot(self):
        return list_paper_files(self.db, self.paper)

    def bind(self, path):
        plan = prepare_binding(self.db, self.snapshot(), path)
        self.assertIsNone(apply_binding(self.db, plan))
        return self.db.get_pdf_by_path(plan.stored_path)["id"]

    def test_add_is_explicit_preview_is_read_only_and_previous_index_survives(self):
        self.assertEqual(self.snapshot().files, ())
        self.db.update_paper(self.paper, notes="人工笔记")
        original = self.db.get_paper_by_id(self.paper)
        old_id = self.bind(self.original)
        self.db.save_fulltext(old_id, "Original index")
        snapshot = self.snapshot()
        raw = Path(self.db.db_path).read_bytes()
        plan = prepare_binding(self.db, snapshot, self.extra)
        self.assertEqual(Path(self.db.db_path).read_bytes(), raw)
        self.assertIsNone(plan.replace_id)
        self.assertEqual(plan.stored_path, str(self.extra.relative_to(self.root)))
        self.assertIsNone(apply_binding(self.db, plan))
        first, second = self.snapshot().files
        self.assertEqual(first, snapshot.files[0])
        self.assertTrue(first.indexed)
        self.assertFalse(second.indexed)
        self.assertTrue(second.available)
        self.assertEqual(second.owners, (self.paper,))
        self.assertEqual(second.sha256, compute_sha256(self.extra))
        self.assertEqual(second.size, self.extra.stat().st_size)
        self.assertEqual(self.db.get_fulltext(old_id), "Original index")
        self.assertEqual(self.db.get_paper_by_id(self.paper), original)
        self.assertFalse(list(self.root.glob("*before_binding*")))

    def test_replace_only_one_shared_link_and_backup_before_changes(self):
        other_id = self.bind(self.original)
        old = self.bind(self.extra)
        self.db.link_paper_pdf(self.other, old)
        self.db.save_fulltext(old, "Original")
        external = make_pdf(self.root.parent / "外部.pdf", "New")
        before = self.snapshot()
        self.assertEqual(before.files[1].owners, (self.paper, self.other))
        plan = prepare_binding(self.db, before, external, replace_id=old)
        backup = apply_binding(self.db, plan)
        self.assertEqual(list(self.root.glob("*before_binding*")), [backup])
        self.assertEqual(list_paper_files(Database(str(backup)), self.paper).files, before.files)
        first, replacement = self.snapshot().files
        self.assertEqual(first.id, other_id)
        self.assertTrue((self.root / replacement.path).samefile(external))
        self.assertFalse((self.root / external.name).exists())
        self.assertEqual(self.db.get_fulltext(old), "Original")
        remaining, = list_paper_files(self.db, self.other).files
        self.assertEqual((remaining.id, remaining.owners), (old, (self.other,)))
        self.assertEqual(compute_sha256(self.extra), remaining.sha256)

    def test_rebinding_unowned_pdf_preserves_its_index_only_if_content_still_matches(self):
        old = self.bind(self.original)
        self.db.save_fulltext(old, "Old fulltext")
        apply_binding(self.db, prepare_binding(self.db, self.snapshot(), self.extra, replace_id=old))
        self.assertEqual(self.db.get_fulltext(old), "Old fulltext")
        self.assertEqual(self.bind(self.original), old)
        self.assertEqual(self.db.get_fulltext(old), "Old fulltext")
        self.db.unlink_paper_pdfs(self.paper)
        make_pdf(self.original, "New content")
        with self.assertRaisesRegex(ValueError, "不一致"):
            prepare_binding(self.db, self.snapshot(), self.original)
        self.assertEqual(self.db.get_fulltext(old), "Old fulltext")

    def test_duplicate_same_content_path_or_hard_link_cannot_create_cross_binding(self):
        alias = self.root / "另一个文件名.pdf"
        os.link(self.original, alias)
        copy = self.root / "副本.pdf"
        copy.write_bytes(self.original.read_bytes())
        old = self.bind(self.original)
        for paper_id in (self.paper, self.other):
            snapshot = list_paper_files(self.db, paper_id)
            for path in (self.original, alias, copy):
                with self.subTest(paper=paper_id, file=path), self.assertRaisesRegex(ValueError, "已关联"):
                    prepare_binding(self.db, snapshot, path)
        with self.assertRaisesRegex(ValueError, "未与该论文关联"):
            prepare_binding(self.db, list_paper_files(self.db, self.other), self.extra, replace_id=old)
        self.assertEqual(self.snapshot().files[0].owners, (self.paper,))

    def test_old_path_spelling_is_retained_when_reusing_a_cross_platform_index(self):
        path = "材料/补充.PDF" if os.name == "nt" else r"材料\补充.PDF"
        old = self.db.upsert_pdf_file(path, compute_sha256(self.extra), self.extra.stat().st_size, 1, "success")
        self.db.save_fulltext(old, "Shared index")
        self.assertEqual(self.bind(self.extra), old)
        self.assertEqual(self.snapshot().files[0].path, path)
        self.assertEqual(self.db.get_fulltext(old), "Shared index")

    def test_invalid_pdf_and_certificate_alias_are_rejected(self):
        invalid = self.root / "bad.pdf"
        invalid.write_bytes(b"not a pdf")
        for path in (invalid, self.root, self.root / "absent.pdf"):
            with self.subTest(file=path), self.assertRaises(ValueError):
                prepare_binding(self.db, self.snapshot(), path)
        self.db.upsert_patent(title="专利", file_path=r"材料\补充.PDF")
        alias = self.root / "alias.pdf"
        os.link(self.extra, alias)
        for path in (self.extra, alias):
            with self.subTest(file=path), self.assertRaisesRegex(ValueError, "证书"):
                prepare_binding(self.db, self.snapshot(), path)
        self.assertEqual(self.snapshot().files, ())

    def test_missing_legacy_path_does_not_prevent_listing_or_replacement(self):
        bad_path = "x" * 300 + ".pdf"
        old = self.db.upsert_pdf_file(bad_path, "old", 123, 1)
        self.db.link_paper_pdf(self.paper, old)
        self.bind(self.original)
        missing, good = self.snapshot().files
        self.assertFalse(missing.available)
        self.assertTrue(good.available)
        apply_binding(self.db, prepare_binding(self.db, self.snapshot(), self.extra, replace_id=old))
        self.assertTrue(all(f.available for f in self.snapshot().files))

    def test_stale_paper_or_attachment_cannot_reuse_a_plan(self):
        old = self.bind(self.original)
        before = self.snapshot()
        self.db.update_paper(self.paper, title="更新")
        with self.assertRaisesRegex(ValueError, "变更"):
            prepare_binding(self.db, before, self.extra)
        for change in (lambda: self.db.link_paper_pdf(self.other, old),
                       lambda: make_pdf(self.original, "Changed original"),
                       lambda: make_pdf(self.extra, "Changed target")):
            plan = prepare_binding(self.db, self.snapshot(), self.extra, replace_id=old)
            change()
            with self.assertRaisesRegex(ValueError, "变更"):
                apply_binding(self.db, plan)
        self.assertFalse(list(self.root.glob("*before_binding*")))
        self.assertEqual(self.snapshot().files[0].id, old)

    def test_another_paper_claiming_the_file_after_preview_is_not_overwritten(self):
        plan = prepare_binding(self.db, self.snapshot(), self.extra)
        apply_binding(self.db, prepare_binding(self.db, list_paper_files(self.db, self.other), self.extra))
        with self.assertRaisesRegex(ValueError, "已关联"):
            apply_binding(self.db, plan)
        self.assertEqual(self.snapshot().files, ())
        self.assertEqual(self.db.get_paper_by_pdf_path(plan.stored_path)["id"], self.other)

    def test_switching_db_or_replacing_it_at_the_same_path_invalidates_preview(self):
        plan = prepare_binding(self.db, self.snapshot(), self.extra)
        copy = self.root / "copy.db"
        save_backup(self.db, copy)
        with self.assertRaisesRegex(ValueError, "切换"):
            apply_binding(Database(str(copy)), plan)
        copy.replace(self.db.db_path)
        with self.assertRaisesRegex(ValueError, "切换"):
            apply_binding(self.db, plan)
        self.assertEqual(self.snapshot().files, ())

    def test_backup_failure_or_target_changing_during_backup_preserves_original(self):
        old = self.bind(self.original)
        plan = prepare_binding(self.db, self.snapshot(), self.extra, replace_id=old)
        with patch("core.paper_files.safety_backup", side_effect=OSError("disk full")), self.assertRaises(OSError):
            apply_binding(self.db, plan)
        with (
            patch("core.paper_files.safety_backup", side_effect=lambda *_: make_pdf(self.extra, "Changed")),
            self.assertRaisesRegex(ValueError, "备份期间"),
        ):
            apply_binding(self.db, plan)
        self.assertEqual(self.snapshot(), plan.snapshot)
        self.assertIsNone(self.db.get_pdf_by_path(plan.stored_path))

    def test_failed_link_insert_rolls_back_the_new_file_record(self):
        old = self.bind(self.original)
        plan = prepare_binding(self.db, self.snapshot(), self.extra, replace_id=old)
        with self.db.connection() as conn:
            conn.execute("CREATE UNIQUE INDEX one_file ON paper_files(paper_id)")
        with self.assertRaises(sqlite3.IntegrityError):
            apply_binding(self.db, plan)
        self.assertEqual(self.snapshot(), plan.snapshot)
        self.assertIsNone(self.db.get_pdf_by_path(plan.stored_path))
