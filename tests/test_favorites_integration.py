"""可选页签、拖放和文献库快捷键的边界。"""
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QMimeData, QPointF, Qt, QUrl
from PySide6.QtGui import QDragEnterEvent, QDropEvent
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMenu, QMessageBox

from core.favorites import Favorites
from core.settings import read_preferences
from db.database import Database
from ui.main_window import MainWindow


class FavoritesIntegrationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=str(self.root / "config")))
        self.directory = self.root / "工作 资料"
        self.directory.mkdir()
        self.file = self.directory / "论文样例 #1.pdf"
        self.file.write_bytes(b"example")
        self.db = Database(str(self.root / "library.db"))
        self.db.upsert_patent(title="资料", file_path=str(self.file.relative_to(self.root)))
        self.db.upsert_paper(title="工作总结")
        self.enterContext(patch.object(MainWindow, "_load_theme_setting"))
        self.warning = self.enterContext(patch.object(QMessageBox, "warning"))
        self.scan = self.enterContext(patch.object(MainWindow, "_scan_directory"))
        self.w = self.window()

    def window(self):
        w = MainWindow(self.db, self.db.db_path)
        self.addCleanup(w.deleteLater)
        self.addCleanup(w.close)
        self.addCleanup(w.hide)
        w.show()
        w.activateWindow()
        self.app.processEvents()
        return w

    def names(self, w):
        return [w.tab_widget.tabText(i) for i in range(w.tab_widget.count())]

    def test_opt_in_order_restart_and_disable_keep_paths(self):
        w = self.w
        base = ["论文", "专利", "软著"]
        self.assertEqual(self.names(w), base)
        self.assertFalse((self.root / "config" / "favorites.json").exists())
        w.favorite_actions["files"].trigger()
        self.assertEqual(self.names(w), base + ["常用文件"])
        w._favorites().add_paths([self.file])
        w.favorite_actions["folders"].trigger()
        self.assertEqual(self.names(w), base + ["常用文件夹", "常用文件"])
        w._favorites().add_paths([self.directory])
        w.favorite_actions["folders"].trigger()
        self.assertFalse(read_preferences()["show_folders"])
        self.assertEqual(self.names(w), base + ["常用文件"])
        again = self.window()
        self.assertEqual(self.names(again), base + ["常用文件"])
        QTest.keyClick(again, Qt.Key_5, Qt.ControlModifier)
        self.assertEqual(again._favorites().rows[0].path, str(self.file))
        again.favorite_actions["folders"].trigger()
        self.assertEqual(again._favorites().rows[0].path, str(self.directory))
        again.favorite_actions["folders"].trigger()
        again.favorite_actions["files"].trigger()
        self.assertEqual(self.names(again), base)
        self.assertTrue(again.library_toolbar.isVisible())
        self.assertEqual(self.file.read_bytes(), b"example")
        self.warning.assert_not_called()

    def test_settings_write_failure_does_not_change_tabs(self):
        with patch("ui.main_window.write_preferences", side_effect=OSError):
            self.w.favorite_actions["folders"].trigger()
        self.warning.assert_called_once()
        self.assertFalse(self.w.favorite_actions["folders"].isChecked())
        self.assertEqual(self.w.tab_widget.count(), 3)

    def drop(self, paths, actions=Qt.MoveAction | Qt.CopyAction):
        data = QMimeData()
        data.setUrls([QUrl.fromLocalFile(str(p)) for p in paths] + [
            QUrl("https://example.invalid/paper.pdf"), QUrl("file://remote/share/sample.pdf"),
            QUrl("file:relative.pdf")])
        enter = QDragEnterEvent(QPointF(40, 150), actions, data, Qt.LeftButton, Qt.NoModifier)
        self.w.dragEnterEvent(enter)
        drop = QDropEvent(QPointF(40, 150), actions, data, Qt.LeftButton, Qt.NoModifier)
        self.w.dropEvent(drop)
        self.assertEqual(enter.isAccepted(), drop.isAccepted())
        if drop.isAccepted():
            self.assertEqual(drop.dropAction(), Qt.CopyAction)
        return drop.isAccepted()

    def test_pdf_drop_in_favorites_bypasses_import_and_rejects_moves_and_urls(self):
        w = self.w
        for key, target in (("files", self.file), ("folders", self.directory)):
            w.favorite_actions[key].trigger()
            self.assertFalse(self.drop([]))
            self.assertFalse(self.drop([target], Qt.MoveAction))
            self.assertTrue(self.drop([self.directory, self.file, self.file]))
            self.assertEqual([row.path for row in Favorites(key, db=self.db).entries], [str(target)])
            w.refresh_action.trigger()
        self.scan.assert_not_called()
        self.assertEqual(self.db.get_all_papers()[0]["title"], "工作总结")
        self.assertEqual(self.file.read_bytes(), b"example")
        w.tab_widget.setCurrentIndex(0)
        self.assertFalse(self.drop([self.directory]))
        self.assertFalse(self.drop([self.file], Qt.MoveAction))
        self.assertTrue(self.drop([self.file], Qt.CopyAction | Qt.MoveAction))
        self.scan.assert_called_once_with(w.root_dir, dropped=[str(self.file)], tab=0)

    def test_switch_keeps_draft_filter_and_details_state_isolates_actions(self):
        w = self.w
        w.search_edit.setText("工作")
        w.paper_table_view.selectRow(0)
        w.detail_panel.title_edit.setText("未保存原稿")
        w.btn_details.click()
        w.favorite_actions["files"].trigger()
        page = w._favorites()
        self.assertFalse(w.library_actions.isVisible())
        self.assertFalse(w.library_toolbar.isVisible())
        self.assertFalse(w.detail_scroll.isVisible())
        self.assertTrue(all(not action.isEnabled() for action in w.record_actions))
        page.add_paths([self.file])
        QTest.keyClick(page.table, Qt.Key_F, Qt.ControlModifier)
        self.assertTrue(page.search.hasFocus())
        page.search.setText("不存在")
        QTest.keyClick(page.search, Qt.Key_Escape)
        self.assertEqual(page.search.text(), "")
        w.refresh_table()
        w.refresh_patents()
        w.refresh_softwares()
        w.tab_widget.setCurrentIndex(0)
        self.assertEqual(w.search_edit.text(), "工作")
        self.assertTrue(w.detail_scroll.isHidden())
        self.assertEqual(w.detail_panel.title_edit.text(), "未保存原稿")
        w.btn_details.click()
        self.assertTrue(w.detail_scroll.isVisible())
        self.assertTrue(w.paper_table_view.selectionModel().hasSelection())
        self.assertTrue(all(action.isEnabled() for action in w.record_actions))

    def test_attachment_context_binds_current_file_and_folder(self):
        w = self.w
        for key in ("files", "folders"):
            w.favorite_actions[key].trigger()
        for label, target in (("加入常用文件", self.file), ("加入常用文件夹", self.directory)):
            w.tab_widget.setCurrentIndex(1)
            table = w.patent_table_view
            self.app.processEvents()

            class Menu(QMenu):
                def exec(self, pos, item=label):
                    next(a for a in self.actions() if a.text() == item).trigger()

            with patch("ui.main_window.QMenu", Menu):
                w._show_context_menu(table.visualRect(table.model().index(0, 1)).center(), "patent")
            self.assertEqual(w._favorites().rows[0].path, str(target))
        self.scan.assert_not_called()

    def test_paste_only_on_request_and_no_external_urls(self):
        data = QMimeData()
        with patch.object(QApplication, "clipboard") as clipboard:
            clipboard.return_value.mimeData.return_value = data
            self.w.favorite_actions["files"].trigger()
            page = self.w._favorites()
            clipboard.assert_not_called()
            data.setUrls([QUrl("https://example.invalid/x"), QUrl("file://remote/share/f")])
            page.paste_button.click()
            self.assertFalse(page.rows)
            data.clear()
            data.setText(str(self.file))
            # 初次从设置进入空页时，粘贴也能直接添加，不会误填到搜索框。
            self.app.processEvents()
            QTest.keyClick(self.app.focusWidget(), Qt.Key_V, Qt.ControlModifier)
            self.assertEqual(page.selected()[0].path, str(self.file))
            extra = self.root / "表格.xlsx"
            extra.touch()
            data.setUrls([QUrl.fromLocalFile(str(extra))])
            self.w.tab_widget.setCurrentIndex(0)
            QTest.keyClick(self.w, Qt.Key_5, Qt.ControlModifier)
            QTest.keyClick(self.app.focusWidget(), Qt.Key_V, Qt.ControlModifier)
            self.assertEqual([r.path for r in page.rows], [str(self.file), str(extra)])
        self.scan.assert_not_called()
