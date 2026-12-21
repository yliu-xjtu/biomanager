"""Language changes affect presentation, not recognition settings or service permissions."""
import os
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from core.i18n import language, set_language
from core.ocr import JOB_MODELS, JOB_URL, display_ocr_message, safe_test_failure
from core.settings import read_preferences, write_preferences
from ui.main_window import (
    LiteratureSettingsDialog,
    PreferencesDialog,
    ProxySettingsDialog,
)


class SettingsLanguageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.addCleanup(set_language, language())
        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=self.enterContext(TemporaryDirectory())))
        self.enterContext(patch("config.OCR_API_URL", ""))
        self.enterContext(patch("config.OCR_API_KEY", ""))
        requests = self.enterContext(patch("requests.sessions.Session.request", side_effect=AssertionError))
        self.addCleanup(requests.assert_not_called)
        set_language("en")

    def dialog(self, cls):
        window = cls()
        self.addCleanup(window.deleteLater)
        self.addCleanup(window.done, QDialog.Rejected)
        window.show()
        self.app.processEvents()
        return window

    def test_english_recognition_controls_keep_service_ids_and_translate_validation(self):
        config = {"ocr_engines": {"mode": "cloud", "current": {"url": JOB_URL, "model": JOB_MODELS[0]}}}
        write_preferences(config)
        scan = self.dialog(PreferencesDialog)
        self.assertEqual(scan.windowTitle(), "Scan Settings")
        self.assertIn("Online", scan.ocr_mode_combo.currentText())
        self.assertEqual(scan.ocr_mode_combo.currentData(), "cloud")
        self.assertIn("first page", scan.import_ocr.text())
        self.assertIn("Set up", scan.ocr_target.text())
        self.assertFalse(scan.import_ocr.isEnabled())
        with patch.object(QMessageBox, "warning") as warning:
            scan.ocr_test_btn.click()
        self.assertIn("TOKEN", warning.call_args.args[2])
        self.assertNotRegex(warning.call_args.args[2], "[一-龥]")
        scan.ocr_key_edit.setText("sample")
        self.assertEqual(scan._cloud_settings(), (JOB_URL, "sample", JOB_MODELS[0]))
        self.assertFalse(scan.import_ocr.isChecked())
        self.assertIn("Discard", scan.cancel_btn.text())
        self.assertEqual(read_preferences(), config)
        self.assertNotIn("private", display_ocr_message(safe_test_failure("[OCR Error] private")))
        set_language("zh")
        other = self.dialog(PreferencesDialog)
        self.assertEqual(other.windowTitle(), "扫描设置")
        self.assertEqual(other.ocr_mode_combo.currentData(), "cloud")

    def test_bibkey_and_proxy_values_are_language_independent(self):
        config = {"bibkey_mode": "medium", "proxy_enabled": True, "proxy_type": "SOCKS4"}
        write_preferences(config)
        literature = self.dialog(LiteratureSettingsDialog)
        self.assertIn("Medium", literature.bibkey_mode_combo.currentText())
        self.assertEqual(literature.bibkey_mode_combo.currentData(), "medium")
        self.assertEqual(literature.impact_interval_combo.currentText(), "Monthly")
        self.assertEqual(literature.impact_interval_combo.itemText(3), "Manual only")
        proxy = self.dialog(ProxySettingsDialog)
        self.assertIn("Use proxy", proxy.proxy_enabled.currentText())
        self.assertEqual(proxy._configuration()["proxy_type"], "SOCKS4")
        self.assertEqual(read_preferences(), config)
