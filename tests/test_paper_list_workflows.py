"""从论文列表、详情和菜单验证类型确认、指标及署名显示。"""
import os
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QEvent, Qt
from PySide6.QtWidgets import QApplication, QMenu

from core.impact_update import ANNUAL
from core.settings import read_preferences, write_preferences
from db.database import Database
from ui.library_view import matching
from ui.main_window import MainWindow


class PaperListWorkflowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=str(self.root)))
        self.db = Database(str(self.root / "library.db"))
        self.journal = self.db.upsert_paper(title="Journal paper", venue="IEEE Transactions on Smart Grid",
                                            authors="Smith, John; Liu, Yang", publication_type="journal")
        self.db.update_paper(self.journal, impact_factor=10.5, impact_factor_year=2023, impact_factor_source=ANNUAL)
        self.conference = self.db.upsert_paper(title="Conference paper", publication_type="conference",
                                               authors="Yang Liu; 王明")
        self.unknown = self.db.upsert_paper(title="Unknown")

    def window(self):
        window = MainWindow(self.db, self.db.db_path)
        self.addCleanup(self.app.sendPostedEvents, None, QEvent.DeferredDelete)
        self.addCleanup(window.deleteLater)
        self.addCleanup(window.hide)
        return window

    def test_visible_columns_and_layout_migration(self):
        first = self.window()
        state = first.table_layouts[0]._state()
        for field in ("impact_factor", "publication_type"):
            state["order"].remove(field)
            del state["widths"][field]
        state["widths"]["authors"] = 182
        state["hidden"].append("confidence")
        write_preferences({"table_layout_paper": state})
        w = self.window()
        table = w.paper_table_view
        col = w.paper_model.fields.index
        self.assertEqual(table.columnWidth(col("authors")), 182)
        self.assertTrue(table.isColumnHidden(col("confidence")))
        self.assertFalse(table.isColumnHidden(col("impact_factor")))
        self.assertFalse(table.isColumnHidden(col("publication_type")))
        self.assertEqual(table.horizontalHeader().visualIndex(col("impact_factor")),
                         table.horizontalHeader().visualIndex(col("venue")) + 2)
        for value, pid in (("会议论文", self.conference), ("期刊论文", self.journal), ("类型待确认", self.unknown)):
            self.assertEqual([p["id"] for p in matching(w._list_filter, ("", None, None, value))], [pid])
        table.sortByColumn(col("impact_factor"), Qt.AscendingOrder)
        index = w.paper_model.index(0, col("impact_factor"))
        self.assertEqual(index.data(), "10.5")
        self.assertIn("2023", index.data(Qt.ToolTipRole))
        self.assertIn(ANNUAL, index.data(Qt.ToolTipRole))

    def test_confirm_type_synchronizes_bibtex_and_clears_inapplicable_factor(self):
        w = self.window()
        panel = w.detail_panel
        for pid, label in ((self.unknown, "待确认"), (self.conference, "会议论文"), (self.journal, "期刊论文")):
            panel.load_paper(self.db.get_paper_by_id(pid))
            self.assertEqual(panel.entry_type_combo.currentText(), label)
            self.assertEqual(panel._form(), panel._baseline)
        panel.entry_type_combo.setCurrentText("会议论文")
        self.assertFalse(panel.impact_factor_edit.isEnabled())
        panel.save_btn.click()
        paper = self.db.get_paper_by_id(self.journal)
        self.assertEqual((paper["entry_type"], paper["publication_type"]), ("inproceedings", "conference"))
        for key in ("impact_factor", "impact_factor_year", "impact_factor_source"):
            self.assertIsNone(paper[key])
        panel.load_paper(self.db.get_paper_by_id(self.unknown))
        panel.entry_type_combo.setCurrentText("期刊论文")
        panel.save_btn.click()
        paper = self.db.get_paper_by_id(self.unknown)
        self.assertEqual((paper["entry_type"], paper["publication_type"]), ("article", "journal"))

    def test_author_display_keeps_originals_and_ocr_equivalences(self):
        w = self.window()
        original = self.db.get_paper_by_id(self.journal)
        w.detail_panel.load_paper(original.copy())
        actions = {a.data(): a for a in w.author_styles.actions()}
        actions["given"].trigger()
        row = next(i for i, p in enumerate(w.paper_model._data) if p["id"] == self.journal)
        self.assertEqual(w.paper_model.index(row, 2).data(), "John Smith; Yang Liu")
        self.assertEqual(read_preferences()["author_style"], "given")
        self.assertEqual(self.window().paper_model.author_style, "given")
        actions["family"].trigger()
        self.assertEqual(w.paper_model.index(row, 2).data(), "Smith, John; Liu, Yang")
        self.assertEqual(self.db.get_paper_by_id(self.journal), original)
        panel = w.detail_panel
        self.assertEqual(panel._form(), panel._baseline)
        panel.parsed_data = {"authors": "John Smith; Yang Liu"}
        self.assertNotIn("authors", panel._ocr_changes(panel._form()))
        panel.parsed_data = {"authors": "Yang Liu; John Smith"}
        self.assertIn("authors", panel._ocr_changes(panel._form()))

    def test_tools_menu_and_detail_use_same_impact_action(self):
        w = self.window()
        tools = next(m for m in w.menuBar().findChildren(QMenu) if m.title() == "工具")
        actions = [a.text() for a in tools.actions()]
        self.assertEqual(actions.count("题录核对…"), 1)
        self.assertFalse(any("联网核对" in t or "大模型核对" in t for t in actions))
        w.detail_panel.load_paper(self.db.get_paper_by_id(self.journal))
        with patch("ui.impact_update.update_impact_factors") as update:
            w.impact_action.trigger()
            update.assert_called_once_with(w, None)
            w.detail_panel.if_btn.click()
            self.assertEqual(update.call_args.args[1][0]["id"], self.journal)
            w.tab_widget.setCurrentIndex(1)
            self.assertFalse(w.impact_action.isEnabled())
            self.assertTrue(w.smart_action.isEnabled())

    def test_venue_and_manual_factor_do_not_keep_stale_annual_source(self):
        self.db.update_paper(self.journal, venue="IEEE TSG")
        self.assertEqual(self.db.get_paper_by_id(self.journal)["impact_factor_year"], 2023)
        self.db.update_paper(self.journal, impact_factor=4.3)
        paper = self.db.get_paper_by_id(self.journal)
        self.assertIsNone(paper["impact_factor_source"])
        self.assertIsNone(paper["impact_factor_year"])
        self.db.update_paper(self.journal, venue="A different journal")
        self.assertIsNone(self.db.get_paper_by_id(self.journal)["impact_factor"])

    def test_upgrade_old_library_retains_manual_values(self):
        old = self.root / "old.db"
        schema = Path("db/schema.sql").read_text(encoding="utf-8")
        schema = schema.replace("    impact_factor_year INTEGER,\n", "").replace("    impact_factor_source TEXT,\n", "")
        with sqlite3.connect(old) as conn:
            conn.executescript(schema)
            conn.execute("DROP TABLE paper_review_confirmations")
            conn.execute("DROP TABLE detached_pdfs")
            conn.execute("INSERT INTO papers(title,impact_factor) VALUES ('Old',3.5)")
        conn.close()
        db = Database(str(old))
        row = db.get_all_papers()[0]
        self.assertEqual(row["impact_factor"], 3.5)
        self.assertIsNone(row["impact_factor_year"])
        with db.connection() as conn:
            for name in ("paper_review_confirmations", "detached_pdfs"):
                self.assertEqual(conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0], 0)
