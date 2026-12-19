"""证书表单必须整笔保存，并保留其他窗口修改的字段。"""

import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication

from db.database import Database
from ui.patent_detail_panel import PatentDetailPanel
from ui.software_detail_panel import SoftwareDetailPanel


class CertificateEditTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        db = self.db = Database(str(Path(folder.name) / "test.db"))
        db.upsert_patent(title="专利", file_path="a.pdf")
        db.upsert_software(software_name="软件", title="旧标题", file_path="b.pdf")
        db.set_patent_tags(1, ["原标签"])
        db.set_software_tags(1, ["原标签"])

    def editors(self):
        for kind, klass, field in [
            ("patent", PatentDetailPanel, "inventors"),
            ("software", SoftwareDetailPanel, "copyright_holder"),
        ]:
            panel = klass()
            self.addCleanup(panel.deleteLater)
            panel.set_database(self.db, None)
            fetch = getattr(self.db, f"get_{kind}_by_id")
            getattr(panel, f"load_{kind}")(fetch(1))
            self.assertEqual(panel._form(), panel._baseline)
            yield kind, panel, field, fetch

    def test_save_refreshes_values_before_signalling_and_preserves_ocr(self):
        for kind, panel, field, fetch in self.editors():
            original = getattr(panel, f"current_{kind}")
            events = []
            panel.data_changed.connect(
                lambda pk, p=panel: events.append((pk, p._form() == p._baseline))
            )
            panel.ocr_result.setPlainText("OCR 草稿")
            getattr(panel, f"{field}_edit").setText(" 王某 ")
            panel.tag_edit.setText("Z; A; Z")
            panel._save()
            self.assertEqual(events, [(1, True)])
            self.assertIs(getattr(panel, f"current_{kind}"), original)
            self.assertEqual(original, fetch(1))
            self.assertEqual(original[field], "王某")
            self.assertEqual(panel.tag_edit.text(), "A; Z")
            self.assertEqual(panel.ocr_result.toPlainText(), "OCR 草稿")
            panel.tag_edit.clear()
            panel._save()
            self.assertEqual(getattr(self.db, f"get_{kind}_tags")(1), [])
            with patch.object(self.db, "save_certificate_edits") as save:
                panel._save()
                save.assert_not_called()
            getattr(panel, f"load_{kind}")(None)
            self.assertEqual(panel._form(), panel._baseline)

    def test_unrelated_edits_and_missing_values_are_not_overwritten(self):
        for kind, panel, field, fetch in self.editors():
            getattr(self.db, f"update_{kind}")(1, abstract="新摘要", **{field: "另一窗口"})
            getattr(self.db, f"set_{kind}_tags")(1, ["外部标签"])
            other = "grant_date" if kind == "patent" else "development_date"
            getattr(panel, f"{other}_edit").setText("2026-01-01")
            panel._save()
            row = fetch(1)
            self.assertEqual(row[other], "2026-01-01")
            self.assertEqual(row["abstract"], "新摘要")
            self.assertEqual(row[field], "另一窗口")
            self.assertEqual(panel._form()[field], "另一窗口")
            self.assertEqual(panel._form()["tags"], "外部标签")
            self.assertIsNone(row["patent_number" if kind == "patent" else "version"])
            if kind == "software":
                self.assertEqual((row["software_name"], row["title"]), ("软件", "旧标题"))

    def test_concurrent_edit_refuses_to_overwrite_data_or_tags(self):
        for kind, panel, field, fetch in self.editors():
            getattr(panel, f"{field}_edit").setText("本地")
            panel.tag_edit.setText("待保存")
            getattr(self.db, f"update_{kind}")(1, **{field: "其他窗口"})
            panel._save()
            self.assertIn("保存失败", panel.status_label.text())
            self.assertEqual(fetch(1)[field], "其他窗口")
            self.assertEqual(panel._form()[field], "本地")
            self.assertEqual(getattr(self.db, f"get_{kind}_tags")(1)[0]["name"], "原标签")

    def test_concurrent_tag_change_keeps_form_unsaved(self):
        for kind, panel, field, fetch in self.editors():
            getattr(self.db, f"set_{kind}_tags")(1, ["其他标签"])
            getattr(panel, f"{field}_edit").setText("本地")
            panel.tag_edit.clear()
            panel._save()
            self.assertIn("标签已变更", panel.status_label.text())
            self.assertNotEqual(panel._form(), panel._baseline)
            self.assertIsNone(fetch(1)[field])
            self.assertEqual(getattr(self.db, f"get_{kind}_tags")(1)[0]["name"], "其他标签")

    def test_tag_write_error_rolls_back_metadata_and_link_removal(self):
        for kind, panel, field, fetch in self.editors():
            before = fetch(1)
            with self.db.connection() as conn:
                conn.execute(f"""CREATE TRIGGER fail_{kind} BEFORE INSERT ON {kind}_tags
                    BEGIN SELECT RAISE(ABORT, '模拟标签写入失败'); END""")
            getattr(panel, f"{field}_edit").setText("本地")
            panel.tag_edit.setText("新标签")
            panel._save()
            self.assertIn("模拟标签写入失败", panel.status_label.text())
            self.assertNotEqual(panel._form(), panel._baseline)
            self.assertEqual(fetch(1), before)
            self.assertEqual(getattr(self.db, f"get_{kind}_tags")(1)[0]["name"], "原标签")
            self.assertNotIn("新标签", [t["name"] for t in self.db.get_all_tags()])

    def test_removed_or_rebound_certificate_cannot_be_updated(self):
        for kind, panel, field, fetch in self.editors():
            getattr(self.db, f"update_{kind}")(1, file_path="replaced.pdf")
            getattr(panel, f"{field}_edit").setText("错误对象")
            panel._save()
            self.assertIn("保存失败", panel.status_label.text())
            self.assertIsNone(fetch(1)[field])
            getattr(self.db, f"delete_{kind}")(1)
            panel._save()
            self.assertIn("保存失败", panel.status_label.text())
            self.assertIsNone(fetch(1))

    def test_ignored_tag_insert_cannot_commit_a_partial_save(self):
        for kind, panel, field, fetch in self.editors():
            with self.db.connection() as conn:
                conn.execute(f"""CREATE TRIGGER ignore_{kind} BEFORE INSERT ON {kind}_tags
                    BEGIN SELECT RAISE(IGNORE); END""")
            getattr(panel, f"{field}_edit").setText("本地")
            panel.tag_edit.setText("新标签")
            panel._save()
            self.assertIn("未完整写入", panel.status_label.text())
            self.assertIsNone(fetch(1)[field])
            self.assertEqual(getattr(self.db, f"get_{kind}_tags")(1)[0]["name"], "原标签")

    def test_tag_read_failure_clears_previous_target(self):
        for kind, panel, field, fetch in self.editors():
            getattr(panel, f"{field}_edit").setText("本地")
            with patch.object(self.db, f"get_{kind}_tags", side_effect=RuntimeError("读取失败")):
                getattr(panel, f"load_{kind}")({**fetch(1), "id": 2})
            self.assertIsNone(getattr(panel, f"current_{kind}"))
            self.assertEqual(panel._baseline, panel._form())
            panel._save()
            self.assertIsNone(fetch(1)[field])
