"""Path mapping is purely lexical and must work without mounted shares or files."""
import unittest
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path, PurePosixPath, PureWindowsPath
from unittest.mock import patch

from core.sync_paths import PREFIX, decode_paths, encode_paths
from db.projects import Project, Task


class SyncPathTests(unittest.TestCase):
    def test_snapshot_move_and_reverse_without_file_access(self):
        first = PurePosixPath("/Users/甲/Cloud")
        second = PureWindowsPath("D:/Shared")
        data = {
            "format": "BioManager/advanced/1",
            "favorites.json": {
                "folders": [{"path": "/Users/甲/Cloud"}, {"path": "/Users/甲/Cloud/科研"}],
                "files": [{"path": "/Users/甲/Cloud/资料/100% #1.pdf", "name": "/Users/甲/Cloud/name"}],
            },
            "research_ideas.json": {"ideas": [{
                "note": "/Users/甲/Cloud/a",
                "sources": ["/Users/甲/Cloud/a", "https://example.org/a%20b", "/Users/甲/Cloud-old/a"],
            }]},
            "research_directions.json": {"directions": [{"path": "/Users/甲/Cloud/work"}]},
        }
        original = deepcopy(data)
        with patch.object(Path, "resolve", side_effect=AssertionError), \
                patch.object(Path, "stat", side_effect=AssertionError), \
                patch.object(Path, "open", side_effect=AssertionError):
            encoded = encode_paths(data, first)
            moved = decode_paths(encoded, second)
            self.assertEqual(encode_paths(moved, second), encoded)
            self.assertEqual(decode_paths(encoded, first), data)
        self.assertEqual(data, original)
        self.assertEqual(encoded["favorites.json"]["folders"], [
            {"path": "biomanager-sync:/"}, {"path": "biomanager-sync:/科研"},
        ])
        self.assertEqual(moved["favorites.json"]["folders"], [
            {"path": r"D:\Shared"}, {"path": r"D:\Shared\科研"},
        ])
        self.assertEqual(moved["favorites.json"]["files"][0], {
            "path": r"D:\Shared\资料\100% #1.pdf", "name": "/Users/甲/Cloud/name",
        })
        self.assertEqual(moved["research_ideas.json"]["ideas"][0], {
            "note": "/Users/甲/Cloud/a",
            "sources": [r"D:\Shared\a", "https://example.org/a%20b", "/Users/甲/Cloud-old/a"],
        })
        moved["research_directions.json"]["directions"][0]["path"] = "changed"
        self.assertEqual(encoded["research_directions.json"], original["research_directions.json"])
        self.assertEqual(data, original)

    def test_windows_projects_to_mac_preserve_task_notes_and_other_volumes(self):
        projects = [asdict(Project(name="研究", folder=path, notes=r"C:\DB\notes")) for path in
                    (r"c:\db\Project A", "C:/DB/数据", r"C:\DB2\outside", r"E:\DB\another", "")]
        data = {"projects": projects, "tasks": [asdict(Task(title=r"C:\DB\hello", notes=PREFIX + "../test"))]}
        encoded = encode_paths(data, "C:/DB/")
        self.assertEqual([row["folder"] for row in encoded["projects"]], [
            PREFIX + "Project A", PREFIX + "数据", r"C:\DB2\outside", r"E:\DB\another", "",
        ])
        moved = decode_paths(encoded, "/Users/乙/iCloud/库")
        self.assertEqual(moved["projects"][0]["folder"], "/Users/乙/iCloud/库/Project A")
        self.assertEqual(moved["projects"][1]["notes"], r"C:\DB\notes")
        self.assertEqual(moved["tasks"], data["tasks"])

    def test_individual_tables_literal_percent_and_repeated_conversion(self):
        data = {"ideas": [{"sources": ("/lib/a%20b", "/lib/test#file", "http://example.org/")}]}
        encoded = encode_paths(data, "/lib")
        self.assertEqual(encoded["ideas"][0]["sources"][0], PREFIX + "a%20b")
        self.assertEqual(encode_paths(encoded, "/else"), encoded)
        self.assertEqual(decode_paths(decode_paths(encoded, "/lib"), "/else"), data)
        self.assertEqual(decode_paths({"files": [{"path": PREFIX + ".hidden"}]}, "/else"),
                         {"files": [{"path": "/else/.hidden"}]})

    def test_unrelated_paths_and_urls_are_never_mapped(self):
        values = [r"\\server\folder", "//server/folder", "/tmp/example", "/LIB/case", "relative/a",
                  "file:///lib/path", "https://example.org/biomanager-sync:/a", r"C:\lib\other",
                  "/lib/../outside", "/lib/sub/../../outside", r"/lib/sub\..\outside"]
        data = {"ideas": [{"sources": values}]}
        self.assertEqual(encode_paths(data, "/lib"), data)
        self.assertEqual(decode_paths(data, "/other"), data)

    def test_reject_unsafe_markers_before_any_remapping_of_original_data(self):
        for folder in ("/lib", "C:/Users/Public/lib"):
            for bad in ("..", ".", "a/../b", "a/./b", ".. /b", "/etc/passwd", "//server/share",
                        r"\\server\share", "C:/outside", "C:relative", "a/d:drive", r"sub\..\x", "a//b",
                        "a/", "a\0b", "a\nb", "https://host", "%2E%2e/sub", "a%2fb", "%5c", "%252f",
                        "%252e%252E/secret", PREFIX + "repeated"):
                with self.subTest(root=folder, path=bad):
                    data = {"projects": [{"folder": PREFIX + "ok"}, {"folder": PREFIX + bad}]}
                    with self.assertRaises(ValueError):
                        decode_paths(data, folder)
                    self.assertEqual(data["projects"][0]["folder"], PREFIX + "ok")
        for bad in ("NUL", "con.txt", "lpt1/test", "sub/file. ", "bad*name"):
            with self.subTest(path=bad), self.assertRaises(ValueError):
                decode_paths({"folders": [{"path": PREFIX + bad}]}, "D:/lib")

    def test_reject_invalid_directory_and_malformed_fields(self):
        for folder in ("", "relative", "C:relative", "//server/share", r"\\server\share", "/base/../out"):
            with self.subTest(root=folder), self.assertRaises(ValueError):
                encode_paths({}, folder)
        for data in ({"ideas": [{"sources": "not a list"}]}, {"folders": [None]}, {"projects": [{}]},
                     {"projects": [{"folder": 7}]}, {"files": [{"path": "biomanager-sync:invalid"}]}):
            with self.subTest(data=data), self.assertRaises(ValueError):
                decode_paths(data, "/lib")
