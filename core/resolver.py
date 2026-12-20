from difflib import SequenceMatcher
from html import unescape
import time
import unicodedata
import logging
import requests
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote
import re
import config
from core.doi import valid_doi
from core.names import author_key, is_organization, normalize_authors, normalize_venue

logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

def make_request(url: str, params: Dict = None, headers: Dict = None, 
                 timeout: int = 10, retries: int = 2) -> Optional[Dict]:
    from core.proxy import get_proxies
    
    headers = headers or {}
    headers['User-Agent'] = config.RESOLVER_USER_AGENT
    headers['Accept'] = 'application/json'
    
    proxies = get_proxies()
    
    for attempt in range(retries):
        try:
            response = requests.get(url, params=params, headers=headers,
                                    timeout=timeout, proxies=proxies, allow_redirects=False)
            if 300 <= response.status_code < 400:
                return None
            response.raise_for_status()
            return response.json()
        except Exception as exc:
            # 异常文本常包含请求参数、代理地址或口令，不记录原始异常或 URL。
            status = getattr(getattr(exc, 'response', None), 'status_code', None)
            logger.warning("题录查询失败 (%d/%d)：%s%s", attempt + 1, retries,
                           type(exc).__name__, f" HTTP {status}" if type(status) is int else "")
            if type(status) is int and 400 <= status < 500:
                break
            if attempt < retries - 1:
                time.sleep(2 ** attempt)
    return None


def _text(value) -> str:
    if not isinstance(value, str) or '\x00' in value or len(value) > 32767:
        return ''
    return ' '.join(value.split())


def _object(value) -> dict:
    return value if isinstance(value, dict) else {}


def _rows(value):
    return [item for item in value if isinstance(item, dict)] if isinstance(value, list) else []


def _first_text(value) -> str:
    if isinstance(value, list):
        return next((_text(v) for v in value if _text(v)), '')
    return _text(value)


def _alternatives(*fields):
    return tuple(dict.fromkeys(
        _text(item) for field in fields
        for item in (field if isinstance(field, (list, tuple)) else [field]) if _text(item)
    ))


def has_han(value):
    return bool(re.search(_HAN, _text(value)))


def local_record(paper, record, *, prefer_han=False):
    """匹配注册方提供的原文与译名，优先和本机同语种的题名、刊名。"""
    if not record:
        return record
    localized = dict(record)
    for key in ("title", "venue"):
        choices = record.get(f"_{key}s") or ()
        if len(choices) < 2:
            continue
        local = paper.get(key) or paper.get("title")
        value = next((v for v in choices if normalize_title(v) == normalize_title(local)), None)
        if not value and (local or prefer_han):
            value = next((v for v in choices if has_han(v) == (prefer_han or has_han(local))), None)
        if value:
            localized[key] = normalize_venue(value) if key == "venue" else value
    return localized


def preserve_chinese(paper, candidate):
    """不把索引中的拼音署名、英文刊名写回已有中文原文。"""
    return {key: value for key, value in candidate.items()
            if key not in ("authors", "venue") or not has_han(paper.get(key)) or has_han(value)}


def _number(value):
    return str(value) if type(value) is int else (_text(value) or None)


def _pagination(first, last=None):
    """网络先发的占位页码 1–1 不能作为正式页码。"""
    first, last = _number(first), _number(last)
    if not first or re.fullmatch(r"1\s*[-‐‑–—]\s*1", first) or first == last == "1":
        return None
    return f"{first}-{last}" if last and first != last else first


def _year(value) -> Optional[int]:
    if type(value) is int:
        return value if 1000 <= value <= 2999 else None
    text = _text(value)
    return int(text) if re.fullmatch(r'[12][0-9]{3}', text) else None


def format_author_from_parts(family: str, given: str) -> str:
    """Crossref 已分开姓和名。中文按姓、名连写，只有一项时保留原文。"""
    family, given = _text(family), _text(given)
    if not family or not given or re.search(r'[\u3400-\u9fff]', family + given):
        return family + given
    return f"{family}, {given}"


def format_author_from_display_name(name: str) -> str:
    """仅把自然顺序的西文个人名转为“姓, 名”。"""
    name = _text(name)
    if ',' in name or '，' in name or is_organization(name) or re.search(r'[\u3400-\u9fff]', name):
        return name
    parts = name.split()
    start = len(parts) - 1
    while start > 1 and parts[start - 1].lower() in {'de', 'del', 'la', 'van', 'von', 'der', 'den', 'da'}:
        start -= 1
    if start <= 0:
        return name
    return format_author_from_parts(' '.join(parts[start:]), ' '.join(parts[:start]))


def _crossref_year(item: Dict, field: str) -> Optional[int]:
    dates = _object(item.get(field)).get('date-parts')
    if isinstance(dates, list) and dates and isinstance(dates[0], list) and dates[0]:
        return _year(dates[0][0])
    return None


def _crossref_paper(item: Dict) -> Dict:
    authors = []
    for author in _rows(item.get('author')):
        name = format_author_from_parts(author.get('family'), author.get('given')) or _text(author.get('name'))
        if name:
            authors.append(name)
    online = _crossref_year(item, 'published-online')
    printed = (_crossref_year(item, 'published-print')
               or _crossref_year(_object(item.get('journal-issue')), 'published-print'))
    title = _first_text(item.get('title')) or _first_text(item.get('original-title'))
    subtitle = _first_text(item.get('subtitle'))
    if (title and subtitle and has_han(title) == has_han(subtitle)
            and normalize_title(subtitle) not in normalize_title(title)):
        title = title.rstrip(':： ') + ': ' + subtitle
    # 标题含副标题时，不把缺少副标题的短版本误判为另一个完整译名。
    titles = _alternatives(title, item.get('original-title'), _alternatives(item.get('title'))[1:])
    venues = _alternatives(item.get('container-title'))
    paper = {
        'doi': valid_doi(item.get('DOI')),
        'title': title,
        '_titles': titles,
        '_venues': venues,
        'authors': normalize_authors('; '.join(authors)),
        'year': printed or online or _crossref_year(item, 'published') or _crossref_year(item, 'issued'),
        'year_print': printed,
        'year_online': online,
        'venue': normalize_venue(_first_text(item.get('container-title'))
                                 or _text(_object(item.get('event')).get('name'))),
        'url': _text(item.get('URL')),
        'type': _text(item.get('type')) or 'article',
        'score': item.get('score', 0),
    }
    paper['volume'] = _number(item.get('volume'))
    paper['issue'] = _number(item.get('issue')) or _number(_object(item.get('journal-issue')).get('issue'))
    paper['pages'] = _pagination(item.get('page')) or _number(item.get('article-number'))
    original_han = has_han(_first_text(item.get('original-title')))
    return local_record({}, paper, prefer_han=original_han or _text(item.get('language')).lower().startswith('zh'))


def query_crossref_by_doi(doi: str) -> Optional[Dict]:
    """只接受 Crossref 返回的同一 DOI，不能把失配响应当作原文献。"""
    doi = valid_doi(doi)
    if not doi:
        return None
    result = _object(make_request(f"{config.CROSSREF_API_URL}/{quote(doi)}"))
    item = _object(result.get('message'))
    if (valid_doi(item.get('DOI')) or '').lower() != doi.lower():
        return None
    return _crossref_paper(item)


def query_crossref(title: str = None, authors: str = None, year: int = None,
                   venue: str = None) -> List[Dict]:
    query_parts = [_text(title)]
    first_author = normalize_authors(_text(authors)).split(';')[0].split(',')[0].split()
    if first_author:
        query_parts.append(first_author[-1])
    if _year(year):
        query_parts.append(str(year))
    query = ' '.join(query_parts).strip()
    if not query:
        return []
    params = {'query.bibliographic': query[:500], 'rows': 5}
    email = _text(config.RESOLVER_EMAIL)
    if email and not email.lower().endswith('@example.com'):
        params['mailto'] = email
    result = _object(make_request(config.CROSSREF_API_URL, params))
    items = _rows(_object(result.get('message')).get('items'))
    return [local_record({'title': title}, _crossref_paper(item)) for item in items[:5]]


def _openalex_paper(work):
    authors = []
    for entry in _rows(work.get('authorships')):
        name = (_text(entry.get('raw_author_name')) or _text(_object(entry.get('author')).get('display_name'))
                or _text(entry.get('display_name')))
        if name:
            authors.append(format_author_from_display_name(name))
    source = _object(_object(work.get('primary_location')).get('source')) or _object(work.get('host_venue'))
    biblio = _object(work.get('biblio'))
    return {
        'doi': valid_doi(work.get('doi')) or valid_doi(_object(work.get('ids')).get('doi')),
        'title': _text(work.get('title')) or _text(work.get('display_name')),
        '_titles': _alternatives(work.get('title'), work.get('display_name')),
        'type': _text(work.get('type_crossref')) or _text(work.get('type')) or 'article',
        'authors': normalize_authors('; '.join(authors)),
        'year': _year(work.get('publication_year')),
        'venue': normalize_venue(_text(source.get('display_name'))),
        'volume': _number(biblio.get('volume')),
        'issue': _number(biblio.get('issue')),
        'pages': _pagination(biblio.get('first_page'), biblio.get('last_page')),
        'score': work.get('relevance_score', 0),
        'url': _text(work.get('doi')) or _text(work.get('id')),
    }


def query_openalex_by_doi(doi: str) -> Optional[Dict]:
    doi = valid_doi(doi)
    if not doi:
        return None
    work = _object(make_request(f"{config.OPENALEX_API_URL}/https://doi.org/{quote(doi)}"))
    paper = _openalex_paper(work)
    if (paper['doi'] or '').lower() == doi.lower():
        return paper
    return None


def lookup_doi(paper, doi):
    """精确 DOI 直查。Crossref 缺记录或只有译名时，再尝试按同一标识符取得原题名。"""
    doi = valid_doi(doi)
    if not doi:
        return "", None
    result = local_record(paper, query_crossref_by_doi(doi))
    local = paper.get("title")
    if result and (not has_han(local) or has_han(result.get("title"))):
        return "Crossref", result
    fallback = local_record(paper, query_openalex_by_doi(doi))
    if fallback and (not result or normalize_title(fallback.get("title")) == normalize_title(local)):
        return "OpenAlex", fallback
    return "Crossref", result


def query_openalex(title: str = None, year: int = None) -> List[Dict]:
    title = _text(title)
    if not title:
        return []
    if doi := valid_doi(title):
        hit = query_openalex_by_doi(doi)
        return [hit] if hit else []
    params = {'search.title': title[:500], 'per_page': 5}
    if _year(year):
        params['filter'] = f'publication_year:{year}'
    result = _object(make_request(config.OPENALEX_API_URL, params))
    return [local_record({'title': title}, _openalex_paper(work)) for work in _rows(result.get('results'))[:5]]


_HAN = r'[\u3400-\u9fff]'
_VERSIONS = re.compile(r'\d+(?:\.\d+)*|\b(?:part|version|vol|volume|section) [ivxlcdm]+\b|'
                       r'第[一二三四五六七八九十百]+[部章节版篇集]|[+#]+')
_PLACEHOLDERS = {
    'untitled', 'untitled document', 'introduction', 'editorial', 'abstract', 'manuscript',
    'table of contents', 'unknown title', 'correction', 'corrigendum', 'supplementary material',
    '未命名文档', '参考文献', '内容摘要', '无标题论文', '标题未知',
}


def normalize_title(title: str) -> str:
    """对齐中英文标点和空白，保留小数点及 C++、C# 等有语义的符号。"""
    text = unicodedata.normalize('NFKC', unescape(_text(title))).casefold()
    text = re.sub(r'[^\w+#.]+|_|(?<!\d)\.|\.(?!\d)', ' ', text)
    text = re.sub(rf'(?<={_HAN})\s+|\s+(?={_HAN})', '', text)
    return ' '.join(text.split())


def _useful_title(raw: str) -> str:
    text = _text(raw)
    if not text or len(text) > 1000 or text.lower().endswith(('.pdf', '.doc', '.docx')):
        return ''
    title = normalize_title(text)
    size = sum(c.isalpha() for c in title) + len(re.findall(_HAN, title))
    return title if size >= 10 and title not in _PLACEHOLDERS else ''


def _similarity(a: str, b: str) -> float:
    if not a or not b:
        return 0.0
    if a == b:
        return 100.0
    # 中文以字、英文以词为单位，同时比较字符顺序，避免长公共词或同一组乱序词主导。
    tokens = [re.findall(rf'{_HAN}|[a-z0-9]+', t) for t in (a, b)]
    chars = SequenceMatcher(None, a, b, autojunk=False).ratio()
    words = SequenceMatcher(None, *tokens, autojunk=False).ratio() if all(tokens) else chars
    return 50 * (chars + words)


def title_similarity(t1: str, t2: str) -> float:
    return _similarity(normalize_title(t1), normalize_title(t2))


def titles_conflict(local_title: str, remote_title: str) -> bool:
    """已给 DOI 时仅拦截明确矛盾，不把缺少标题、文件名、截断题名当作矛盾。"""
    a, b = _useful_title(local_title), _useful_title(remote_title)
    if not a or not b:
        return False
    first, second = _VERSIONS.findall(a), _VERSIONS.findall(b)
    if first and second and any(x != y for x, y in zip(first, second)):
        return True
    if a in b or b in a:
        return False
    return _similarity(a, b) < 65


def _review_score(score):
    return min(score, config.DOI_MATCH_THRESHOLD - 1)


def calculate_confidence(paper: Dict, candidate: Dict) -> float:
    """保留 40/20/20/20 权重。题名证据不足或明确冲突时，其他字段不能将分数抬过阈值。"""
    a, b = (_useful_title(p.get('title')) for p in (paper, candidate))
    similarity = _similarity(a, b)
    score = 0.4 * similarity
    review = similarity < 90 or _VERSIONS.findall(a) != _VERSIONS.findall(b)

    year = _year(paper.get('year'))
    years = {_year(candidate.get(k)) for k in ('year', 'year_online')} - {None}
    if year and years:
        gap = min(abs(year - y) for y in years)
        score += 20 if gap == 0 else 10 if gap == 1 else 0
        review |= gap > 1

    first, second = (author_key(_text(p.get('authors'))) for p in (paper, candidate))
    if first and second:
        if first == second:
            score += 20
        else:
            review = True

    venues = [normalize_venue(_text(p.get('venue'))).casefold() for p in (paper, candidate)]
    if all(venues):
        if venues[0] != venues[1]:
            review = True
        elif venues[0] not in {'ieee', 'acm', 'springer', 'elsevier', 'wiley', 'unknown'}:
            score += 20
    return _review_score(score) if review else score


def resolve_doi(paper: Dict) -> Tuple[Optional[str], float, str, Dict]:
    """已有 DOI 时定向查询。无 DOI 时按标识符合并候选，多解交给人工核对。"""
    if paper.get('doi'):
        doi = valid_doi(paper['doi'])
        if not doi:
            return None, 0, 'none', {}
        _, result = lookup_doi(paper, doi)
        if not result or (valid_doi(result.get('doi')) or '').lower() != doi.lower():
            return None, 0, 'none', {}
        if titles_conflict(paper.get('title'), result.get('title')):
            return None, _review_score(calculate_confidence(paper, result)), 'review', result
        return doi, 100, 'doi_lookup', preserve_chinese(paper, result)

    if not _useful_title(paper.get('title')):
        return None, 0, 'none', {}
    # 不把可能被误识别的姓名、年份传给检索服务，尤其避免中文首发年过滤掉正式刊载记录。
    results = [*query_crossref(paper['title']), *query_openalex(paper['title'])]
    candidates = {}
    for candidate in results:
        doi = valid_doi(candidate.get('doi'))
        if not doi:
            continue
        score = calculate_confidence(paper, candidate)
        key = doi.lower()
        if key not in candidates or score > candidates[key][0]:
            candidates[key] = (score, dict(candidate, doi=doi))
    if not candidates:
        return None, 0, 'none', {}

    ranked = sorted(candidates.values(), key=lambda row: row[0], reverse=True)
    score, best = ranked[0]
    if score < config.DOI_MATCH_THRESHOLD or (len(ranked) > 1 and score - ranked[1][0] <= 5):
        return None, _review_score(score), 'review', best
    return best['doi'], score, 'auto', preserve_chinese(paper, best)


def detect_publication_type(venue: str) -> str:
    """优先识别明确刊名，再按完整单词识别会议，避免 SP 命中 Springer 或 Aerospace。"""
    name = normalize_venue(_text(venue)).casefold()
    if re.search(r'\b(?:journal|transactions|letters|surveys|ieee access|proceedings of (?:the ieee|'
                 r'the national academy of sciences|the acm on))\b|学报|期刊|杂志', name):
        return 'journal'
    if re.search(r'\b(?:proceedings|conference|workshop|symposium|colloquium|ccs|ndss|sp|s&p|'
                 r'usenix security|icml|neurips|cvpr|iccv|eccv|iclr|acl|emnlp|naacl|ijcai|aaai|'
                 r'sigir|kdd|www|icde|vldb|sigmod|icdm|icassp|interspeech|icra|iros)\b|会议|研讨会', name):
        return 'conference'
    if name in {'knowledge-based systems', 'applied energy', 'scientific reports', '电力系统自动化'}:
        return 'journal'
    if re.search(r'\b(?:nature|science|cell|physica|applied physics|review|pnas)\b', name):
        return 'journal'
    return 'other'
