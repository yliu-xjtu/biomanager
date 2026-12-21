"""Explicit, read-only lookups against the licensed Web of Science Journals API.

https://developer.clarivate.com/apis/wos-journal/swagger
The JIF filter and JCR year are both required to include the metric in search hits.
"""
import json
import re
from threading import Event

import requests

from core.i18n import tr
from core.journal_if_database import normalize_journal_name
from core.names import normalize_venue
from core.paper_kind import paper_entry

_ENDPOINT = "https://api.clarivate.com/apis/wos-journals/v1/journals"


def journal_names(papers):
    """Only send the deduplicated journal names shown in the query preview."""
    names = {}
    for paper in papers:
        if paper_entry(paper) == "article":
            name = normalize_venue(paper.get("venue"))
            if name and len(name) <= 500:
                names.setdefault(name.casefold(), name)
    return list(names.values())


def _match(data, name, year):
    if not isinstance(data, dict) or not isinstance(data.get("hits"), list):
        raise TypeError
    target = normalize_journal_name(name)
    matches = [hit for hit in data["hits"] if isinstance(hit, dict)
               and isinstance(hit.get("name"), str)
               and normalize_journal_name(hit["name"]) == target]
    if len(matches) != 1:
        return None
    hit = matches[0]
    reports = hit.get("journalCitationReports")
    if not (isinstance(reports, list) and len(reports) == 1 and isinstance(reports[0], dict)
            and reports[0].get("year") == year):
        return None
    metrics = hit.get("metrics")
    impact = metrics.get("impactMetrics") if isinstance(metrics, dict) else None
    value = impact.get("jif") if isinstance(impact, dict) else None
    if re.fullmatch(r"[0-9]{1,3}(?:\.[0-9]+)?", str(value)):
        return float(value)


class JcrLookupError(ValueError):
    """Safe to display. Never include raw responses or authentication data."""


def lookup(names, year, key, cancelled: Event, progress):
    """All-or-nothing on network errors. No disk writes, redirects or fuzzy matches."""
    if not key or not key.isascii() or not key.isprintable() or " " in key:
        raise JcrLookupError(tr("请检查 Journals API 密钥。", "Check the Journals API key."))
    from core.proxy import get_proxies

    values = {}
    try:
        proxies = get_proxies()
        with requests.Session() as session:
            for i, name in enumerate(names):
                # Official quota is 5 requests/second. Leave some headroom.
                if cancelled.is_set() or (i and cancelled.wait(0.25)):
                    return {}
                params = {"q": name, "jcrYear": year, "jif": "gte:0.0", "limit": 50}
                with session.get(_ENDPOINT, params=params, headers={"X-ApiKey": key},
                                 allow_redirects=False, timeout=(5, 12), stream=True, proxies=proxies) as response:
                    if response.status_code in (401, 403):
                        raise JcrLookupError(tr("请核对密钥和 Journals API 订阅权限。",
                                                "Check your key and Journals API subscription."))
                    if response.status_code == 429:
                        raise JcrLookupError(tr("已达到请求上限，请稍后重试。",
                                                "Rate limit reached. Try again later."))
                    if response.status_code != 200:
                        raise ValueError
                    data = bytearray()
                    for chunk in response.iter_content(65536):
                        if cancelled.is_set():
                            return {}
                        data.extend(chunk)
                        if len(data) > 2 * 1024 * 1024:
                            raise ValueError
                value = _match(json.loads(data), name, year)
                if value is not None:
                    values[normalize_journal_name(name)] = value
                progress(i + 1)
    except JcrLookupError:
        raise
    except (ValueError, TypeError, OSError, RecursionError):
        raise JcrLookupError(tr("未能读取 Clarivate 数据，请检查网络及 JIF 年度。",
                                "Could not read Clarivate data. Check the connection and JIF year.")) from None
    return values
