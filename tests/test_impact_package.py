"""Exercise package updates offline, including the same UI entry as single-paper queries."""
import hashlib
import io
import json
import os
import sqlite3
import time
import unittest
from contextlib import closing
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from zipfile import ZIP_DEFLATED, ZipFile

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import QThreadPool
from PySide6.QtWidgets import QApplication

from core.impact_package import fetch_catalog, needs_check
from core.impact_update import HISTORICAL, JCR, PACKAGE, Catalog, proposed
from core.settings import write_preferences
from ui.impact_update import ImpactDialog

FGCS = "Future Generation Computer Systems"
FGCS_INDEXED = FGCS + "-The International Journal of eScience"


def _wheel():
    stream = io.BytesIO()
    with ZipFile(stream, "w", ZIP_DEFLATED) as wheel, TemporaryDirectory() as tmp:
        path = Path(tmp) / "test.db"
        with closing(sqlite3.connect(path)) as conn:
            conn.execute("CREATE TABLE factor(journal TEXT PRIMARY KEY, factor REAL, issn TEXT, jcr TEXT)")
            conn.executemany("INSERT INTO factor VALUES (?, ?, '-', 'Q1')",
                             ((f"Example Journal {i}", 1.1) for i in range(10000)))
            conn.executemany("INSERT INTO factor VALUES (?, ?, '-', 'Q1')",
                             [("IEEE TIFS", 4.2), ("Other", 8.3), ("Other ", 2.7), (FGCS_INDEXED, 5.9)])
            conn.commit()
        wheel.write(path, "impact_factor/data/impact_factor.sqlite3")
        wheel.writestr("impact_factor/data/impact_factor.2025.sqlite3", b"archive")
        wheel.writestr("impact_factor/__init__.py", b"raise AssertionError")
    return stream.getvalue()


def _response(content, status=200):
    response = MagicMock()
    response.__enter__.return_value = response
    response.status_code = status
    response.iter_content.return_value = [content]
    return response


class PackageUpdateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])
        cls.wheel = _wheel()
        cls.digest = hashlib.sha256(cls.wheel).hexdigest()

    def setUp(self):
        self.enterContext(patch.dict(os.environ, BIOMANAGER_DATA_DIR=self.enterContext(TemporaryDirectory())))
        self.session = self.enterContext(patch("core.impact_package.requests.Session")).return_value.__enter__.return_value
        name = "impact_factor-1.1.4-py3-none-any.whl"
        self.url = "https://files.pythonhosted.org/packages/ab/cd/def/" + name
        self.release = {
            "info": {"name": "impact-factor", "version": "1.1.4", "description": "已更新 **2026年数据***"},
            "urls": [{"filename": name, "packagetype": "bdist_wheel", "yanked": False, "size": len(self.wheel),
                      "url": self.url, "digests": {"sha256": self.digest}}]}
        self.row = {"title": "Private title", "venue": "TIFS", "publication_type": "journal",
                    "impact_factor": None, "impact_factor_year": None}
        self.cached = Catalog(2025, {"nature": 3.2}, PACKAGE, self.digest, 0)

    def _prepare(self, wheel=None):
        self.session.get.side_effect = [_response(json.dumps(self.release).encode()),
                                        _response(self.wheel if wheel is None else wheel)]

    def _dialog(self):
        dialog = ImpactDialog(None, SimpleNamespace(papers=[self.row]), "1")
        self.addCleanup(dialog.deleteLater)
        self.addCleanup(dialog.close)
        dialog.show()
        self.assertTrue(QThreadPool.globalInstance().waitForDone(5000))
        self.app.processEvents()
        return dialog

    def test_package_preview_automatic_then_offline_and_explicit_recheck(self):
        self._prepare()
        dialog = self._dialog()
        self.assertEqual(dialog.count, 1)
        self.assertTrue(dialog.submit.isEnabled())
        self.assertEqual(dialog.table.item(0, 2).text(), "4.2")
        catalog = dialog.source.currentData()
        self.assertEqual((catalog.year, catalog.source, catalog.wheel_hash), (2025, PACKAGE, self.digest))
        self.assertEqual(Catalog.load(PACKAGE), catalog)
        self.assertNotIn("other", catalog.factors)
        self.assertNotIn("Private title", repr(self.session.get.call_args_list))
        self.assertNotIn("TIFS", repr(self.session.get.call_args_list))
        self.assertEqual([c.args[0] for c in self.session.get.call_args_list],
                         ["https://pypi.org/pypi/impact-factor/json", self.url])
        self.assertTrue(all(not c.kwargs["allow_redirects"] for c in self.session.get.call_args_list))
        self.session.get.reset_mock()
        reopened = self._dialog()
        self.session.get.assert_not_called()
        self.assertEqual(reopened.count, 1)
        self._prepare()
        reopened.check.click()
        self.assertTrue(QThreadPool.globalInstance().waitForDone(5000))
        self.app.processEvents()
        self.session.get.assert_called_once()
        self.assertEqual(reopened.count, 1)

    def test_subtitle_and_abbreviations_match_without_guessing_similar_names(self):
        self.row["venue"] = FGCS
        self._prepare()
        dialog = self._dialog()
        self.assertEqual(dialog.count, 1)
        self.assertEqual(dialog.table.item(0, 2).text(), "5.9")
        catalog = dialog.source.currentData()
        for venue in (FGCS, FGCS_INDEXED, FGCS_INDEXED.replace("-", " – "), "FGCS",
                      "Future Gener Comput Syst", "Future Gener. Comput. Syst.", FGCS + " 49 (2015) 94–103"):
            self.assertEqual(proposed(dict(self.row, venue=venue), catalog), (5.9, 2025, PACKAGE), venue)
        for venue in ("Future Generation", FGCS + " Letters", FGCS + " - Another Journal", "2026 FGCS"):
            self.assertIsNone(proposed(dict(self.row, venue=venue), catalog), venue)
        self.assertIsNone(proposed(dict(self.row, publication_type="conference"), catalog))

    def test_previous_package_cache_resolves_aliases_offline_and_skips_conflicts(self):
        self.row["venue"] = FGCS
        old = replace(self.cached, factors={FGCS_INDEXED.casefold(): 4.1}, checked_at=int(time.time()))
        old.save()
        dialog = self._dialog()
        self.session.get.assert_not_called()
        self.assertEqual(dialog.count, 1)
        self.assertEqual(dialog.table.item(0, 2).text(), "4.1")
        loaded = Catalog.load(PACKAGE)
        self.assertEqual(loaded, replace(old, factors={FGCS.casefold(): 4.1}))
        replace(old, factors={**old.factors, FGCS.casefold(): 3.1, "nature": 2.4}).save()
        self.assertEqual(Catalog.load(PACKAGE).factors, {"nature": 2.4})
        self.assertEqual(self._dialog().count, 0)
        self.session.get.assert_not_called()

    def test_unconfirmed_record_explains_why_the_journal_was_skipped(self):
        self.row.update(venue=FGCS, publication_type="other")
        for cached in (False, True):
            if cached:
                replace(self.cached, factors={FGCS_INDEXED.casefold(): 5.9}).save()
            dialog = self._dialog()
            self.assertFalse(dialog.submit.isEnabled())
            self.assertIn("类型待确认", dialog.message.text())
            self.assertIn("期刊论文", dialog.message.text())
        self.session.get.assert_not_called()

    def test_check_intervals_use_calendar_months_and_successful_check_time(self):
        cases = (
            ("weekly", datetime(2026, 1, 3, 14), datetime(2026, 1, 10, 14)),
            ("monthly", datetime(2024, 1, 31, 14), datetime(2024, 2, 29, 14)),
            ("monthly", datetime(2025, 12, 31, 14), datetime(2026, 1, 31, 14)),
            ("six_months", datetime(2025, 8, 31, 14), datetime(2026, 2, 28, 14)),
        )
        for interval, start, due in cases:
            with self.subTest(interval=interval, start=start):
                cached = replace(self.cached, checked_at=int(start.timestamp()))
                with patch("core.impact_package.time.time", return_value=due.timestamp() - 1):
                    self.assertFalse(needs_check(cached, interval))
                with patch("core.impact_package.time.time", return_value=due.timestamp()):
                    self.assertTrue(needs_check(cached, interval))
        self.assertTrue(needs_check(replace(self.cached, checked_at=10**20)))
        self.assertFalse(needs_check(self.cached, "manual"))

    def test_manual_only_never_connects_on_open_even_without_cache(self):
        write_preferences({"impact_check_interval": "manual"})
        self._prepare()
        dialog = self._dialog()
        self.session.get.assert_not_called()
        self.assertIn("检查更新", dialog.status.text())
        self.assertFalse(dialog.submit.isEnabled())
        dialog.check.click()
        self.assertTrue(QThreadPool.globalInstance().waitForDone(5000))
        self.app.processEvents()
        self.assertEqual(dialog.count, 1)
        self.assertEqual(self.session.get.call_count, 2)
        self.session.get.reset_mock()
        write_preferences({"impact_check_interval": "weekly"})
        self.assertEqual(self._dialog().count, 1)
        self.session.get.assert_not_called()
        write_preferences({"impact_check_interval": "manual"})
        self.cached.save()
        self.assertEqual(self._dialog().source.currentData(), self.cached)
        self.session.get.assert_not_called()

    def test_changing_frequency_reuses_existing_cache_and_success_resets_timer(self):
        replace(self.cached, checked_at=int(time.time()) - 10 * 86400).save()
        self._prepare()
        for pref in ({}, {"impact_check_interval": []}, {"impact_check_interval": "six_months"}):
            write_preferences(pref)
            self._dialog()
            self.session.get.assert_not_called()
        write_preferences({"impact_check_interval": "weekly"})
        self._dialog()
        self.session.get.assert_called_once()
        self.session.get.reset_mock()
        self._dialog()
        self.session.get.assert_not_called()

    def test_failed_refresh_keeps_cache_and_never_offers_undated_values(self):
        self.row["venue"] = "Nature"
        self.session.get.side_effect = OSError("proxy-secret")
        failed = self._dialog()
        self.assertFalse(failed.submit.isEnabled())
        self.assertNotIn("proxy-secret", failed.status.text())
        self.cached.save()
        fallback = self._dialog()
        self.assertIn("2025", fallback.status.text())
        self.assertEqual(fallback.source.currentData(), self.cached)
        self.assertEqual(Catalog.load(PACKAGE), self.cached)
        self.assertEqual(fallback.count, 1)

    def test_reject_unverified_year_downgrade_redirects_and_corrupted_files(self):
        for bad in ({"url": "http://files.pythonhosted.org/untrusted"},
                    {"url": self.url.replace(".org", ".org.untrusted.example")},
                    {"yanked": True}, {"size": 100 * 1024 * 1024}):
            with self.subTest(bad=bad), patch.dict(self.release["urls"][0], bad):
                self._prepare()
                with self.assertRaises(ValueError):
                    fetch_catalog(None, Event())
        with patch.dict(self.release["info"], description="New data"):
            self._prepare()
            with self.assertRaises(ValueError):
                fetch_catalog(None, Event())
        self._prepare()
        with self.assertRaises(ValueError):
            fetch_catalog(replace(self.cached, year=2026), Event())
        self._prepare(self.wheel[:-1] + b"X")
        with self.assertRaises(ValueError):
            fetch_catalog(None, Event())
        self.session.get.side_effect = [_response(b"", 302)]
        with self.assertRaises(ValueError):
            fetch_catalog(None, Event())
        self.assertIsNone(Catalog.load(PACKAGE))

    def test_cancelled_check_discards_pending_result(self):
        cancelled = Event()
        cancelled.set()
        with self.assertRaises(ValueError):
            fetch_catalog(None, cancelled)
        self.session.get.assert_not_called()
        self._prepare()
        dialog = ImpactDialog(None, SimpleNamespace(papers=[self.row]), "1")
        self.addCleanup(dialog.deleteLater)
        dialog.show()
        dialog.reject()
        self.assertTrue(QThreadPool.globalInstance().waitForDone(5000))
        self.app.processEvents()
        self.assertIsNone(Catalog.load(PACKAGE))

    def test_newer_and_manual_values_protected_historical_records_upgraded(self):
        self.assertTrue(needs_check(self.cached))
        self.assertFalse(needs_check(replace(self.cached, checked_at=int(time.time()))))
        row = dict(self.row, venue="Nature", impact_factor=1.5)
        self.assertIsNone(proposed(row, self.cached))
        expected = (3.2, 2025, PACKAGE)
        self.assertEqual(proposed(row, self.cached, True), expected)
        self.assertEqual(proposed(dict(row, impact_factor_source=HISTORICAL), self.cached), expected)
        row.update(impact_factor_year=2024, impact_factor_source=PACKAGE)
        self.assertEqual(proposed(row, self.cached), expected)
        row.update(impact_factor_year=2025, impact_factor_source=JCR)
        self.assertIsNone(proposed(row, self.cached))
        row.update(impact_factor_year=2026)
        self.assertIsNone(proposed(row, self.cached, True))
        self.assertIsNone(proposed(dict(row, publication_type="conference"), self.cached, True))
