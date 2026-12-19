"""跨系统迁移、批量预览、拒绝歧义和整批回滚。"""
import os
import sqlite3
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import fitz

from core.attachments import find_missing, prepare_relink
from core.batch_relink import apply_batch_relink, preview_batch_relink
from core.scanner import compute_sha256
from db.database import Database


class BatchRelinkTests(unittest.TestCase):
    def setUp(self):
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "资料 #1"
        self.root.mkdir()
        self.db = Database(str(self.root / "文献库.db"))
        self.directory = self.root / "新目录"
        self.directory.mkdir()
        self.one = self.pdf("子文件夹/改名.PDF")
        self.two = self.pdf("第二份.pdf")

    def pdf(self, name):
        path = self.directory / name
        path.parent.mkdir(exist_ok=True, parents=True)
        with fitz.open() as doc:
            doc.new_page()
            doc.set_metadata({"title": path.stem})
            path.write_bytes(doc.tobytes())
        return path

    def link(self, old, target, digest=None):
        paper = self.db.upsert_paper(title=old)
        file_id = self.db.upsert_pdf_file(
            old, compute_sha256(target).upper() if digest is None else digest,
            target.stat().st_size, 0, "needs_ocr", "已有状态",
        )
        self.db.link_paper_pdf(paper, file_id)
        return paper, file_id

    def preview(self, items=None, **kwargs):
        return preview_batch_relink(self.db, find_missing(self.db) if items is None else items,
                                    self.directory, **kwargs)

    def plans(self):
        self.link("old1.pdf", self.one)
        self.link("old2.pdf", self.two)
        return [r.plan for r in self.preview().rows]

    def assert_unchanged(self):
        self.assertIsNotNone(self.db.get_pdf_by_path("old1.pdf"))
        self.assertIsNotNone(self.db.get_pdf_by_path("old2.pdf"))

    def test_preview_once_per_file_shared_pdf_and_one_recoverable_backup(self):
        old = "/Users/old/paper.pdf" if os.name == "nt" else r"D:\old\paper.pdf"
        paper, fid = self.link(old, self.one)
        other = self.db.upsert_paper(title="另一篇")
        self.db.link_paper_pdf(other, fid)
        self.db.save_fulltext(fid, "已保存的全文")
        self.db.update_paper(paper, notes="重要备注")
        _, fid2 = self.link("另一份.pdf", self.two)
        (self.directory / "说明.txt").write_text("忽略", encoding="utf-8")
        before = Path(self.db.db_path).read_bytes()
        progress = Mock()
        with patch("core.batch_relink.compute_sha256", wraps=compute_sha256) as hashes:
            preview = self.preview(progress=progress)
            self.assertEqual(hashes.call_count, 2)
        self.assertEqual(Path(self.db.db_path).read_bytes(), before)
        self.assertFalse(list(self.root.glob("*before_relink*")))
        self.assertEqual((preview.scanned, preview.warnings), (2, ()))
        self.assertTrue(any(call.args[1] == 2 for call in progress.call_args_list))
        first, second = (r.plan for r in preview.rows)
        self.assertEqual(first.affected_ids, (paper, other))
        self.assertEqual(first.stored_path, str(self.one.relative_to(self.root)))
        self.assertEqual(second.item.file_id, fid2)
        backup = apply_batch_relink(self.db, [first, second])
        self.assertEqual(list(self.root.glob("*before_relink*")), [backup])
        self.assertEqual(len(find_missing(Database(str(backup)))), 3)
        self.assertFalse(find_missing(self.db))
        self.assertEqual(self.db.get_fulltext(fid), "已保存的全文")
        self.assertEqual(self.db.get_paper_by_id(paper)["notes"], "重要备注")
        pdf = self.db.get_pdf_by_path(first.stored_path)
        self.assertEqual((pdf["id"], pdf["parse_status"], pdf["parse_error"]), (fid, "needs_ocr", "已有状态"))
        self.assertEqual(compute_sha256(self.one), first.sha256)
        self.assertEqual(compute_sha256(self.two), second.sha256)

    def test_selected_subset_only_and_external_directory(self):
        self.link("old1.pdf", self.one)
        self.link("old2.pdf", self.two)
        self.directory = self.directory.rename(self.root.parent / "外部目录")
        preview = self.preview()
        first = preview.rows[0].plan
        apply_batch_relink(self.db, [first])
        self.assertEqual(first.stored_path, os.path.relpath(first.new_path, self.root))
        self.assertEqual([i.path for i in find_missing(self.db)], ["old2.pdf"])

    def test_identical_copies_and_competing_missing_paths_even_if_filtered(self):
        self.link("old1.pdf", self.one)
        self.link("old2.pdf", self.two)
        self.link("old3.pdf", self.two)
        (self.directory / "副本.pdf").write_bytes(self.one.read_bytes())
        first, second = self.preview(find_missing(self.db)[:2]).rows
        self.assertIsNone(first.plan)
        self.assertIn("2 份", first.reason)
        self.assertIsNone(second.plan)
        self.assertIn("多个失效", second.reason)

    def test_no_filename_guess_for_missing_or_invalid_hash_and_certificates(self):
        self.link("无指纹.pdf", self.one, "")
        self.link("部分指纹.pdf", self.one, compute_sha256(self.one)[:12])
        self.db.upsert_patent(title="专利", file_path="证书.pdf")
        self.db.upsert_software(title="软件", file_path="登记.pdf")
        with patch("core.batch_relink.compute_sha256") as hash_file:
            rows = self.preview().rows
        hash_file.assert_not_called()
        self.assertEqual(len(rows), 4)
        self.assertTrue(all(r.plan is None and r.reason for r in rows))
        self.link(self.two.name, self.one)
        self.one.unlink()
        self.assertTrue(all(r.plan is None for r in self.preview().rows))

    def test_invalid_pdf_and_already_registered_targets(self):
        self.one.write_bytes(b"not a PDF")
        self.link("old1.pdf", self.one)
        self.link("old2.pdf", self.two)
        self.db.upsert_patent(title="其他记录", file_path=str(self.two.relative_to(self.root)))
        first, second = self.preview().rows
        self.assertIsNone(first.plan)
        self.assertIn("无法读取", first.reason)
        self.assertIsNone(second.plan)
        self.assertIn("已在库中", second.reason)

    def test_unreadable_file_warns_and_other_results_remain_available(self):
        self.link("old1.pdf", self.one)
        self.link("old2.pdf", self.two)

        def read(path):
            if path == self.two:
                raise PermissionError("无读取权限")
            return compute_sha256(path)

        with patch("core.batch_relink.compute_sha256", side_effect=read):
            preview = self.preview()
        self.assertEqual(preview.scanned, 1)
        self.assertIn(self.two.name, preview.warnings[0])
        self.assertTrue(preview.rows[0].plan)
        self.assertIsNone(preview.rows[1].plan)

    def test_hardlinked_occupied_target_and_post_preview_occupancy(self):
        plans = self.plans()
        other = self.root / "already.pdf"
        os.link(self.two, other)
        self.db.upsert_software(title="软件", file_path=other.name)
        self.assertIsNone(self.preview().rows[1].plan)
        with self.assertRaises(ValueError):
            apply_batch_relink(self.db, plans)
        self.assert_unchanged()
        self.assertFalse(list(self.root.glob("*before_relink*")))

    @unittest.skipIf(os.name == "nt", "Windows 创建符号链接需要额外权限")
    def test_does_not_follow_file_or_directory_symlinks(self):
        self.link("old1.pdf", self.one)
        self.link("old2.pdf", self.two)
        external = self.root / "外部"
        external.mkdir()
        self.one.rename(external / "one.pdf")
        self.two.rename(external / "two.pdf")
        (self.directory / "链接").symlink_to(external, target_is_directory=True)
        self.two.symlink_to(external / "two.pdf")
        preview = self.preview()
        self.assertEqual(preview.scanned, 0)
        self.assertTrue(all(row.plan is None for row in preview.rows))

    def test_switch_and_record_change_even_if_file_unmodified(self):
        plans = self.plans()
        other = Database(str(self.root / "other.db"))
        with self.assertRaisesRegex(ValueError, "切换"):
            apply_batch_relink(other, plans)
        with self.assertRaisesRegex(ValueError, "切换"):
            preview_batch_relink(other, find_missing(self.db), self.directory)
        self.db.update_paper(plans[1].item.record_id, notes="在预览后修改")
        with self.assertRaisesRegex(ValueError, "变更"):
            apply_batch_relink(self.db, plans)
        self.assert_unchanged()
        self.assertFalse(list(self.root.glob("*before_relink*")))

    def test_new_link_and_reappearing_original_stop_all_changes(self):
        plans = self.plans()
        self.db.link_paper_pdf(self.db.upsert_paper(title="共享"), plans[1].item.file_id)
        with self.assertRaisesRegex(ValueError, "变更"):
            apply_batch_relink(self.db, plans)
        plans = [r.plan for r in self.preview().rows]
        (self.root / "old2.pdf").write_bytes(self.two.read_bytes())
        with self.assertRaises(ValueError):
            apply_batch_relink(self.db, plans)
        self.assert_unchanged()
        self.assertFalse(list(self.root.glob("*before_relink*")))

    def test_rejects_mismatched_duplicate_tampered_or_empty_selection(self):
        first, second = self.plans()
        conflict = prepare_relink(self.db, first.item, self.two)
        for selected in ([], [first, first], [conflict], [first, replace(second, stored_path="wrong.pdf")]):
            with self.assertRaises(ValueError):
                apply_batch_relink(self.db, selected)
        self.assert_unchanged()
        self.assertFalse(list(self.root.glob("*before_relink*")))

    def test_rehashes_files_and_stops_on_backup_errors_or_file_changes(self):
        plans = self.plans()
        with (patch("core.batch_relink.compute_sha256", return_value="0" * 64),
              self.assertRaisesRegex(ValueError, "变更")):
            apply_batch_relink(self.db, plans)
        with patch("core.batch_relink.safety_backup", side_effect=OSError("disk full")), self.assertRaises(OSError):
            apply_batch_relink(self.db, plans)
        with (patch("core.batch_relink.safety_backup", side_effect=lambda *_: self.two.write_bytes(b"change")),
              self.assertRaisesRegex(ValueError, "备份期间")):
            apply_batch_relink(self.db, plans)
        self.assert_unchanged()

    def test_sql_failure_on_second_path_rolls_back_first(self):
        plans = self.plans()
        with self.db.connection() as conn:
            conn.execute("CREATE UNIQUE INDEX conflicting_names ON pdf_files(filename IS NOT NULL) "
                         "WHERE filename IS NOT NULL")
        with self.assertRaises(sqlite3.IntegrityError):
            apply_batch_relink(self.db, plans)
        self.assert_unchanged()

    def test_cancellation_during_search_and_after_first_write(self):
        plans = self.plans()
        seen = []
        with self.assertRaises(InterruptedError):
            self.preview(cancelled=lambda: bool(seen),
                         progress=lambda _, total, path: seen.append(path) if total else None)
        self.assertFalse(list(self.root.glob("*before_relink*")))
        from core.attachments import _update_pdf_path
        with patch("core.batch_relink._update_pdf_path", wraps=_update_pdf_path) as update:
            with self.assertRaises(InterruptedError):
                apply_batch_relink(self.db, plans, cancelled=lambda: update.called)
            update.assert_called_once()
        self.assert_unchanged()
