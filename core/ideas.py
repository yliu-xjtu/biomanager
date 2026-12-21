"""研究想法。素材只记录路径或网页链接。"""
from dataclasses import asdict, dataclass, field, replace
from uuid import uuid4

from PySide6.QtCore import QLockFile, QUrl

from core import settings
from core.favorites import local_path, stored_path
from core.folder_mapping import folder_map

STAGES = ("待验证", "进行中", "已搁置")
_NAME = "research_ideas.json"


def web_link(value):
    if not isinstance(value, str) or any(c.isspace() or ord(c) < 32 for c in value):
        return False
    url = QUrl(value, QUrl.StrictMode)
    return bool(url.isValid() and url.scheme() in ("http", "https") and url.host() and not url.userInfo())


@dataclass(frozen=True)
class Idea:
    id: str = field(default_factory=lambda: uuid4().hex)
    title: str = ""
    note: str = ""
    stage: str = STAGES[0]
    sources: tuple[str, ...] = ()
    analysis: str = ""

    def __post_init__(self):
        for value in (self.id, self.title, self.note, self.stage, self.analysis):
            if not isinstance(value, str) or "\0" in value:
                raise ValueError("文字中含有无效字符。")
        if not self.id or "\n" in self.title or "\r" in self.title or self.stage not in STAGES:
            raise ValueError("请检查想法标题或状态。")
        if not isinstance(self.sources, tuple) or not all(stored_path(s) or web_link(s) for s in self.sources):
            raise ValueError("请添加本机文件、文件夹或 HTTP(S) 网页链接。")

    def label(self):
        text = self.title.strip() or self.note.strip() or self.analysis.strip()
        if text:
            return text.splitlines()[0]
        if self.sources:
            source = self.sources[0]
            path = stored_path(source)
            return path.name if path else QUrl(source).host()
        return "未命名想法"

    def matches(self, query, local_sources=()):
        text = "\n".join((self.title, self.note, self.analysis, self.stage, *self.sources, *local_sources)).casefold()
        return all(word in text for word in query.casefold().split())


def parse_ideas(data):
    if not isinstance(data, dict) or set(data) != {"ideas"} or not isinstance(data["ideas"], list):
        raise ValueError
    entries = {}
    for row in data["ideas"]:
        if not isinstance(row, dict) or set(row) != set(Idea.__dataclass_fields__) or not isinstance(row["sources"], list):
            raise ValueError
        idea = Idea(**{**row, "sources": tuple(row["sources"])})
        if idea.id in entries:
            raise ValueError
        entries[idea.id] = idea
    return entries


class IdeaStore:
    def __init__(self, db=None):
        self._store = None
        if db is not None:
            from db.advanced import AdvancedStore
            self._store = AdvancedStore(db)
        else:
            self.path = settings.config_dir() / _NAME
        self.entries = self._read()[1]

    def _read(self):
        if self._store is not None:
            data = self._store.snapshot()[_NAME]
            return data, parse_ideas(data)
        if self.path.is_symlink():
            raise ValueError("研究想法文件是符号链接，请检查配置目录。")
        try:
            data = settings._read_file(self.path)
            return data, parse_ideas(data)
        except FileNotFoundError:
            return {"ideas": []}, {}
        except (TypeError, ValueError, RecursionError) as exc:
            raise ValueError("请检查 research_ideas.json 的内容。原文件已保留。") from exc

    def save(self, idea):
        previous = self.entries.get(idea.id)
        added = set(idea.sources).difference(previous.sources if previous else ())
        # Only translate new local choices. Editing a note must never rebind earlier sources.
        if added:
            if any(not local_path(s) and not web_link(s) for s in added):
                raise ValueError("请添加本机文件、文件夹或 HTTP(S) 网页链接。")
            if self._store is not None:
                mapper = folder_map(self._store.db)
                idea = replace(idea, sources=tuple(
                    mapper.shared(s) if s in added and local_path(s) else s for s in idea.sources
                ))
        if previous != idea:
            self._write(idea.id, idea)
        return idea

    def remove(self, key):
        if key not in self.entries:
            raise ValueError("想法已不存在，请刷新。")
        self._write(key, None)

    def _write(self, key, idea):
        if self._store is not None:
            self._commit(key, idea)
            return
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = QLockFile(str(self.path) + ".lock")
        if not lock.tryLock(100):
            raise ValueError("研究想法正在保存或配置目录不可写，请稍后重试。")
        try:
            self._commit(key, idea)
        finally:
            lock.unlock()

    def _commit(self, key, idea):
        expected, entries = self._read()
        if self.entries != entries:
            raise ValueError("研究想法已在其他窗口变更。请复制要保留的文字，放弃本次编辑后刷新。")
        if idea is None:
            del entries[key]
        elif key not in entries:
            entries = {key: idea, **entries}
        else:
            entries[key] = idea
        data = {"ideas": [{**asdict(item), "sources": list(item.sources)} for item in entries.values()]}
        if self._store is not None:
            self._store.save(_NAME, data, expected=expected)
        else:
            settings._write_file(self.path, data)
        self.entries = entries
