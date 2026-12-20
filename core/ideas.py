"""保存在本机的研究想法。素材只记录路径或网页链接。"""
import os
from dataclasses import asdict, dataclass, field
from pathlib import Path
from uuid import uuid4

from PySide6.QtCore import QLockFile, QUrl

from core import settings

STAGES = ("待验证", "进行中", "已搁置")


def web_link(value):
    if not isinstance(value, str) or any(c.isspace() or ord(c) < 32 for c in value):
        return False
    url = QUrl(value, QUrl.StrictMode)
    return bool(url.isValid() and url.scheme() in ("http", "https") and url.host() and not url.userInfo())


def local_path(value):
    return (isinstance(value, str) and "\0" not in value and not value.startswith(("//", "\\\\"))
            and os.path.isabs(value))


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
        if not isinstance(self.sources, tuple) or not all(local_path(s) or web_link(s) for s in self.sources):
            raise ValueError("请添加本机文件、文件夹或 HTTP(S) 网页链接。")

    def label(self):
        text = self.title.strip() or self.note.strip() or self.analysis.strip()
        if text:
            return text.splitlines()[0]
        if self.sources:
            source = self.sources[0]
            return Path(source).name if local_path(source) else QUrl(source).host()
        return "未命名想法"

    def matches(self, query):
        text = "\n".join((self.title, self.note, self.analysis, self.stage, *self.sources)).casefold()
        return all(word in text for word in query.casefold().split())


class IdeaStore:
    def __init__(self):
        self.path = settings.config_dir() / "research_ideas.json"
        self.entries = self._read()

    def _read(self):
        if self.path.is_symlink():
            raise ValueError("研究想法文件是符号链接，请检查配置目录。")
        try:
            data = settings._read_file(self.path)
            if set(data) != {"ideas"} or not isinstance(data["ideas"], list):
                raise ValueError
            entries = {}
            for row in data["ideas"]:
                if set(row) != set(Idea.__dataclass_fields__) or not isinstance(row["sources"], list):
                    raise ValueError
                row["sources"] = tuple(row["sources"])
                idea = Idea(**row)
                if idea.id in entries:
                    raise ValueError
                entries[idea.id] = idea
            return entries
        except FileNotFoundError:
            return {}
        except (TypeError, ValueError, RecursionError) as exc:
            raise ValueError("请检查 research_ideas.json 的内容。原文件已保留。") from exc

    def save(self, idea):
        if self.entries.get(idea.id) != idea:
            self._write(idea.id, idea)

    def remove(self, key):
        if key not in self.entries:
            raise ValueError("想法已不存在，请刷新。")
        self._write(key, None)

    def _write(self, key, idea):
        self.path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        lock = QLockFile(str(self.path) + ".lock")
        if not lock.tryLock(100):
            raise ValueError("研究想法正在保存或配置目录不可写，请稍后重试。")
        try:
            entries = self._read()
            if self.entries != entries:
                raise ValueError("研究想法已在其他窗口变更。请复制要保留的文字，放弃本次编辑后刷新。")
            if idea is None:
                del entries[key]
            elif key not in entries:
                entries = {key: idea, **entries}
            else:
                entries[key] = idea
            settings._write_file(self.path, {"ideas": [asdict(item) for item in entries.values()]})
            self.entries = entries
        finally:
            lock.unlock()
