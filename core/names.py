"""作者、刊物名的保守整理。展示用姓名和匹配用首作者键分开处理。"""
import re
import unicodedata

_ORGANIZATION = re.compile(
    r"\b(?:academy|academies|administration|agency|association|board|bureau|centers?|centres?|"
    r"collaboration|college|committee|commission|company|consortium|corporation|council|"
    r"department|division|foundation|government|group|hospital|inc|institutes?|laborator(?:y|ies)|"
    r"labs?|limited|ltd|ministry|office|organi[sz]ation|research|school|society|team|university|"
    r"universities|united nations|working party)\b|大学|研究所|研究院|中心|协会|学会|委员会|公司|"
    r"工作组|课题组|团队|实验室|联合会|科学院|医院", re.IGNORECASE,
)
_COMPOUND = re.compile(r"[A-Za-z]+ & [A-Za-z]+")
_GROUP = re.compile(r"[{};；、]")
_JOIN = re.compile(r"[{}]|(?:[,，]\s*|\s+)(?:and|&)\s+", re.IGNORECASE)
_HAN_SPACES = re.compile(r"(?<=[\u3400-\u9fff])\s+|\s+(?=[\u3400-\u9fff])")
_UNKNOWN = {"unknown", "anonymous", "unknown author", "n/a", "none",
            "未知", "佚名", "匿名", "未知作者", "不详", "作者不详"}


def _clean(text):
    return " ".join(text.split()) if isinstance(text, str) else ""


def _braced(name):
    return name.startswith("{") and name.endswith("}")


def is_organization(name: str) -> bool:
    """按机构或 BibTeX 整体姓名处理，禁止自动倒置其中的单词。"""
    name = _clean(name)
    return _braced(name) or bool(_ORGANIZATION.search(name) or _COMPOUND.fullmatch(name))


def _split(text, pattern):
    """只在 BibTeX 花括号外部分隔，保留嵌套括号和原始拼写。"""
    start = depth = 0
    for match in pattern.finditer(text):
        if match[0] == "{":
            depth += 1
        elif match[0] == "}":
            depth = max(0, depth - 1)
        elif not depth:
            part = text[start:match.start()].strip()
            if part:
                yield part
            start = match.end()
    part = text[start:].strip()
    if part:
        yield part


def _authors(text):
    for group in _split(_clean(text), _GROUP):
        parts = list(_split(group, _JOIN))
        # 机构内部也常有 and，缺少花括号时保守保留整个分号段。
        if _COMPOUND.fullmatch(group) or any(not _braced(p) and is_organization(p) for p in parts):
            yield group
        else:
            yield from parts


def _clean_authors(text):
    for name in _authors(text):
        if not is_organization(name):
            name = re.sub(r"(?<=[A-Za-z])，(?=\s*[A-Za-z])", ",", name)
            name = re.sub(r"\s*,\s*", ", ", name).strip()
        yield name


def normalize_authors(text: str) -> str:
    """统一作者分隔符，不拆英文逗号、不改姓名顺序、不按重名去重。"""
    return "; ".join(_clean_authors(text))


def byline(row):
    """本人署名和引用导出共用同一作者顺序，兼容旧记录中用逗号分隔的中文姓名。"""
    result = []
    for part in _clean_authors(row.get("authors")):
        pieces = re.split(r"[,，]\s*", part)
        if all(re.fullmatch(r"[\u3400-\u9fff]{2,5}", _HAN_SPACES.sub("", p)) for p in pieces):
            result.extend(pieces)
        else:
            result.append(part)
    return result


_PARTICLES = {"de", "da", "do", "dos", "van", "von", "der", "del", "la", "le", "den", "di", "al", "el"}
_NON_PERSON = re.compile(
    r"\b(?:et al|jr|sr|ii|iii|iv|phd|md|ieee|member|fellow|the|of|and)\b", re.IGNORECASE)


def _latin_parts(name):
    """只拆分简单的拉丁字母姓名。保留机构、后缀、花括号和有歧义的逗号名单。"""
    if (not name or len(name) > 100 or is_organization(name) or _NON_PERSON.search(name)
            or any("LATIN" not in unicodedata.name(c, "") and c not in " ,.'’‐–-" for c in name)):
        return None
    if "," in name:
        family, _, given = name.partition(",")
        family, given = family.strip(), given.strip()
        # “Yang Liu, Ming Fan”可能是两人，不能把两段当作一人的姓和名。
        if ("," in given or not any(c.isalpha() for c in family) or not any(c.isalpha() for c in given)
                or any(p.casefold() not in _PARTICLES for p in family.split()[:-1])):
            return None
        return family, given
    parts = name.split()
    if (len(parts) < 2 or (len(parts[0]) > 1 and parts[0].isalpha() and parts[0].isupper())
            or not all(p[0].isupper() or p in _PARTICLES for p in parts)):
        return None
    last = len(parts) - 1
    while last > 1 and parts[last - 1].casefold() in _PARTICLES:
        last -= 1
    if len(parts[-1].rstrip(".")) < 2 or parts[-1].endswith("."):
        return None
    return " ".join(parts[last:]), " ".join(parts[:last])


def display_authors(value: str, style: str = "original") -> str:
    """只影响展示，不改原始题录、署名次序或引用格式。"""
    if not isinstance(value, str):
        return ""
    if style not in ("given", "family"):
        return value
    names = []
    for name in _authors(value):
        parts = _latin_parts(name.replace("，", ","))
        if parts:
            family, given = parts
            name = f"{family}, {given}" if style == "family" else f"{given} {family}"
        names.append(name)
    return "; ".join(names)


def search_author_aliases(value):
    """为检索快照补充单人姓名的写法，短语搜索不会跨越相邻作者。"""
    for name in _authors(value):
        if _HAN_SPACES.search(name):
            yield _HAN_SPACES.sub("", name)
        parts = _latin_parts(name.replace("，", ","))
        if parts:
            family, given = parts
            direct = f"{given} {family}"
            for alias in (direct, f"{family}, {given}", f"{family},{given}"):
                if alias != name:
                    yield alias
            if "." in direct:
                yield _clean(direct.replace(".", " "))


def author_key(text: str) -> str:
    """仅供比较首作者，不能写回作者字段。保持缩写和全名的区别。"""
    text = unicodedata.normalize("NFKC", text) if isinstance(text, str) else ""
    name = next(_authors(text), "").casefold()
    if _braced(name):
        name = name[1:-1].strip()
    elif "," in name and (parts := _latin_parts(name)):
        family, given = parts
        name = f"{given} {family}"
    name = _HAN_SPACES.sub("", _clean(name.replace(".", " ")))
    if name in _UNKNOWN or sum(char.isalpha() for char in name) < 2:
        return ""
    return name


def author_keys(value: str) -> tuple[str, ...]:
    """逐人比较，保留同名作者的个数和位置，兼容旧库中文逗号名单。"""
    return tuple(author_key(name) for name in byline({"authors": value}))


def same_authors(old: str, new: str) -> bool:
    """忽略姓名格式差异，不凭缩写猜全名，也不把不同的未知作者视为相同。"""
    keys = author_keys(old)
    return bool(keys) and all(keys) and keys == author_keys(new)


# 只接受完整名称或白名单中的明确缩写，不做子串、相似度或影响因子匹配。
_VENUES = {
    "IEEE Transactions on Information Forensics and Security": (
        "IEEE Trans. Inf. Forensics Security", "IEEE Trans. Inf. Forensics Secur.",
        "IEEE Trans. Inf. Forensics and Security", "IEEE TIFS", "TIFS"),
    "IEEE Transactions on Dependable and Secure Computing": (
        "IEEE Trans. Dependable Secure Comput.", "IEEE Trans. Dependable Sec. Comput.", "IEEE TDSC", "TDSC"),
    "IEEE Transactions on Power Systems": ("IEEE Trans. Power Syst.", "IEEE TPWRS", "TPWRS"),
    "IEEE Transactions on Smart Grid": ("IEEE Trans. Smart Grid", "IEEE TSG"),
    "IEEE Transactions on Industrial Informatics": (
        "IEEE Trans. Ind. Informat.", "IEEE Trans. Ind. Inform.", "IEEE Trans. Ind. Informatics", "IEEE TII"),
    "IEEE Transactions on Industrial Electronics": ("IEEE Trans. Ind. Electron.", "IEEE TIE"),
    "IEEE Transactions on Instrumentation and Measurement": ("IEEE Trans. Instrum. Meas.", "IEEE TIM"),
    "IEEE Transactions on Automation Science and Engineering": ("IEEE Trans. Autom. Sci. Eng.", "IEEE TASE"),
    "IEEE Transactions on Pattern Analysis and Machine Intelligence": (
        "IEEE Trans. Pattern Anal. Mach. Intell.", "IEEE TPAMI", "TPAMI"),
    "IEEE Transactions on Neural Networks and Learning Systems": (
        "IEEE Trans. Neural Netw. Learn. Syst.", "IEEE TNNLS", "TNNLS"),
    "IEEE Transactions on Knowledge and Data Engineering": ("IEEE Trans. Knowl. Data Eng.", "IEEE TKDE", "TKDE"),
    "IEEE Internet of Things Journal": ("IEEE Internet Things J.", "IEEE Internet of Things J."),
    "IEEE Access": (),
    "ACM Computing Surveys": ("ACM Comput. Surv.",),
    "Knowledge-Based Systems": ("Knowl.-Based Syst.", "Knowl. Based Syst.", "Knowledge Based Systems"),
    # ISSN 0167-739X. The publisher uses the short title and JCR includes the subtitle.
    "Future Generation Computer Systems": (
        "Future Generation Computer Systems-The International Journal of eScience",
        "Future Generation Computer Systems: The International Journal of eScience",
        "Future Gener. Comput. Syst.", "FGCS"),
    "Applied Energy": ("Appl. Energy",),
    "Journal of Power Sources": ("J. Power Sources",),
    "Proceedings of the National Academy of Sciences": ("PNAS", "Proc. Natl. Acad. Sci."),
    "Journal of the American Chemical Society": ("JACS", "J. Am. Chem. Soc."),
    "Nature Communications": ("Nat. Commun.",),
    "Scientific Reports": ("Sci. Rep.",),
}


def _venue_key(name):
    key = unicodedata.normalize("NFKC", name).casefold().replace(" & ", " and ")
    # Only used to look up an entire approved alias. Never strip arbitrary subtitles.
    key = re.sub(r"\s*[-‐‑‒–—−]\s*", "-", key)
    key = re.sub(r"(?<=\w)\.(?= |$)", "", key)
    return re.sub(r"^ieee (?:transactions|trans) on ", "ieee trans ", key)


_ALIASES = {_venue_key(alias): title for title, aliases in _VENUES.items() for alias in (title, *aliases)}

JOURNAL_IMPRINT = re.compile(
    r"(.{3,150}?)\s*,?\s+([1-9]\d{0,3})(?:\s*\((\d{1,3})\))?\s*"
    r"\(((?:19|20)\d{2})\)\s+([eE]?\d{1,8}(?:\s*[-–—]\s*\d{1,8})?)")


def known_journal(text: str) -> str:
    """Only accept a known journal or its exact volume, year and pages header."""
    name = _clean(text)
    if ")" in name and (header := JOURNAL_IMPRINT.fullmatch(name)):
        name = header[1]
    return _ALIASES.get(_venue_key(name), "")


def normalize_venue(text: str) -> str:
    """只对已知全称和别名统一写法，未知期刊和带年份的会议只整理空白。"""
    return known_journal(text) or _clean(text)
