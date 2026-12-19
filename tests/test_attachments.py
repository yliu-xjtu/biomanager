import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import fitz

from core.attachments import apply_relink, attachment_path, find_missing, prepare_relink
from core.scanner import compute_sha256, import_paper
from db.backup import save_backup
from db.database import Database


def make_pdf(path, title="Paper"):
    path.parent.mkdir(parents=True, exist_ok=True)
    with fitz.open() as doc:
        doc.new_page()
        doc.set_metadata({"title": title})
        path.write_bytes(doc.tobytes())
    return path


class AttachmentTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name) / "文献库 #1"
        self.root.mkdir()
        self.db = Database(str(self.root / "library.db"))
        self.paper = self.db.upsert_paper(title="论文")
        self.target = make_pdf(self.root / "新位置" / "附件.PDF")

    def link(self, name="old.pdf", digest=None):
        if digest is None:
            digest = compute_sha256(self.target)
        file_id = self.db.upsert_pdf_file(name, digest, 10, 20, "success", filename=name)
        self.db.link_paper_pdf(self.paper, file_id)
        return file_id

    def test_read_only_all_links_windows_paths_and_cancellation(self):
        self.link(r"新位置\附件.PDF")
        second = self.link(r"old\moved.pdf")
        self.db.upsert_paper(title="未绑定")
        self.db.upsert_patent(title="未绑定", file_path="")
        self.db.upsert_software(title="未绑定")
        self.db.upsert_patent(title="专利", file_path="missing.png")
        self.db.upsert_software(title="简称", software_name="软著", file_path="missing.pdf")
        before = Path(self.db.db_path).read_bytes()
        items = find_missing(self.db)
        self.assertEqual([(i.kind, i.title, i.file_id) for i in items],
                         [("paper", "论文", second), ("patent", "专利", None), ("software", "软著", None)])
        self.assertEqual(attachment_path(self.root, r"新位置\附件.PDF"), self.target)
        cancelled = Mock(side_effect=[False, False, True])
        self.assertEqual(find_missing(self.db, cancelled=cancelled), [])
        self.assertEqual(Path(self.db.db_path).read_bytes(), before)

    def test_same_file_preserves_index_status_and_shared_links(self):
        file_id = self.link()
        other = self.db.upsert_paper(title="共享附件")
        self.db.link_paper_pdf(other, file_id)
        self.db.save_fulltext(file_id, "原索引")
        self.db.update_pdf_status(file_id, "needs_ocr", "原状态")
        before = self.target.read_bytes()
        item = find_missing(self.db)[0]
        wrong = make_pdf(self.root / "wrong.pdf", "Different")
        with self.assertRaisesRegex(ValueError, "共享"):
            prepare_relink(self.db, item, wrong)
        plan = prepare_relink(self.db, item, self.target)
        self.assertTrue(plan.match)
        self.assertEqual(plan.affected_count, 2)
        backup = apply_relink(self.db, plan)
        self.assertEqual(Database(str(backup)).get_pdf_by_path("old.pdf")["id"], file_id)
        self.assertEqual(find_missing(self.db), [])
        row = self.db.get_pdf_by_path(str(self.target.relative_to(self.root)))
        self.assertEqual((row["id"], row["filename"], row["parse_status"], row["parse_error"]),
                         (file_id, self.target.name, "needs_ocr", "原状态"))
        self.assertEqual(self.db.get_fulltext(file_id), "原索引")
        self.assertEqual(self.target.read_bytes(), before)
        self.assertFalse((self.root / "old.pdf").exists())
        self.assertEqual(len(self.db.get_all_papers()), 2)

    def test_changed_or_unknown_digest_clears_index_marks_review_and_keeps_notes(self):
        self.db.update_paper(self.paper, notes="人工批注")
        for i, digest in enumerate(("0" * 64, "")):
            with self.subTest(digest=digest):
                file_id = self.link(f"old{i}.pdf", digest)
                self.db.save_fulltext(file_id, "过期全文")
                target = make_pdf(self.root.parent / f"outside{i}.pdf")
                plan = prepare_relink(self.db, find_missing(self.db)[0], target)
                self.assertIs(plan.match, False if digest else None)
                apply_relink(self.db, plan)
                row = self.db.get_pdf_by_path(os.path.relpath(target, self.root))
                self.assertEqual((row["sha256"], row["parse_status"]), (compute_sha256(target), "needs_review"))
                self.assertIsNone(self.db.get_fulltext(file_id))
                self.assertEqual(self.db.get_paper_by_id(self.paper)["notes"], "人工批注")

    def test_certificate_relinks_reject_invalid_types_and_occupied_paths(self):
        patent = self.db.upsert_patent(title="专利", file_path="missing.png")
        software = self.db.upsert_software(title="软件", file_path="missing.pdf")
        first, second = find_missing(self.db)
        image = self.root / "证书.png"
        image.write_bytes(b"not an image")
        with self.assertRaises(ValueError):
            prepare_relink(self.db, first, image)
        with fitz.open(self.target) as doc:
            image.write_bytes(doc[0].get_pixmap().tobytes("png"))
        plan = prepare_relink(self.db, first, image)
        self.assertIsNone(plan.match)
        apply_relink(self.db, plan)
        self.assertEqual(self.db.get_patent_by_id(patent)["file_path"], image.name)
        with self.assertRaisesRegex(ValueError, "已在库中"):
            prepare_relink(self.db, second, image)
        apply_relink(self.db, prepare_relink(self.db, second, self.target))
        self.assertEqual(self.db.get_software_by_id(software)["file_path"], str(self.target.relative_to(self.root)))

    def test_invalid_pdf_or_another_papers_attachment_is_never_used(self):
        self.link()
        item, = find_missing(self.db)
        img = self.root / "image.png"
        with fitz.open(self.target) as doc:
            img.write_bytes(doc[0].get_pixmap().tobytes("png"))
        fake = self.root / "fake.pdf"
        fake.write_bytes(img.read_bytes())
        for path in (self.root, self.root / "missing.pdf", img, fake):
            with self.subTest(path=path), self.assertRaises(ValueError):
                prepare_relink(self.db, item, path)
        other = self.db.upsert_paper(title="另一篇")
        file_id = self.db.upsert_pdf_file(r"新位置\附件.PDF", compute_sha256(self.target), 10, 20)
        self.db.link_paper_pdf(other, file_id)
        with self.assertRaisesRegex(ValueError, "已在库中"):
            prepare_relink(self.db, item, self.target)

    def test_recheck_rejects_stale_item_file_or_reappearing_original(self):
        self.link()
        item, = find_missing(self.db)
        plan = prepare_relink(self.db, item, self.target)
        self.db.update_paper(self.paper, notes="确认期间有修改")
        with self.assertRaisesRegex(ValueError, "变更"):
            apply_relink(self.db, plan)
        plan = prepare_relink(self.db, item, self.target)
        make_pdf(self.target, "Changed")
        with self.assertRaisesRegex(ValueError, "变更"):
            apply_relink(self.db, plan)
        plan = prepare_relink(self.db, item, self.target)
        make_pdf(self.root / "old.pdf")
        with self.assertRaisesRegex(ValueError, "原附件已恢复"):
            apply_relink(self.db, plan)
        self.assertIsNotNone(self.db.get_pdf_by_path("old.pdf"))
        self.assertFalse(list(self.root.glob("*before_relink*")))

    def test_switch_or_changed_ownership_cannot_reuse_confirmation(self):
        file_id = self.link()
        plan = prepare_relink(self.db, find_missing(self.db)[0], self.target)
        other = Database(str(self.root / 'other.db'))
        with self.assertRaisesRegex(ValueError, "切换"):
            apply_relink(other, plan)
        self.db.link_paper_pdf(self.db.upsert_paper(title="新增关联"), file_id)
        with self.assertRaisesRegex(ValueError, "变更"):
            apply_relink(self.db, plan)
        self.assertIsNotNone(self.db.get_pdf_by_path("old.pdf"))
        self.assertFalse(list(self.root.glob("*before_relink*")))

    def test_same_path_replaced_by_a_copy_requires_fresh_confirmation(self):
        self.link()
        plan = prepare_relink(self.db, find_missing(self.db)[0], self.target)
        copy = self.root / "copy.db"
        save_backup(self.db, copy)
        copy.replace(self.db.db_path)
        with self.assertRaisesRegex(ValueError, "切换"):
            apply_relink(self.db, plan)
        self.assertIsNotNone(self.db.get_pdf_by_path("old.pdf"))
        self.assertFalse(list(self.root.glob("*before_relink*")))

    def test_backup_failure_or_file_change_during_backup_prevents_update(self):
        self.link()
        plan = prepare_relink(self.db, find_missing(self.db)[0], self.target)
        with patch("core.attachments.safety_backup", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                apply_relink(self.db, plan)
        with patch("core.attachments.safety_backup", side_effect=lambda *_: make_pdf(self.target, "Changed")):
            with self.assertRaisesRegex(ValueError, "备份期间"):
                apply_relink(self.db, plan)
        self.assertIsNotNone(self.db.get_pdf_by_path("old.pdf"))

    def test_after_rescan_renamed_file_merges_only_its_duplicate_link(self):
        old_id = self.link()
        self.db.save_fulltext(old_id, "original index")
        relative = str(self.target.relative_to(self.root))
        self.assertEqual(import_paper(self.db, str(self.target), relative), self.paper)
        new_id = self.db.get_pdf_by_path(relative)["id"]
        plan = prepare_relink(self.db, find_missing(self.db)[0], self.target)
        self.assertEqual(plan.merge_file_id, new_id)
        backup = apply_relink(self.db, plan)
        self.assertIsNone(self.db.get_pdf_by_path("old.pdf"))
        self.assertEqual(self.db.get_fulltext(new_id), "original index")
        self.assertEqual(self.db.get_paper_by_pdf_path(relative)["id"], self.paper)
        self.assertEqual(Database(str(backup)).get_fulltext(old_id), "original index")
        with self.db.connection() as conn:
            self.assertEqual(conn.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(conn.execute("SELECT * FROM paper_files").fetchall(), [(self.paper, new_id)])

    def test_distinct_indexes_block_merge_even_after_preview(self):
        old_id = self.link()
        new_id = self.link(str(self.target.relative_to(self.root)))
        self.db.save_fulltext(old_id, "A")
        self.db.save_fulltext(new_id, "A")
        plan = prepare_relink(self.db, find_missing(self.db)[0], self.target)
        self.db.save_fulltext(new_id, "B")
        with self.assertRaisesRegex(ValueError, "全文索引"):
            apply_relink(self.db, plan)
        self.assertEqual(self.db.get_fulltext(old_id), "A")
        self.assertEqual(self.db.get_fulltext(new_id), "B")

    def test_certificate_relink_cannot_clear_a_custom_foreign_reference(self):
        patent = self.db.upsert_patent(title="专利", file_path="missing.pdf")
        with self.db.connection() as conn:
            conn.execute("CREATE UNIQUE INDEX patent_path ON patents(file_path)")
            conn.execute("""CREATE TABLE annotations(
                file TEXT REFERENCES patents(file_path) ON UPDATE SET NULL, note TEXT)""")
            conn.execute("INSERT INTO annotations VALUES ('missing.pdf', '外部标注')")
        plan = prepare_relink(self.db, find_missing(self.db)[0], self.target)
        with self.assertRaises(ValueError):
            apply_relink(self.db, plan)
        self.assertEqual(self.db.get_patent_by_id(patent)["file_path"], "missing.pdf")
        with self.db.connection() as conn:
            self.assertEqual(conn.execute("SELECT * FROM annotations").fetchall(), [("missing.pdf", "外部标注")])

    def test_invalid_windows_names_are_ignored_but_inaccessible_bindings_block_relink(self):
        self.link()
        item = find_missing(self.db)[0]
        self.db.upsert_patent(title="另一条记录", file_path="legacy.pdf")
        original_stat = Path.stat

        def stat(path, *args, **kwargs):
            if path.name == "legacy.pdf":
                raise error
            return original_stat(path, *args, **kwargs)

        with patch.object(Path, "stat", stat):
            for code in (123, 206):
                with self.subTest(winerror=code):
                    error = OSError("Invalid legacy filename")
                    error.winerror = code
                    plan = prepare_relink(self.db, item, self.target)
                    self.assertTrue(plan.match)
            error = PermissionError("Access denied")
            with self.assertRaises(PermissionError):
                apply_relink(self.db, plan)
        self.assertIsNotNone(self.db.get_pdf_by_path("old.pdf"))

    def test_invalid_legacy_paths_do_not_block_other_relinks_or_their_own_repair(self):
        self.link("missing.pdf")
        self.db.upsert_patent(title="超长文件名", file_path="x" * 300 + ".pdf")
        self.db.upsert_software(title="内嵌空字符", file_path="name\0.pdf")
        items = find_missing(self.db)
        self.assertEqual(len(items), 3)
        for item in items:
            with self.subTest(kind=item.kind):
                target = make_pdf(self.root / f"{item.kind}.pdf")
                apply_relink(self.db, prepare_relink(self.db, item, target))
        self.assertEqual(find_missing(self.db), [])
