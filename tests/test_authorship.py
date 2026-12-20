"""署名仅靠本地姓名和明确的 PDF 首页证据，模拟多文献库及多窗口。"""
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

import fitz
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QDialog, QLabel, QMessageBox

from core import i18n, settings
from core.authorship import (
    REVIEW,
    Decision,
    Profile,
    authorship_map,
    evidence,
    inspect_pdf,
    key_for,
    position,
    read_cache,
    save_cache,
)
from core.scanner import compute_sha256
from db.database import Database
from ui.authorship import AuthorshipDialog
from ui.main_window import MainWindow


class AuthorshipTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=str(self.root / "config")))
        self.db = self.root / "a.db"
        self.profile = Profile("王林；Lin Wang", "lin@example.org")
        self.paper = {"id": 17, "title": "First paper", "authors": "Pat Ng; Wang, Lin", "file_path": "a.pdf"}
        self.warning = self.enterContext(patch.object(QMessageBox, "warning"))

    def pdf(self, *pages):
        path = self.root / self.paper["file_path"]
        with fitz.open() as doc:
            for line in pages:
                doc.new_page().insert_text((40, 50), line)
            doc.save(path)
        self.paper["sha256"] = compute_sha256(path)
        return path

    def dialog(self, *rows, **scopes):
        dlg = AuthorshipDialog(None, self.db, rows, **scopes)
        self.addCleanup(dlg.deleteLater)
        dlg.show()
        self.app.processEvents()
        return dlg

    def check(self, dlg):
        dlg.check.click()
        for _ in range(200):
            if dlg.worker is None:
                return
            QTest.qWait(10)
        self.fail("未完成首页检查")

    def test_byline_exact_or_review(self):
        for names, expected in [("Pat Ng; Wang, LIN", 2), ("王 林；李明", 1), ("李明、王林*", 2),
                                ("陈小明，王林，张小强", 2), ("Wang, Lin; Lin Wang", REVIEW),
                                ("Pat Ng and Lin Wang", 2), ("王林杰; Ling Wang", None),
                                ("Wang, L.", None), ("王林; Lin Wang", REVIEW), (None, None)]:
            with self.subTest(names=names):
                self.assertEqual(position({"authors": names}, self.profile.aliases), expected)

    def test_profile_examples_multiple_names_and_addresses(self):
        profile = Profile("李明；Li, Ming", "ming@example.org；li@example.edu, ming@work.com，me@example.org")
        profile.validate()
        self.assertEqual(position({"authors": "Ming Li; Jane Doe"}, profile.aliases), 1)
        self.assertEqual(position({"authors": "张三；李明"}, profile.aliases), 2)
        for address in ("ming@example.org", "li@example.edu", "ming@work.com", "me@example.org"):
            self.assertTrue(evidence(f"Corresponding author: {address}", profile))
        for invalid in ("，", "ming@example.org,broken"):
            with self.assertRaises(ValueError):
                Profile(profile.names, invalid).validate()
        dlg = self.dialog(self.paper)
        hints = [label.text() for label in dlg.findChildren(QLabel) if label.isVisible()]
        self.assertTrue(any("李明" in text and "Ming Li" in text and "Li, Ming" in text for text in hints))
        self.assertTrue(any(text.count("@") == 2 for text in hints))
        self.assertGreater(dlg.names.width(), dlg.width() / 2)
        self.assertGreater(dlg.emails.width(), dlg.width() / 2)
        dlg.names.setText("Wang, Lin")
        QTest.qWait(350)
        self.assertEqual(dlg.table.item(0, 1).text(), "2")

    def test_local_check_and_edits_survive_switches_and_save_across_scopes(self):
        self.profile.save()
        self.pdf("Corresponding author: Lin Wang")
        other = self.paper | {"id": 18, "authors": "王林; 张三"}
        dlg = self.dialog(self.paper, other, filtered=[other], selected=[self.paper])
        self.assertEqual(dlg.scope.currentIndex(), 0)
        self.assertEqual(dlg.table.rowCount(), 2)
        self.assertIn("第一作者 1 篇", dlg.summary.text())
        self.assertIn("通讯待确认 2 篇", dlg.summary.text())
        dlg.scope.setCurrentIndex(2)
        self.check(dlg)
        self.assertEqual(dlg.rows, [self.paper])
        self.assertIn("通讯作者 1 篇", dlg.summary.text())
        dlg.scope.setCurrentIndex(1)
        self.assertEqual(dlg.rows, [other])
        self.assertEqual(dlg.table.item(0, 2).text(), "未确认")
        dlg.contact.setCurrentIndex(2)
        dlg.scope.setCurrentIndex(0)
        self.assertIn("通讯待确认 0 篇", dlg.summary.text())
        self.assertEqual([dlg.table.item(i, 2).text() for i in range(2)], ["是", "否"])
        dlg.scope.setCurrentIndex(1)
        self.assertEqual(read_cache(self.db), {})
        dlg.accept()
        self.assertEqual(authorship_map(self.db, [self.paper, other]), {17: (2, "是"), 18: (1, "否")})

    def test_empty_scope_and_cancel_do_not_discard_existing_decision(self):
        self.profile.save()
        key = key_for(self.paper, self.profile)
        original = {key: Decision(contact="是")}
        save_cache(self.db, {}, original)
        dlg = self.dialog(self.paper, filtered=[], selected=[])
        dlg.contact.setCurrentIndex(2)
        dlg.scope.setCurrentIndex(2)
        self.assertFalse(dlg.check.isEnabled())
        self.assertFalse(dlg.contact.isEnabled())
        dlg.scope.setCurrentIndex(0)
        self.assertEqual(dlg.contact.currentData(), "否")
        dlg.reject()
        self.assertEqual(read_cache(self.db), original)

    def test_english_uses_original_cache_and_keeps_storage_language_independent(self):
        self.profile.save()
        self.pdf("Corresponding author: Lin Wang")
        self.addCleanup(i18n.set_language, i18n.language())
        i18n.set_language("en")
        dlg = self.dialog(self.paper)
        self.assertIn("All papers", dlg.scope.currentText())
        self.assertEqual(dlg.table.item(0, 2).text(), "Unknown")
        self.check(dlg)
        self.assertIn("Corresponding 1", dlg.summary.text())
        self.assertIn("Name matches", dlg.table.item(0, 3).text())
        dlg.contact.setCurrentIndex(2)
        self.assertEqual(dlg.table.item(0, 2).text(), "No")
        dlg.accept()
        key = key_for(self.paper, self.profile)
        self.assertEqual(read_cache(self.db)[key], Decision(contact="否", evidence="通讯作者标注匹配姓名"))
        i18n.set_language("zh")
        self.assertEqual(self.dialog(self.paper).table.item(0, 2).text(), "否")

    def test_unrelated_emails_and_symbols_are_insufficient(self):
        for text in ("王林*，李明", "Corresponding author: Lin Wangyu", "通讯作者：王林杰",
                     "Corresponding author: X. Li, lin@example.org", "Corresponding author: lin@example.org.eu",
                     "Corresponding author: alin@example.org", "Lin Wang\n* Corresponding author.",
                     "Corresponding authors: John Stone. Lin Wang is with another team.",
                     "王林，李明* \n* 通讯作者", "王林\nE-mail: lin@example.org", "Lin Wang* \n* Equal contribution."):
            with self.subTest(text=text):
                self.assertFalse(evidence(text, self.profile))

    def test_supported_declarations(self):
        for text in ("Corresponding author: Wang, Lin", "通信作者：王 林", "通讯作者：王林（负责人）",
                     "Corresponding author is Lin Wang.", "Correspondence to: Lin Wang", "通讯作者：\n王林",
                     "Corresponding authors: Jane Doe and Lin Wang.", "通信作者：张三、王林",
                     "Lin Wang1*, Pat Ng \n* Corresponding author.", "王林*，李明\n* 通讯作者",
                     "Corresponding author: E-mail: LIN@EXAMPLE.ORG."):
            with self.subTest(text=text):
                self.assertTrue(evidence(text, self.profile))

    def test_first_page_only_and_changed_attachment(self):
        path = self.pdf("Lin Wang", "Corresponding author: Lin Wang")
        self.assertFalse(inspect_pdf(self.db, self.paper, self.profile)[0])
        path.write_bytes(b"replaced")
        found, status = inspect_pdf(self.db, self.paper, self.profile)
        self.assertFalse(found)
        self.assertIn("重新扫描", status)
        path.unlink()
        self.assertFalse(inspect_pdf(self.db, self.paper, self.profile)[0])

    def test_signature_scope_and_conflicting_edit(self):
        self.assertEqual(authorship_map(self.db, [self.paper]), {})
        settings.write_preferences({"dark_mode": True})
        self.profile.save()
        self.assertTrue(settings.read_preferences()["dark_mode"])
        key = key_for(self.paper, self.profile)
        save_cache(self.db, {}, {key: Decision(contact="是")})
        self.assertEqual(authorship_map(self.db, [self.paper])[17], (2, "是"))
        self.assertEqual(authorship_map(self.root / "b.db", [self.paper])[17], (2, ""))
        for change in ({"authors": "Lin Wang"}, {"sha256": "new"}, {"title": "Other"}, {"doi": "10.0001/a"}):
            self.assertEqual(authorship_map(self.db, [self.paper | change])[17][1], "")
        with self.assertRaisesRegex(ValueError, "其他窗口"):
            save_cache(self.db, {}, {key: Decision(contact="否")})
        self.assertEqual(read_cache(self.db)[key].contact, "是")
        Profile("Pat Ng").save()
        self.assertEqual(authorship_map(self.db, [self.paper])[17], (1, ""))

    def test_cached_auto_review_and_manual_override(self):
        self.pdf("Corresponding author: Lin Wang")
        ambiguous = self.paper | {"id": 19, "authors": "Lin Wang; Wang, Lin"}
        dlg = self.dialog(self.paper, ambiguous)
        dlg.names.setText(self.profile.names)
        self.check(dlg)
        self.assertEqual(dlg.table.item(0, 1).text(), "2")
        self.assertEqual(dlg.table.item(0, 2).text(), "是")
        self.assertEqual(dlg.table.item(1, 1).text(), REVIEW)
        self.assertEqual(dlg.table.item(1, 2).text(), REVIEW)
        self.assertEqual(authorship_map(self.db, [self.paper]), {})
        dlg.table.selectRow(1)
        dlg.rank.setCurrentIndex(2)
        dlg.contact.setCurrentIndex(2)
        self.check(dlg)
        self.assertEqual(dlg.table.item(1, 2).text(), "否")
        dlg.accept()
        self.assertTrue(dlg.changed)
        self.assertEqual(authorship_map(self.db, [self.paper, ambiguous]), {17: (2, "是"), 19: (2, "否")})
        cache = next((self.root / "config").glob("authorship-*.json"))
        self.assertNotIn("Lin Wang", cache.read_text(encoding="utf-8"))
        dlg = self.dialog(ambiguous)
        self.assertEqual(dlg.rank.currentIndex(), 2)
        dlg.contact.setCurrentIndex(1)
        dlg.reject()
        self.assertEqual(authorship_map(self.db, [ambiguous])[19], (2, "否"))
        self.warning.assert_not_called()

    def test_empty_scope_invalid_profile_and_corrupt_cache(self):
        dlg = self.dialog()
        self.assertFalse(dlg.check.isEnabled())
        dlg.names.setText("王林")
        dlg.emails.setText("wrong")
        dlg.accept()
        self.warning.assert_called_once()
        self.assertFalse(dlg.changed)
        dlg.emails.clear()
        dlg.accept()
        self.assertEqual(dlg.result(), QDialog.Accepted)
        save_cache(self.db, {}, {key_for(self.paper, Profile.load()): Decision(contact="否")})
        cache = next((self.root / "config").glob("authorship-*.json"))
        cache.write_text("{", encoding="utf-8")
        self.assertEqual(authorship_map(self.db, [self.paper]), {})
        dlg = self.dialog(self.paper)
        self.assertFalse(dlg.check.isEnabled())
        dlg.accept()
        self.assertFalse(dlg.changed)
        self.assertEqual(cache.read_text(encoding="utf-8"), "{")

    def test_stop_while_busy_does_not_close_or_write_unfinished_work(self):
        self.profile.save()
        started, resume = Event(), Event()

        def slow(*_):
            started.set()
            resume.wait(2)
            return "通讯作者标注匹配姓名", ""

        dlg = self.dialog(self.paper, self.paper | {"id": 18})
        with patch("ui.authorship.inspect_pdf", side_effect=slow) as inspect:
            dlg.check.click()
            self.assertTrue(started.wait(2))
            dlg.reject()
            self.assertTrue(dlg.isVisible())
            self.assertFalse(dlg.buttons.isEnabled())
            self.assertFalse(dlg.scope.isEnabled())
            self.assertFalse(dlg.contact.isEnabled())
            resume.set()
            for _ in range(100):
                if dlg.worker is None:
                    break
                QTest.qWait(10)
            self.assertIsNone(dlg.worker)
            inspect.assert_called_once()
        self.assertTrue(dlg.buttons.isEnabled())
        self.assertTrue(dlg.scope.isEnabled())
        dlg.reject()
        self.assertEqual(read_cache(self.db), {})

    def test_main_window_scope_columns_filters_and_switch_while_papers_hidden(self):
        self.enterContext(patch.object(MainWindow, "_load_theme_setting"))
        db = Database(str(self.db))
        first = db.upsert_paper(title="论文一", authors="王林; 张三")
        second = db.upsert_paper(title="论文二", authors="Pat Yu; Wang, Lin")
        third = db.upsert_paper(title="第三项", authors="Li Wang; He Zhang")
        w = MainWindow(db, db.db_path)
        self.addCleanup(w.deleteLater)
        self.addCleanup(w.close)
        w.show()
        self.app.processEvents()
        table, model = w.paper_table_view, w.paper_model
        indices = [model.fields.index(k) for k in ("author_rank", "corresponding")]
        self.assertTrue(all(table.isColumnHidden(i) for i in indices))
        w.search_edit.setText("论文")

        def configure(dlg):
            self.assertEqual({row["id"] for row in dlg.rows}, {first, second, third})
            dlg.scope.setCurrentIndex(1)
            self.assertEqual({row["id"] for row in dlg.rows}, {first, second})
            dlg.names.setText(self.profile.names)
            dlg.names.editingFinished.emit()
            dlg.table.selectRow(next(i for i, row in enumerate(dlg.rows) if row["id"] == second))
            dlg.contact.setCurrentIndex(1)
            dlg.accept()
            return dlg.result()

        with patch.object(AuthorshipDialog, "exec", configure):
            w._authorship()
        self.assertTrue(all(not table.isColumnHidden(i) for i in indices))
        header = table.horizontalHeader()
        start = header.visualIndex(model.fields.index("authors"))
        self.assertEqual([header.visualIndex(i) for i in indices], [start + 1, start + 2])
        table.selectRow(0)
        scopes = []

        def open_scope(dlg):
            self.assertEqual({row["id"] for row in dlg.rows}, {first, second, third})
            dlg.scope.setCurrentIndex(2)
            scopes.append([r["id"] for r in dlg.rows])

        with patch.object(AuthorshipDialog, "exec", open_scope):
            w._authorship()
            self.assertEqual(scopes, [[model._data[0]["id"]]])
        w._reset_filters()
        for status, record in (("第一作者", first), ("通讯作者", second)):
            w.state_filter.setCurrentText(status)
            self.assertEqual([r["id"] for r in model._data], [record])
        self.assertEqual([model.index(0, i).data() for i in indices], ["2", "是"])
        other = Database(str(self.root / "b.db"))
        other.upsert_paper(title="论文一", authors="王林; 张三")
        other.upsert_paper(title="论文二", authors="Pat Yu; Wang, Lin")
        w.tab_widget.setCurrentIndex(1)
        w._switch_database(other.db_path)
        self.assertEqual(w.db_path, other.db_path)
        self.assertFalse(model.authorship.get(second, (None, ""))[1])

        def from_other_tab(dlg):
            self.assertEqual(dlg.scope.count(), 1)
            self.assertEqual(len(dlg.rows), 2)

        with patch.object(AuthorshipDialog, "exec", from_other_tab):
            w._authorship()
        w.tab_widget.setCurrentIndex(0)
        self.assertEqual(model.authorship[second], (2, ""))
        w.state_filter.setCurrentText("通讯作者")
        self.assertEqual(model.rowCount(), 0)
        self.warning.assert_not_called()
