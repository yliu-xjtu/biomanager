import time
import logging
import requests
from typing import Dict, List, Optional, Tuple
from urllib.parse import quote
import re
import config
from core.doi import normalize_doi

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
                                    timeout=timeout, proxies=proxies)
            response.raise_for_status()
            return response.json()
        except Exception as e:
            wait_time = (2 ** attempt) * 1
            logger.warning(f"Request failed (attempt {attempt+1}/{retries}): {e}, retry in {wait_time}s")
            if attempt < retries - 1:
                time.sleep(wait_time)
    return None

def format_author_from_parts(family: str, given: str) -> str:
    """格式化作者姓名，Crossref格式：family=姓, given=名 → '姓, 名'
    中文名保持原样输出
    """
    family = (family or '').strip()
    given = (given or '').strip()
    
    # 如果姓或名包含中文字符，保持原样输出
    if any('\u4e00' <= c <= '\u9fff' for c in family + given):
        if family and given:
            return f"{family}{given}"
        elif family:
            return family
        elif given:
            return given
        return ''
    
    if family and given:
        return f"{family}, {given}"
    elif family:
        return family
    elif given:
        return given
    return ''

def _crossref_year(item: Dict, field: str) -> Optional[int]:
    dates = (item.get(field) or {}).get('date-parts')
    if dates and dates[0]:
        year = str(dates[0][0])
        if year.isdigit() and int(year):
            return int(year)
    return None


def _crossref_paper(item: Dict) -> Dict:
    authors = []
    for author in item.get('author') or []:
        if author:
            name = format_author_from_parts(author.get('family'), author.get('given')) or author.get('name')
            if name:
                authors.append(name)
    online = _crossref_year(item, 'published-online')
    return {
        'doi': normalize_doi(item.get('DOI')),
        'title': (item.get('title') or [''])[0] or '',
        'authors': '; '.join(authors),
        'year': (_crossref_year(item, 'published-print') or online
                 or _crossref_year(item, 'published') or _crossref_year(item, 'issued')),
        'year_online': online,
        'venue': (item.get('container-title') or [''])[0] or '',
        'url': item.get('URL') or '',
        'type': item.get('type', 'article'),
        'volume': str(item.get('volume') or '') or None,
        'issue': str(item.get('issue') or '') or None,
        'pages': str(item.get('page') or '') or None,
        'score': item.get('score', 0),
    }


def query_crossref_by_doi(doi: str) -> Optional[Dict]:
    """通过DOI直接查询Crossref获取完整元数据"""
    doi = normalize_doi(doi)
    if not doi:
        return None
    result = make_request(f"{config.CROSSREF_API_URL}/{quote(doi)}")
    if result and result.get('message'):
        paper = _crossref_paper(result['message'])
        paper['doi'] = paper['doi'] or doi
        return paper
    return None


def query_crossref(title: str = None, authors: str = None, year: int = None, 
                   venue: str = None) -> List[Dict]:
    """查询Crossref API"""
    query_parts = []
    if title:
        query_parts.append(title)
    if authors:
        first_author = authors.split(';')[0].split(',')[0].split()
        if first_author:
            query_parts.append(first_author[-1])
    if year:
        query_parts.append(str(year))
    
    query = ' '.join(query_parts) if query_parts else ''
    if not query:
        return []
    
    url = config.CROSSREF_API_URL
    params = {
        'query.bibliographic': query[:500],
        'rows': 5,
        'mailto': config.RESOLVER_EMAIL
    }
    
    result = make_request(url, params)
    items = ((result or {}).get('message') or {}).get('items') or []
    return [_crossref_paper(item) for item in items[:5] if item]


def format_author_from_display_name(name: str) -> str:
    """格式化OpenAlex显示名称：'FirstName LastName' → 'LastName, FirstName'
    中文名保持原样输出
    """
    if not name:
        return ''
    
    # 如果包含中文字符，保持原样
    if any('\u4e00' <= c <= '\u9fff' for c in name):
        return name.strip()
    
    parts = name.strip().split()
    if len(parts) >= 2:
        return f"{parts[-1]}, {' '.join(parts[:-1])}"
    return name

def query_openalex(title: str = None, year: int = None) -> List[Dict]:
    if not title:
        return []
    
    query = f'title.search:"{title}"'
    if year:
        query += f',publication_year:{year}'
    result = make_request(config.OPENALEX_API_URL, {'filter': query, 'per-page': 5})
    items = []
    for work in ((result or {}).get('results') or [])[:5]:
        if not work:
            continue
        authors = []
        for entry in work.get('authorships') or []:
            if entry:
                name = (entry.get('author') or {}).get('display_name') or entry.get('display_name')
                if name:
                    authors.append(format_author_from_display_name(name))
        source = (work.get('primary_location') or {}).get('source') or work.get('host_venue') or {}
        items.append({
            'doi': normalize_doi(work.get('doi')),
            'title': work.get('title') or '',
            'authors': '; '.join(authors),
            'year': work.get('publication_year'),
            'venue': source.get('display_name') or '',
            'score': work.get('relevance_score', 0),
            'url': work.get('doi') or work.get('id') or '',
        })
    return items


def normalize_title(title: str) -> str:
    if not title:
        return ''
    return re.sub(r'[^\w\s]', '', title.lower())

def title_similarity(t1: str, t2: str) -> float:
    if not t1 or not t2:
        return 0.0
    s1 = normalize_title(t1)
    s2 = normalize_title(t2)
    words1 = set(s1.split())
    words2 = set(s2.split())
    if not words1 or not words2:
        return 0.0
    intersection = len(words1 & words2)
    union = len(words1 | words2)
    return intersection / union * 100 if union > 0 else 0.0

def calculate_confidence(paper: Dict, candidate: Dict) -> float:
    score = 0
    
    title_sim = title_similarity(paper.get('title'), candidate.get('title'))
    score += title_sim * 0.4
    
    paper_year = paper.get('year')
    cand_year = candidate.get('year')
    if paper_year and cand_year:
        if paper_year == cand_year:
            score += 20
        elif abs(paper_year - cand_year) <= 1:
            score += 10
    
    p_authors = (paper.get('authors') or '').lower().split(';')[0].strip()
    c_authors = (candidate.get('authors') or '').lower().split(';')[0].strip()
    if p_authors and c_authors:
        if p_authors[:10] == c_authors[:10]:
            score += 20
        elif p_authors.split() and c_authors.split() and p_authors.split()[-1] == c_authors.split()[-1]:
            score += 10
    
    p_venue = (paper.get('venue') or '').lower()
    c_venue = (candidate.get('venue') or '').lower()
    if p_venue and c_venue and any(w in c_venue for w in p_venue.split()[:3]):
        score += 20
    
    return min(score, 100)

def resolve_doi(paper: Dict) -> Tuple[Optional[str], float, str, Dict]:
    """
    解析DOI，返回 (doi, confidence, source, full_metadata)
    如果有DOI，优先通过DOI直接查询获取完整元数据
    """
    pdf_doi = paper.get('doi')
    
    if pdf_doi:
        by_doi = query_crossref_by_doi(pdf_doi)
        if by_doi:
            logger.info(f"Found metadata by DOI: {pdf_doi}")
            return pdf_doi, 100, 'doi_lookup', by_doi
    
    results = []
    if paper.get('title'):
        results.extend(query_crossref(
            paper.get('title'), paper.get('authors'), 
            paper.get('year'), paper.get('venue')
        ))
        results.extend(query_openalex(paper.get('title'), paper.get('year')))
    
    if not results:
        return None, 0, 'none', {}
    
    best_match = None
    best_score = 0
    for candidate in results:
        score = calculate_confidence(paper, candidate)
        if score > best_score:
            best_score = score
            best_match = candidate
    
    if best_match and best_score >= config.DOI_MATCH_THRESHOLD:
        logger.info(f"Auto-matched DOI: {best_match.get('doi')} (score: {best_score})")
        return best_match['doi'], best_score, 'auto', best_match
    elif best_match:
        logger.info(f"Candidate found but below threshold: {best_match.get('doi')} (score: {best_score})")
        return None, best_score, 'review', best_match
    
    return None, 0, 'none', {}


CONFERENCE_KEYWORDS = [
    'proceedings', 'conference', 'ccs', 'ndss', 'sp', 'oakland', 
    'usenix security', ' ieee symposium', 'acm conference', 
    'icml', 'neurips', 'cvpr', 'iccv', 'eccv', 'iclr',
    'acl', 'emnlp', 'naacl', 'ijcai', 'aaai', 'sigir',
    'kdd', 'www', 'icde', 'vldb', 'sigmod', 'icdm',
    'icassp', 'interspeech', 'icra', 'iros',
    'workshop', 'symposium', 'colloquium'
]

JOURNAL_KEYWORDS = [
    'journal', 'transactions', 'letters', 'ieee', 'acm', 
    'elsevier', 'springer', 'wiley', 'taylor', 'francis',
    'scie', 'sci', 'nature', 'science', 'cell',
    'physica', 'applied physics', 'review'
]


def detect_publication_type(venue: str) -> str:
    """
    根据出版物名称自动检测是期刊还是会议
    返回: 'journal', 'conference', 'book', 或 'other'
    """
    if not venue:
        return 'other'
    
    venue_lower = venue.lower().strip()
    
    for kw in CONFERENCE_KEYWORDS:
        if kw in venue_lower:
            return 'conference'
    
    for kw in JOURNAL_KEYWORDS:
        if kw in venue_lower:
            return 'journal'
    
    return 'other'
