"""Use the data shipped by impact_factor without installing or executing downloaded code."""
import hashlib
import io
import json
import re
import time
from calendar import monthrange
from dataclasses import replace
from datetime import date, datetime
from pathlib import Path
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import requests

from core.i18n import tr
from core.impact_update import PACKAGE, Catalog, read_catalog
from core.proxy import get_proxies

_PYPI = "https://pypi.org/pypi/impact-factor/json"
_DATABASE = "impact_factor/data/impact_factor.sqlite3"
_LIMIT = 16 * 1024 * 1024


def check_intervals():
    return {
        "weekly": tr("每周", "Weekly"),
        "monthly": tr("每月", "Monthly"),
        "six_months": tr("每 6 个月", "Every 6 months"),
        "manual": tr("仅手动", "Manual only"),
    }


def check_interval(settings):
    value = settings.get("impact_check_interval")
    return value if isinstance(value, str) and value in check_intervals() else "monthly"


def needs_check(cached, interval="monthly"):
    """Only gate automatic requests. Both kinds of successful checks reset checked_at."""
    if interval == "manual":
        return False
    now = time.time()
    if not cached or not 0 < cached.checked_at <= now:
        return True
    if interval == "weekly":
        return now - cached.checked_at >= 7 * 86400
    # Preserve local time and clamp month-end dates, e.g. Jan 31 to Feb 28 or 29.
    last = datetime.fromtimestamp(cached.checked_at)
    years, month = divmod(last.month - 1 + (6 if interval == "six_months" else 1), 12)
    year = last.year + years
    day = min(last.day, monthrange(year, month + 1)[1])
    return datetime.fromtimestamp(now) >= last.replace(year=year, month=month + 1, day=day)


def _get(session, url, limit, cancelled):
    with session.get(url, timeout=(12, 20), proxies=get_proxies(), stream=True,
                     allow_redirects=False) as response:
        if response.status_code != 200:
            raise ValueError
        data = bytearray()
        for chunk in response.iter_content(65536):
            if cancelled.is_set() or len(data) + len(chunk) > limit:
                raise ValueError
            data.extend(chunk)
        return data


def _release(meta):
    info = meta["info"]
    # This package identifies the *release* edition, e.g. 2026 JCR reports 2025 JIF.
    # Do not guess the metric year from today's date or a package upload timestamp.
    editions = set(re.findall(r"已更新[\s*]*(20\d{2})\s*年数据", info["description"]))
    if (info["name"] not in ("impact-factor", "impact_factor") or len(editions) != 1
            or not re.fullmatch(r"\d+\.\d+\.\d+", info["version"])):
        raise ValueError
    edition = int(editions.pop())
    if not 2026 <= edition <= date.today().year:
        raise ValueError
    name = f"impact_factor-{info['version']}-py3-none-any.whl"
    wheel, = (item for item in meta["urls"] if item["filename"] == name
              and item["packagetype"] == "bdist_wheel" and not item["yanked"])
    url = wheel["url"]
    digest = wheel["digests"]["sha256"]
    if (not re.fullmatch(r"https://files\.pythonhosted\.org/packages/[0-9a-f/]+/" + re.escape(name), url)
            or not re.fullmatch(r"[0-9a-f]{64}", digest) or not 0 < wheel["size"] <= _LIMIT):
        raise ValueError
    return edition - 1, url, digest, wheel["size"]


def fetch_catalog(cached, cancelled):
    """Fetch only package metadata if unchanged. The caller owns cache replacement."""
    if cancelled.is_set():
        raise ValueError
    with requests.Session() as session:
        year, url, digest, size = _release(json.loads(_get(session, _PYPI, 1024 * 1024, cancelled)))
        if cached and cached.year > year:
            raise ValueError
        if cached and cached.wheel_hash == digest:
            if cached.year != year:
                raise ValueError
            return replace(cached, checked_at=int(time.time()))
        wheel = _get(session, url, size, cancelled)
        if len(wheel) != size or hashlib.sha256(wheel).hexdigest() != digest:
            raise ValueError

    # Read exactly one whitelisted, size-limited resource. Ignore old data, source
    # code and arbitrary paths. SQLite opens this file in immutable read-only mode.
    with ZipFile(io.BytesIO(wheel)) as archive, TemporaryDirectory() as tmp:
        if archive.namelist().count(_DATABASE) != 1 or archive.getinfo(_DATABASE).file_size > _LIMIT:
            raise ValueError
        path = Path(tmp) / "impact_factor.sqlite3"
        path.write_bytes(archive.read(_DATABASE))
        data = read_catalog(path, year)
        if cancelled.is_set() or len(data.factors) < 10000:
            raise ValueError
        return Catalog(data.year, data.factors, PACKAGE, digest, int(time.time()))
