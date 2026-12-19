"""模拟 AI Studio 任务和 BOS 短链，不接触账号、网络或真实文档。"""
import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import fitz
import requests

from core.ocr import (
    JOB_MODELS,
    JOB_URL,
    cloud_config_error,
    cloud_ocr,
    get_cloud_config,
    get_ocr_config,
    is_job_url,
    ocr_pdf_page,
    safe_test_failure,
)

TOKEN = "dummy-token"
SHORT = "https://paddleocr.aistudio-app.com/api/v2/ocr"
RESULT_URL = "https://example.bj.bcebos.com/file.jsonl?authorization=private"
JOB_ID = "ocrjob-fake"
LINES = {"result": {"ocrResults": [
    {"prunedResult": {"rec_texts": ["姓名甲", "姓名乙"]}, "ocrImage": "https://unused.invalid/image.png"}
]}}
LAYOUT = {"result": {"layoutParsingResults": [
    {"markdown": {"text": "# 示例\n甲与乙", "images": {"x": "https://unused.invalid/x.png"}}}
]}}


def api(**data):
    result = Mock(status_code=200)
    result.json.return_value = {"code": 0, "data": data}
    return result


def done(url=RESULT_URL):
    return api(jobId=JOB_ID, state="done", resultUrl={"jsonUrl": url})


def download(*rows):
    result = Mock(status_code=200)
    raw = "\r\n\n".join(json.dumps(row, ensure_ascii=False) for row in rows).encode("utf-8-sig")
    result.iter_content.return_value = (raw[:6], raw[6:])
    return result


class JobTests(unittest.TestCase):
    def setUp(self):
        self.post = self.enterContext(patch("requests.post", return_value=api(jobId=JOB_ID)))
        self.get = self.enterContext(patch("requests.get"))
        self.sleep = self.enterContext(patch("core.paddle_jobs.time.sleep"))
        self.enterContext(patch("core.proxy.get_proxies", return_value={}))

    def test_multipart_parameters_and_polling_for_each_model(self):
        self.assertEqual(JOB_MODELS, ("PaddleOCR-VL-1.8", "PP-OCRv6", "PP-StructureV3"))
        self.assertEqual(JOB_URL, SHORT + "/jobs")
        for model in JOB_MODELS:
            with self.subTest(model=model):
                self.post.reset_mock()
                self.get.reset_mock()
                self.sleep.reset_mock()
                content = download(LINES if model == "PP-OCRv6" else LAYOUT)
                self.get.side_effect = [api(state="pending"), api(state="running"), done(), content]
                text = cloud_ocr(b"image", SHORT, TOKEN, model)
                self.assertEqual(text, "姓名甲\n姓名乙" if model == "PP-OCRv6" else "# 示例\n甲与乙")
                self.post.assert_called_once()
                self.assertEqual(self.post.call_args.args, (JOB_URL,))
                request = self.post.call_args.kwargs
                self.assertEqual(request["headers"], {"Authorization": "bearer " + TOKEN})
                self.assertEqual(request["files"], {"file": ("page.png", b"image", "image/png")})
                self.assertFalse(request["allow_redirects"])
                self.assertEqual(request["data"]["model"], model)
                flag = "useTextlineOrientation" if model == "PP-OCRv6" else "useChartRecognition"
                self.assertEqual(json.loads(request["data"]["optionalPayload"]),
                                 {"useDocOrientationClassify": False, "useDocUnwarping": False, flag: False})
                self.assertEqual([c.args for c in self.sleep.call_args_list], [(5,), (5,)])
                self.assertEqual(self.get.call_count, 4)
                for poll in self.get.call_args_list[:-1]:
                    self.assertEqual(poll.args, (JOB_URL + "/" + JOB_ID,))
                    self.assertEqual(poll.kwargs["headers"], request["headers"])
                    self.assertFalse(poll.kwargs["allow_redirects"])
                self.assertEqual(self.get.call_args.args, (RESULT_URL,))
                self.assertFalse(self.get.call_args.kwargs["allow_redirects"])
                self.assertNotIn(TOKEN, str(self.get.call_args))
                self.assertNotIn("headers", self.get.call_args.kwargs)
                content.close.assert_called_once()

    def test_selected_model_and_legacy_preferences(self):
        expected = {"url": SHORT, "key": TOKEN}
        with patch("core.ocr.read_preferences", return_value={"ocr_engines": {"current": expected}}) as read:
            self.assertEqual(get_cloud_config(), (JOB_URL, TOKEN, JOB_MODELS[0]))
            read.assert_called_once()
            expected["model"] = JOB_MODELS[-1]
            self.assertEqual(get_ocr_config(), (JOB_URL, TOKEN))
            self.assertEqual(get_cloud_config(), (JOB_URL, TOKEN, JOB_MODELS[-1]))
            expected["url"] = "https://sync.invalid/layout-parsing"
            self.assertEqual(get_cloud_config(), (expected["url"], TOKEN))
        for url in (SHORT, JOB_URL, JOB_URL + "/"):
            self.assertTrue(is_job_url(url))
        for url in (JOB_URL + "?token=private", JOB_URL + "/abc", JOB_URL.replace("https:", "http:"),
                    JOB_URL.replace(".com", ".com.example.invalid"), JOB_URL.replace(".com", ".com:1234")):
            self.assertFalse(is_job_url(url))
            self.assertTrue(cloud_config_error(url, TOKEN))
        self.assertIn("模型", cloud_ocr(b"image", JOB_URL, TOKEN, "unknown"))
        self.post.assert_not_called()

    def test_config_file_keeps_selected_model_without_mixing_partial_credentials(self):
        selected = {"model": "PP-OCRv6"}
        with patch("config.OCR_API_URL", JOB_URL), patch("config.OCR_API_KEY", TOKEN), \
                patch("core.ocr.read_preferences", return_value={"ocr_engines": {"current": selected}}):
            self.assertEqual(get_cloud_config(), (JOB_URL, TOKEN, "PP-OCRv6"))
            selected["url"] = "https://sync.invalid/ocr"
            self.assertEqual(get_cloud_config(), (selected["url"], ""))

    def test_renders_only_one_page_and_reads_all_jsonl_lines(self):
        self.get.side_effect = [done(), download(LAYOUT, LINES)]
        with TemporaryDirectory() as tmp:
            source = Path(tmp) / "private-filename.pdf"
            with fitz.open() as doc:
                doc.new_page(width=120, height=210)
                doc.new_page(width=100, height=100)
                doc.save(source)
            result = ocr_pdf_page(source, cloud_config=(JOB_URL, TOKEN, "PP-StructureV3"))
            self.assertEqual(result, "# 示例\n甲与乙\n\n姓名甲\n姓名乙")
            filename, image, mime = self.post.call_args.kwargs["files"]["file"]
            self.assertEqual((filename, mime), ("page.png", "image/png"))
            self.assertTrue(image.startswith(b"\x89PNG"))
            pix = fitz.Pixmap(image)
            self.assertEqual((pix.width, pix.height), (360, 630))

    def test_image_only_is_not_success_and_never_fetches_annotated_images(self):
        body = {"result": {"ocrResults": [{"ocrImage": "https://unused.invalid/annotated.png"}]}}
        self.get.side_effect = [done(), download(body)]
        result = cloud_ocr(b"image", JOB_URL, TOKEN, "PP-OCRv6")
        self.assertTrue(result.startswith("[OCR Warning]"))
        self.assertIn("标注图", safe_test_failure(result))
        self.assertEqual(self.get.call_count, 2)

    def test_job_and_http_errors_are_sanitized(self):
        for status, code in [(403, 12001), (400, 10007), (200, 11003), (401, 401), (429, 12002)]:
            self.post.return_value.status_code = status
            self.post.return_value.json.return_value = {"code": code, "msg": TOKEN}
            failure = cloud_ocr(b"image", JOB_URL, TOKEN)
            self.assertNotIn(TOKEN, failure)
            self.assertIn(str(code), safe_test_failure(failure))
        self.post.side_effect = requests.ConnectionError(RESULT_URL)
        self.assertNotIn("private", cloud_ocr(b"image", JOB_URL, TOKEN))
        self.get.assert_not_called()

    def test_polling_is_bounded_and_rejects_failed_or_mismatched_jobs(self):
        self.get.return_value = api(state="pending")
        with patch("core.paddle_jobs._MAX_POLLS", 3):
            self.assertIn("超时", cloud_ocr(b"image", JOB_URL, TOKEN))
        self.assertEqual(self.get.call_count, 3)
        self.post.assert_called_once()
        with patch("core.paddle_jobs.time.monotonic", side_effect=[0, 1, 200]):
            self.assertIn("超时", cloud_ocr(b"image", JOB_URL, TOKEN))
        for state in (api(state="failed", errorMsg=TOKEN), api(state="done", jobId="other"),
                      api(state="unknown"), api(state="done")):
            self.get.return_value = state
            error = cloud_ocr(b"image", JOB_URL, TOKEN)
            self.assertTrue(error.startswith("[OCR Error]"), error)
            self.assertNotIn(TOKEN, error)
        self.post.return_value = api(jobId="../unexpected")
        self.get.reset_mock()
        self.assertIn("格式", cloud_ocr(b"image", JOB_URL, TOKEN))
        self.get.assert_not_called()

    def test_rejects_external_links_and_oversize_or_malformed_downloads(self):
        for url in ("http://example.bcebos.com/file", "https://example.bcebos.com.invalid/file",
                    "https://example.invalid/file", "https://name@example.bcebos.com/file",
                    "https://example.bcebos.com:443@invalid.example/file", "https://127.0.0.1/file"):
            self.get.reset_mock()
            self.get.return_value = done(url)
            self.assertIn("链接", cloud_ocr(b"image", JOB_URL, TOKEN))
            self.get.assert_called_once()
        content = download(LINES)
        self.get.side_effect = [done(), content]
        with patch("core.paddle_jobs._MAX_BYTES", 20):
            self.assertIn("大小", cloud_ocr(b"image", JOB_URL, TOKEN))
        content.close.assert_called_once()
        for bad in (b"not JSON", b"\x80", b"[]", b'{"result": null}'):
            malformed = download(LAYOUT)
            malformed.iter_content.return_value = (*malformed.iter_content.return_value, b"\n", bad)
            self.get.side_effect = [done(), malformed]
            self.assertIn("格式", cloud_ocr(b"image", JOB_URL, TOKEN))
        self.get.side_effect = [done(), Mock(status_code=302)]
        self.assertIn("下载", cloud_ocr(b"image", JOB_URL, TOKEN))
