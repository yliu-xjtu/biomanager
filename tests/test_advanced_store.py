"""Exercise real SQLite transactions and restores in disposable library folders."""
import json
import os
import sqlite3
import unittest
from concurrent.futures import ThreadPoolExecutor
from copy import deepcopy
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
from unittest.mock import patch

from core.i18n import language, set_language
from core.sync_paths import PREFIX
from db.advanced import AdvancedStore
from db.backup import reset_database, restore_backup, save_backup
from db.database import Database
from db.projects import Project, ProjectStore, Task

FAVORITES = "favorites.json"
DIRECTIONS = "research_directions.json"
IDEAS = "research_ideas.json"


class AdvancedStoreTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.config = self.root / "settings"
        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=str(self.config)))
        self.folder = self.root / "本机 #1"
        self.folder.mkdir()
        self.path = self.folder / "资料.db"
        self.db = Database(str(self.path))
        self.before = self.path.read_bytes()
        self.store = AdvancedStore(self.db)
        self.empty = {"format": "BioManager/advanced/1", FAVORITES: {}, DIRECTIONS: {"directions": []}, IDEAS: {"ideas": []}}
        self.data = self.content(self.folder)

    @staticmethod
    def content(folder):
        source = str(folder / "素材" / "a #1.txt")
        return {
            "format": "BioManager/advanced/1",
            FAVORITES: {
                "folders": [{"id": "a", "name": "库", "path": str(folder), "group": ""}],
                "files": [{"id": "b", "name": "材料", "path": source, "group": "常用"}],
            },
            DIRECTIONS: {"directions": [{"id": "1", "name": "方向", "students": [
                {"id": "s", "name": "A", "goal": "调研", "progress": "", "degree": "phd"}
            ]}]},
            IDEAS: {"ideas": [{
                "id": "x", "title": "Idea", "note": "A's note\n第二行", "stage": "待验证", "analysis": "",
                "sources": [source, "https://example.org/a#name", r"D:\Other\report.pdf"],
            }]},
        }

    def test_reads_and_invalid_edits_do_not_initialize_or_read_machine_settings(self):
        self.config.mkdir()
        local = self.config / FAVORITES
        local.write_text("unrelated local data", encoding="utf-8")
        self.assertFalse(self.store.initialized())
        result = self.store.snapshot()
        self.assertEqual(result, self.empty)
        result[IDEAS]["ideas"].append({})
        self.assertEqual(self.store.snapshot(), self.empty)
        self.store.save(FAVORITES, {}, expected={})
        for name, data in [(FAVORITES, {"token": "private"}), (DIRECTIONS, {"directions": [{}]}),
                           (IDEAS, {"ideas": [None]}), ("preferences.json", {}), ("format", "other")]:
            with self.subTest(name=name), self.assertRaises(ValueError):
                self.store.save(name, data, expected=self.empty.get(name))
        with self.assertRaises(ValueError):
            self.store.replace({**self.data, "format": "future"}, expected=self.empty)
        self.assertEqual(self.path.read_bytes(), self.before)
        self.assertEqual(local.read_text(encoding="utf-8"), "unrelated local data")
        self.assertEqual(list(self.folder.iterdir()), [self.path])

    def test_each_save_compares_one_section_inside_transaction(self):
        peer = AdvancedStore(Database(str(self.path)))
        self.store.save(DIRECTIONS, self.data[DIRECTIONS], expected=self.empty[DIRECTIONS])
        peer.save(IDEAS, self.data[IDEAS], expected=self.empty[IDEAS])
        self.store.save(FAVORITES, self.data[FAVORITES], expected={})
        self.assertEqual(peer.snapshot(), self.data)
        with self.assertRaises(ValueError):
            peer.save(DIRECTIONS, self.empty[DIRECTIONS], expected=self.empty[DIRECTIONS])
        with patch("db.advanced.safety_backup") as backup, self.assertRaises(ValueError):
            self.store.replace(self.empty, expected=self.empty)
        backup.assert_not_called()
        self.assertEqual(self.store.snapshot(), self.data)
        self.assertFalse(self.config.exists())
        self.assertEqual(list(self.folder.iterdir()), [self.path])

    def test_concurrent_first_edits_to_same_section_have_one_winner(self):
        ready = Barrier(2)
        stores = [self.store, AdvancedStore(Database(str(self.path)))]

        def save(i):
            changed = deepcopy(self.data[DIRECTIONS])
            changed["directions"][0]["name"] = str(i)
            ready.wait(timeout=5)
            try:
                stores[i].save(DIRECTIONS, changed, expected=self.empty[DIRECTIONS])
            except ValueError:
                return None
            return changed

        with ThreadPoolExecutor(max_workers=2) as pool:
            winners = [result for result in pool.map(save, range(2)) if result]
        self.assertEqual(winners, [self.store.snapshot()[DIRECTIONS]])

    def test_unrelated_edit_does_not_turn_an_external_link_into_a_relative_link(self):
        # The destination happens to be the parent of a previously external file.
        external = self.content(self.root)[FAVORITES]
        self.store.save(FAVORITES, external, expected={})
        second = self.root / "second.db"
        save_backup(self.db, second)
        other = AdvancedStore(Database(str(second)))
        other.save(DIRECTIONS, self.data[DIRECTIONS], expected=self.empty[DIRECTIONS])
        third = self.folder / "third.db"
        save_backup(other.db, third)
        self.assertEqual(AdvancedStore(Database(str(third))).snapshot()[FAVORITES], external)

    def test_whole_restore_is_backed_up_and_preserves_projects_and_papers(self):
        paper = self.db.upsert_paper(title="论文")
        projects = ProjectStore(self.db)
        p = projects.save_project(Project(name="Project", tag="项目"))
        t = projects.save_task(Task(project_id=p.id, title="Review"))
        backup = self.store.replace(self.data, expected=self.empty)
        self.assertEqual(backup.parent, self.folder)
        previous = Database(str(backup))
        self.assertFalse(AdvancedStore(previous).initialized())
        self.assertEqual(previous.get_paper_by_id(paper)["title"], "论文")
        self.assertEqual(ProjectStore(previous).snapshot(), ([p], [t]))
        undo = self.store.replace(self.empty, expected=self.data)
        self.assertEqual(AdvancedStore(Database(str(undo))).snapshot(), self.data)
        self.assertTrue(AdvancedStore(self.db).initialized())
        self.assertEqual(self.store.snapshot(), self.empty)
        self.assertEqual(ProjectStore(self.db).snapshot(), ([p], [t]))
        self.assertEqual(self.db.get_paper_by_id(paper)["title"], "论文")

    def test_closed_library_and_sql_backup_rebase_only_library_links(self):
        source = Path(self.data[FAVORITES]["files"][0]["path"])
        source.parent.mkdir()
        source.write_text("private linked file body", encoding="utf-8")
        self.store.replace(self.data, expected=self.empty)
        with self.db.connection() as conn:
            raw = conn.execute("SELECT payload FROM advanced_data").fetchone()[0]
        self.assertNotIn("private linked file body", raw)
        self.assertNotIn(str(self.folder), raw)
        self.assertEqual(json.loads(raw)[FAVORITES]["files"][0]["path"], PREFIX + "素材/a #1.txt")
        self.assertEqual(self.store.snapshot(), self.content(self.folder))
        for suffix in (".sql", ".db"):
            with self.subTest(suffix=suffix):
                backup = self.root / ("backup" + suffix)
                save_backup(self.db, backup)
                folder = self.root / ("异机" + suffix)
                folder.mkdir()
                other = Database(str(folder / "library.db"))
                stale = AdvancedStore(other)
                restore_backup(other, backup)
                self.assertEqual(AdvancedStore(other).snapshot(), self.content(folder))
                self.assertFalse((folder / "素材").exists())
                with self.assertRaises(ValueError):
                    stale.snapshot()
        clone = self.root / "copied.db"
        clone.write_bytes(self.path.read_bytes())
        self.assertEqual(AdvancedStore(Database(str(clone))).snapshot(), self.content(self.root))

    def test_invalid_incoming_advanced_data_cannot_replace_healthy_database(self):
        local = self.db.upsert_paper(title="保留本地")
        source = Database(str(self.root / "incoming.db"))
        AdvancedStore(source).replace(self.data, expected=self.empty)
        original = Path(source.db_path)
        with source.connection() as conn:
            good = conn.execute("SELECT payload FROM advanced_data").fetchone()[0]
        duplicate = '{"format":"future",' + good[1:]
        traversal = good.replace(PREFIX, PREFIX + "../outside/")
        for payload in ("{", "{}", duplicate, traversal):
            with self.subTest(payload=payload):
                with source.connection() as conn:
                    conn.execute("UPDATE advanced_data SET payload = ?", (payload,))
                with self.assertRaises(ValueError):
                    restore_backup(self.db, original)
                with self.assertRaises(ValueError):
                    AdvancedStore(source).save(FAVORITES, self.data[FAVORITES], expected={})
                with source.connection() as conn:
                    self.assertEqual(conn.execute("SELECT payload FROM advanced_data").fetchone()[0], payload)
        self.assertEqual(self.db.get_paper_by_id(local)["title"], "保留本地")
        self.assertFalse(self.store.initialized())
        self.assertEqual(list(self.folder.iterdir()), [self.path])

    def test_restore_validates_path_collisions_in_destination_not_staging_directory(self):
        source = Database(str(self.root / "incoming.db"))
        AdvancedStore(source).replace(self.content(self.root), expected=self.empty)
        with source.connection() as conn:
            raw = json.loads(conn.execute("SELECT payload FROM advanced_data").fetchone()[0])
            raw[FAVORITES]["files"].append(dict(self.data[FAVORITES]["files"][0], id="other"))
            conn.execute("UPDATE advanced_data SET payload = ?", (json.dumps(raw),))
        self.assertEqual(len(AdvancedStore(source).snapshot()[FAVORITES]["files"]), 2)
        with self.assertRaises(ValueError):
            restore_backup(self.db, source.db_path)
        self.assertEqual(self.path.read_bytes(), self.before)

    def test_replacement_switch_and_reset_invalidate_prior_store(self):
        other = Database(str(self.root / "other.db"))
        self.db.db_path = other.db_path
        with self.assertRaises(ValueError):
            self.store.save(FAVORITES, self.data[FAVORITES], expected={})
        self.db.db_path = str(self.path)
        Path(other.db_path).replace(self.path)
        with self.assertRaises(ValueError):
            self.store.replace(self.data, expected=self.empty)
        old = AdvancedStore(self.db)
        reset_database(self.db)
        with self.assertRaises(ValueError):
            old.save(IDEAS, self.data[IDEAS], expected=self.empty[IDEAS])
        self.assertFalse(AdvancedStore(self.db).initialized())

    def test_backup_or_insert_failure_rolls_back_and_translates_errors(self):
        self.addCleanup(set_language, language())
        set_language("en")
        with patch("db.advanced.safety_backup", side_effect=OSError("disk full")), self.assertRaisesRegex(OSError, "space"):
            self.store.replace(self.data, expected=self.empty)
        self.assertFalse(self.store.initialized())
        native = self.db.get_connection

        def fail_insert():
            conn = native()
            conn.set_authorizer(lambda op, obj, *_: sqlite3.SQLITE_DENY
                                if op == sqlite3.SQLITE_INSERT and obj == "advanced_data" else sqlite3.SQLITE_OK)
            return conn

        with patch.object(self.db, "get_connection", fail_insert), self.assertRaises(OSError):
            self.store.save(IDEAS, self.data[IDEAS], expected=self.empty[IDEAS])
        self.assertFalse(self.store.initialized())
        self.assertEqual(self.path.read_bytes(), self.before)

    def test_unknown_schema_and_custom_references_are_left_untouched(self):
        with self.db.connection() as conn:
            conn.execute("CREATE TABLE advanced_data (secret TEXT)")
            conn.execute("INSERT INTO advanced_data VALUES ('unchanged')")
        with self.assertRaises(ValueError):
            AdvancedStore(self.db).save(FAVORITES, self.data[FAVORITES], expected={})
        with self.db.connection() as conn:
            self.assertEqual(conn.execute("SELECT secret FROM advanced_data").fetchone(), ("unchanged",))
            conn.execute("DROP TABLE advanced_data")
            conn.execute("CREATE TABLE linked (ref INTEGER REFERENCES advanced_data(id) ON UPDATE CASCADE)")
        with self.assertRaises(ValueError):
            AdvancedStore(self.db).replace(self.data, expected=self.empty)
        self.assertEqual(list(self.folder.iterdir()), [self.path])
