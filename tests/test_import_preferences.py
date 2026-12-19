"""自动识别的联网授权按服务地址保存，不沿用仅供手动操作的旧配置。"""
import os
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from core.import_services import ImportOptions, target_id
from core.model_review import DEFAULT_URL
from core.ocr import JOB_URL
from core.settings import read_preferences, write_preferences
from ui.main_window import PreferencesDialog


class ImportPreferenceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=self.enterContext(TemporaryDirectory())))
        self.enterContext(patch("config.OCR_API_URL", ""))
        self.enterContext(patch("config.OCR_API_KEY", ""))
        self.enterContext(patch.object(QMessageBox, "warning"))
        self.enterContext(patch.object(QMessageBox, "question", return_value=QMessageBox.Cancel))
        service = self.enterContext(patch("requests.sessions.Session.request", side_effect=AssertionError))
        self.addCleanup(service.assert_not_called)
        self.config = {
            "ocr_engines": {"mode": "cloud", "current": {"url": JOB_URL, "key": "demo-ocr"}},
            "use_llm": True, "api_url": DEFAULT_URL, "llm_model": "test", "api_key": "demo-model",
        }
        self.approved = {"enabled": True, "index": False, "ocr": target_id(JOB_URL), "model": target_id(DEFAULT_URL)}

    def open_settings(self):
        dialog = PreferencesDialog()
        self.addCleanup(dialog.deleteLater)
        self.addCleanup(dialog.done, QDialog.Rejected)
        dialog.show()
        self.app.processEvents()
        return dialog

    def test_old_cloud_preferences_require_opt_in_and_save(self):
        write_preferences(self.config)
        dialog = self.open_settings()
        self.assertTrue(dialog.smart_import.isChecked())
        self.assertFalse(dialog.save_btn.isVisible())
        for option in (dialog.import_ocr, dialog.import_model):
            self.assertTrue(option.isEnabled())
            self.assertFalse(option.isChecked())
            option.click()
        self.assertTrue(dialog.save_btn.isVisible())
        self.assertIn("paddleocr.aistudio-app.com", dialog.ocr_target.text())
        self.assertIn("api.deepseek.com", dialog.model_target.text())
        self.assertEqual(read_preferences(), self.config)
        self.assertEqual(ImportOptions.load(), ImportOptions())
        dialog.save_btn.click()
        self.assertEqual(read_preferences()["smart_import"], self.approved)
        options = ImportOptions.load()
        self.assertEqual(options.ocr[0], JOB_URL)
        self.assertEqual(options.model["api_url"], DEFAULT_URL)
        self.assertFalse(options.index)
        restored = self.open_settings()
        self.assertTrue(restored.import_model.isChecked())
        self.assertTrue(restored.import_ocr.isChecked())
        self.assertFalse(restored.save_btn.isVisible())
        restored.smart_import.click()
        self.assertFalse(restored.import_ocr.isEnabled())
        self.assertFalse(restored.import_model.isEnabled())
        restored.save_btn.click()
        self.assertEqual(read_preferences()["smart_import"], {"enabled": False, "index": False, "ocr": "", "model": ""})
        self.assertEqual(ImportOptions.load(), ImportOptions(enabled=False))
        self.assertFalse(self.open_settings().smart_import.isChecked())

    def test_doi_check_requires_separate_opt_in_and_no_api_keys(self):
        write_preferences({"smart_import": {"index": "true"}})
        dialog = self.open_settings()
        self.assertFalse(dialog.import_index.isChecked())
        dialog.import_index.click()
        self.assertTrue(dialog.save_btn.isVisible())
        dialog.save_btn.click()
        self.assertEqual(read_preferences()["smart_import"], {"enabled": True, "index": True, "ocr": "", "model": ""})
        self.assertEqual(ImportOptions.load(), ImportOptions(index=True))
        restored = self.open_settings()
        self.assertTrue(restored.import_index.isChecked())
        restored.smart_import.click()
        self.assertFalse(restored.import_index.isEnabled())
        self.assertFalse(restored.import_index.isChecked())

    def test_external_ocr_credentials_are_never_copied_into_preferences(self):
        with patch("config.OCR_API_URL", JOB_URL), patch("config.OCR_API_KEY", "external-demo"):
            dialog = self.open_settings()
            self.assertFalse(dialog.import_ocr.isChecked())
            dialog.import_ocr.click()
            dialog.save_btn.click()
            self.assertNotIn("external-demo", str(read_preferences()))
            self.assertEqual(ImportOptions.load().ocr[:2], (JOB_URL, "external-demo"))
        self.assertFalse(ImportOptions.load().ocr)

    def test_local_services_stay_off_until_each_is_configured(self):
        dialog = self.open_settings()
        self.assertFalse(dialog.import_model.isEnabled())
        self.assertFalse(dialog.import_ocr.isEnabled())
        dialog.ocr_mode_combo.setCurrentIndex(1)
        dialog.parse_method_combo.setCurrentIndex(1)
        self.assertFalse(dialog.import_ocr.isEnabled())
        self.assertFalse(dialog.import_model.isEnabled())
        dialog.api_key_edit.setText("demo-model")
        dialog.import_model.click()
        dialog.ocr_key_edit.setText("demo-ocr")
        self.assertTrue(dialog.import_ocr.isEnabled())
        self.assertFalse(dialog.import_ocr.isChecked())
        dialog.save_btn.click()
        self.assertEqual(read_preferences()["smart_import"], {**self.approved, "ocr": ""})

    def test_changed_service_revokes_only_affected_permission_and_hides_query(self):
        write_preferences({**self.config, "smart_import": self.approved})
        dialog = self.open_settings()
        url = DEFAULT_URL + "?request=query-value"
        dialog.api_url_edit.setText(url)
        self.assertFalse(dialog.import_model.isChecked())
        self.assertTrue(dialog.import_ocr.isChecked())
        self.assertNotIn("query-value", dialog.model_target.text())
        dialog.import_model.click()
        dialog.ocr_switch_btn.click()
        self.assertFalse(dialog.import_ocr.isChecked())
        dialog.ocr_switch_btn.click()
        self.assertFalse(dialog.import_ocr.isChecked())
        self.assertTrue(dialog.import_model.isChecked())
        dialog.save_btn.click()
        saved = read_preferences()["smart_import"]
        self.assertEqual(saved, {"enabled": True, "index": False, "ocr": "", "model": target_id(url)})
        self.assertNotIn("query-value", str(saved))
        self.assertNotIn("demo-", str(saved))

    def test_changed_on_disk_or_invalid_settings_do_not_rearm_cloud_calls(self):
        for field in ({"ocr": True, "model": DEFAULT_URL}, self.approved, "invalid"):
            with self.subTest(field=field):
                write_preferences({**self.config, "api_url": "https://other.invalid/text",
                                   "ocr_engines": {"mode": "local"}, "smart_import": field})
                dialog = self.open_settings()
                self.assertFalse(dialog.import_model.isChecked())
                self.assertFalse(dialog.import_ocr.isChecked())
                dialog.api_url_edit.setText(DEFAULT_URL)
                dialog.ocr_mode_combo.setCurrentIndex(1)
                dialog.ocr_key_edit.setText("demo")
                self.assertFalse(dialog.import_model.isChecked())
                self.assertFalse(dialog.import_ocr.isChecked())

    def test_discard_and_failed_save_do_not_enable_uploads(self):
        write_preferences(self.config)
        dialog = self.open_settings()
        dialog.import_model.click()
        dialog.import_ocr.click()
        with patch("ui.main_window.write_preferences", side_effect=OSError):
            dialog.save_btn.click()
        self.assertTrue(dialog.save_btn.isVisible())
        dialog.cancel_btn.click()
        self.assertEqual(read_preferences(), self.config)
