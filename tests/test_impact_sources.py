"""Offline contract tests for JCR, SQLite reference files and their independent caches."""
import json
import os
import sqlite3
import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QThreadPool
from PySide6.QtWidgets import QApplication, QDialog

from core import i18n
from core.impact_update import (
    JCR,
    REFERENCE,
    Catalog,
    YearRequired,
    proposed,
    read_catalog,
)
from core.jcr import JcrLookupError, journal_names, lookup
from core.paper_kind import impact_tooltip
from ui.impact_update import ImpactDialog
from ui.jcr import JcrDialog


def _hit(name="Nature", year=2024, value="2.4"):
    return {"name": name, "journalCitationReports": [{"year": year}],
            "metrics": {"impactMetrics": {"jif": value, "jci": "93.8", "jif5Years": "40"}}}


class ImpactSourceTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=str(self.root / "config")))
        self.row = {"venue": "Nature", "publication_type": "journal", "impact_factor": None,
                    "impact_factor_year": None, "authors": "Private", "title": "Private"}
        self.enterContext(patch("core.proxy.get_proxies", return_value={}))
        self.session = self.enterContext(patch("core.jcr.requests.Session")).return_value.__enter__.return_value
        self.response = self.session.get.return_value.__enter__.return_value
        self.response.status_code = 200

    def _lookup(self, *hits):
        self.response.iter_content.return_value = [json.dumps({"hits": hits}).encode()]
        return lookup(["Nature"], 2024, "test-key", Event(), lambda n: None)

    def test_jcr_contract_limits_fields_and_rejects_wrong_year_or_conflicts(self):
        names = journal_names([self.row, dict(self.row, venue="NATURE"), dict(self.row, venue="IEEE TIFS"),
                               dict(self.row, venue="Other", publication_type="conference"),
                               dict(self.row, venue="Unknown", publication_type="")])
        self.assertEqual(names, ["Nature", "IEEE Transactions on Information Forensics and Security"])
        self.assertEqual(self._lookup(_hit("Nature Medicine"), _hit("NATURE")), {"nature": 2.4})
        self.session.get.assert_called_once_with(
            "https://api.clarivate.com/apis/wos-journals/v1/journals",
            params={"q": "Nature", "jcrYear": 2024, "jif": "gte:0.0", "limit": 50},
            headers={"X-ApiKey": "test-key"}, allow_redirects=False, timeout=(5, 12), stream=True, proxies={})
        for hits in ([_hit("Nature Medicine")], [_hit(year=2023)], [_hit(), _hit(value="3.4")],
                     [_hit(value=None)], [_hit(value="<0.1")], [_hit(value="NaN")]):
            with self.subTest(hits=hits):
                self.assertFalse(self._lookup(*hits))

    def test_failed_or_cancelled_requests_do_not_expose_credentials_or_update_cache(self):
        cached = Catalog(2023, {"nature": 1.0}, JCR)
        cached.save()
        stop = Event()
        stop.set()
        self.assertFalse(lookup(["Nature"], 2024, "test-key", stop, MagicMock()))
        self.session.get.assert_not_called()
        for status in (301, 403, 429, 500):
            self.response.status_code = status
            with self.assertRaises(JcrLookupError) as error:
                self._lookup()
            self.assertNotIn("test-key", str(error.exception))
        self.session.get.side_effect = OSError("test-key")
        with self.assertRaises(JcrLookupError) as error:
            self._lookup()
        self.assertNotIn("test-key", str(error.exception))
        self.assertEqual(Catalog.load(JCR), cached)

    def test_reference_requires_year_and_cannot_overwrite_annual_or_existing_values(self):
        p = self.root / "示例 ?#impact_factor.sqlite3"
        with closing(sqlite3.connect(p)) as conn:
            conn.execute("CREATE TABLE factor(journal TEXT PRIMARY KEY, factor REAL, issn TEXT, jcr TEXT)")
            conn.executemany("INSERT INTO factor VALUES (?, ?, '-', 'Q1')",
                             [("Nature", 2.4), ("IEEE TIFS", 3), ("TIFS", 4), ("Other", -1)])
            conn.commit()
        before = p.read_bytes()
        with self.assertRaises(YearRequired):
            read_catalog(p)
        reference = read_catalog(p, 2024)
        self.assertEqual(before, p.read_bytes())
        self.assertEqual(reference, Catalog(2024, {"nature": 2.4}, REFERENCE))
        self.assertEqual(proposed(self.row, reference), (2.4, 2024, REFERENCE))
        self.assertIsNone(proposed(dict(self.row, impact_factor=1.0), reference, True))
        annual = Catalog(2023, {"nature": 1.0})
        annual.save()
        reference.save()
        self.assertEqual(Catalog.load(), annual)
        self.assertEqual(Catalog.load(REFERENCE), reference)
        with closing(sqlite3.connect(p)) as conn:
            conn.execute("ALTER TABLE factor RENAME TO hidden")
            conn.execute("CREATE VIEW factor AS SELECT * FROM hidden")
        with self.assertRaises(ValueError):
            read_catalog(p, 2024)

    def test_async_preview_reopens_offline_and_caches_by_source(self):
        self.addCleanup(i18n.set_language, i18n.language())
        i18n.set_language("en")
        self.response.iter_content.return_value = [json.dumps({"hits": [_hit()]}).encode()]
        dialog = JcrDialog(None, ["Nature"])
        self.addCleanup(dialog.deleteLater)
        dialog.year.setValue(2024)
        dialog.key.setText("test-key")
        dialog.submit.click()
        self.assertTrue(QThreadPool.globalInstance().waitForDone(3000))
        self.app.processEvents()
        self.assertEqual(dialog.result(), QDialog.Accepted)
        self.assertEqual(dialog.values, {"nature": 2.4})
        self.assertFalse(dialog.key.text())
        previous = Catalog(2024, {"elsewhere": 1.2, "nature": 1.0}, JCR)
        previous.save()
        annual = Catalog(2023, {"nature": 9.8})
        annual.save()
        batch = SimpleNamespace(papers=[self.row])
        main = ImpactDialog(None, batch, "Selected (1)")
        self.addCleanup(main.deleteLater)
        with patch("ui.impact_update.JcrDialog", return_value=dialog), patch.object(dialog, "exec", return_value=1):
            main._query()
        saved = Catalog.load(JCR)
        self.assertEqual(saved, Catalog(2024, {"nature": 2.4, "elsewhere": 1.2}, JCR))
        self.assertEqual(Catalog.load(), annual)
        self.assertFalse(any(b"test-key" in p.read_bytes() for p in self.root.rglob("*.json")))
        reopened = ImpactDialog(None, batch, "Selected (1)")
        self.addCleanup(reopened.deleteLater)
        self.assertEqual(reopened.source.currentData(), saved)
        self.assertEqual(reopened.count, 1)
        self.assertIn("Update", reopened.submit.text())
        self.session.get.assert_called_once()
        self.assertEqual(proposed(self.row, saved), (2.4, 2024, JCR))
        reference = dict(self.row, impact_factor=2.4, impact_factor_year=2024, impact_factor_source=REFERENCE)
        self.assertIsNone(proposed(reference, saved))
        self.assertEqual(proposed(reference, saved, True), (2.4, 2024, JCR))
        self.assertIn("third-party", impact_tooltip(dict(self.row, impact_factor=2.4, impact_factor_source=REFERENCE)))
