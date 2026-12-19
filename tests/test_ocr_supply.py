"""Exercise the OCR model build step without external requests or model data."""
import hashlib
import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from tools import prepare_ocr


class PrepareOCRTests(unittest.TestCase):
    def setUp(self):
        tmp = TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cache = Path(tmp.name) / "简中 OCR"
        self.samples = {name: f"test {name}".encode() for name in prepare_ocr.FILES}
        hashes = {name: hashlib.sha256(data).hexdigest() for name, data in self.samples.items()}
        self.enterContext(patch.object(prepare_ocr, "FILES", hashes))
        self.request = self.enterContext(patch("urllib.request.urlopen", side_effect=self.response))

    def response(self, url, timeout):
        self.assertIn(prepare_ocr.REVISION, url)
        return BytesIO(self.samples[url.rsplit("/", 1)[1]])

    def test_first_run_prepares_exact_inventory_and_reuses_valid_files(self):
        paths = prepare_ocr.prepare(self.cache)
        self.assertEqual(self.request.call_count, 3)
        self.assertEqual({p.name for p in paths}, {"chi_sim.traineddata", "eng.traineddata", "LICENSE", "SOURCE.txt"})
        source = (self.cache / "SOURCE.txt").read_text()
        self.assertIn(prepare_ocr.SOURCE, source)
        self.assertIn("Apache-2.0", source)
        for name, data in self.samples.items():
            self.assertEqual((self.cache / name).read_bytes(), data)
        (self.cache / "unrelated.txt").touch()
        self.request.reset_mock()
        self.assertEqual(prepare_ocr.prepare(self.cache), paths)
        self.assertEqual(prepare_ocr.prepare(self.cache, offline=True), paths)
        self.request.assert_not_called()

    def test_offline_fails_for_missing_or_corrupt_files_and_repairs_only_stale_file(self):
        with self.assertRaisesRegex(RuntimeError, "Missing or invalid"):
            prepare_ocr.prepare(self.cache, offline=True)
        self.request.assert_not_called()
        prepare_ocr.prepare(self.cache)
        self.request.reset_mock()
        (self.cache / "LICENSE").write_bytes(b"stale")
        with self.assertRaisesRegex(RuntimeError, "LICENSE"):
            prepare_ocr.prepare(self.cache, offline=True)
        self.request.assert_not_called()
        prepare_ocr.prepare(self.cache)
        self.request.assert_called_once()
        self.assertEqual((self.cache / "LICENSE").read_bytes(), self.samples["LICENSE"])

    def test_corrupt_response_cannot_replace_cached_file(self):
        self.cache.mkdir()
        dest = self.cache / "chi_sim.traineddata"
        dest.write_bytes(b"old version")
        self.request.side_effect = None
        self.request.return_value = BytesIO(b"unexpected response")
        with self.assertRaisesRegex(RuntimeError, "SHA-256 mismatch"):
            prepare_ocr.prepare(self.cache)
        self.assertEqual(dest.read_bytes(), b"old version")
        self.assertEqual(list(self.cache.iterdir()), [dest])
