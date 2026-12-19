"""合成专利样本。核对旧条目、校验位、模型证据与确认边界。"""
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from core.extractor import extract_certificate_info
from core.patent_fields import checked_number, ocr_number
from core.patent_model import patent_model_fields
from db.database import Database
from ui.patent_detail_panel import PatentDetailPanel
from ui.patent_review import PatentReviewDialog

ZL = "ZL202410000001.X"
TEXT = """发明专利证书
发明名称：一种计时
装置
发明人：张三李四；王小五
专利号：ＺＬ 2024 1 0000001。ｘ
专利权人：示例大学
地址：示例街
申请日时发明人：其他姓名"""
NAMES = ["张三", "李四", "王小五"]
MODEL = {"use_llm": True, "api_url": "https://model.invalid/chat", "api_key": "synthetic"}


class PatentEvidenceTests(unittest.TestCase):
    def test_number_integrity_and_ocr_noise(self):
        self.assertEqual(checked_number("ZL202010000001.1"), "ZL202010000001.1")
        self.assertEqual(ocr_number(TEXT), ZL)
        self.assertEqual(ocr_number("专 Fl 号: ZL 2024\nI O000001·X"), ZL)
        for bad in ("CN123456789B", "证书号第1000001号", "202410000001.X",
                    "ZL202410000001", "ZL202410000001.1", "ZL202410000001.X9",
                    TEXT + "\n专利号: ZL202010000001.1"):
            self.assertIsNone(ocr_number(bad), bad)

    def test_missing_number_uses_local_region_but_conflicting_readings_never_guess(self):
        missing = TEXT.replace("ＺＬ", "??")
        with patch("core.local_ocr.local_ocr_page", return_value=missing) as ocr, \
                patch("core.patent_fields.read_form", return_value=missing) as form, \
                patch("core.patent_fields.read_number", return_value=ZL) as region:
            self.assertEqual(extract_certificate_info("test.png")["data"]["patent_number"], ZL)
            ocr.return_value = TEXT
            form.return_value = TEXT.replace("2024 1 0000001。ｘ", "2020 1 0000001.1")
            result = extract_certificate_info("test.png")
            self.assertIsNone(result["data"]["patent_number"])
            self.assertIn("patent_number", result["review_fields"])
            region.assert_called_once()

    def test_bad_ocr_check_digit_cannot_be_written(self):
        bad = TEXT.replace("。ｘ", ".4")
        with patch("core.local_ocr.local_ocr_page", return_value=bad), \
                patch("core.patent_fields.read_form", return_value=bad), \
                patch("core.patent_fields.read_number", return_value=None):
            result = extract_certificate_info("test.jpg")
            self.assertIn("patent_number", result["review_fields"])
            self.assertIsNone(result["data"]["patent_number"])

    def test_names_read_only_in_form_require_consistent_characters(self):
        form = TEXT.replace("张三李四", "张三；李四")
        with patch("core.local_ocr.local_ocr_page", return_value=form.replace("发明人", "文字")), \
                patch("core.patent_fields.read_form", return_value=form), \
                patch("core.patent_fields._read_region", return_value=form.replace("王小五", "王晓五")):
            result = extract_certificate_info("test.jpg")
            self.assertIn("inventors", result["review_fields"])
            self.assertIsNone(result["data"]["inventors"])
            self.assertEqual(result["data"]["patent_number"], ZL)

    def test_model_must_respect_labels_order_and_existing_separators(self):
        with patch("core.patent_model.request_json") as call:
            call.return_value = dict(title="一种计时装置", inventors=NAMES, patentee="示例大学",
                                     patent_number=ZL, grant_number="CN123456789B", grant_date="2025-11-11")
            self.assertEqual(patent_model_fields(TEXT + " " * 3000 + "private", MODEL),
                             dict(title="一种计时装置", inventors=";".join(NAMES), patentee="示例大学"))
            self.assertNotIn("private", call.call_args.args[0])
            for names in [NAMES[::-1], ["其他姓名"], ["张三", "李四王", "小五"], ["张三"], ["张三", "李四", "王小六"]]:
                call.return_value = dict(title="示例大学", inventors=names, patentee="示例街")
                self.assertEqual(patent_model_fields(TEXT, MODEL), {})


class PatentAssistanceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        (self.root / "old.pdf").write_bytes(b"test only")
        self.db = Database(str(self.root / "test.db"))
        self.pid = self.db.upsert_patent(title="手工标题", file_path="old.pdf")
        self.panel = PatentDetailPanel()
        self.addCleanup(self.panel.deleteLater)
        self.panel.set_database(self.db, lambda path: str(self.root / path))
        self.panel.load_patent(self.db.get_patent_by_id(self.pid))
        self.panel.ocr_result.setPlainText(TEXT)
        net = patch("requests.post", side_effect=AssertionError("unexpected upload"))
        self.addCleanup(net.stop)
        self.post = net.start()
        self.addCleanup(self.post.assert_not_called)

    def wait(self):
        self.assertTrue(self.panel.ocr_thread.wait(5000))
        self.app.processEvents()

    def test_number_only_preview_does_not_edit_other_fields_or_write_until_save(self):
        data = dict(patent_number=ZL, title="新标题", inventors="张三")
        with patch("core.extractor.extract_certificate_info", return_value={"type": "patent", "data": data}):
            self.assertFalse(self.panel.number_btn.isHidden())
            self.panel.number_btn.click()
            self.wait()
        self.assertEqual(self.panel.patent_number_edit.text(), ZL)
        self.assertEqual(self.panel.title_edit.text(), "手工标题")
        self.assertFalse(self.db.get_patent_by_id(self.pid)["patent_number"])
        self.panel.save_btn.click()
        row = self.db.get_patent_by_id(self.pid)
        self.assertEqual(row["patent_number"], ZL)
        self.assertFalse(row["inventors"])
        self.assertTrue(self.panel.number_btn.isHidden())

    def test_duplicate_or_bad_check_digit_block_number_only(self):
        self.db.upsert_patent(title="其他", patent_number=ZL)
        for number in (ZL, "ZL202410000001.1"):
            result = dict(type="patent", data={"patent_number": number})
            with patch("core.extractor.extract_certificate_info", return_value=result):
                self.panel.number_btn.click()
                self.wait()
                self.assertFalse(self.panel.patent_number_edit.text())

    def test_model_is_opt_in_unchecked_and_bound_to_input(self):
        def review(dialog):
            self.assertEqual(dialog.selected(), {})
            self.assertEqual(dialog.changes, {"inventors": "张三;李四;王小五"})
            dialog.table.item(0, 0).setCheckState(Qt.Checked)
            return QDialog.Accepted

        with patch("core.llm_parser.load_settings", return_value=MODEL), \
                patch.object(QMessageBox, "question", return_value=QMessageBox.No) as consent, \
                patch("core.patent_model.request_json", return_value={"inventors": NAMES}) as call, \
                patch.object(PatentReviewDialog, "exec", review):
            self.panel.model_btn.click()
            self.assertIn("model.invalid", consent.call_args.args[2])
            self.assertNotIn(MODEL["api_key"], consent.call_args.args[2])
            call.assert_not_called()
            consent.return_value = QMessageBox.Yes
            self.panel.model_btn.click()
            self.panel.ocr_result.setPlainText("已编辑")
            self.wait()
            self.assertFalse(self.panel.inventors_edit.text())
            self.panel.ocr_result.setPlainText(TEXT)
            self.panel.model_btn.click()
            self.wait()
            self.assertEqual(self.panel.inventors_edit.text(), ";".join(NAMES))
            self.assertFalse(self.db.get_patent_by_id(self.pid)["inventors"])
