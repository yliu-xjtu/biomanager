"""验证手工登记、论文新版本、索引滞后和随库迁移。"""
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

from core.funding_extract import GrantHit
from db.backup import restore_backup, save_backup
from db.database import Database
from db.funding import (
    check_index,
    funding_records,
    parse_numbers,
    record_evidence,
    save_funding,
)


class FundingTests(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.db = Database(str(self.root / "科研.db"))
        self.pid = self.db.upsert_paper(title="Grid analysis", year=2026, doi="10.1234/grid")
        self.patent_id = self.db.upsert_patent(
            title="检测方法", patent_number="ZL202110920069.6", grant_number="CN116055099B",
            application_date="2021年8月", grant_date="2024-01-15")

    def paper(self):
        return next(r for r in funding_records(self.db) if r.kind == "paper")

    def patents(self):
        return [r for r in funding_records(self.db) if r.kind == "patent"]

    def pdf(self, fingerprint, *numbers, trusted=True):
        hits = [GrantHit(n, 8, "本研究由项目 " + n + " 资助。") for n in numbers]
        with self.db.connection() as conn:
            return record_evidence(conn, self.pid, "pdf", fingerprint, hits, trusted=trusted)

    def test_ordered_manual_entries_do_not_require_project_or_change_patent_identifiers(self):
        numbers = parse_numbers(" ００１２，A-123；a–123、0012\r\n B12345")
        self.assertEqual(numbers, ("0012", "A-123", "B12345"))
        save_funding(self.db, [self.paper()], numbers)
        save_funding(self.db, self.patents(), ["A-123"])
        paper, patent = self.paper(), self.patents()[0]
        self.assertEqual((paper.numbers, paper.mode, paper.year), (numbers, "manual", "2026"))
        self.assertEqual(paper.position("ａ－１２３"), 2)
        self.assertEqual(paper.position("A-12"), 0)
        self.assertEqual((patent.mode, patent.numbers), ("single", ("A-123",)))
        self.assertEqual((patent.application_year, patent.year), ("2021", "2024"))
        self.assertEqual(patent.identifier, "ZL202110920069.6")
        self.assertEqual(self.db.get_patent_by_id(self.patent_id)["grant_number"], "CN116055099B")
        with self.db.connection() as conn:
            self.assertIsNone(conn.execute("SELECT 1 FROM sqlite_master WHERE name='research_projects'").fetchone())
        for invalid in ("X\x00Y", "X" * 97, "---"):
            with self.assertRaises(ValueError):
                parse_numbers(invalid)

    def test_patents_default_to_single_and_legacy_mode_requires_explicit_choice(self):
        numbers = ("2024-YB-001", "2024-YB-002")
        with self.assertRaises(ValueError):
            save_funding(self.db, self.patents(), numbers)
        self.assertFalse(self.patents()[0].numbers)
        save_funding(self.db, self.patents(), numbers, legacy=True)
        patent, = self.patents()
        self.assertEqual((patent.numbers, patent.mode), (numbers, "legacy"))
        save_funding(self.db, [patent], ["2024-YB-003"])
        self.assertEqual(self.patents()[0].numbers, ("2024-YB-003",))
        save_funding(self.db, self.patents(), [])
        self.assertFalse(self.patents()[0].numbers)

    def test_batch_refuses_conflicts_and_rolls_back_earlier_rows(self):
        self.db.upsert_patent(title="第二件")
        batch = self.patents()
        for invalid in ([batch[0], self.paper()], [batch[0], batch[0]], []):
            with self.assertRaises(ValueError):
                save_funding(self.db, invalid, ["123"])
        save_funding(self.db, [batch[-1]], ["123"])
        for invalid in (batch, self.patents()):
            with self.assertRaises(ValueError):
                save_funding(self.db, invalid, ["456"])
        self.assertEqual([r.numbers for r in self.patents()], [(), ("123",)])
        save_funding(self.db, self.patents()[1:], [])
        save_funding(self.db, self.patents(), ["456"])
        self.assertEqual([r.numbers for r in self.patents()], [("456",), ("456",)])

    def test_proof_reordering_and_new_pdf_do_not_overwrite_manual_numbers(self):
        self.assertFalse(self.pdf("early", "001", "002"))
        self.assertEqual(self.paper().mode, "pdf")
        self.assertEqual(self.paper().numbers, ("001", "002"))
        self.assertTrue(self.pdf("proof", "002", "001"))
        self.assertEqual(self.paper().numbers, ("001", "002"))
        corrected = ("002", "003")
        save_funding(self.db, [self.paper()], corrected)
        self.assertFalse(self.pdf("proof", "002", "001"))
        self.assertFalse(self.paper().pending)
        self.assertEqual(len(self.paper().evidence), 2)
        self.assertFalse(self.pdf("typeset", *corrected))
        self.assertTrue(self.pdf("final", "002", "003", "004"))
        paper = self.paper()
        self.assertEqual((paper.numbers, paper.mode), (corrected, "manual"))
        self.assertTrue(paper.pending)
        self.assertEqual(paper.evidence[0].hits[-1].number, "004")
        self.assertEqual(paper.evidence[0].hits[-1].page, 8)

    def test_untrusted_pdf_and_confirmed_absence_require_review_before_fill(self):
        self.assertTrue(self.pdf("uncertain", "9988", trusted=False))
        self.assertFalse(self.paper().numbers)
        save_funding(self.db, [self.paper()], [])
        self.assertFalse(self.paper().pending)
        self.assertTrue(self.pdf("revised", "9999"))
        self.assertEqual((self.paper().mode, self.paper().numbers), ("manual", ()))

    def test_index_numbers_do_not_create_positions_and_late_additions_are_reviewed(self):
        a, b, c = (GrantHit(n, 0, "基金") for n in ("0001", "0002", "0003"))
        self.assertTrue(check_index(self.db, self.paper(), [b, a]))
        self.assertFalse(self.paper().numbers)
        self.assertEqual(self.paper().position("0001"), 0)
        save_funding(self.db, [self.paper()], ["0001", "0002"])
        self.assertFalse(check_index(self.db, self.paper(), [a, b]))
        self.assertEqual(len(self.paper().evidence), 1)
        self.assertFalse(check_index(self.db, self.paper(), [a]))
        self.assertFalse(self.paper().pending)
        self.assertTrue(check_index(self.db, self.paper(), [b, a, c]))
        self.assertTrue(self.paper().pending)
        self.assertEqual(self.paper().numbers, ("0001", "0002"))

    def test_trusted_pdf_resolves_a_matching_index_candidate_without_reordering(self):
        indexed = [GrantHit(n, 0, "基金") for n in ("A-002", "A-001")]
        self.assertTrue(check_index(self.db, self.paper(), indexed))
        self.assertTrue(self.paper().pending)
        self.pdf("final", "A-001", "A-002")
        paper = self.paper()
        self.assertFalse(paper.pending)
        self.assertEqual(paper.numbers, ("A-001", "A-002"))
        self.assertEqual({e.source for e in paper.evidence}, {"crossref", "pdf"})

    def test_pdf_missing_an_index_candidate_still_requires_review(self):
        self.assertTrue(check_index(self.db, self.paper(), [GrantHit("001", 0, "基金")]))
        self.pdf("early", "002")
        self.assertTrue(self.paper().pending)

    def test_in_place_restore_invalidates_editor_and_in_flight_lookup_even_for_identical_rows(self):
        original = self.paper()
        target = self.root / "snapshot.db"
        save_backup(self.db, target)
        restore_backup(self.db, target)
        with self.assertRaises(ValueError):
            save_funding(self.db, [original], ["001"])
        with self.assertRaises(ValueError):
            check_index(self.db, original, [GrantHit("001", 0, "基金")])
        self.assertFalse(self.paper().numbers)
        self.assertFalse(self.paper().evidence)

    def test_stale_identity_and_other_library_are_rejected(self):
        original = self.paper()
        other_path = self.root / "copy.db"
        save_backup(self.db, other_path)
        with self.assertRaises(ValueError):
            save_funding(Database(str(other_path)), [original], ["001"])
        self.db.update_paper(self.pid, doi="10.1234/different")
        with self.assertRaises(ValueError):
            check_index(self.db, original, [GrantHit("001", 0, "基金")])
        with self.assertRaises(ValueError):
            save_funding(self.db, [original], ["001"])
        self.assertFalse(self.paper().evidence)
        self.assertFalse(self.paper().numbers)

    def test_backup_round_trip_and_cascade_are_scoped_to_the_correct_output(self):
        def stored():
            return [(r.kind, r.id, r.numbers, r.mode, r.evidence) for r in funding_records(self.db)]

        save_funding(self.db, self.patents(), ["001", "002"], legacy=True)
        save_funding(self.db, [self.paper()], ["001"])
        self.pdf("revised", "003")
        expected = stored()
        for extension in (".db", ".sql"):
            with self.subTest(extension=extension):
                target = self.root / ("备份" + extension)
                save_backup(self.db, target)
                self.db.delete_paper(self.pid)
                self.assertEqual(self.patents()[0].numbers, ("001", "002"))
                self.db.delete_patent(self.patent_id)
                with self.db.connection() as conn:
                    for table in ("output_funding", "funding_numbers", "funding_evidence"):
                        self.assertIsNone(conn.execute(f"SELECT 1 FROM {table}").fetchone())
                restore_backup(self.db, target)
                self.assertEqual(stored(), expected)
