"""文献库在 Windows、macOS 和区分 Unicode 拼写的文件系统之间迁移。"""

import os
import tempfile
import unittest
from pathlib import Path
from unicodedata import normalize

import fitz

from core.attachments import apply_relink, find_missing, prepare_relink
from core.paths import attachment_path
from core.scanner import (
    compute_sha256,
    copy_dropped_pdf,
    import_paper,
    is_path_excluded,
    library_path,
    registered_paths,
)
from db.database import Database
from ui.add_paper_dialog import DownloadThread


class LibraryPathTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name) / "文献库"
        self.root.mkdir()
        self.db = Database(str(self.root / "library.db"))

    def link(self, name, digest="old"):
        paper = self.db.upsert_paper(title="原始论文")
        fid = self.db.upsert_pdf_file(name, digest, 10, 1, "success")
        self.db.link_paper_pdf(paper, fid)
        return paper

    def test_same_pdf_reuses_old_separator_and_unicode_spelling(self):
        stored = r"综述\Énergie\Café.pdf"
        actual = self.root / normalize("NFD", "综述/Énergie/Café.pdf")
        actual.parent.mkdir(parents=True)
        actual.write_bytes(b"existing")
        self.link(stored, compute_sha256(actual))
        name = library_path(actual, self.root, registered_paths(self.db))
        self.assertEqual(name, stored)
        self.assertIsNone(import_paper(self.db, actual, name))
        self.assertTrue(attachment_path(self.root, stored).samefile(actual))
        self.assertFalse(find_missing(self.db))
        self.assertTrue(is_path_excluded(actual, self.root, [r"综述\Énergie"]))
        with self.db.connection() as conn:
            self.assertEqual(conn.execute("SELECT path FROM pdf_files").fetchall(), [(stored,)])

    def test_separate_unicode_names_including_hardlinks_stay_distinct(self):
        old = self.root / "Café.pdf"
        new = self.root / normalize("NFD", old.name)
        old.write_bytes(b"first")
        if new.exists():
            self.skipTest("本地文件系统将两种拼写识别为同一个文件")
        new.write_bytes(b"second")
        self.link(old.name, compute_sha256(old))
        registry = registered_paths(self.db)
        self.assertEqual(library_path(new, self.root, registry), new.name)
        new.unlink()
        os.link(old, new)
        self.assertEqual(library_path(new, self.root, registry), new.name)

    def test_missing_attachments_are_reserved_for_drop_download_and_rename(self):
        old = "示例-Café.pdf"
        incoming = self.root.parent / normalize("NFD", old)
        incoming.write_bytes(b"external")
        self.db.upsert_patent(title="原始证书", file_path=old)
        self.link("示例-Café_1.pdf")
        path = copy_dropped_pdf(incoming, self.root, self.db)
        self.assertEqual(Path(path).name, f"{incoming.stem}_2.pdf")
        self.assertEqual(library_path(self.root / incoming.name, self.root, registered_paths(self.db)), old)
        worker = DownloadThread("", "", str(self.root), incoming.name, db=self.db)
        download = Path(worker._save_download(b"downloaded"))
        self.assertEqual(download.name, f"{incoming.stem}_3.pdf")
        self.assertEqual(download.read_bytes(), b"downloaded")
        self.assertFalse((self.root / old).exists())
        self.assertEqual(len(find_missing(self.db)), 2)

    def test_foreign_absolute_path_requires_relink_even_if_same_name_exists(self):
        old = "/Users/old/books/a.pdf" if os.name == "nt" else r"D:\books\a.pdf"
        actual = self.root / "a.pdf"
        with fitz.open() as doc:
            doc.new_page()
            actual.write_bytes(doc.tobytes())
        if os.name != "nt":
            (self.root / old).write_bytes(b"other")
        self.link(old, compute_sha256(actual))
        self.assertIsNone(attachment_path(self.root, old))
        if os.name != "nt":
            literal = library_path(self.root / old, self.root, registered_paths(self.db))
            self.assertNotEqual(literal, old)
            self.assertEqual(attachment_path(self.root, literal).read_bytes(), b"other")
        item, = find_missing(self.db)
        self.assertIn("重新定位", item.reason)
        plan = prepare_relink(self.db, item, actual)
        apply_relink(self.db, plan)
        self.assertEqual(self.db.get_all_papers()[0]["file_path"], actual.name)

    @unittest.skipIf(os.name == "nt", "Windows 创建目录符号链接需额外权限")
    def test_drop_into_symlinked_library_preserves_relative_paths(self):
        alias = self.root.parent / "alias"
        alias.symlink_to(self.root, target_is_directory=True)
        inside = self.root / "one.pdf"
        inside.write_bytes(b"first")
        self.assertEqual(library_path(inside.resolve(), alias), "one.pdf")
        dropped = self.root.parent / "copy.pdf"
        dropped.write_bytes(inside.read_bytes())
        self.link("one.pdf", compute_sha256(inside))
        for source in (inside, dropped):
            saved = copy_dropped_pdf(source, alias, self.db)
            self.assertEqual(library_path(saved, alias), "one.pdf")
        new = self.root.parent / "fresh.pdf"
        new.write_bytes(b"second")
        saved = copy_dropped_pdf(new, alias, self.db)
        self.assertEqual(library_path(saved, alias), "fresh.pdf")
        self.assertEqual((self.root / "fresh.pdf").read_bytes(), b"second")
