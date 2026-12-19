"""只用虚构证书与模拟响应，验证自动补空和人工复核边界。"""
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from unittest.mock import Mock

import fitz

from core.import_patent import improve_patent
from core.patent_fields import parse

NAMES = "张东;钱文;李明;孙山;陈明甲"
MISREAD = NAMES.replace("山", "木")
NUMBER = "ZL202410000001.X"
TEXT = (f"发明名称：一种测试装置\n发明人：{NAMES}\n专利号：{NUMBER}\n"
        "授权公告号：CN100000001B\n地址：不要发送的地址")


def certificate(path, label="发明人"):
    with fitz.open() as doc:
        page = doc.new_page(width=2480, height=3508)
        for x, char in zip((350, 464, 578), label):
            page.insert_text((x, 1234), char, fontname="china-s", fontsize=48)
        x = 672
        for char in NAMES:
            page.insert_text((x, 1234), char, fontname="china-s", fontsize=48)
            x += 24 if char == ";" else 48
        doc.save(path)


class ImportPatentTests(unittest.TestCase):
    def setUp(self):
        self.services = Mock(can_ocr=True, can_model=True, path=None)
        self.services.ocr.return_value = TEXT
        self.services.model.return_value = {}

    def review(self, source=TEXT, *, candidates=(), missing=True):
        result = {"type": "patent", "data": parse(source), "raw_text": source,
                  "inventor_candidates": candidates, "review_fields": ("inventors",) if missing else ()}
        if missing:
            result["data"]["inventors"] = None
        before = deepcopy(result)
        changes = improve_patent(result, self.services)
        self.assertEqual(result, before)
        return changes

    def test_no_calls_for_complete_or_non_patent(self):
        self.assertFalse(self.review(missing=False))
        self.assertFalse(improve_patent({"type": "software"}, self.services))
        self.assertFalse(self.services.mock_calls)

    def test_matching_independent_readings_fill_empty_names(self):
        self.assertEqual(self.review(), {"inventors": NAMES})
        self.services.ocr.assert_called_once_with()
        self.services.model.assert_not_called()
        self.services.problem.assert_not_called()

    def test_cloud_alone_or_disagreement_goes_to_review(self):
        for names in ("", MISREAD, "钱文;张东;李明;孙山;陈明甲"):
            with self.subTest(names=names):
                self.services.reset_mock()
                self.assertFalse(self.review(TEXT.replace(NAMES, names)))
                self.services.offer.assert_called_once_with("inventors", NAMES)
                self.services.problem.assert_called_once()
                self.services.model.assert_not_called()

    def test_unrelated_certificate_or_multiple_numbers_block_offers(self):
        for text in (TEXT.replace("装置", "系统"), TEXT.replace("001B", "002B"),
                     TEXT + "\nCN100000002B", TEXT.replace(".X", ".0")):
            with self.subTest(text=text):
                self.services.ocr.return_value = text
                self.assertFalse(self.review())
                self.services.offer.assert_not_called()
                self.services.model.assert_not_called()

    def test_historical_names_and_unauthorized_services_are_not_used(self):
        source = TEXT.replace("发明人", "申请日时发明人")
        self.services.ocr.return_value = source
        self.assertFalse(self.review(source))
        self.services.offer.assert_not_called()
        self.services.reset_mock()
        self.services.can_ocr = self.services.can_model = False
        self.assertFalse(self.review(TEXT.replace(";", "")))
        self.services.ocr.assert_not_called()
        self.services.model.assert_not_called()

    def test_fill_only_checked_number_with_matching_grant(self):
        source = TEXT.replace(NUMBER, "")
        self.services.ocr.return_value = TEXT.replace(NAMES, MISREAD)
        self.assertEqual(self.review(source, missing=False), {"patent_number": NUMBER})
        for text in (TEXT.replace(".X", ".0"), TEXT.replace("001B", "002B")):
            self.services.ocr.return_value = text
            self.assertFalse(self.review(source, missing=False))

    def test_model_can_only_restore_boundaries_with_original_evidence(self):
        self.services.can_ocr = False
        self.services.model.return_value = {"inventors": NAMES}
        self.assertEqual(self.review(TEXT.replace(";", " ")), {"inventors": NAMES})
        self.services.model.assert_called_once_with("发明人：" + NAMES.replace(";", ""))
        self.assertFalse(self.review(TEXT.replace(";", "")))
        self.services.offer.assert_called_once_with("inventors", NAMES)
        self.services.ocr.assert_not_called()

    def test_model_cannot_change_characters_or_order(self):
        self.services.can_ocr = False
        for names in (MISREAD, "钱文;张东;李明;孙山;陈明甲"):
            self.services.model.return_value = {"inventors": names}
            self.assertFalse(self.review(TEXT.replace(";", " ")))
        self.services.offer.assert_not_called()

    def test_model_splits_local_text_independently_of_cloud(self):
        self.services.model.return_value = {"inventors": NAMES}
        self.assertEqual(self.review(TEXT.replace(";", "")), {"inventors": NAMES})
        self.services.model.assert_called_once_with("发明人：" + NAMES.replace(";", ""))
        self.services.model.return_value = {"inventors": MISREAD}
        self.assertFalse(self.review(TEXT.replace(";", "")))
        self.services.offer.assert_called_once_with("inventors", NAMES)

    def test_visual_verification_requires_label_and_exactly_one_disputed_character(self):
        source = TEXT.replace(NAMES, MISREAD)
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "page.pdf"
            self.services.path = str(path)
            certificate(path)
            # 所有本机读数都错了同一字，只能用原图独立核实云端的候选字。
            self.assertEqual(self.review(source, candidates=(MISREAD, MISREAD.replace("木", "水"))),
                             {"inventors": NAMES})
            self.services.problem.assert_not_called()
            self.assertFalse(self.review(source.replace("文", "天")))
            self.services.ocr.return_value = TEXT.replace("山", "天")
            self.assertFalse(self.review(source))
            self.services.offer.assert_called_with("inventors", NAMES.replace("山", "天"))
            self.services.ocr.return_value = TEXT
            other = Path(td) / "other.pdf"
            self.services.path = str(other)
            certificate(other, label="申请人")
            self.assertFalse(self.review(source))
            other.unlink()
            self.assertFalse(self.review(source))
