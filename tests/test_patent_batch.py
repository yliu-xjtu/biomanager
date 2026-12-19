"""合成证书和临时文献库。批量核对的写入与授权边界。"""
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import fitz

from core.patent_batch import apply_patents, prepare_patents
from db.database import Database

ZL = "ZL202410000001.X"
CN = "CN100000001B"
NAMES = "甲某;乙某某;丙某"
TEXT = f"""发明专利证书
发明名称：示例装置
发明人：甲某；乙某某；丙某
专利号：{ZL}
授权公告号：{CN}
专利权人：示例单位
申请日时发明人：其他姓名"""
MODEL = {"use_llm": True, "api_url": "https://example.invalid/chat", "api_key": "synthetic"}


class PatentBatchTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.db = Database(self.root / "books.db")
        net = patch("requests.sessions.Session.request", side_effect=AssertionError("unexpected network"))
        self.addCleanup(net.stop)
        self.addCleanup(net.start().assert_not_called)

    def add(self, text=TEXT, *, grant_number=CN, hidden=False, **fields):
        path = self.root / f"sample-{len(self.db.get_all_patents())}.pdf"
        with fitz.open() as doc:
            page = doc.new_page()
            page.insert_text((50, 70), text, fontname="china-s", render_mode=3 if hidden else 0)
            doc.save(path)
        return self.db.upsert_patent(title="示例装置", grant_number=grant_number, file_path=path.name, **fields)

    def prepare(self, **kwargs):
        return prepare_patents(self.db, self.db.get_all_patents(), **kwargs)

    def test_filtered_batch_only_writes_empty_fields_after_one_backup(self):
        pid = self.add()
        other = self.add(TEXT.replace(CN, "CN100000002B").replace(ZL, "ZL202010000001.1"),
                         grant_number="CN100000002B", inventors="已核对")
        ignored = self.db.upsert_patent(title="不在筛选中")
        rows = [self.db.get_patent_by_id(n) for n in (other, pid)]
        with patch("core.patent_batch.local_ocr_page") as ocr:
            batch = prepare_patents(self.db, rows)
        ocr.assert_not_called()
        self.assertEqual([i.record["id"] for i in batch.items], [other, pid])
        self.assertEqual(batch.items[0].changes, {"patent_number": "ZL202010000001.1"})
        self.assertEqual(batch.items[1].changes, {"patent_number": ZL, "inventors": NAMES})
        self.assertFalse(self.db.get_patent_by_id(pid)["inventors"])
        self.assertFalse(list(self.root.glob("*_before_*.db")))
        count, backup = apply_patents(self.db, batch)
        self.assertEqual(count, 2)
        self.assertEqual(list(self.root.glob("*_before_*.db")), [Path(backup)])
        self.assertFalse(Database(backup).get_patent_by_id(pid)["inventors"])
        self.assertEqual(self.db.get_patent_by_id(pid)["inventors"], NAMES)
        self.assertEqual(self.db.get_patent_by_id(other)["inventors"], "已核对")
        self.assertFalse(self.db.get_patent_by_id(ignored)["inventors"])
        with self.assertRaises(ValueError):
            apply_patents(self.db, batch)

    def test_invisible_text_requires_two_independent_reads_and_disagreement_is_never_voted_away(self):
        self.add(hidden=True, patent_number=ZL)
        with patch("core.patent_batch.local_ocr_page", return_value=TEXT) as page, \
                patch("core.patent_batch.read_form", return_value=TEXT) as form, \
                patch("core.patent_batch.patent_model_fields") as model:
            self.assertEqual(self.prepare().ready[0].changes, {"inventors": NAMES})
            page.assert_called_once()
            form.assert_called_once()
            for other in ("", TEXT.replace("丙某", "戊某"), TEXT.replace(CN, "CN100000002B"),
                          TEXT.replace(ZL, "ZL202010000001.1"), TEXT.replace("示例装置", "别的装置")):
                form.return_value = other
                batch = self.prepare(model_settings=MODEL)
                self.assertFalse(batch.ready)
                self.assertTrue(batch.items[0].needs_inventors)
            model.assert_not_called()

    def test_without_old_numbers_title_alone_is_insufficient(self):
        pid = self.add(grant_number=None)
        self.assertFalse(self.prepare().ready)
        self.db.update_patent(pid, patentee="示例单位")
        self.assertEqual(self.prepare().ready[0].changes, {"patent_number": ZL, "inventors": NAMES})

    def test_duplicate_numbers_both_in_batch_and_outside_filter(self):
        pid = self.add()
        self.add(TEXT.replace(CN, "CN100000002B"), grant_number="CN100000002B")
        self.assertFalse(self.prepare().ready)
        self.db.upsert_patent(title="其他记录", patent_number="ＺＬ２０２４ １ ００００００１。ｘ")
        self.assertFalse(prepare_patents(self.db, [self.db.get_patent_by_id(pid)]).ready)

    def test_changed_database_record_file_or_new_duplicate_aborts_before_backup(self):
        pid = self.add()
        batch = self.prepare()
        with self.assertRaises(ValueError):
            apply_patents(Database(self.root / "other.db"), batch)
        self.db.update_patent(pid, abstract="用户修改")
        with self.assertRaises(ValueError):
            apply_patents(self.db, batch)
        batch = self.prepare()
        conflict = self.db.upsert_patent(title="重复记录", patent_number=ZL)
        with self.assertRaises(ValueError):
            apply_patents(self.db, batch)
        self.db.update_patent(conflict, patent_number=None)
        with patch("core.patent_batch.compute_sha256", return_value="0" * 64), self.assertRaises(ValueError):
            apply_patents(self.db, batch)
        (self.root / batch.items[0].record["file_path"]).write_bytes(b"changed")
        with self.assertRaises(ValueError):
            apply_patents(self.db, batch)
        self.assertFalse(list(self.root.glob("*_before_*.db")))
        self.assertFalse(self.db.get_patent_by_id(pid)["inventors"])

    def test_backup_failure_and_partial_write_roll_back_the_whole_batch(self):
        self.add()
        self.add(TEXT.replace(CN, "CN100000002B").replace(ZL, "ZL202010000001.1"), grant_number="CN100000002B")
        batch = self.prepare()
        with patch("core.patent_batch.safety_backup", side_effect=OSError("disk full")), self.assertRaises(OSError):
            apply_patents(self.db, batch)
        update = self.db.update_patent

        def fail_second(pid, **fields):
            if pid == batch.ready[1].record["id"]:
                raise sqlite3.IntegrityError("test failure")
            update(pid, **fields)

        with patch.object(self.db, "update_patent", side_effect=fail_second), self.assertRaises(sqlite3.IntegrityError):
            apply_patents(self.db, batch)
        self.assertTrue(all(not row["patent_number"] and not row["inventors"] for row in self.db.get_all_patents()))

    def test_model_must_match_both_original_characters_and_visible_spaces(self):
        self.add(TEXT.replace("甲某；乙某某；丙某", "甲某 乙某某 丙某"), patent_number=ZL)
        with patch("core.patent_model.request_json") as model:
            self.assertFalse(self.prepare().ready)
            model.assert_not_called()
            model.return_value = {"inventors": NAMES.split(";")}
            self.assertEqual(self.prepare(model_settings=MODEL).ready[0].changes, {"inventors": NAMES})
            self.assertEqual(model.call_args.args[0], "发明人：甲某乙某某丙某")
            for wrong in (["甲某乙", "某某", "丙某"], ["甲某", "乙某某", "丁某"], ["甲某"]):
                model.return_value = {"inventors": wrong}
                self.assertFalse(self.prepare(model_settings=MODEL).ready)

    def test_cancellation_discards_partial_results_and_prevents_model_requests(self):
        self.add(TEXT.replace("甲某；乙某某；丙某", "甲某 乙某某 丙某"))
        progress = []
        with patch("core.patent_model.request_json") as model:
            batch = self.prepare(model_settings=MODEL, cancelled=lambda: bool(progress),
                                 progress=lambda done, total: progress.append((done, total)))
            model.assert_not_called()
        self.assertTrue(batch.cancelled)
        self.assertEqual(batch.items, ())
        with self.assertRaises(ValueError):
            apply_patents(self.db, batch)
