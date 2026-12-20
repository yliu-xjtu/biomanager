"""按署名原始顺序识别本人位置。首页只接受明确的通讯作者标识。"""
import hashlib
import json
import re
from dataclasses import asdict, dataclass
from functools import cached_property
from pathlib import Path
from unicodedata import normalize

from PySide6.QtCore import QLockFile

from core import settings
from core.front_page import first_page
from core.i18n import tr
from core.names import author_key, byline

REVIEW = "待核对"
_EMAIL = re.compile(r"[\w.+%-]+@[\w.-]+\.[a-z]{2,}", re.IGNORECASE)
_MARKER = re.compile(
    r"\bcorresponding\s+authors?\b|\bcorrespondence\s+(?:to|should be addressed to)\b|通\s*[讯信]\s*作\s*者",
    re.IGNORECASE,
)
_STAR = r"[*∗⁎]"


def _parts(text):
    return [part.strip() for part in re.split(r"[;；、\n]", text) if part.strip()]


def _mailboxes(text):
    # 逗号可分隔邮箱，但英文姓名中的逗号必须保留给 author_key。
    return _parts(re.sub(r"[,，]", ";", text))


@dataclass(frozen=True)
class Profile:
    names: str = ""
    emails: str = ""

    @classmethod
    def load(cls):
        try:
            prefs = settings.read_preferences()
        except RecursionError:
            return cls()
        return cls(*(v if isinstance(v, str) else "" for v in (
            prefs.get("author_names"), prefs.get("author_emails")
        )))

    @cached_property
    def aliases(self):
        return frozenset(key for name in _parts(self.names) if (key := author_key(name)))

    def validate(self):
        if self.names or self.emails:
            if not self.aliases or any(not author_key(n) or len(n) > 120 for n in _parts(self.names)):
                raise ValueError(tr("请填写本人姓名，多种署名用分号分隔。",
                                    "Enter your full name. Separate name variants with semicolons."))
            emails = _mailboxes(self.emails)
            if self.emails and (not emails or any(not _EMAIL.fullmatch(m) for m in emails)):
                raise ValueError(tr("请检查邮箱地址，多个邮箱用分号或逗号分隔。",
                                    "Check your email addresses. Separate them with semicolons or commas."))

    def save(self):
        self.validate()
        settings.write_preferences({"author_names": self.names, "author_emails": self.emails})


def position(row, aliases):
    if not aliases:
        return None
    hits = [i for i, name in enumerate(byline(row), 1)
            if author_key(name.rstrip("*∗⁎†‡ ")) in aliases]
    if len(hits) > 1:
        return REVIEW
    return hits[0] if hits else None


def _patterns(profile):
    for name in profile.aliases:
        words = name.split()
        choices = [r"[ \t]*".join(map(re.escape, name)) if re.fullmatch(r"[\u3400-\u9fff]+", name)
                   else r"[ \t]+".join(map(re.escape, words))]
        if len(words) == 2:
            choices.append(re.escape(words[1]) + r"[ \t]*,[ \t]*" + re.escape(words[0]))
        yield re.compile(r"(?<![\w-])(?:" + "|".join(choices) + r")(?![^\W\d_]|[-'])", re.IGNORECASE)


def evidence(text, profile):
    """不把末位署名、普通联系邮箱、同一行其他作者的邮箱或单独星号当作依据。"""
    text = normalize("NFKC", text).replace("\r", "\n")
    names = list(_patterns(profile))
    emails = {mail.casefold() for mail in _mailboxes(profile.emails)}
    marked = False
    for match in _MARKER.finditer(text):
        line = text[:match.start()].rsplit("\n", 1)[-1].strip()
        tail = text[match.end():].split("\n", 1)[0].strip()
        if re.fullmatch(_STAR, line) and not tail.strip(" .。:"):
            marked = True
            continue
        if not tail.strip(" :"):
            tail = text[match.end():].lstrip(" :\t\n").split("\n", 1)[0]
        tail = re.sub(r"^[\s:.,\-—(]*(?:(?:is|are|dr\.|prof\.)\s+)?", "", tail, flags=re.IGNORECASE)
        # 合列多个通讯作者时只检查该句列举的名字，不把后续联系人邮箱误作本人证据。
        candidates = [tail]
        if match[0].lower().endswith("authors") or match[0].startswith("通"):
            declaration = re.split(r"[。!?]|\.\s", tail)[0]
            candidates.extend(re.split(r"[,;、]\s*(?:and\s+)?|\s+and\s+|和", declaration,
                                       flags=re.IGNORECASE)[1:])
        if any(name.match(candidate) for name in names for candidate in candidates):
            return "通讯作者标注匹配姓名"
        contact = re.sub(r"^(?:e-?mail(?: address)?|电子邮箱|邮箱)\s*[:：]?\s*", "", tail, flags=re.IGNORECASE)
        email = _EMAIL.match(contact)
        if email and email[0].casefold() in emails:
            return "通讯作者标注匹配邮箱"
    if marked:
        for name in names:
            if re.search(name.pattern + r"[\d \t,]{0,8}" + _STAR, text, re.IGNORECASE):
                return "署名星号对应通讯作者脚注"
    return ""


def inspect_pdf(db_path, row, profile):
    """仅检查列表所示 PDF 的首页。没有可核实的证据时保留未知状态。"""
    text, problem = first_page(db_path, row)
    if problem:
        return "", problem
    found = evidence(text, profile)
    return found, found or "未发现明确通讯作者标注"


@dataclass(frozen=True)
class Decision:
    rank: int | None = None
    contact: str = ""
    evidence: str = ""

    def values(self, row, aliases):
        matched = position(row, aliases)
        rank = self.rank or matched
        contact = self.contact
        if not contact and self.evidence:
            contact = "是" if isinstance(matched, int) and rank == matched else REVIEW
        return rank, contact


def key_for(row, profile):
    # 不存 PDF 原文、路径或作者资料。题录、附件或本人资料变更后重新判断。
    values = [profile.names, profile.emails, *(row.get(k) for k in (
        "id", "title", "doi", "authors", "file_path", "sha256"
    ))]
    return hashlib.sha256(json.dumps(values, default=str).encode()).hexdigest()


def _file(db_path):
    digest = hashlib.sha256(str(Path(db_path).absolute()).encode()).hexdigest()
    return settings.config_dir() / f"authorship-{digest}.json"


def read_cache(db_path):
    path = _file(db_path)
    if path.is_symlink():
        raise ValueError(tr("署名记录为符号链接，请检查配置目录。",
                            "The authorship file is a symbolic link. Check your settings folder."))
    try:
        data = settings._read_file(path)
    except FileNotFoundError:
        return {}
    result = {}
    for key, value in data.items():
        try:
            item = Decision(**value)
        except TypeError as exc:
            raise ValueError(tr("署名记录格式有误。", "Invalid authorship file.")) from exc
        if (item.rank is not None and (type(item.rank) is not int or item.rank < 1)
                or item.contact not in ("", "是", "否") or not isinstance(item.evidence, str)):
            raise ValueError(tr("署名记录格式有误。", "Invalid authorship file."))
        result[key] = item
    return result


def save_cache(db_path, original, changes):
    path = _file(db_path)
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    lock = QLockFile(str(path) + ".lock")
    if not lock.tryLock(100):
        raise ValueError(tr("署名记录正在写入或配置目录不可写。",
                            "The authorship file is busy or the settings folder is read-only."))
    try:
        current = read_cache(db_path)
        for key, decision in changes.items():
            if current.get(key) != original.get(key) and current.get(key) != decision:
                raise ValueError(tr("其他窗口已修改署名，请重新打开后核对。",
                                    "Authorship changed in another window. Reopen this dialog to review it."))
            if decision == Decision():
                current.pop(key, None)
            else:
                current[key] = decision
        settings._write_file(path, {k: asdict(v) for k, v in current.items()})
    finally:
        lock.unlock()


def authorship_map(db_path, rows):
    profile = Profile.load()
    aliases = profile.aliases
    if not aliases or not db_path:
        return {}
    try:
        profile.validate()
        cache = read_cache(db_path)
    except (ValueError, OSError, RecursionError):
        return {}
    default = Decision()
    return {row["id"]: (cache.get(key_for(row, profile), default) if cache else default).values(row, aliases)
            for row in rows}
