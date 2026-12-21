"""离线验证设置界面中即时保存、待提交配置和关闭保护的边界。"""
import os
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication,
    QDialog,
    QInputDialog,
    QMessageBox,
    QPushButton,
)

from core import extractor
from core.settings import read_preferences, write_preferences
from ui.main_window import (
    LiteratureSettingsDialog,
    PreferencesDialog,
    ProxySettingsDialog,
)


class PreferenceWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        temp = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=temp))
        self.enterContext(patch("config.OCR_API_URL", ""))
        self.enterContext(patch("config.OCR_API_KEY", ""))
        from core import proxy
        self.proxy = proxy
        self.enterContext(patch.object(proxy, "_proxy_config", {"enabled": False}))
        self.addCleanup(extractor.set_bibkey_mode, extractor.get_bibkey_mode())
        self.warning = self.enterContext(patch.object(QMessageBox, "warning"))
        self.question = self.enterContext(patch.object(QMessageBox, "question", return_value=QMessageBox.Cancel))
        self.info = self.enterContext(patch.object(QMessageBox, "information"))
        network = self.enterContext(patch("requests.sessions.Session.request", side_effect=AssertionError))
        self.addCleanup(network.assert_not_called)
        self.addCleanup(self.info.assert_not_called)

    def show(self, kind):
        dialog = kind()
        self.addCleanup(dialog.done, QDialog.Rejected)
        dialog.show()
        self.app.processEvents()
        return dialog

    def assert_clean(self, dialog):
        self.assertTrue(dialog.cancel_btn.isVisible())
        self.assertEqual(dialog.cancel_btn.text(), "关闭")
        self.assertFalse(dialog.save_btn.isVisible())
        self.assertFalse(dialog.config_notice.isVisible())

    def assert_pending(self, dialog):
        self.assertTrue(dialog.save_btn.isVisible())
        self.assertEqual(dialog.save_btn.text(), "保存配置")
        self.assertEqual(dialog.cancel_btn.text(), "放弃更改")
        self.assertTrue(dialog.config_notice.isVisible())

    def test_bibkey_load_is_read_only_and_changes_take_effect_immediately(self):
        write_preferences({"bibkey_mode": "long", "unrelated": 1})
        with patch("ui.main_window.write_preferences") as save:
            dialog = self.show(LiteratureSettingsDialog)
            dialog._load_settings()
            save.assert_not_called()
        self.assertEqual(dialog.bibkey_mode_combo.currentData(), "long")
        self.assertEqual([btn.text() for btn in dialog.findChildren(QPushButton)], ["关闭"])
        dialog.bibkey_mode_combo.setCurrentIndex(0)
        self.assertTrue(dialog.isVisible())
        self.assertIn("已保存", dialog.bibkey_status.text())
        self.assertEqual(read_preferences(), {"bibkey_mode": "short", "unrelated": 1})
        self.assertEqual(extractor.get_bibkey_mode(), "short")
        with patch("core.settings.os.replace", side_effect=PermissionError) as write:
            dialog.bibkey_mode_combo.setCurrentIndex(1)
            write.assert_called_once()
        self.warning.assert_called_once()
        self.assertEqual(dialog.bibkey_mode_combo.currentData(), "short")
        self.assertEqual(extractor.get_bibkey_mode(), "short")
        self.assertEqual(read_preferences()["bibkey_mode"], "short")
        self.assertIn("未保存", dialog.bibkey_status.text())
        dialog.close_btn.click()
        self.assertFalse(dialog.isVisible())
        self.question.assert_not_called()

    def test_impact_interval_saves_immediately_and_rolls_back_independently(self):
        initial = {"bibkey_mode": "long", "other": 42}
        write_preferences(initial)
        dialog = self.show(LiteratureSettingsDialog)
        combo = dialog.impact_interval_combo
        self.assertEqual(combo.currentData(), "monthly")
        self.assertEqual(read_preferences(), initial)
        for interval in ("weekly", "monthly", "six_months", "manual"):
            combo.setCurrentIndex(combo.findData(interval))
            self.assertEqual(read_preferences(), dict(initial, impact_check_interval=interval))
        with patch("core.settings.os.replace", side_effect=PermissionError):
            combo.setCurrentIndex(combo.findData("weekly"))
        self.warning.assert_called_once()
        self.assertEqual(combo.currentData(), "manual")
        dialog.bibkey_mode_combo.setCurrentIndex(0)
        dialog.close_btn.click()
        reopened = self.show(LiteratureSettingsDialog)
        self.assertEqual(reopened.impact_interval_combo.currentData(), "manual")
        self.assertEqual(reopened.bibkey_mode_combo.currentData(), "short")
        self.assertEqual(read_preferences()["other"], 42)

    def test_exclusions_commit_independently_of_pending_credentials_and_discard(self):
        write_preferences({"excluded_folders": ["旧库"], "api_key": "saved"})
        dialog = self.show(PreferencesDialog)
        self.assert_clean(dialog)
        dialog.parse_method_combo.setCurrentIndex(1)
        dialog.api_key_edit.setText("draft")
        with patch.object(QInputDialog, "getText", return_value=("backup\\old", True)):
            dialog.add_exclude_btn.click()
            dialog.add_exclude_btn.click()
        self.assertEqual(read_preferences(), {"excluded_folders": ["旧库", "backup/old"], "api_key": "saved"})
        self.assertIn("已保存", dialog.exclude_notice.text())
        dialog.exclude_list.setCurrentRow(0)
        dialog.remove_exclude_btn.click()
        self.assertEqual(read_preferences()["excluded_folders"], ["backup/old"])
        self.assert_pending(dialog)
        dialog.cancel_btn.click()
        self.question.assert_not_called()
        self.assertFalse(dialog.isVisible())
        self.assertEqual(read_preferences(), {"excluded_folders": ["backup/old"], "api_key": "saved"})

    def test_failed_exclusions_do_not_change_list_or_selection(self):
        write_preferences({"excluded_folders": ["旧库"]})
        dialog = self.show(PreferencesDialog)
        dialog.exclude_list.setCurrentRow(0)
        with patch("ui.main_window.write_preferences", side_effect=OSError), \
                patch.object(QInputDialog, "getText", return_value=("归档", True)):
            dialog.add_exclude_btn.click()
            dialog.remove_exclude_btn.click()
        self.assertEqual(self.warning.call_count, 2)
        self.assertIn("保存失败", dialog.exclude_notice.text())
        self.assertEqual(dialog.exclude_list.count(), 1)
        self.assertEqual(dialog.exclude_list.currentItem().text(), "旧库")
        self.assertEqual(read_preferences(), {"excluded_folders": ["旧库"]})
        self.assert_clean(dialog)
        dialog.close()
        self.question.assert_not_called()

    def test_undo_configuration_and_close_does_not_write(self):
        for kind in (PreferencesDialog, ProxySettingsDialog):
            with self.subTest(dialog=kind.__name__):
                dialog = self.show(kind)
                self.assert_clean(dialog)
                mode = dialog.ocr_mode_combo if kind is PreferencesDialog else dialog.proxy_enabled
                mode.setCurrentIndex(1)
                self.assert_pending(dialog)
                mode.setCurrentIndex(0)
                self.assert_clean(dialog)
                dialog.close()
                self.assertFalse(dialog.isVisible())
        self.question.assert_not_called()
        self.assertEqual(read_preferences(), {})

    def test_escape_cancel_then_save_from_title_bar_preserves_other_preferences(self):
        dialog = self.show(PreferencesDialog)
        dialog.data_dir.setText("/custom-data")
        self.assert_pending(dialog)
        QTest.keyClick(dialog, Qt.Key_Escape)
        self.question.assert_called_once()
        self.assertTrue(dialog.isVisible())
        self.assertEqual(read_preferences(), {})
        write_preferences({"excluded_folders": ["另一窗口的更改"]})
        self.question.return_value = QMessageBox.Save
        dialog.close()
        self.assertEqual(dialog.result(), QDialog.Accepted)
        self.assertEqual(read_preferences()["ocr_engines"]["tesseract"]["data_dir"], "/custom-data")
        self.assertEqual(read_preferences()["excluded_folders"], ["另一窗口的更改"])

    def test_failed_save_on_close_keeps_draft_and_discard_leaves_values_unchanged(self):
        dialog = self.show(ProxySettingsDialog)
        dialog.proxy_enabled.setCurrentIndex(1)
        dialog.proxy_port_edit.setText("9000")
        self.question.return_value = QMessageBox.Save
        with patch("ui.main_window.write_preferences", side_effect=PermissionError):
            dialog.close()
        self.warning.assert_called_once()
        self.assertTrue(dialog.isVisible())
        self.assert_pending(dialog)
        self.assertFalse(self.proxy.is_proxy_enabled())
        self.assertEqual(dialog.proxy_port_edit.text(), "9000")
        self.question.return_value = QMessageBox.Discard
        QTest.keyClick(dialog, Qt.Key_Escape)
        self.assertFalse(dialog.isVisible())
        self.assertEqual(read_preferences(), {})

    def test_invalid_proxy_port_blocks_both_test_and_save(self):
        dialog = self.show(ProxySettingsDialog)
        dialog.proxy_enabled.setCurrentIndex(1)
        for port in ("", "0", "-1", "65536", "1.5", "http"):
            with self.subTest(port=port):
                self.warning.reset_mock()
                dialog.proxy_port_edit.setText(port)
                dialog.proxy_test_btn.click()
                dialog.save_btn.click()
                self.assertEqual(self.warning.call_count, 2)
                self.assertTrue(dialog.isVisible())
                self.assertEqual(read_preferences(), {})
                self.assertFalse(self.proxy.is_proxy_enabled())
        dialog.proxy_port_edit.setText("65535")
        dialog.save_btn.click()
        self.assertEqual(read_preferences()["proxy_port"], "65535")
        self.assertTrue(self.proxy.get_proxy_url().endswith(":65535"))
        self.assertFalse(dialog.isVisible())
