"""常用文件和文件夹的用户操作。系统、剪贴板和文件选择器均用离线替身。"""
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QItemSelectionModel, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QMessageBox

from core.favorites import Favorites
from ui.favorites import FavoritesPage, _Editor


class FavoritesPageTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=str(self.root / "配置")))
        self.folder = self.root / "项目资料"
        self.folder.mkdir()
        self.alpha = self.folder / "Alpha #1 & $(sample).pdf"
        self.beta = self.root / "Beta.docx"
        self.gamma = self.folder / "Gamma.xlsx"
        for file in (self.alpha, self.beta, self.gamma):
            file.write_bytes(b"original")

        def fake(name, result):
            return self.enterContext(patch("ui.favorites." + name, return_value=result))

        self.pick_many = fake("QFileDialog.getOpenFileNames", ([], ""))
        self.pick_one = fake("QFileDialog.getOpenFileName", ("", ""))
        self.pick_folder = fake("QFileDialog.getExistingDirectory", "")
        self.question = fake("QMessageBox.question", QMessageBox.No)
        self.warning = fake("QMessageBox.warning", None)
        self.open_url = fake("QDesktopServices.openUrl", True)
        self.finder = fake("QProcess.startDetached", (True, 1))
        self.clipboard = self.enterContext(patch("ui.favorites.QApplication.clipboard")).return_value

    def page(self, kind="files"):
        page = FavoritesPage(kind)
        self.addCleanup(page.deleteLater)
        self.addCleanup(page.close)
        page.resize(860, 480)
        page.show()
        page.activateWindow()
        self.app.processEvents()
        return page

    def edit(self, page, group, name=None, *, save=True):
        dialogs = []

        def run(editor):
            dialogs.append(editor)
            editor.group.setCurrentText(group)
            if name is not None:
                editor.name.setText(name)
            action = QDialogButtonBox.Save if save else QDialogButtonBox.Cancel
            editor.findChild(QDialogButtonBox).button(action).click()
            return editor.result()

        with patch.object(_Editor, "exec", run):
            page.edit_button.click()
        self.assertEqual(len(dialogs), 1)
        return dialogs[0]

    def test_add_multiple_copy_in_table_order_and_never_copy_hidden_items(self):
        p = self.page()
        self.pick_many.return_value = ([str(x) for x in (self.alpha, self.beta, self.gamma, self.beta, self.folder)], "")
        p.add_button.click()
        self.assertEqual(len(p.selected()), 3)
        self.assertFalse(p.open_button.isEnabled())
        self.assertFalse(p.reveal_button.isEnabled())
        self.assertIn("重复", p.hint.text())
        self.assertIn("类型", p.hint.text())
        # selectRow 会读取其他快捷键测试留下的 Ctrl 状态，导致已选中的第三行被取消。
        selection = p.table.selectionModel()
        selection.select(p.table.model().index(2, 0), QItemSelectionModel.ClearAndSelect | QItemSelectionModel.Rows)
        selection.select(p.table.model().index(0, 0), QItemSelectionModel.Select | QItemSelectionModel.Rows)
        self.assertEqual([entry.path for entry in p.selected()], [str(self.alpha), str(self.gamma)])
        p.table.setFocus()
        self.app.processEvents()
        QTest.keyClick(p.table, Qt.Key_C, Qt.ControlModifier)
        self.clipboard.setText.assert_called_once_with(f"{self.alpha}\n{self.gamma}")
        p.search.setText("alpha")
        p.copy_button.click()
        self.clipboard.setText.assert_called_with(str(self.alpha))
        p.search.setText("不存在")
        self.assertFalse(p.selected())
        self.assertFalse(p.copy_button.isEnabled())
        self.assertFalse(p.remove_button.isEnabled())
        self.assertTrue(p.empty.isVisible())
        self.assertIn("匹配", p.empty.text())
        self.open_url.assert_not_called()

    def test_alias_path_group_and_search_words_intersect(self):
        p = self.page()
        p.add_paths([self.alpha, self.beta, self.gamma])
        self.app.processEvents()
        point = p.table.visualItemRect(p.table.item(0, 0)).center()
        QTest.mouseClick(p.table.viewport(), Qt.LeftButton, pos=point)
        self.edit(p, "计划 2026", "申报书")
        p.search.setText("申报书  项目资料  ＡＬＰＨＡ 计划")
        self.assertEqual([r.path for r in p.rows], [str(self.alpha)])
        p.group.setCurrentIndex(p.group.findData(""))
        self.assertFalse(p.rows)
        p.reset_button.click()
        self.assertEqual(len(p.rows), 3)
        p.group.setCurrentText("计划 2026")
        self.assertEqual([r.name for r in p.rows], ["申报书"])
        p.search.setText("Beta")
        self.assertFalse(p.rows)
        p.reset_button.click()
        p.search.setText("项目资料")
        self.assertEqual([r.path for r in p.rows], [str(self.alpha), str(self.gamma)])
        self.assertEqual(self.alpha.read_bytes(), b"original")

    def test_group_selected_only_filtered_move_blocked_and_manual_order_persists(self):
        p = self.page()
        p.add_paths([self.alpha, self.beta, self.gamma])
        p.search.setText("项目资料")
        p.table.selectAll()
        editor = self.edit(p, "项目甲")
        self.assertFalse(hasattr(editor, "path"))
        self.assertEqual([r.group for r in p.rows], ["项目甲", "", "项目甲"])
        self.assertEqual([r.path for r in p.selected()], [str(self.alpha), str(self.gamma)])
        p.group.setCurrentText("项目甲")
        p.table.selectRow(1)
        self.assertFalse(p.up_button.isEnabled())
        p.move(-1)
        self.assertEqual([r.path for r in Favorites("files").entries], list(map(str, (self.alpha, self.beta, self.gamma))))
        p.reset_button.click()
        p.up_button.click()
        self.assertEqual([r.path for r in p.selected()], [str(self.gamma)])
        p.reload()
        self.assertEqual([r.path for r in p.rows], list(map(str, (self.alpha, self.gamma, self.beta))))
        self.edit(p, "取消", "不应保存", save=False)
        self.assertEqual(p.rows, Favorites("files").entries)
        self.assertEqual(p.rows[1].name, self.gamma.name)

    def test_missing_file_rebind_keeps_alias_and_never_auto_opens_a_new_target(self):
        p = self.page()
        p.add_paths([self.alpha])
        self.edit(p, "研究", "代表作")
        old, = p.rows
        self.alpha.unlink()
        p.open_button.click()
        self.pick_one.assert_not_called()
        self.question.return_value = QMessageBox.Yes
        p.open_button.click()
        self.assertEqual(p.rows, [old])
        self.pick_one.return_value = (str(self.beta), "")
        p.open_button.click()
        saved, = Favorites("files").entries
        self.assertEqual((saved.id, saved.name, saved.group, saved.path), (old.id, "代表作", "研究", str(self.beta)))
        self.open_url.assert_not_called()
        self.assertEqual(p.selected(), [saved])
        p.open_button.click()
        self.assertEqual(self.open_url.call_args.args[0].toLocalFile(), str(self.beta))

    def test_duplicate_reselects_target_not_the_previously_selected_file(self):
        page = self.page()
        page.add_paths([self.alpha, self.beta])
        page.table.selectRow(1)
        page.search.setText("Beta")
        page.add_paths([self.alpha])
        self.assertEqual([e.path for e in page.selected()], [str(self.alpha)])
        page.open_button.click()
        self.assertEqual(self.open_url.call_args.args[0].toLocalFile(), str(self.alpha))
        page.add_paths([self.folder])
        self.assertFalse(page.selected())
        self.assertFalse(page.open_button.isEnabled())

    def test_remove_shortcuts_only_after_confirmation_preserves_originals(self):
        folders = self.page("folders")
        self.pick_folder.return_value = str(self.folder)
        folders.add_button.click()
        files = self.page()
        files.add_paths([self.alpha, self.beta])
        files.remove_button.click()
        self.assertEqual(len(files.rows), 2)
        self.question.return_value = QMessageBox.Yes
        files.remove_button.click()
        self.assertFalse(Favorites("files").entries)
        self.assertEqual(len(Favorites("folders").entries), 1)
        folders.remove_button.click()
        self.assertFalse(Favorites("folders").entries)
        self.assertEqual(self.alpha.read_bytes(), b"original")
        self.assertEqual(self.beta.read_bytes(), b"original")

    def test_mac_finder_passes_one_exact_path_without_shell_for_either_kind(self):
        with patch("ui.favorites.MAC", True):
            for kind, item in (("files", self.alpha), ("folders", self.folder)):
                p = self.page(kind)
                p.add_paths([item])
                p.reveal_button.click()
                self.finder.assert_called_once_with("/usr/bin/open", ["-R", str(item)])
                self.finder.reset_mock()
                self.open_url.assert_not_called()
            self.finder.return_value = (False, 0)
            p.reveal_button.click()
            self.warning.assert_called_once()

    def test_double_click_and_return_open_only_target_and_ambiguous_search_waits(self):
        p = self.page()
        p.add_paths([self.alpha, self.beta, self.gamma])
        self.app.processEvents()
        point = p.table.visualItemRect(p.table.item(0, 0)).center()
        QTest.mouseClick(p.table.viewport(), Qt.LeftButton, pos=point)
        QTest.mouseDClick(p.table.viewport(), Qt.LeftButton, pos=point)
        self.open_url.assert_called_once()
        url = self.open_url.call_args.args[0]
        self.assertTrue(url.isLocalFile())
        self.assertEqual(url.toLocalFile(), str(self.alpha))
        self.open_url.reset_mock()
        p.search.setText("项目资料")
        p.search.setFocus()
        QTest.keyClick(p.search, Qt.Key_Return)
        self.open_url.assert_not_called()
        self.assertEqual([r.path for r in p.selected()], [str(self.alpha)])
        p.search.setText("Beta")
        p.search.setFocus()
        QTest.keyClick(p.search, Qt.Key_Return)
        self.open_url.assert_called_once()
        self.assertEqual(self.open_url.call_args.args[0].toLocalFile(), str(self.beta))
        self.finder.assert_not_called()
