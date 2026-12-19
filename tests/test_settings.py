"""配置、日志、旧安装迁移以及从任意启动目录运行。"""

import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from core import settings
from startup_dialog import load_last_db_path, save_last_db_path


class SettingsTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.home = self.root / "用户 甲"
        self.data = self.root / "data"
        self.install = self.root / "installed"
        self.install.mkdir()
        for mocked in (
            patch.dict(os.environ, {"BIOMANAGER_DATA_DIR": str(self.data)}),
            patch.object(Path, "home", return_value=self.home),
            patch.object(settings, "_legacy_dir", return_value=self.install),
        ):
            mocked.start()
            self.addCleanup(mocked.stop)

    def test_default_platform_directories(self):
        os.environ.pop("BIOMANAGER_DATA_DIR")
        for key in ("XDG_CONFIG_HOME", "XDG_STATE_HOME", "APPDATA", "LOCALAPPDATA"):
            os.environ.pop(key, None)
        for platform, config, logs in (
            ("darwin", "Library/Application Support", "Library/Logs/BioManager"),
            ("win32", "AppData/Roaming", "AppData/Local/BioManager/Logs"),
            ("linux", ".config", ".local/state/BioManager"),
        ):
            with self.subTest(platform=platform), patch("sys.platform", platform):
                self.assertEqual(settings.config_dir(), self.home / config / "BioManager")
                self.assertEqual(settings.log_path(), self.home / logs / "app.log")
                self.assertTrue(settings.log_path().parent.is_dir())

    def test_override_platform_directories(self):
        os.environ.pop("BIOMANAGER_DATA_DIR")
        os.environ.update({
            "XDG_CONFIG_HOME": str(self.data), "XDG_STATE_HOME": "relative",
            "APPDATA": str(self.data), "LOCALAPPDATA": str(self.root),
        })
        with patch("sys.platform", "win32"):
            self.assertEqual(settings.config_dir(), self.data / "BioManager")
            self.assertEqual(settings.log_path(), self.root / "BioManager/Logs/app.log")
        with patch("sys.platform", "linux"):
            self.assertEqual(settings.config_dir(), self.data / "BioManager")
            self.assertEqual(settings.log_path(), self.home / ".local/state/BioManager/app.log")

    def test_working_directory_is_not_a_settings_source(self):
        os.environ.pop("BIOMANAGER_DATA_DIR")
        os.environ["XDG_CONFIG_HOME"] = str(self.data)
        unrelated = self.root / "unrelated"
        unrelated.mkdir()
        (unrelated / "preferences.json").write_text('{"use_llm":true}', encoding="utf-8")
        (unrelated / "app_config.json").write_text(
            json.dumps({"last_db_path": str(unrelated / "other.db")}), encoding="utf-8"
        )
        previous = Path.cwd()
        with patch("sys.platform", "linux"):
            try:
                os.chdir(unrelated)
                self.assertEqual(settings.read_preferences(), {})
                self.assertIsNone(load_last_db_path())
                settings.write_preferences({"bibkey_mode": "long"})
                save_last_db_path(self.root / "文献.db")
            finally:
                os.chdir(previous)
            self.assertEqual(settings.read_preferences(), {"bibkey_mode": "long"})
            self.assertEqual(load_last_db_path(), str(self.root / "文献.db"))
        self.assertEqual((unrelated / "preferences.json").read_text(), '{"use_llm":true}')

    def test_migration_copies_only_once_and_resolves_legacy_relative_path(self):
        os.environ.pop("BIOMANAGER_DATA_DIR")
        legacy = self.install / "preferences.json"
        source = '{"dark_mode":true, "excluded_folders":["旧库"]}'
        legacy.write_text(source, encoding="utf-8-sig")
        (self.install / "app_config.json").write_text(
            '{"last_db_path":"旧库/论文.db"}', encoding="utf-8"
        )
        with patch("sys.platform", "darwin"):
            self.assertEqual(settings.read_preferences(), json.loads(source))
            self.assertEqual(load_last_db_path(), str(self.install / "旧库" / "论文.db"))
            self.assertEqual(legacy.read_text(encoding="utf-8-sig"), source)
            legacy.write_text('{"dark_mode":false}', encoding="utf-8")
            self.assertEqual(settings.read_preferences(), json.loads(source))
            save_last_db_path(None)
            self.assertIsNone(load_last_db_path())

    def test_isolated_data_never_imports_configuration(self):
        (self.install / "preferences.json").write_text('{"dark_mode":true}', encoding="utf-8")
        self.assertEqual(settings.read_preferences(), {})
        self.assertEqual(settings.log_path(), self.data / "logs" / "app.log")

    def test_invalid_or_unreadable_configuration_is_not_overwritten(self):
        self.data.mkdir()
        filename = self.data / "preferences.json"
        for original in (b"{", b"[]", b"\xff"):
            filename.write_bytes(original)
            with self.assertLogs("core.settings", level="WARNING"):
                self.assertEqual(settings.read_preferences(), {})
            with self.assertRaises(ValueError):
                settings.write_preferences({"proxy_enabled": False})
            self.assertEqual(filename.read_bytes(), original)

    def test_atomic_replace_failure_preserves_contents_and_removes_temporary_file(self):
        settings.write_preferences({"custom": "保留"})
        with patch("core.settings.os.replace", side_effect=PermissionError):
            with self.assertRaises(PermissionError):
                settings.write_preferences({"custom": "变化"})
        self.assertEqual(settings.read_preferences(), {"custom": "保留"})
        self.assertEqual(list(self.data.iterdir()), [self.data / "preferences.json"])
        if os.name == "posix":
            self.assertEqual((self.data / "preferences.json").stat().st_mode & 0o077, 0)

    def test_dialogs_and_services_share_the_same_preferences(self):
        from core import extractor, llm_parser, ocr, proxy, scanner
        from ui.main_window import (
            LiteratureSettingsDialog,
            PreferencesDialog,
            ProxySettingsDialog,
        )

        self.app = QApplication.instance() or QApplication([])
        self.addCleanup(extractor.set_bibkey_mode, extractor.get_bibkey_mode())
        settings.write_preferences({"custom": "preserve"})
        with patch.object(QMessageBox, "information"), patch.object(proxy, "_proxy_config", {}):
            scan = PreferencesDialog()
            scan.ocr_url_edit.setText("https://example.invalid/")
            scan.ocr_key_edit.setText("example")
            scan.exclude_list.addItem("旧库")
            scan.api_url_edit.setText("https://example.invalid/llm")
            scan._save_settings()
            literature = LiteratureSettingsDialog()
            literature.bibkey_mode_combo.setCurrentIndex(2)
            literature._save_settings()
            dialog = ProxySettingsDialog()
            dialog.proxy_enabled.setCurrentIndex(1)
            dialog.proxy_port_edit.setText("9000")
            dialog._save_settings()
            proxy.load_proxy_settings()
            self.assertTrue(proxy.get_proxy_url().endswith(":9000"))
            self.assertEqual(llm_parser.load_settings()["api_url"], "https://example.invalid/llm")
            self.assertEqual(ocr.get_ocr_config(), ("https://example.invalid/", "example"))
            self.assertEqual(scanner.get_excluded_folders(), ["旧库"])
            self.assertEqual(settings.read_preferences()["bibkey_mode"], "long")
            self.assertEqual(settings.read_preferences()["custom"], "preserve")

    def test_failed_dialog_save_does_not_claim_success_or_close(self):
        from ui.main_window import LiteratureSettingsDialog

        self.app = QApplication.instance() or QApplication([])
        dialog = LiteratureSettingsDialog()
        with patch.object(QMessageBox, "information") as success, \
                patch.object(QMessageBox, "warning") as warning, \
                patch("core.settings.os.replace", side_effect=PermissionError):
            dialog._save_settings()
            warning.assert_called_once()
            success.assert_not_called()
            self.assertNotEqual(dialog.result(), QDialog.Accepted)

    def test_service_logs_exclude_content_urls_and_credentials(self):
        import fitz
        import requests

        from core import llm_parser, ocr, proxy

        pdf = self.root / "sample.pdf"
        with fitz.open() as doc:
            doc.new_page(width=32, height=32)
            doc.save(pdf)
        key = "test-only-token"
        url = f"https://example.invalid/?key={key}"
        text = "用户原始文档内容"
        settings.write_preferences({
            "ocr_engines": {"current": {"url": url, "key": key}},
            "use_llm": True, "api_url": url, "api_key": key,
            "proxy_enabled": True, "proxy_host": "private-proxy.example",
        })
        with patch.object(proxy, "_proxy_config", {}), patch("requests.post") as request, \
                self.assertLogs("core", level="INFO") as logs:
            proxy.load_proxy_settings()
            request.return_value.status_code = 200
            request.return_value.json.return_value = {
                "result": {"layoutParsingResults": [{"markdown": {"text": text}}]}
            }
            self.assertEqual(ocr.ocr_pdf_page(pdf, cloud_config=ocr.get_ocr_config()), text)
            request.return_value.status_code = 403
            request.return_value.text = f"{text} {url}"
            self.assertIn("403", ocr.ocr_pdf_page(pdf, cloud_config=ocr.get_ocr_config()))
            self.assertIsNone(llm_parser.parse_with_llm(text))
            request.side_effect = requests.ConnectionError(url)
            self.assertNotIn(key, ocr.ocr_pdf_page(pdf, cloud_config=ocr.get_ocr_config()))
            self.assertIsNone(llm_parser.parse_with_llm(text))
        output = "\n".join(logs.output)
        self.assertIn("403", output)
        for private in (key, "example.invalid", text, "private-proxy.example"):
            self.assertNotIn(private, output)
