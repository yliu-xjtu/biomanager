"""按完整刊名查询影响因子。模糊搜索结果不用于自动填写。"""
import logging
import time
from math import isfinite

from core.journal_if_database import get_impact_factor_from_db, normalize_journal_name
from core.names import normalize_venue

logger = logging.getLogger(__name__)


def _matching_factors(results, journal: str) -> set[float]:
    key = normalize_journal_name(journal)
    factors = set()
    for row in results or ():
        if not isinstance(row, dict):
            continue
        name = row.get("journal") or row.get("journal_name")
        if normalize_journal_name(name) != key:
            continue
        value = row.get("factor")
        if isinstance(value, bool):
            continue
        try:
            factor = float(value)
        except (TypeError, ValueError, OverflowError):
            continue
        if isfinite(factor) and factor > 0:
            factors.add(factor)
    return factors


def query_impact_factor(journal_name: str) -> float | None:
    """优先查询可选的 impact_factor 包，没有可靠命中时查询本地库。"""
    journal = normalize_venue(journal_name)
    if not journal:
        return None

    try:
        from impact_factor.core import Factor
        matches = _matching_factors(Factor().search(journal), journal)
    except ImportError:
        logger.debug("impact_factor 未安装，使用本地库")
    except Exception:
        logger.warning("impact_factor 查询失败，使用本地库", exc_info=True)
    else:
        if len(matches) == 1:
            return matches.pop()
        if matches:
            logger.warning("同名期刊的影响因子存在冲突，跳过自动填写: %s", journal)
            return None

    return get_impact_factor_from_db(journal)


def batch_query_impact_factors(journals: list[str]) -> dict[str, float]:
    """批量查询期刊影响因子。"""
    results = {}
    for journal in set(journals):
        if journal:
            if_query = query_impact_factor(journal)
            if if_query:
                results[journal] = if_query
            time.sleep(0.1)
    return results
