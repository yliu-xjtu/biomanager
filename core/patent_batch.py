"""按筛选快照核对证书。只补缺项，姓名有歧义时交回详情页核对。"""
import re
from collections import defaultdict
from dataclasses import dataclass, replace
from types import MappingProxyType
from unicodedata import normalize

import fitz

from core.attachments import _IMAGE_TYPES, _file_state
from core.local_ocr import local_ocr_page
from core.names import is_organization
from core.patent_fields import (
    _layout_text,
    _number_conflicts,
    checked_number,
    is_certificate,
    number_key,
    ocr_number,
    parse,
    read_form,
    uncertain_names,
)
from core.patent_model import patent_model_fields
from core.paths import attachment_path
from core.scanner import compute_sha256
from db.maintenance import (
    LibraryFile,
    library_file,
    maintenance_transaction,
    read_snapshot,
    safety_backup,
)

MODEL_LIMIT = 300
_IDS = ("patent_number", "grant_number")


def _empty(value):
    return not str(value or "").strip()


@dataclass(frozen=True)
class PatentItem:
    record: dict
    changes: dict
    reason: str
    numbers: tuple = ()
    fingerprint: tuple = ()

    def __post_init__(self):
        for key in ("record", "changes"):
            object.__setattr__(self, key, MappingProxyType(dict(getattr(self, key))))

    @property
    def needs_inventors(self):
        names = self.changes.get("inventors") or self.record.get("inventors")
        return _empty(names) or uncertain_names(names)


@dataclass(frozen=True)
class PatentBatch:
    library: LibraryFile
    items: tuple
    cancelled: bool = False

    @property
    def ready(self):
        return tuple(item for item in self.items if item.changes)


def _file(library, record):
    path = attachment_path(library.path.parent, record.get("file_path") or "")
    if not path or not path.is_file() or path.suffix.lower() not in _IMAGE_TYPES | {".pdf"}:
        raise ValueError("没有可读取的证书，请先重新定位。")
    return path.resolve(strict=True)


def _fingerprint(path):
    state = _file_state(path)
    digest = compute_sha256(path)
    if _file_state(path) != state:
        raise ValueError("证书在读取期间已变更。")
    return path, state, digest


def _read(path, cancelled):
    # 扫描件可能有不可见的自动 OCR 层，不将它视作可靠的排版文字。
    if path.suffix.lower() == ".pdf":
        with fitz.open(path) as document:
            page = document[0]
            text = page.get_text()
            if is_certificate(text) and all(s["type"] != 3 and s.get("opacity", 1) > 0 for s in page.get_texttrace()):
                return (text,)
    page = local_ocr_page(path)
    return (page, "" if cancelled() else read_form(path))


def _key(text):
    return "".join(normalize("NFKC", str(text or "")).split())


def _evidence(record, readings):
    if not all(is_certificate(text) for text in readings) or _number_conflicts(readings):
        raise ValueError("证书识别不足或编号冲突，请核对原件。")
    fields = [parse(text) for text in readings]
    for text, row in zip(readings, fields):
        number = ocr_number(text) if len(readings) > 1 else checked_number(row["patent_number"])
        if row["patent_number"] and not number:
            raise ValueError("专利号校验未通过。")
        row["patent_number"] = number
        if row["title"] and record["title"] and _key(row["title"]) != _key(record["title"]):
            raise ValueError("证书名称与当前记录不同。")

    common = {}
    numbers = set()
    for key in _IDS:
        values = {number_key(row[key]) for row in fields if row[key]}
        old = number_key(record[key])
        if old and values and values != {old}:
            raise ValueError("证书编号与当前记录不符。")
        numbers.update(values)
        if len(values) == 1 and all(row[key] for row in fields):
            common[key] = fields[0][key]
    if any(number_key(record[k]) for k in _IDS):
        if not any(number_key(record[k]) == number_key(v) for k, v in common.items()):
            raise ValueError("未能用记录中的编号核实证书。")
    else:
        # 没有任何旧编号时仅凭文件名或题名不足以建立对应。
        matches = any(not _empty(record[k]) and all(_key(r[k]) == _key(record[k]) for r in fields)
                      for k in ("application_date", "grant_date", "patentee"))
        if not (common.get("patent_number") and matches and not _empty(record["title"])
                and all(row["title"] for row in fields)):
            raise ValueError("缺少可核实的编号、题名或日期等证据。")
    names = {row["inventors"] for row in fields}
    return tuple(numbers), common.get("patent_number"), names.pop() if len(names) == 1 else None


def _valid_names(value):
    names = (value or "").split(";")
    return (1 <= len(names) <= 60 and len(names) == len(set(names))
            and all(re.fullmatch(r"[\u3400-\u9fff]{2,4}", n) and not is_organization(n)
                    and n not in ("未知", "不详", "发明人", "设计人", "不公开", "匿名") for n in names))


def _split(names, readings, settings):
    # 模型只看到本栏。原文无分隔证据时不凭模型猜姓名边界。
    excerpt = "发明人：" + names
    if (not settings or len(excerpt) > MODEL_LIMIT or not re.fullmatch(r"[\u3400-\u9fff;]+", names)
            or not uncertain_names(names) or is_organization(names)):
        return None
    for text in readings:
        front = re.split(r"申请\s*(?:日\s*)?时", _layout_text(text), maxsplit=1)[0]
        match = re.search(r"(?:发\s*明\s*人|设\s*计\s*人)[:\s]+([\u3400-\u9fff;,、 \t]+)", front)
        if not match:
            continue
        spaced = re.sub(r"[;,、 \t]+", ";", match[1].strip(";,、 \t"))
        if not _valid_names(spaced) or spaced.replace(";", "") != names.replace(";", ""):
            continue
        verified = patent_model_fields(excerpt, settings).get("inventors")
        return spaced if verified == spaced else None
    return None


def _owners(records, items=()):
    owners = defaultdict(set)
    for row in records:
        for key in _IDS:
            if number_key(row[key]):
                owners[number_key(row[key])].add(row["id"])
    for item in items:
        for number in item.numbers:
            owners[number].add(item.record["id"])
    return owners


def _inspect(library, record, cancelled):
    if not (_empty(record["inventors"]) or _empty(record["patent_number"])):
        return PatentItem(record, {}, "已有姓名及编号，不自动覆盖。"), None
    path = _file(library, record)
    fingerprint = _fingerprint(path)
    readings = _read(path, cancelled)
    if _file(library, record) != path or _file_state(path) != fingerprint[1]:
        raise ValueError("证书在读取期间已变更。")
    numbers, number, names = _evidence(record, readings)
    changes = {}
    pending = None
    if number and _empty(record["patent_number"]):
        changes["patent_number"] = number
    if names and _empty(record["inventors"]):
        if _valid_names(names):
            changes["inventors"] = names
        else:
            pending = names, readings
    source = "证书文字层" if len(readings) == 1 else "全页和表格编号一致"
    return PatentItem(record, changes, source, numbers, fingerprint), pending


def prepare_patents(db, records, *, model_settings=None, cancelled=None, progress=None):
    """在工作线程只读分析当前列表。取消后整批丢弃，不产生可写入的部分结果。"""
    cancelled = cancelled or (lambda: False)
    library = library_file(db)
    stopped = PatentBatch(library, (), True)
    with read_snapshot(db) as conn:
        current = {row["id"]: dict(row) for row in conn.execute("SELECT * FROM patents")}
    records = tuple(dict(r) for r in records)
    if len({r["id"] for r in records}) != len(records) or any(current.get(r["id"]) != r for r in records):
        raise ValueError("筛选结果已变化，请刷新后重新核对。")
    items, pending = [], {}
    for index, record in enumerate(records):
        if cancelled():
            return stopped
        try:
            item, split = _inspect(library, record, cancelled)
            if split and model_settings:
                pending[index] = split
        except ValueError as exc:
            item = PatentItem(record, {}, str(exc))
        except (OSError, RuntimeError, IndexError, fitz.mupdf.FzErrorBase):
            item = PatentItem(record, {}, "证书读取失败，请核对原件。")
        items.append(item)
        if progress:
            progress(index + 1, len(records))

    owners = _owners(current.values(), items)
    for i, item in enumerate(items):
        if cancelled():
            return stopped
        if any(len(owners[key]) > 1 for key in item.numbers):
            items[i] = replace(item, changes={}, reason="编号与库内或同批其他记录重复。")
            continue
        if i in pending:
            path = _file(library, item.record)
            if (library_file(db) != library or (path, _file_state(path)) != item.fingerprint[:2]
                    or db.get_patent_by_id(item.record["id"]) != item.record):
                raise ValueError("记录或证书已变化，请刷新后重新核对。")
            names = _split(*pending[i], model_settings)
            if names:
                item = replace(item, changes={**item.changes, "inventors": names}, reason=item.reason + "，模型分隔与原文一致")
        if item.numbers and item.needs_inventors:
            item = replace(item, reason=item.reason + "，姓名待核对")
        if item.numbers and _empty(item.record["patent_number"]) and "patent_number" not in item.changes:
            item = replace(item, reason=item.reason + "，专利号待核对")
        items[i] = item
    if library_file(db) != library:
        raise ValueError("文献库已切换，请重新核对。")
    return stopped if cancelled() else PatentBatch(library, tuple(items))


def apply_patents(db, batch):
    """所见记录、附件、编号均未变化时，共用一个备份和事务。"""
    ready = batch.ready
    if batch.cancelled or not ready or library_file(db) != batch.library:
        raise ValueError("没有可写入的结果或文献库已变更。")
    for item in ready:
        if _fingerprint(_file(batch.library, item.record)) != item.fingerprint:
            raise ValueError("证书已变更，请重新核对。")
    with maintenance_transaction(db) as conn:
        if library_file(db) != batch.library:
            raise ValueError("文献库已切换，请重新核对。")
        current = {row["id"]: dict(row) for row in conn.execute("SELECT * FROM patents")}
        owners = _owners(current.values(), ready)
        for item in ready:
            changes = item.changes
            if (current.get(item.record["id"]) != item.record or not changes.keys() <= {"inventors", "patent_number"}
                    or any(not _empty(item.record[k]) for k in changes)
                    or any(len(owners[key]) > 1 for key in item.numbers)
                    or ("inventors" in changes and not _valid_names(changes["inventors"]))
                    or ("patent_number" in changes and not checked_number(changes["patent_number"]))):
                raise ValueError("记录已变化或编号重复，请重新核对。")
        backup = safety_backup(db, "patents")
        for item in ready:
            pid = item.record["id"]
            db.update_patent(pid, connection=conn, **item.changes)
            saved = conn.execute("SELECT * FROM patents WHERE id=?", (pid,)).fetchone()
            if not saved or any(saved[k] != v for k, v in item.changes.items()):
                raise ValueError("专利未完整写入，已撤回本次修改。")
        for item in ready:
            path = _file(batch.library, item.record)
            if (path, _file_state(path)) != item.fingerprint[:2]:
                raise ValueError("证书已变更，已撤回本次修改。")
    return len(ready), str(backup)
