"""Edits on a second device must not silently rebase another device's absolute links."""
import json
import os
import unittest
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from core.favorites import Favorites
from core.sync_paths import PREFIX
from db.advanced import AdvancedStore
from db.backup import save_backup
from db.database import Database

FAVORITES = "favorites.json"
IDEAS = "research_ideas.json"


def _entry(key, path):
    return {"id": key, "path": str(path), "name": key, "group": ""}


def _idea(key, *sources):
    return {"id": key, "title": key, "note": "", "stage": "待验证", "analysis": "",
            "sources": list(map(str, sources))}


class LinkPreservationTests(unittest.TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=str(root / "config")))
        self.home = root / "home"
        self.office = root / "office"
        self.home.mkdir()
        self.office.mkdir()
        self.first = AdvancedStore(Database(str(self.home / "main.db")))

    @staticmethod
    def copy(store, path):
        save_backup(store.db, path)
        return AdvancedStore(Database(str(path)))

    def test_reordered_shortcuts_keep_links_but_new_and_relinked_items_are_portable(self):
        folders = [_entry("folder", self.office / "原目录"), _entry("deleted", self.home / "old")]
        files = [_entry("f", self.office / "letter.pdf"), _entry("move", self.office / "draft.pdf"),
                 _entry("local", self.home / "in-library.txt")]
        self.first.save(FAVORITES, {"folders": folders, "files": files}, expected={})
        second = self.copy(self.first, self.office / "main.db")
        previous = second.snapshot()[FAVORITES]
        changed = deepcopy(previous)
        changed["folders"] = [_entry("new", self.office / "new"), dict(folders[0], group="team")]
        changed["files"].reverse()
        changed["files"][1]["path"] = str(self.office / "final.pdf")
        changed["files"][2]["name"] = "Renamed"
        second.save(FAVORITES, changed, expected=previous)
        self.assertEqual(second.snapshot()[FAVORITES], changed)
        result = self.copy(second, self.home / "return.db").snapshot()[FAVORITES]
        self.assertEqual(result["folders"], [_entry("new", self.home / "new"), dict(folders[0], group="team")])
        self.assertEqual(result["files"], [files[2], _entry("move", self.home / "final.pdf"),
                                           dict(files[0], name="Renamed")])

    def test_sources_follow_idea_id_and_path_across_edits_and_reordering(self):
        link = "https://example.org/work"
        path = self.office / "draft.pdf"
        original = [_idea("old", path, link, self.home / "a.txt"), _idea("remove", self.home)]
        self.first.save(IDEAS, {"ideas": original}, expected={"ideas": []})
        second = self.copy(self.first, self.office / "main.db")
        updated = {"ideas": [_idea("new", path),
                             dict(_idea("old", self.office / "a.txt", self.office / "b.txt", link, path),
                                  note="changed")]}
        second.save(IDEAS, updated, expected=second.snapshot()[IDEAS])
        self.assertEqual(second.snapshot()[IDEAS], updated)
        result = self.copy(second, self.home / "return.db").snapshot()[IDEAS]
        self.assertEqual(result["ideas"], [
            _idea("new", self.home / "draft.pdf"),
            dict(_idea("old", self.home / "a.txt", self.home / "b.txt", link, path), note="changed"),
        ])

    def test_note_edit_does_not_collapse_temporarily_identical_sources(self):
        original = _idea("both", self.home / "data", self.office / "data")
        self.first.save(IDEAS, {"ideas": [original]}, expected={"ideas": []})
        second = self.copy(self.first, self.office / "main.db")
        before = second.snapshot()[IDEAS]
        self.assertEqual(before["ideas"][0]["sources"], [str(self.office / "data")] * 2)
        second.save(IDEAS, {"ideas": [dict(before["ideas"][0], note="keep both")]}, expected=before)
        with second.db.connection() as conn:
            payload = json.loads(conn.execute("SELECT payload FROM advanced_data").fetchone()[0])
        self.assertEqual(payload[IDEAS]["ideas"][0]["sources"], [PREFIX + "data", str(self.office / "data")])
        result = self.copy(second, self.home / "return.db").snapshot()[IDEAS]
        self.assertEqual(result["ideas"], [dict(original, note="keep both")])

    def test_two_links_coinciding_on_another_computer_keep_distinct_origins(self):
        folders = [_entry("portable", self.home / "Docs"), _entry("external", self.office / "Docs")]
        self.first.save(FAVORITES, {"folders": folders}, expected={})
        second = self.copy(self.first, self.office / "main.db")
        shortcuts = Favorites("folders", second.db)
        self.assertEqual([e.path for e in shortcuts.entries], [str(self.office / "Docs")] * 2)
        shortcuts.edit("external", name="Renamed", path=shortcuts.entries[1].path, group="")
        second.save(IDEAS, {"ideas": [_idea("a")]}, expected={"ideas": []})
        current = second.snapshot()[FAVORITES]
        with self.assertRaises(ValueError):
            second.save(FAVORITES, {"folders": [*current["folders"], _entry("third", self.office / "Docs")]},
                        expected=current)
        returned = self.copy(second, self.home / "return.db").snapshot()
        self.assertEqual(returned[FAVORITES]["folders"], [folders[0], dict(folders[1], name="Renamed")])
        self.assertEqual(returned[IDEAS]["ideas"], [_idea("a")])

    def test_first_profile_creation_keeps_open_store_usable(self):
        with self.first.db.connection() as conn:
            conn.execute("CREATE TABLE folder_profiles (id TEXT PRIMARY KEY)")
        self.first.save(FAVORITES, {"files": []}, expected={})
        self.assertEqual(self.first.snapshot()[FAVORITES], {"files": []})
