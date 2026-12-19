"""合成的首页和模型回复，不使用用户文件、凭据或服务。"""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch

import fitz

from core.attachments import _file_state
from core.local_review import suggest_pdf
from core.model_review import DEFAULT_URL, LIMIT, model_fields, request_json
from core.paper_files import PaperFile, PaperFiles
from core.scanner import compute_sha256

SETTINGS = {"use_llm": True, "api_url": DEFAULT_URL, "api_key": "fake"}
TITLE = "Seasonal forecasting of urban rainfall"
FRONT = (
    "Rainfall Studies 12 (2024) 34\nSeasonal fore-\ncasting of urban rainfall\n"
    "Alex North¹*, Jane Reed²\nInstitute of Earth Studies\nAbstract\nPublic data.\n"
)


class ModelEvidenceTests(unittest.TestCase):
    def setUp(self):
        mock = patch("requests.post")
        self.post = mock.start()
        self.addCleanup(mock.stop)
        self.post.return_value.status_code = 200

    def respond(self, data, reason="stop"):
        item = {"message": {"content": json.dumps(data)}, "finish_reason": reason}
        self.post.return_value.json.return_value = {"choices": [item]}

    def test_generic_response_is_bounded_and_must_be_a_complete_object(self):
        expected = {"label": "example"}
        self.respond(expected)
        self.assertEqual(request_json("x" * LIMIT + "hidden", SETTINGS, "example"), expected)
        options = self.post.call_args.kwargs
        self.assertFalse(options["allow_redirects"])
        self.assertEqual(options["json"]["thinking"], {"type": "disabled"})
        self.assertEqual(
            options["json"]["messages"],
            [
                {"role": "system", "content": "example"},
                {"role": "user", "content": "x" * LIMIT},
            ],
        )
        self.respond(expected, "length")
        self.assertFalse(request_json("example", SETTINGS, "example"))
        self.respond([expected])
        self.assertFalse(request_json("example", SETTINGS, "example"))

    def test_reflowed_title_and_marked_names_keep_order_and_ignore_identifiers(self):
        self.respond(
            {
                "title": TITLE,
                "authors": ["Alex North¹*", "Jane Reed"],
                "year": 2024,
                "venue": "Rainfall Studies",
                "doi": "10.1234/example",
                "url": "https://example.invalid",
            }
        )
        self.assertEqual(
            model_fields(FRONT, SETTINGS),
            {"title": TITLE, "authors": "Alex North; Jane Reed", "year": 2024, "venue": "Rainfall Studies"},
        )
        for authors in (
            ["Jane Reed", "Alex North"],
            ["Alex North", "Institute of Earth Studies"],
            ["Alex North", "Jane Reed２"],
        ):
            self.respond({"authors": authors})
            self.assertFalse(model_fields(FRONT, SETTINGS))

    def test_chinese_ocr_byline_and_publication_year_over_submission(self):
        text = (
            "示例学报 2024 年第 10 卷\n城 市 园 林\n中的水文分布\n张 安¹、李 远²\n"
            "示例大学\n收稿日期 2022 年；网络首发 2023 年\n摘要\n演示文本"
        )
        data = {"title": "城市园林中的水文分布", "authors": ["张安", "李远"], "venue": "示例学报"}
        self.respond({**data, "year": 2024})
        self.assertEqual(
            model_fields(text, SETTINGS),
            {
                **data,
                "authors": "张安; 李远",
                "year": 2024,
            },
        )
        self.respond({"year": 2022, "authors": ["示例大学"]})
        self.assertFalse(model_fields(text, SETTINGS))

    def test_year_reference_email_and_identifiers_do_not_become_fields(self):
        text = (
            FRONT + "Received in 2021\n10.1234/abc-2022\nuser.name@example.invalid\n"
            "References\nA Study of Winter. Sky Journal. 2019\n"
        )
        for year in (2019, 2021, 2022):
            self.respond(
                {"title": "A Study of Winter", "authors": ["User Name"], "year": year, "venue": "Sky Journal"}
            )
            self.assertFalse(model_fields(text, SETTINGS))
        self.respond({"title": "Methods for C++", "venue": "10.1234/abc-2022"})
        self.assertFalse(model_fields("Methods for C#\n" + text, SETTINGS))

    def test_empty_or_broken_ocr_input_does_not_send_or_expand_the_excerpt(self):
        for text in ("", "[OCR Error] failed", "\ufffd" * LIMIT + FRONT, "\ue000" * 300 + "Copyright"):
            notes = []
            self.assertFalse(model_fields(text, SETTINGS, notes=notes))
            self.assertIn("未发送", notes[0])
        self.post.assert_not_called()

    def test_image_pdf_uses_local_ocr_then_compares_by_field_without_automatic_writes(self):
        with TemporaryDirectory() as folder:
            path = Path(folder) / "scan.pdf"
            with fitz.open() as doc:
                page = doc.new_page()
                tile = fitz.Pixmap(fitz.csRGB, fitz.IRect(0, 0, 60, 90), False)
                tile.clear_with(255)
                page.insert_image(page.rect, pixmap=tile)
                doc.new_page().insert_text((40, 84), "other page")
                doc.save(str(path))
            paper = {"id": 1, "title": None, "notes": "my private note"}
            library = SimpleNamespace(path=path.with_name("dummy.db"))
            file = PaperFile(
                1,
                path.name,
                path.stat().st_size,
                compute_sha256(path),
                "needs_review",
                (1,),
                False,
                _file_state(path),
            )
            snapshot = PaperFiles(1, "", (file,), library, tuple(paper.values()))
            batch = SimpleNamespace(library=library, displayed=None)
            self.respond(
                {
                    "title": TITLE,
                    "authors": ["Alex North", "Jane Reed"],
                    "year": 2024,
                    "venue": "invalid-model-value",
                }
            )
            with (
                patch("core.local_review.list_paper_files", return_value=snapshot),
                patch("core.local_ocr.find_tessdata", return_value="example"),
                patch("core.local_ocr.read_page", return_value=FRONT),
                patch("core.extractor.extract_title_from_ocr", return_value=TITLE),
                patch("core.extractor.extract_authors_from_ocr", return_value="Alex North"),
            ):
                result = suggest_pdf(None, batch, paper, model_settings=SETTINGS)
        self.post.assert_called_once()
        self.assertEqual(self.post.call_args.kwargs["json"]["messages"][1]["content"], FRONT.strip())
        self.assertFalse(result.defaults)
        self.assertEqual(result.values, {"title": TITLE, "authors": "Alex North; Jane Reed", "year": 2024})
        self.assertIn("首页 OCR 文字", result.note)
        self.assertIn("与本地一致（标题", result.note)
        self.assertIn("与本地不同（作者", result.note)
        self.assertIn("已过滤期刊或会议", result.note)
        self.assertNotIn("invalid-model-value", result.note)
