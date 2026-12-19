"""同步 PaddleOCR 接口和配置提示，不使用真实凭据或文档。"""
import base64
import unittest
from unittest.mock import patch

import requests

from core.ocr import cloud_config_error, cloud_ocr, ocr_pdf_page, safe_test_failure


class PaddleEndpointTests(unittest.TestCase):
    token = "synthetic-token"
    url = "https://example.invalid/ocr?private=not-for-display"
    image = b"synthetic-image"

    def setUp(self):
        self.post = self.enterContext(patch("requests.post"))
        self.enterContext(patch("core.proxy.get_proxies", return_value={}))
        self.response = self.post.return_value
        self.response.status_code = 200

    def run_service(self, body):
        self.response.json.return_value = body
        return cloud_ocr(self.image, self.url, self.token)

    def test_baidu_websites_wrong_job_addresses_and_unsafe_urls_never_receive_images(self):
        for url in (
            "https://aistudio.baidu.com/paddleocr",
            "https://AISTUDIO.BAIDU.COM./paddleocr/task?source=web",
            "https://aistudio.baidu.com/paddleocr/task#api",
            "https://ai.baidu.com/ai-doc/AISTUDIO/Example",
            "https://untrusted.aistudio-app.com/api/v2/ocr/jobs",
            "https://example.invalid/api/v2/ocr/jobs/abc",
            "https://example.aistudio-app.com/",
            "https://user@example.invalid/ocr", "http://example.invalid/ocr",
            "https://", "https://host:99999", "https://host/ocr\r\n", None,
        ):
            with self.subTest(address=url):
                hint = cloud_config_error(url, self.token)
                self.assertTrue(hint)
                self.assertEqual(safe_test_failure(cloud_ocr(self.image, url, self.token)), hint)
                with patch("fitz.open") as read:
                    self.assertEqual(safe_test_failure(ocr_pdf_page("ignored", cloud_config=(url, self.token))), hint)
                    read.assert_not_called()
        for token in (None, "", "  ", "token fake", "abc\r\ndef"):
            self.assertIn("TOKEN", cloud_config_error(self.url, token))
            self.assertTrue(cloud_ocr(self.image, self.url, token).startswith("[OCR Error]"))
        self.post.assert_not_called()

    def test_text_recognition_reads_lines_in_order(self):
        for url in ("https://example.aistudio-app.com/ocr", "https://example.aistudio-app.com/layout-parsing",
                    "https://example.invalid:9090/v1/sync"):
            self.assertEqual(cloud_config_error(url, self.token), "")
        lines = ["专利号", "ZL 2020 1 1234567 . X", None, " ", 42]
        result = self.run_service({"errorCode": 0, "result": {"ocrResults": [
            {"prunedResult": {"rec_texts": lines}, "ocrImage": "unused"},
            {"prunedResult": {"rec_texts": ["第二页"]}},
        ]}})
        self.assertEqual(result, "专利号\nZL 2020 1 1234567 . X\n\n第二页")
        self.post.assert_called_once_with(
            self.url, allow_redirects=False,
            headers={"Authorization": "token " + self.token, "Content-Type": "application/json"},
            json={"file": base64.b64encode(self.image).decode("ascii"), "fileType": 1},
            timeout=60, proxies={},
        )

    def test_layout_prefers_markdown_and_falls_back_to_ordered_blocks(self):
        self.url = "https://example.aistudio-app.com/layout-parsing"
        blocks = {"parsing_res_list": [{"block_content": "题名"}, None, {"block_content": "作者"}]}
        result = self.run_service({"errorCode": "0", "result": {"layoutParsingResults": [
            {"markdown": {"text": "首页"}, "prunedResult": blocks},
            {"markdown": {"text": "  "}, "prunedResult": blocks},
        ]}})
        self.assertEqual(result, "首页\n\n题名\n作者")

    def test_known_status_and_error_code_hide_server_messages(self):
        with self.assertLogs("core.ocr", level="INFO") as logs:
            for code in (401, 403, 404, 413, 422, 429, 500, 503, 504):
                with self.subTest(code=code):
                    self.response.status_code = code
                    problem = self.run_service({"errorMsg": self.token})
                    self.response.status_code = 200
                    for value in (code, str(code)):
                        self.assertEqual(self.run_service({"errorCode": value, "errorMsg": self.url}), problem)
                    hint = safe_test_failure(problem)
                    self.assertIn(str(code), hint)
                    self.assertNotIn(self.token, hint)
                    self.assertNotIn(self.url, hint)
            self.post.side_effect = requests.ConnectionError(self.url)
            self.assertNotIn(self.url, safe_test_failure(self.run_service(None)))
        self.assertNotIn(self.token, str(logs.output))
        self.assertNotIn(self.url, str(logs.output))

    def test_dialog_never_echoes_unknown_results(self):
        for data in (None, [], {"result": self.token}, {"result": {"ocrResults": [{}]}},
                     {"errorCode": self.token}, {"error": self.token}, {"code": 0, "data": {"jobId": self.token}}):
            result = self.run_service(data)
            self.assertTrue(result.startswith("[OCR "))
            self.assertNotIn(self.token, result)
        self.response.json.side_effect = ValueError(self.token)
        self.assertIn("格式", safe_test_failure(self.run_service(None)))
        for result in (None, {}, self.token, "[OCR Error] " + self.token, "[OCR Warning] " + self.token,
                       "[OCR Error] 403 认证失败 " + self.token):
            self.assertNotIn(self.token, safe_test_failure(result))
            self.assertTrue(safe_test_failure(result))
