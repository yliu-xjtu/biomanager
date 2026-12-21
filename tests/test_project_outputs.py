"""项目台账与导出预览使用同一条标签规则。"""
import os
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from xml.etree import ElementTree
from zipfile import ZipFile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication, QFileDialog, QLabel

from core.achievement_export import project_counts, report_snapshot
from db.database import Database
from db.maintenance import read_snapshot
from db.projects import Project, ProjectStore
from ui.achievement_report import AchievementReport


class ProjectOutputTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = db = Database(str(self.root / "library.db"))
        self.tag = "项目A_100%'"
        self.other = "项目AB100%'"
        self.first = db.upsert_paper(title="论文甲", authors="作者甲", year=2024)
        db.set_paper_tags(self.first, [self.tag, "私人标记"])
        db.set_paper_tags(db.upsert_paper(title="论文乙", year=2025), [self.tag])
        db.set_paper_tags(db.upsert_paper(title="无关成果", year=2021), [self.other])
        db.set_patent_tags(db.upsert_patent(title="装置甲", grant_date="2025-12-31"), [self.tag])
        db.set_software_tags(db.upsert_software(title="软件甲"), [self.tag])
        db.get_or_create_tag("未使用")
        self.choose = self.enterContext(patch.object(QFileDialog, "getSaveFileName", return_value=("", "")))

    def report(self, tag):
        view = AchievementReport.for_project(None, self.db, "项目示例", tag, dirty=True)
        self.addCleanup(view.deleteLater)
        self.addCleanup(view.close)
        view.show()
        self.app.processEvents()
        return view

    def test_counts_include_empty_labels_and_only_existing_records_in_one_snapshot(self):
        with self.db.connection() as conn:
            conn.execute("PRAGMA foreign_keys = OFF")
            conn.execute("INSERT INTO paper_tags SELECT 500, id FROM tags WHERE name=?", (self.tag,))
        with patch("db.maintenance.read_snapshot", wraps=read_snapshot) as read:
            counts = project_counts(self.db)
            read.assert_called_once_with(self.db)
        self.assertEqual(counts, {
            self.tag: (2, 1, 1), self.other: (1, 0, 0), "私人标记": (1, 0, 0), "未使用": (0, 0, 0),
        })
        for name, totals in counts.items():
            snap = report_snapshot(self.db, tag=name)
            self.assertEqual(tuple(map(len, snap.values())), totals)

    def test_project_never_includes_another_tag_or_uses_all_records_as_fallback(self):
        for tag in (None, "", "  "):
            with self.assertRaisesRegex(ValueError, "标签"):
                AchievementReport.for_project(None, self.db, "未绑定", tag)
        for tag in ("未使用", "不存在", self.tag.lower(), "全部标签", "%"):
            view = self.report(tag)
            self.assertEqual(view.total, 0)
            self.assertFalse(view.save.isEnabled())
            self.assertFalse(view.copy.isEnabled())
            self.assertEqual(view.tag.currentText(), tag)
            self.assertIn("暂无关联成果", view.notice.text())
            view.save.click()
            view.close()
        self.choose.assert_not_called()

    def test_stale_project_cannot_export_a_tag_reassigned_in_another_window(self):
        store = ProjectStore(self.db)
        original = store.save_project(Project(name="项目甲", tag=self.tag))
        current = AchievementReport.for_project(None, self.db, original.name, original.tag,
                                                project_id=original.id)
        self.addCleanup(current.deleteLater)
        self.assertEqual(current.total, 4)
        other = ProjectStore(Database(self.db.db_path))
        renamed = other.save_project(replace(original, name="新项目名"), original)
        with self.assertRaisesRegex(ValueError, "刷新项目台账"):
            AchievementReport.for_project(None, self.db, original.name, original.tag, project_id=original.id)
        other.save_project(replace(renamed, tag=self.other), renamed)
        other.save_project(Project(name=original.name, tag=original.tag))
        for old in (renamed, original):
            with self.assertRaisesRegex(ValueError, "刷新项目台账"):
                AchievementReport.for_project(None, self.db, old.name, old.tag, project_id=old.id)
        self.choose.assert_not_called()

    def test_exact_scope_year_and_category_can_narrow_or_clear(self):
        view = self.report(self.tag)
        self.assertIn("项目示例", view.windowTitle())
        self.assertTrue(any("未保存" in label.text() for label in view.findChildren(QLabel)))
        for combo in (view.tag, view.scope):
            self.assertEqual(combo.count(), 1)
            self.assertFalse(combo.isEnabled())
        self.assertEqual(view.tag.currentText(), self.tag)
        self.assertEqual(view.start.findText("2021"), -1)
        self.assertEqual(view.summary.rows[-1], ["合计", 2, 1, 1, 4])
        self.assertEqual(view.detail.rowCount(), 4)
        self.assertTrue(all(box.isVisible() for box in view.kinds))
        view.start.setCurrentText("2025")
        self.assertEqual(view.summary.rows[-1], ["合计", 1, 1, 0, 2])
        view.kinds[1].click()
        self.assertEqual([row[2] for row in view.detail.rows], ["论文乙"])
        view.kinds[0].click()
        self.assertFalse(view.save.isEnabled())
        view.kinds[2].click()
        self.assertFalse(view.save.isEnabled())
        self.assertFalse(view.copy.isEnabled())
        view.start.setCurrentIndex(0)
        for box in view.kinds:
            box.setChecked(True)
        self.assertEqual(view.total, 4)

    def test_workbook_matches_project_snapshot_and_omits_unrelated_labels(self):
        view = self.report(self.tag)
        view.end.setCurrentText("2024")
        view.kinds[2].click()
        self.db.set_paper_tags(self.first, [self.other])
        path = self.root / "导出.xlsx"
        self.choose.return_value = (str(path), "")
        view.save.click()
        self.assertEqual(view.output, path)
        with ZipFile(path) as book:
            self.assertNotIn("xl/worksheets/sheet4.xml", book.namelist())
            contents = []
            for i in range(1, 4):
                sheet = ElementTree.fromstring(book.read(f"xl/worksheets/sheet{i}.xml"))
                contents.append({cell.get("r"): "".join(cell.itertext()) for cell in sheet.findall(".//{*}c")})
            self.assertEqual(contents[0]["D4"], str(view.total))
            self.assertEqual(contents[1]["B4"], view.detail.rows[0][2])
            self.assertEqual(contents[1]["M4"], self.tag)
            self.assertNotIn("B5", contents[1])
            self.assertNotIn("B4", contents[2])
            for hidden in ("私人标记", "无关成果", "论文乙", "装置甲", "软件甲"):
                self.assertNotIn(hidden, str(contents))
