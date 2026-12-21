"""星标、想法和关联素材在真实主窗口中协同工作。"""
import os
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QEvent, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QInputDialog, QMessageBox

from core.duplicates import find_duplicates
from core.ideas import IdeaStore
from core.merge import apply_merge, compare_papers
from core.settings import read_preferences, write_preferences
from db.backup import restore_backup, save_backup
from db.database import Database
from db.stars import set_starred
from ui.main_window import MainWindow


class ResearchWorkflows(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=str(self.root / "测试配置")))
        self.enterContext(patch.object(MainWindow, "_load_theme_setting"))
        self.warning = self.enterContext(patch.object(QMessageBox, "warning"))
        self.db = Database(str(self.root / "成果.db"))
        self.db.upsert_paper(title="A", year=2024)
        self.db.upsert_paper(title="B", year=2025)
        self.db.upsert_patent(title="专利")
        self.db.upsert_software(software_name="软件")

    def window(self):
        w = MainWindow(self.db, self.db.db_path)
        self.addCleanup(self.app.sendPostedEvents, None, QEvent.DeferredDelete)
        self.addCleanup(w.deleteLater)
        self.addCleanup(w.close)
        w.show()
        w.activateWindow()
        self.app.processEvents()
        return w

    def test_star_in_all_categories_order_and_filter(self):
        w = self.window()
        for tab, getter in enumerate([self.db.get_all_papers, self.db.get_all_patents, self.db.get_all_softwares]):
            w.tab_widget.setCurrentIndex(tab)
            table = w.tables[tab]
            table.sortByColumn(1, Qt.DescendingOrder)
            table.selectRow(0)
            before = getter()
            rid = table.model()._data[0]["id"]
            w.btn_star.click()
            self.assertEqual([d | {"starred": int(d["id"] == rid)} for d in before], getter())
            self.assertEqual(table.model().index(0, 0).data(), "★ 1")
            w.state_filter.setCurrentText("已星标")
            self.assertEqual([row["id"] for row in table.model()._data], [rid])
            w.btn_star.click()
            self.assertFalse(table.model()._data)
            self.assertEqual(before, getter())
            self.assertFalse(w.btn_star.isEnabled())
        self.warning.assert_not_called()

    def test_mixed_multi_selection_and_conflict(self):
        w = self.window()
        table = w.paper_table_view
        table.selectRow(0)
        w.btn_star.click()
        table.selectAll()
        w.btn_star.click()
        before = self.db.get_all_papers()
        self.assertTrue(all(row["starred"] for row in before))
        self.db.update_paper(before[-1]["id"], title="其他窗口已改名")
        with self.assertRaises(ValueError):
            set_starred(self.db, 0, before, False)
        self.assertTrue(all(row["starred"] for row in self.db.get_all_papers()))

    def test_legacy_schema_star_survives_merge_backup_and_restore(self):
        path = self.root / "旧库.db"
        sql = (Path(__file__).parents[1] / "db/schema.sql").read_text(encoding="utf-8")
        con = sqlite3.connect(path)
        con.executescript("\n".join(line for line in sql.splitlines() if "starred" not in line))
        con.execute("INSERT INTO papers (title,year) VALUES ('状态估计的测试论文',2024)")
        con.commit()
        con.close()
        db = Database(str(path))
        self.assertEqual(db.get_all_papers()[0]["starred"], 0)
        db.upsert_paper(title="状态估计的测试论文", year=2024)
        set_starred(db, 0, [db.get_paper_by_id(2)], True)
        comparison = compare_papers(db, find_duplicates(db)[0])
        apply_merge(db, comparison, 1, {})
        self.assertEqual(db.get_paper_by_id(1)["starred"], 1)
        for ext in ("sql", "db"):
            target = self.root / ("星标." + ext)
            save_backup(db, target)
            set_starred(db, 0, db.get_all_papers(), False)
            restore_backup(db, target)
            self.assertEqual(db.get_paper_by_id(1)["starred"], 1)

    def test_ideas_shortcut_order_link_local_excerpts_and_hide(self):
        path = self.root / "原件.pdf"
        path.write_bytes(b"test")
        file_id = self.db.upsert_pdf_file(path.name, "abc", 4, 1)
        self.db.link_paper_pdf(1, file_id)
        w = self.window()
        self.assertIsNone(w.ideas_page)
        w.ideas_action.trigger()
        page = w.ideas_page
        page.title.setText("改进泛化")
        page.note.setPlainText("已有的想法")
        w.directions_action.trigger()
        w.projects_action.trigger()
        w.favorite_actions["folders"].trigger()
        w.favorite_actions["files"].trigger()
        self.assertEqual([w.tab_widget.tabText(i) for i in range(3, 8)],
                         ["常用文件夹", "常用文件", "项目台账", "研究方向", "研究想法"])
        QTest.keyClick(w, Qt.Key_8, Qt.ControlModifier)
        self.assertIs(w.tab_widget.currentWidget(), page)
        self.assertEqual(w.refresh_action.text(), "刷新研究想法")
        self.assertFalse(w.publication_action.isEnabled())
        w.tab_widget.setCurrentIndex(0)
        table = w.paper_table_view
        table.selectAll()
        with patch.object(QInputDialog, "getItem", return_value=("1. 改进泛化", True)), \
                patch.object(w, "_scan_directory") as scan:
            w._link_idea_materials(table)
            self.assertIs(w.tab_widget.currentWidget(), page)
            self.assertEqual(page.materials.count(), 1)
            self.assertTrue(page.excerpt.isEnabled())
            with patch("ui.idea_excerpt.choose_excerpt", return_value="选中的原文") as excerpt:
                page.excerpt.click()
            excerpt.assert_called_once_with(page, str(path))
            self.assertEqual(page.note.toPlainText(), "已有的想法\n选中的原文")
            scan.assert_not_called()
        w.ideas_action.trigger()
        self.assertIsNone(w.ideas_page)
        self.assertFalse(read_preferences()["show_ideas"])
        w.ideas_action.trigger()
        self.assertIn("选中的原文", w.ideas_page.note.toPlainText())
        self.assertEqual(len(IdeaStore(db=self.db).entries), 1)
        self.assertEqual(path.read_bytes(), b"test")
        self.warning.assert_not_called()

    def test_idea_write_failure_does_not_hide_or_close(self):
        write_preferences({"show_ideas": True})
        w = self.window()
        w._show_ideas()
        page = w.ideas_page
        page.note.setPlainText("保留草稿")
        with patch.object(page.store, "save", side_effect=OSError("只读")):
            w.ideas_action.trigger()
            self.assertIs(w.ideas_page, page)
            self.assertTrue(w.ideas_action.isChecked())
            self.assertFalse(w.close())
            self.assertEqual(page.note.toPlainText(), "保留草稿")
        self.assertTrue(w.close())
        self.assertEqual(next(iter(IdeaStore(db=self.db).entries.values())).note, "保留草稿")

    def test_existing_paper_column_layout_preserved(self):
        w = self.window()
        original = w.table_layouts[0]._state()
        original["order"] = original["order"][:-2]
        original["widths"]["title"] = 217
        for key in ("author_rank", "corresponding"):
            original["widths"].pop(key)
            original["hidden"].remove(key)
        write_preferences({"table_layout_paper": original})
        table = self.window().paper_table_view
        self.assertEqual(table.columnWidth(1), 217)
        self.assertTrue(table.isColumnHidden(table.model().fields.index("author_rank")))
