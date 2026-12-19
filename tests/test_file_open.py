import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import Qt
from PySide6.QtGui import QDesktopServices
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox

from db.database import Database
from ui.file_opener import open_local_path
from ui.main_window import FulltextSearchDialog, MainWindow, PaperDetailViewDialog


class FileOpenTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.path = self.root / '附件 #1' / '样本 100%.pdf'
        self.path.parent.mkdir()
        self.path.touch()
        opener = patch.object(QDesktopServices, 'openUrl', return_value=True)
        self.open_url = opener.start()
        self.addCleanup(opener.stop)
        warning = patch.object(QMessageBox, 'warning')
        self.warning = warning.start()
        self.addCleanup(warning.stop)

    def window(self):
        db = Database(str(self.root / 'library.db'))
        rel = str(self.path.relative_to(self.root))
        paper_id = db.upsert_paper(title='论文')
        pdf_id = db.upsert_pdf_file(rel, 'hash', 0, 0, parse_status='success')
        db.save_fulltext(pdf_id, '关键字')
        db.link_paper_pdf(paper_id, pdf_id)
        db.upsert_patent(title='专利', file_path=rel)
        db.upsert_software(title='软件', software_name='软件', file_path=str(self.path))
        window = MainWindow(db, db.db_path)
        self.addCleanup(window.close)
        window.show()
        self.app.processEvents()
        return window

    def assert_opened(self, *paths):
        actual = [call.args[0] for call in self.open_url.call_args_list]
        self.assertTrue(all(url.isLocalFile() for url in actual))
        self.assertEqual([Path(url.toLocalFile()) for url in actual], list(paths))
        self.open_url.reset_mock()

    def test_shortcuts_and_double_click_use_the_attachment_of_each_tab(self):
        window = self.window()
        for tab, table in enumerate((window.paper_table_view, window.patent_table_view,
                                     window.software_table_view)):
            with self.subTest(tab=tab):
                window.tab_widget.setCurrentIndex(tab)
                table.setFocus()
                table.selectRow(0)
                self.app.processEvents()
                QTest.keyClick(table, Qt.Key_Return)
                QTest.keyClick(table, Qt.Key_E, Qt.ControlModifier)
                table.doubleClicked.emit(table.model().index(0, 1))
                self.assert_opened(self.path, self.path.parent, self.path)
        window.search_edit.setFocus()
        QTest.keyClick(window.search_edit, Qt.Key_Return)
        self.open_url.assert_not_called()
        window._open_database_folder()
        self.assert_opened(self.root)
        self.warning.assert_not_called()

    def test_detail_and_search_open_relative_to_database(self):
        window = self.window()
        window.paper_table_view.selectRow(0)
        window.detail_panel.open_btn.click()
        detail = PaperDetailViewDialog(window.db, window.db.get_all_papers(), window.root_dir)
        detail.paper_list.itemDoubleClicked.emit(detail.paper_list.item(0))
        search = FulltextSearchDialog(window.db, window.root_dir)
        search.search_input.setText('关键字')
        search.search_btn.click()
        self.assertEqual(search.result_table.rowCount(), 1)
        search.result_table.doubleClicked.emit(search.result_table.model().index(0, 3))
        self.assert_opened(self.path, self.path, self.path)
        self.warning.assert_not_called()

    def test_context_menu_uses_clicked_row_instead_of_previous_selection(self):
        class Menu(QMenu):
            def exec(self, pos):
                self.actions()[0].trigger()
                self.actions()[1].trigger()

        window = self.window()
        window.tab_widget.setCurrentIndex(1)
        table = window.patent_table_view
        table.model().update_data([{'id': 1, 'title': 'A'}, {'id': 2, 'title': 'B', 'file_path': str(self.path)}])
        table.selectRow(0)
        pos = table.visualRect(table.model().index(1, 1)).center()
        with patch('ui.main_window.QMenu', Menu):
            window._show_context_menu(pos, 'patent')
        self.assert_opened(self.path, self.path.parent)

    def test_missing_file_and_failed_handler_are_reported(self):
        open_local_path(None, None)
        open_local_path(None, self.root / 'missing.pdf')
        self.open_url.assert_not_called()
        self.open_url.return_value = False
        open_local_path(None, self.path)
        self.assert_opened(self.path)
        self.assertEqual(self.warning.call_count, 3)
