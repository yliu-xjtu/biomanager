import os
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QThreadPool
from PySide6.QtWidgets import QApplication, QDialog, QLineEdit, QMessageBox

from core.ocr import JOB_MODELS, JOB_URL, get_cloud_config
from core.settings import read_preferences, write_preferences
from ui.detail_panel import DetailPanel
from ui.main_window import PreferencesDialog
from ui.ocr_worker import refresh_ocr_action
from ui.patent_detail_panel import PatentDetailPanel
from ui.software_detail_panel import SoftwareDetailPanel


class OCRControlsTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.start_patch(patch.dict(os.environ, BIOMANAGER_DATA_DIR=tmp.name))
        self.start_patch(patch("config.OCR_API_URL", ""))
        self.start_patch(patch("config.OCR_API_KEY", ""))
        self.info = self.start_patch(patch.object(QMessageBox, "information"))
        self.warning = self.start_patch(patch.object(QMessageBox, "warning"))
        self.question = self.start_patch(patch.object(QMessageBox, "question", return_value=QMessageBox.No))
        self.post = self.start_patch(patch("requests.post", side_effect=AssertionError("unexpected network")))
        self.addCleanup(self.post.assert_not_called)
        self.cloud = {"url": "https://example.invalid/ocr", "key": "synthetic-credential"}

    def start_patch(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def show_settings(self):
        dialog = PreferencesDialog()
        self.addCleanup(dialog.done, QDialog.Rejected)
        dialog.show()
        self.app.processEvents()
        return dialog

    def run_ocr_test(self, dialog):
        dialog.ocr_test_btn.click()
        self.assertFalse(dialog.ocr_group.isEnabled())
        self.assertTrue(QThreadPool.globalInstance().waitForDone(5000))
        self.app.processEvents()
        self.assertTrue(dialog.ocr_group.isEnabled())

    def test_local_default_tests_unsaved_directory_offline(self):
        write_preferences({"ocr_engines": {"tesseract": {"data_dir": "/missing", "path": "old-binary"}}})
        dialog = self.show_settings()
        self.assertEqual(dialog.ocr_mode_combo.currentData(), "local")
        self.assertTrue(dialog.data_dir.isVisible())
        self.assertFalse(dialog.ocr_key_edit.isVisible())
        self.assertIn("不上传", dialog.ocr_hint.text())
        dialog.data_dir.clear()
        with patch("core.local_ocr.find_tessdata", return_value=Path("bundled")) as find, \
                patch("core.local_ocr.test_engine", return_value=True) as test, \
                patch("subprocess.run") as run:
            self.run_ocr_test(dialog)
        find.assert_called_once_with("")
        test.assert_called_once_with(Path("bundled"))
        run.assert_not_called()
        self.info.assert_called_once()
        self.assertEqual(read_preferences()["ocr_engines"]["tesseract"]["data_dir"], "/missing")

    def test_legacy_cloud_can_switch_to_local_without_losing_settings(self):
        legacy = {"current": {**self.cloud, "option": 2}, "tesseract": {"path": "old-binary"}, "custom": 3}
        write_preferences({"ocr_engines": legacy, "unrelated": 4})
        dialog = self.show_settings()
        self.assertEqual(dialog.ocr_mode_combo.currentData(), "cloud")
        self.assertTrue(dialog.ocr_key_edit.isVisible())
        self.assertEqual(dialog.ocr_key_edit.echoMode(), QLineEdit.Password)
        self.assertFalse(dialog.data_dir.isVisible())
        self.assertIn("发送", dialog.ocr_hint.text())
        dialog.ocr_mode_combo.setCurrentIndex(0)
        dialog.data_dir.setText("/models")
        dialog.save_btn.click()
        saved = read_preferences()
        self.assertEqual(saved["unrelated"], 4)
        self.assertEqual(saved["ocr_engines"], {
            **legacy, "mode": "local", "tesseract": {"path": "old-binary", "data_dir": "/models"},
        })
        self.assertEqual(self.show_settings().ocr_mode_combo.currentData(), "local")

    def test_new_online_setup_runs_selected_job_on_sample_before_saving(self):
        dialog = self.show_settings()
        self.assertFalse(dialog.ocr_model_combo.isVisible())
        dialog.ocr_mode_combo.setCurrentIndex(1)
        self.assertTrue(dialog.ocr_model_combo.isVisible())
        self.assertEqual(dialog.ocr_url_edit.text(), JOB_URL)
        self.assertTrue(dialog.ocr_url_edit.isReadOnly())
        models = dialog.ocr_model_combo
        self.assertEqual(tuple(models.itemText(i) for i in range(models.count())), JOB_MODELS)
        self.assertEqual(models.currentData(), "PaddleOCR-VL-1.8")
        models.setCurrentText("PP-OCRv6")
        dialog.ocr_key_edit.setText(self.cloud["key"])
        with patch("core.ocr.cloud_ocr", return_value="BioManager OCR") as service:
            self.run_ocr_test(dialog)
        service.assert_called_once()
        image, *config = service.call_args.args
        self.assertTrue(image.startswith(b"\x89PNG"))
        self.assertEqual(config, [JOB_URL, self.cloud["key"], "PP-OCRv6"])
        self.assertIn("PP-OCRv6", self.info.call_args.args[2])
        self.assertNotIn(self.cloud["key"], str(self.info.call_args))
        self.assertFalse(read_preferences())
        dialog.save_btn.click()
        self.assertEqual(get_cloud_config(), tuple(config))
        self.assertEqual(self.show_settings().ocr_model_combo.currentData(), "PP-OCRv6")

    def test_short_official_address_is_upgraded_without_losing_saved_fields(self):
        current = {**self.cloud, "url": JOB_URL.removesuffix("/jobs"), "option": 2}
        write_preferences({"ocr_engines": {"current": current}})
        dialog = self.show_settings()
        self.assertEqual(dialog.ocr_url_edit.text(), JOB_URL)
        self.assertEqual(dialog.ocr_key_edit.text(), self.cloud["key"])
        self.assertTrue(dialog.ocr_model_combo.isVisible())
        dialog.ocr_model_combo.setCurrentText("PP-StructureV3")
        dialog.save_btn.click()
        self.assertEqual(read_preferences()["ocr_engines"]["current"], {
            **current, "url": JOB_URL, "model": "PP-StructureV3",
        })

    def test_job_errors_show_quota_advice_without_server_content(self):
        dialog = self.show_settings()
        dialog.ocr_mode_combo.setCurrentIndex(1)
        dialog.ocr_model_combo.setCurrentText("PP-StructureV3")
        dialog.ocr_key_edit.setText(self.cloud["key"])
        with patch("requests.post") as post:
            post.return_value.status_code = 200
            post.return_value.json.return_value = {"code": 12001, "errorMsg": self.cloud["key"]}
            self.run_ocr_test(dialog)
        post.assert_called_once()
        self.assertEqual(post.call_args.args[0], JOB_URL)
        self.assertEqual(post.call_args.kwargs["data"]["model"], "PP-StructureV3")
        self.assertIn("12001", self.warning.call_args.args[2])
        self.assertIn("额度", self.warning.call_args.args[2])
        self.assertNotIn(self.cloud["key"], str(self.warning.call_args))

    def test_switching_services_keeps_each_token_with_its_own_host(self):
        write_preferences({"ocr_engines": {"current": self.cloud}})
        dialog = self.show_settings()
        self.assertFalse(dialog.ocr_model_combo.isVisible())
        self.assertFalse(dialog.ocr_url_edit.isReadOnly())
        dialog.ocr_switch_btn.click()
        self.assertTrue(dialog.ocr_model_combo.isVisible())
        self.assertEqual(dialog.ocr_url_edit.text(), JOB_URL)
        self.assertFalse(dialog.ocr_key_edit.text())
        dialog.ocr_key_edit.setText("job-token")
        dialog.ocr_switch_btn.click()
        self.assertEqual(dialog.ocr_url_edit.text(), self.cloud["url"])
        self.assertEqual(dialog.ocr_key_edit.text(), self.cloud["key"])
        dialog.ocr_switch_btn.click()
        self.assertEqual(dialog.ocr_key_edit.text(), "job-token")
        self.assertEqual(read_preferences()["ocr_engines"]["current"], self.cloud)

    def test_editing_custom_url_removes_old_host_token(self):
        write_preferences({"ocr_engines": {"current": self.cloud}})
        dialog = self.show_settings()
        dialog.ocr_url_edit.selectAll()
        dialog.ocr_url_edit.insert(JOB_URL.removesuffix("/jobs"))
        self.assertFalse(dialog.ocr_key_edit.text())
        self.assertTrue(dialog.ocr_model_combo.isVisible())
        dialog.ocr_test_btn.click()
        self.assertIn("TOKEN", self.warning.call_args.args[2])

    def test_confirmation_uses_selected_model_even_if_preferences_change(self):
        current = {**self.cloud, "url": JOB_URL, "model": "PP-StructureV3"}
        write_preferences({"ocr_engines": {"mode": "cloud", "current": current}})

        def change_settings(*args):
            write_preferences({"ocr_engines": {"current": {**current, "model": "PP-OCRv6"}}})
            return QMessageBox.Yes

        self.question.side_effect = change_settings
        panel = PatentDetailPanel()
        panel.load_patent({"id": 1, "title": "A", "file_path": "a.pdf"})
        with patch("core.ocr.ocr_pdf_page", return_value="[OCR Warning] empty") as request:
            panel._trigger_ocr()
            worker = panel.ocr_thread
            self.assertTrue(worker.wait(3000))
            self.app.processEvents()
        prompt = self.question.call_args.args[2]
        self.assertIn("paddleocr.aistudio-app.com", prompt)
        self.assertIn("PP-StructureV3", prompt)
        self.assertNotIn(self.cloud["key"], prompt)
        request.assert_called_once_with(
            "a.pdf", page_num=0, cloud_config=(JOB_URL, self.cloud["key"], "PP-StructureV3")
        )
        self.assertIsNone(worker.cloud_config)

    def test_cloud_test_uses_sample_and_does_not_display_response(self):
        dialog = self.show_settings()
        dialog.ocr_mode_combo.setCurrentIndex(1)
        dialog.ocr_url_edit.setText(self.cloud["url"])
        dialog.ocr_key_edit.setText(self.cloud["key"])
        with patch("core.ocr.cloud_ocr", return_value="[OCR Error] " + self.cloud["key"]) as service:
            self.run_ocr_test(dialog)
        service.assert_called_once()
        image, url, key = service.call_args.args
        self.assertTrue(image.startswith(b"\x89PNG"))
        self.assertEqual((url, key), (self.cloud["url"], self.cloud["key"]))
        self.warning.assert_called_once()
        self.assertNotIn(self.cloud["key"], str(self.warning.call_args))
        self.assertFalse(read_preferences())

    def test_config_only_credentials_are_not_copied_into_preferences(self):
        with patch("config.OCR_API_URL", self.cloud["url"]), patch("config.OCR_API_KEY", self.cloud["key"]):
            dialog = self.show_settings()
            self.assertEqual(dialog.ocr_mode_combo.currentData(), "cloud")
            self.assertFalse(dialog.ocr_key_edit.text())
            dialog.save_btn.click()
        self.assertEqual(read_preferences()["ocr_engines"]["mode"], "cloud")
        self.assertNotIn(self.cloud["key"], str(read_preferences()))

    def test_config_only_job_can_switch_api_and_save_a_different_model(self):
        with patch("config.OCR_API_URL", JOB_URL), patch("config.OCR_API_KEY", self.cloud["key"]):
            dialog = self.show_settings()
            self.assertTrue(dialog.ocr_model_combo.isVisible())
            dialog.ocr_switch_btn.click()
            self.assertFalse(dialog.ocr_model_combo.isVisible())
            self.assertEqual(dialog._cloud_settings(), ("", ""))
            dialog.ocr_switch_btn.click()
            dialog.ocr_model_combo.setCurrentText("PP-OCRv6")
            dialog.save_btn.click()
            self.assertEqual(get_cloud_config(), (JOB_URL, self.cloud["key"], "PP-OCRv6"))
        self.assertNotIn(self.cloud["key"], str(read_preferences()))

    def test_unknown_job_model_requires_selection_before_upload(self):
        current = {**self.cloud, "url": JOB_URL, "model": "obsolete-model"}
        write_preferences({"ocr_engines": {"current": current}})
        dialog = self.show_settings()
        self.assertEqual(dialog.ocr_model_combo.currentIndex(), -1)
        dialog.ocr_test_btn.click()
        dialog.save_btn.click()
        self.assertEqual(self.warning.call_count, 2)
        self.assertIn("模型", self.warning.call_args.args[2])
        self.assertEqual(read_preferences()["ocr_engines"]["current"], current)

    def test_unconfigured_cloud_and_plain_http_are_rejected(self):
        dialog = self.show_settings()
        dialog.ocr_mode_combo.setCurrentIndex(1)
        dialog.save_btn.click()
        dialog.ocr_url_edit.setText("http://example.invalid/ocr")
        dialog.ocr_key_edit.setText(self.cloud["key"])
        dialog.ocr_test_btn.click()
        dialog.save_btn.click()
        self.assertEqual(self.warning.call_count, 3)
        self.assertFalse(read_preferences())

    def test_web_address_blocked_and_token_mismatch_explained(self):
        dialog = self.show_settings()
        dialog.ocr_mode_combo.setCurrentIndex(1)
        dialog.ocr_key_edit.setText(self.cloud["key"])
        dialog.ocr_url_edit.setText("https://aistudio.baidu.com/paddleocr")
        dialog.ocr_test_btn.click()
        dialog.save_btn.click()
        self.assertIn("API_URL", self.warning.call_args.args[2])
        self.assertIn("网页", self.warning.call_args.args[2])
        self.assertFalse(read_preferences())
        dialog.ocr_url_edit.setText("https://example.aistudio-app.com/ocr")
        with patch("requests.post") as post:
            post.return_value.status_code = 403
            self.run_ocr_test(dialog)
        self.assertIn("403", self.warning.call_args.args[2])
        self.assertIn("TOKEN", self.warning.call_args.args[2])
        self.assertNotIn(self.cloud["key"], str(self.warning.call_args))

    def test_missing_local_model_does_not_fall_back_to_saved_cloud(self):
        write_preferences({"ocr_engines": {"mode": "local", "current": self.cloud}})
        panel = DetailPanel()
        panel.load_paper({"id": 1, "title": "A", "file_path": "a.pdf"})
        with patch("core.local_ocr.find_tessdata", return_value=None), patch("ui.ocr_worker.OCRThread.start") as start:
            panel._trigger_ocr()
        start.assert_not_called()
        self.question.assert_not_called()
        self.assertIn("语言包", self.warning.call_args.args[2])
        self.assertTrue(panel.ocr_btn.isEnabled())

    def test_declining_upload_preserves_results_in_all_panels(self):
        write_preferences({"ocr_engines": {"mode": "cloud", "current": self.cloud}})
        for kind, loader in ((DetailPanel, "load_paper"), (PatentDetailPanel, "load_patent"),
                             (SoftwareDetailPanel, "load_software")):
            with self.subTest(kind=kind.__name__), patch("ui.ocr_worker.OCRThread.start") as start:
                self.question.reset_mock()
                panel = kind()
                getattr(panel, loader)({"id": 1, "title": "A", "file_path": "a.pdf"})
                panel.ocr_result.setPlainText("existing")
                panel._trigger_ocr()
                self.question.assert_called_once()
                self.assertEqual(self.question.call_args.args[-1], QMessageBox.No)
                start.assert_not_called()
                self.assertEqual(panel.ocr_result.toPlainText(), "existing")
                self.assertFalse(panel.ocr_in_progress)

    def test_visible_online_buttons_disclose_destination_and_skip_repeated_prompt(self):
        current = {**self.cloud, "url": JOB_URL, "model": "PP-OCRv6"}
        write_preferences({"ocr_engines": {"mode": "cloud", "current": current}})
        before = read_preferences()
        for kind, loader in ((DetailPanel, "load_paper"), (PatentDetailPanel, "load_patent"),
                             (SoftwareDetailPanel, "load_software")):
            with self.subTest(kind=kind.__name__), \
                    patch("core.ocr.ocr_pdf_page", return_value="[OCR Warning] empty") as request:
                panel = kind()
                self.addCleanup(panel.close)
                getattr(panel, loader)({"id": 1, "title": "A", "file_path": "a.pdf"})
                panel.show()
                self.app.processEvents()
                for attempt in (1, 2):
                    self.assertEqual(panel.ocr_btn.text(), "在线 OCR")
                    self.assertTrue(panel.ocr_notice.isVisible())
                    for text in ("首页图片", "paddleocr.aistudio-app.com", "PP-OCRv6", "额度"):
                        self.assertIn(text, panel.ocr_notice.text())
                    self.assertNotIn(current["key"], panel.ocr_notice.text())
                    panel.ocr_btn.click()
                    self.assertTrue(panel.ocr_thread.wait(3000))
                    self.app.processEvents()
                    self.assertEqual(request.call_count, attempt)
                    request.assert_called_with("a.pdf", page_num=0, cloud_config=(JOB_URL, current["key"], "PP-OCRv6"))
                self.question.assert_not_called()
        self.assertEqual(read_preferences(), before)

    def test_visible_button_rechecks_service_and_model_without_exposing_query(self):
        panel = PatentDetailPanel()
        self.addCleanup(panel.close)
        panel.load_patent({"id": 1, "title": "A", "file_path": "a.pdf"})
        panel.show()
        self.app.processEvents()
        self.assertEqual(panel.ocr_btn.text(), "本地 OCR")
        self.assertFalse(panel.ocr_notice.isVisible())
        panel.ocr_result.setPlainText("existing")
        with patch("ui.ocr_worker.OCRThread.start") as start:
            for target in (
                self.cloud,
                {**self.cloud, "url": self.cloud["url"] + "?hidden=value"},
                {**self.cloud, "url": JOB_URL, "model": "PP-OCRv6"},
                {**self.cloud, "url": JOB_URL, "model": "PP-StructureV3"},
            ):
                write_preferences({"ocr_engines": {"mode": "cloud", "current": target}})
                self.question.reset_mock()
                panel.ocr_btn.click()
                self.question.assert_called_once()
                self.assertNotIn("hidden", panel.ocr_notice.text() + self.question.call_args.args[2])
                self.assertEqual(panel.ocr_result.toPlainText(), "existing")
            start.assert_not_called()
        self.assertIn("PP-StructureV3", panel.ocr_notice.text())
        write_preferences({"ocr_engines": {"mode": "local", "current": self.cloud}})
        refresh_ocr_action(panel)
        self.assertEqual(panel.ocr_btn.text(), "本地 OCR")
        self.assertFalse(panel.ocr_notice.isVisible())

    def test_certificate_results_are_inline_and_preserve_existing_fields(self):
        for kind, loader, fields, field_name in (
            (PatentDetailPanel, "load_patent", {"title": "识别名", "inventors": "陈甲;李乙"}, "发明人"),
            (SoftwareDetailPanel, "load_software", {"software_name": "识别名", "version": "2.1"}, "版本号"),
        ):
            with self.subTest(kind=kind.__name__):
                panel = kind()
                getattr(panel, loader)({"id": 1, "title": "原名", "software_name": "原名", "file_path": "a.pdf"})
                panel.ocr_result.setPlainText("sample")
                panel.parsed_data = fields
                panel._apply_ocr_result()
                self.assertIn("已补充 1 项", panel.status_label.text())
                self.assertIn("已保留", panel.status_label.text())
                self.assertIn(field_name, panel.status_label.toolTip())
                self.assertNotIn("原名", panel.status_label.toolTip())
                panel.ocr_result.clear()
                self.assertFalse(panel.status_label.toolTip())
        self.warning.assert_not_called()
        self.info.assert_not_called()

    def test_cloud_request_keeps_the_confirmed_service_and_hides_credentials(self):
        url = self.cloud["url"] + "?session=private-query"
        write_preferences({"ocr_engines": {"mode": "cloud", "current": {**self.cloud, "url": url}}})

        def change_settings(*args):
            other = {"url": "https://other.invalid/ocr", "key": "other"}
            write_preferences({"ocr_engines": {"mode": "cloud", "current": other}})
            return QMessageBox.Yes

        self.question.side_effect = change_settings
        panel = DetailPanel()
        panel.load_paper({"id": 1, "title": "A", "file_path": "a.pdf"})
        with patch("core.ocr.ocr_pdf_page", return_value="[OCR Warning] empty") as request:
            panel._trigger_ocr()
            worker = panel.ocr_thread
            self.assertTrue(worker.wait(3000))
            self.app.processEvents()
        prompt = self.question.call_args.args[2]
        self.assertIn("example.invalid", prompt)
        self.assertNotIn("private-query", prompt)
        self.assertNotIn(self.cloud["key"], prompt)
        request.assert_called_once_with("a.pdf", page_num=0, cloud_config=(url, self.cloud["key"]))
        self.assertIsNone(worker.cloud_config)

    def test_queued_local_job_cannot_become_an_upload(self):
        panel = DetailPanel()
        panel.load_paper({"id": 1, "title": "A", "file_path": "a.pdf"})
        with patch("core.ocr.is_ocr_configured", return_value=True), patch("ui.ocr_worker.OCRThread.start"):
            panel._trigger_ocr()
        write_preferences({"ocr_engines": {"mode": "cloud", "current": self.cloud}})
        with patch("core.local_ocr.local_ocr_page", return_value="[OCR Warning] empty") as local, \
                patch("core.ocr.cloud_ocr") as remote:
            panel.ocr_thread.run()
            panel._on_ocr_finished()
        local.assert_called_once_with("a.pdf", 0)
        remote.assert_not_called()
        self.question.assert_not_called()

    def test_automatic_ocr_never_sends_text_to_legacy_llm(self):
        write_preferences({"use_llm": True, "api_url": self.cloud["url"], "api_key": self.cloud["key"]})
        panel = DetailPanel()
        panel.load_paper({"id": 1, "title": "A", "file_path": "a.pdf"})
        with patch("core.ocr.is_ocr_configured", return_value=True), \
                patch("core.ocr.ocr_pdf_page", return_value="DOI: 10.1234/sample"), \
                patch("core.llm_parser.parse_with_llm") as llm:
            panel._trigger_ocr()
            self.assertTrue(panel.ocr_thread.wait(3000))
            self.app.processEvents()
        llm.assert_not_called()
        self.question.assert_not_called()
        self.assertEqual(panel.doi_edit.text(), "10.1234/sample")

    def test_declining_manual_llm_falls_back_to_local_parsing(self):
        write_preferences({"use_llm": True, "api_url": self.cloud["url"], "api_key": self.cloud["key"]})
        panel = DetailPanel()
        panel.load_paper({"id": 1, "title": "A", "file_path": "a.pdf"})
        panel.ocr_result.setPlainText("DOI: 10.1234/sample")
        panel.parse_btn.click()
        self.question.assert_called_once()
        self.assertEqual(self.question.call_args.args[-1], QMessageBox.No)
        self.assertEqual(panel.doi_edit.text(), "10.1234/sample")

    def test_manual_llm_uses_only_confirmed_service_without_redirects(self):
        url = self.cloud["url"] + "?session=private-query"
        write_preferences({"use_llm": True, "api_url": url, "api_key": self.cloud["key"]})

        def change_settings(*args):
            write_preferences({"api_url": "https://other.invalid", "api_key": "other"})
            return QMessageBox.Yes

        self.question.side_effect = change_settings
        panel = DetailPanel()
        panel.load_paper({"id": 1, "title": "A", "file_path": "a.pdf"})
        panel.ocr_result.setPlainText("Sample text")
        with patch("core.llm_parser.requests.post") as post:
            post.return_value.status_code = 200
            post.return_value.json.return_value = {"choices": [{"message": {"content": "年份: 2022"}}]}
            panel.parse_btn.click()
        prompt = self.question.call_args.args[2]
        self.assertIn("example.invalid", prompt)
        self.assertNotIn("private-query", prompt)
        self.assertNotIn(self.cloud["key"], prompt)
        post.assert_called_once()
        self.assertEqual(post.call_args.args[0], url)
        self.assertEqual(post.call_args.kwargs["headers"]["Authorization"], "Bearer " + self.cloud["key"])
        self.assertFalse(post.call_args.kwargs["allow_redirects"])
        self.assertEqual(panel.year_edit.text(), "2022")
