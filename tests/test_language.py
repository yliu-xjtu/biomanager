"""Exercise both UI languages while keeping raw library data and service choices intact."""
import os
import unittest
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from core.i18n import language, set_language
from core.model_review import DEFAULT_URL
from core.ocr import JOB_URL
from core.settings import read_preferences, write_preferences
from db.database import Database
from startup_dialog import StartupDialog
from ui.main_window import MainWindow, PreferencesDialog


class LanguageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.temp = self.enterContext(TemporaryDirectory())
        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=self.temp))
        self.addCleanup(set_language, language())
        self.addCleanup(self.app.setStyleSheet, self.app.styleSheet())
        self.addCleanup(self.app.setPalette, self.app.palette())
        set_language("zh")
        network = self.enterContext(patch("requests.sessions.Session.request", side_effect=AssertionError))
        self.addCleanup(network.assert_not_called)

    def show(self, widget):
        self.addCleanup(widget.deleteLater)
        self.addCleanup(widget.close)
        widget.show()
        self.app.processEvents()
        return widget

    def test_welcome_and_menu_do_not_discard_other_settings_or_change_open_library(self):
        write_preferences({"show_directions": True, "dark_mode": True})
        start = self.show(StartupDialog(allow_language=True))
        start.locale_box.setCurrentIndex(1)
        start.locale_box.activated.emit(1)
        self.assertIn("Open an existing library", start.btn_open_db.text())
        self.assertEqual(read_preferences()["language"], "en")
        start.reject()
        db = Database(os.path.join(self.temp, "测试.db"))
        db.upsert_paper(title="论文")
        db.upsert_paper(title="专利", doi="10.1000/example")
        win = self.show(MainWindow(db, db.db_path))
        self.assertEqual(win.tab_widget.tabText(0), "Papers")
        self.assertEqual(win.paper_model.headerData(1, Qt.Horizontal), "Title")
        self.assertIn("Click to sort", win.paper_model.headerData(1, Qt.Horizontal, Qt.ToolTipRole))
        self.assertEqual(win.patent_model.headerData(3, Qt.Horizontal), "Patent number")
        self.assertEqual(win.software_model.headerData(1, Qt.Horizontal), "Software name")
        self.assertEqual(win.tab_widget.tabText(3), "Research groups")
        win.state_filter.setCurrentText("Missing DOI")
        self.assertEqual([p["title"] for p in win.paper_model._data], ["论文"])
        win.tab_widget.setCurrentIndex(1)
        win.tab_widget.setCurrentIndex(0)
        self.assertEqual(win.state_filter.currentText(), "Missing DOI")
        self.assertEqual(win.paper_model.rowCount(), 1)
        win._reset_filters()
        self.assertEqual(win.paper_model.rowCount(), 2)
        zh, en = win.language_options.actions()
        with patch("ui.main_window.write_preferences", side_effect=OSError), patch.object(QMessageBox, "warning"):
            zh.trigger()
        self.assertTrue(en.isChecked())
        with patch.object(QMessageBox, "information") as info:
            zh.trigger()
            info.assert_called_once()
        self.assertTrue(zh.isChecked())
        self.assertEqual(language(), "en")
        self.assertEqual(read_preferences()["language"], "zh")
        self.assertTrue(read_preferences()["show_directions"])
        self.assertEqual({r["title"] for r in db.get_all_papers()}, {"论文", "专利"})

    def test_service_addresses_have_their_own_rows_in_both_languages(self):
        write_preferences({"ocr_engines": {"mode": "cloud", "current": {"url": JOB_URL, "key": "demo"}},
                           "use_llm": True, "api_url": DEFAULT_URL, "llm_model": "test", "api_key": "demo"})
        for locale in ("zh", "en"):
            set_language(locale)
            dialog = self.show(PreferencesDialog())
            dialog.resize(520, 640)
            self.app.processEvents()
            for check, host, following in [(dialog.import_ocr, dialog.ocr_target, dialog.import_model),
                                           (dialog.import_model, dialog.model_target, dialog.import_index)]:
                self.assertIs(check.parent(), host.parent())
                self.assertLess(check.geometry().bottom(), host.y())
                self.assertLess(host.geometry().bottom(), following.y())
                self.assertGreaterEqual(host.width() - host.indent(), host.fontMetrics().horizontalAdvance(host.text()))
                self.assertNotIn("demo", host.text())
            self.assertEqual(dialog.ocr_target.text(), "paddleocr.aistudio-app.com")
            dialog.close()
