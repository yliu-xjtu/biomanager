"""扫描设置采用应用主题，在窄屏可滚动，在宽屏给服务地址留出空间。"""
import os
import unittest
from collections import Counter
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtGui import QColor
from PySide6.QtWidgets import QApplication, QDialog, QScrollArea

from ui.main_window import PreferencesDialog
from ui.theme import get_theme


class SettingsThemeTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.addCleanup(self.app.setStyleSheet, self.app.styleSheet())
        self.app.setStyleSheet(get_theme(True))
        with patch("ui.main_window.read_preferences", return_value={}), \
                patch("core.ocr.read_preferences", return_value={}):
            self.dialog = PreferencesDialog()
        self.addCleanup(self.dialog.deleteLater)
        self.addCleanup(self.dialog.done, QDialog.Rejected)
        self.scroll = self.dialog.findChild(QScrollArea)
        self.dialog.show()
        self.app.processEvents()

    def test_rendered_hint_background_tracks_active_theme(self):
        dialog = self.dialog
        viewport = self.scroll.viewport()
        for dark in (True, False):
            self.app.setStyleSheet(get_theme(dark))
            for mode in ("local", "cloud"):
                with self.subTest(dark=dark, mode=mode):
                    dialog.ocr_mode_combo.setCurrentIndex(dialog.ocr_mode_combo.findData(mode))
                    self.app.processEvents()
                    # 不能只检查调色板。系统窗口背景可能实际覆盖了滚动区域。
                    hint = dialog.ocr_hint
                    rect = hint.rect().translated(hint.mapTo(viewport, hint.rect().topLeft()))
                    image = viewport.grab(rect).toImage()
                    pixels = Counter(image.pixel(x, y) for y in range(0, image.height(), 2)
                                     for x in range(0, image.width(), 2))
                    background = QColor(pixels.most_common(1)[0][0])
                    self.assertEqual(background.name(), dialog.palette().window().color().name())
                    foreground = hint.palette().windowText().color()
                    self.assertGreater(abs(foreground.lightness() - background.lightness()), 120)

    def test_scroll_and_resizable_address_fields(self):
        dialog = self.dialog
        dialog.ocr_mode_combo.setCurrentIndex(dialog.ocr_mode_combo.findData("cloud"))
        dialog.parse_method_combo.setCurrentIndex(1)
        dialog.resize(480, 360)
        self.app.processEvents()
        self.assertGreater(self.scroll.verticalScrollBar().maximum(), 0)
        self.assertTrue(dialog.rect().contains(dialog.save_btn.geometry()))
        fields = (dialog.ocr_url_edit, dialog.api_url_edit)
        widths = [edit.width() for edit in fields]
        dialog.resize(720, 360)
        self.app.processEvents()
        for edit, previous in zip(fields, widths):
            self.assertGreater(edit.width(), previous)
