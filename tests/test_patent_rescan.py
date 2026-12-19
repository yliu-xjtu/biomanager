"""已登记的证书不重写，异名同号不自动创建第二条记录。"""
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtWidgets import QApplication, QMessageBox

from db.database import Database
from ui.main_window import MainWindow


ZL = "ZL202010000001.X"
CN = "CN100000001B"


class PatentRescanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "library"
        self.root.mkdir()
        self.db = Database(str(self.root / "library.db"))
        self.window = MainWindow(self.db, self.db.db_path)
        self.addCleanup(self.window.deleteLater)
        self.addCleanup(self.window.close)
        self.window.tab_widget.setCurrentIndex(1)
        self.info = self.start(patch.object(QMessageBox, "information"))
        self.warning = self.start(patch.object(QMessageBox, "warning"))
        self.start(patch("core.scanner.get_excluded_folders", return_value=[]))
        self.read = self.start(patch("core.extractor.extract_certificate_info", return_value={
            "type": "patent", "data": {"title": "新识别结果", "patent_number": ZL, "grant_number": CN},
        }))

    def start(self, patcher):
        self.addCleanup(patcher.stop)
        return patcher.start()

    def drop(self, window, files):
        window._process_dropped_files(files)
        self.assertTrue(window.scan_thread.wait(5000))
        QApplication.processEvents()
        self.assertIsNone(window.scan_thread)

    def refresh(self):
        self.window._refresh_database()
        self.assertTrue(self.window.scan_thread.wait(5000))
        self.app.processEvents()
        self.assertIsNone(self.window.scan_thread)

    def test_refresh_and_drop_same_incomplete_record_explain_how_to_review(self):
        path = self.root / "专利.pdf"
        path.write_bytes(b"existing")
        self.db.upsert_patent(title="保留", file_path=path.name, patent_number=" ", grant_number=CN)
        original = self.db.get_all_patents()
        self.refresh()
        self.drop(self.window, [str(path)])
        self.assertEqual(self.info.call_count, 2)
        for call in self.info.call_args_list:
            self.assertIn("专利详情 → 补识专利号", call.args[2])
            self.assertIn(path.name, call.args[2])
        self.read.assert_not_called()
        self.assertEqual(self.db.get_all_patents(), original)

    def test_existing_software_and_numbered_patent_need_no_prompt(self):
        for name in ("软件.pdf", "专利.pdf"):
            (self.root / name).write_bytes(b"existing")
        self.db.upsert_patent(title="已有", patent_number=ZL, file_path="专利.pdf")
        self.db.upsert_software(title="已有", file_path="软件.pdf")
        self.refresh()
        self.read.assert_not_called()
        self.info.assert_not_called()
        self.warning.assert_not_called()

    def test_rescan_renamed_copy_protects_original_record_and_both_files(self):
        path = self.root / "专利.pdf"
        copy = self.root / "专利-新版.pdf"
        path.write_bytes(b"original")
        copy.write_bytes(b"another scan")
        self.db.upsert_patent(title="手工编写", patent_number="ｚｌ 2020 1 0000001x", file_path=path.name)
        original = self.db.get_all_patents()
        self.refresh()
        self.assertIn(ZL, self.warning.call_args.args[2])
        self.assertIn("核对", self.warning.call_args.args[2])
        self.assertEqual(self.db.get_all_patents(), original)
        self.assertEqual(path.read_bytes(), b"original")
        self.assertEqual(copy.read_bytes(), b"another scan")

    def test_duplicate_grant_blocks_external_drop_before_copy(self):
        self.db.upsert_patent(title="旧记录", grant_number="cn 100000001 Ｂ")
        incoming = self.root.parent / "new.pdf"
        incoming.write_bytes(b"new")
        self.drop(self.window, [str(incoming)])
        self.assertIn(CN, self.warning.call_args.args[2])
        self.assertFalse((self.root / incoming.name).exists())
        self.assertEqual(incoming.read_bytes(), b"new")
        old, = self.db.get_all_patents()
        self.assertIsNone(old["patent_number"])

    def test_external_drop_reads_once_and_detects_change_during_recognition(self):
        incoming = self.root.parent / "new.pdf"
        incoming.write_bytes(b"new")

        def replace(path):
            Path(path).write_bytes(b"replacement")
            return self.read.return_value

        self.read.side_effect = replace
        self.drop(self.window, [str(incoming)])
        self.assertIn("变更", self.warning.call_args.args[2])
        self.assertFalse((self.root / incoming.name).exists())
        self.assertFalse(self.db.get_all_patents())
        self.read.side_effect = None
        self.read.reset_mock()
        self.drop(self.window, [str(incoming), str(incoming)])
        self.read.assert_called_once()
        self.assertEqual((self.root / incoming.name).read_bytes(), b"replacement")
        self.assertEqual([r["patent_number"] for r in self.db.get_all_patents()], [ZL])

    def test_parallel_import_checks_numbers_under_write_lock(self):
        def insert(index):
            return self.db.import_patent(title=str(index), patent_number=ZL)[1]

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(insert, [1, 2]), [None, ZL])
        self.assertEqual(len(self.db.get_all_patents()), 1)

    def test_short_or_empty_identifiers_and_manual_entries_are_not_merged(self):
        self.db.upsert_patent(title="手工", patent_number=ZL)
        self.db.upsert_patent(title="手工", patent_number=ZL)
        for number in ("", "ZL123"):
            for _ in range(2):
                _, conflict = self.db.import_patent(title="同名", patent_number=number, grant_number="CN123")
                self.assertIsNone(conflict)
        self.assertEqual(len(self.db.get_all_patents()), 6)
