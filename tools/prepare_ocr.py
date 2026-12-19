"""Prepare the two local OCR languages for development and desktop builds."""

import argparse
import hashlib
import tempfile
import time
import urllib.request
from pathlib import Path

DEST = Path(__file__).resolve().parents[1] / "resources" / "tessdata"
REVISION = "87416418657359cb625c412a48b6e1d6d41c29bd"
SOURCE = f"https://github.com/tesseract-ocr/tessdata_fast/tree/{REVISION}"
BASE = f"https://raw.githubusercontent.com/tesseract-ocr/tessdata_fast/{REVISION}"
FILES = {
    "chi_sim.traineddata": "a5fcb6f0db1e1d6d8522f39db4e848f05984669172e584e8d76b6b3141e1f730",
    "eng.traineddata": "7d4322bd2a7749724879683fc3912cb542f19906c83bcc1a52132556427170b2",
    "LICENSE": "cfc7749b96f63bd31c3c42b5c471bf756814053e847c10f3eb003417bc523d30",
}


def _download(name):
    for attempt in range(3):
        try:
            with urllib.request.urlopen(f"{BASE}/{name}", timeout=60) as response:
                # The largest pinned file is under 4 MiB. Bound unexpected responses.
                return response.read(5 * 1024 * 1024)
        except OSError as exc:
            if attempt == 2:
                raise RuntimeError(f"Cannot download {name} from {BASE}: {exc}") from exc
            time.sleep(2 ** attempt)


def _install(path, content):
    with tempfile.TemporaryDirectory(dir=path.parent) as stage:
        temp = Path(stage) / path.name
        temp.write_bytes(content)
        temp.replace(path)


def prepare(directory=DEST, *, offline=False):
    """Return only the verified files, never arbitrary contents of the cache."""
    directory.mkdir(parents=True, exist_ok=True)
    notice = f"Tesseract tessdata_fast (unmodified)\n{SOURCE}\nApache-2.0 (see LICENSE)\n\nSHA-256\n"
    for name, expected in FILES.items():
        notice += f"{expected}  {name}\n"
        path = directory / name
        if path.is_file():
            with path.open("rb") as stream:
                if hashlib.file_digest(stream, "sha256").hexdigest() == expected:
                    continue
        if offline:
            raise RuntimeError(f"Missing or invalid {name}. Run python tools/prepare_ocr.py to repair.")
        data = _download(name)
        if hashlib.sha256(data).hexdigest() != expected:
            raise RuntimeError(f"SHA-256 mismatch for {name} from {BASE}. Check your download.")
        _install(path, data)
    source = directory / "SOURCE.txt"
    if not source.is_file() or source.read_bytes() != notice.encode("ascii"):
        _install(source, notice.encode("ascii"))
    return [directory / name for name in FILES] + [source]


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--offline", action="store_true", help="Verify cached files without downloading")
    args = parser.parse_args()
    prepare(offline=args.offline)
    print(f"Verified local OCR models and license in {DEST}")
