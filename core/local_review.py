"""已入库的论文从附件离线重提题录，不重新导入或重绑 PDF。"""
from collections import Counter
from dataclasses import dataclass, replace

from core.attachments import _file_state
from core.doi import valid_doi
from core.metadata import BATCH_FIELDS, LABELS, Suggestion, clean_fields, differences
from core.names import same_authors
from core.paper_files import PaperFiles, _check_snapshot, list_paper_files
from core.paths import attachment_path
from core.scanner import compute_sha256


@dataclass(frozen=True)
class PDFSuggestion(Suggestion):
    snapshot: PaperFiles
    manual: frozenset

    @property
    def defaults(self):
        return super().defaults - self.manual


def _verify_pdf(snapshot):
    source = snapshot.files[0]
    path = attachment_path(snapshot.library.path.parent, source.path)
    if (not path or not path.is_file() or _file_state(path) != source.file_state
            or compute_sha256(path) != source.sha256.lower() or _file_state(path) != source.file_state):
        raise ValueError(f"论文 #{snapshot.paper_id} 的 PDF 已变更，请检查附件后再试。")
    return path


def _model_comparison(local, verified, used_ocr):
    """比较本机提取值与核实过的建议，界面上只显示字段名。"""
    groups = {}
    for key, value in verified.items():
        if key not in local:
            label = "仅模型提取"
        elif local[key] == value or (key == "authors" and same_authors(local[key], value)):
            label = "与本地一致"
        else:
            label = "与本地不同"
        groups.setdefault(label, []).append(LABELS[key])
    origin = "首页 OCR 文字" if used_ocr else "首页文字"
    summary = "，".join(f"{label}（{'、'.join(keys)}）" for label, keys in groups.items())
    return f"已对照{origin}。{summary}。"


def read_front(db, batch, paper, *, allow_unattached=False):
    """多种核对方式共用同一份已验证的附件。失败时返回可直接展示的原因。"""
    from core.extractor import extract_metadata_from_pdf

    pid = paper["id"]
    snapshot = list_paper_files(db, pid)
    if snapshot.library != batch.library or snapshot.record_state != tuple(paper.values()):
        return Suggestion(paper, {}, "论文或文献库已变更，请刷新列表。")
    if not snapshot.files:
        if allow_unattached and not (batch.displayed or {}).get(pid, (None,))[0]:
            return snapshot, {}
        return Suggestion(paper, {}, "未关联 PDF。请先添加附件。")
    source = snapshot.files[0]
    if not source.available:
        return Suggestion(paper, {}, "首份 PDF 已失效。请先重新定位，不会改用其他附件。")
    if batch.displayed is not None and batch.displayed.get(pid) != (source.path, source.sha256):
        return Suggestion(paper, {}, "当前附件与列表不一致，请刷新后重新核对。")
    if source.owners != (pid,):
        return Suggestion(paper, {}, "多篇论文共用此 PDF，请先在文献库检查中核对。")
    if not source.sha256 or len(source.sha256) != 64:
        return Suggestion(paper, {}, "附件缺少完整指纹，请先重新扫描。")
    path = _verify_pdf(snapshot)
    meta = extract_metadata_from_pdf(str(path))
    if _file_state(path) != source.file_state:
        return Suggestion(paper, {}, "读取期间 PDF 已变更，已跳过。")
    if meta.get("error"):
        return Suggestion(paper, {}, f"无法读取 PDF。{meta['error']}")
    return snapshot, meta


def suggest_pdf(db, batch, paper, *, model_settings=None):
    from core.resolver import titles_conflict

    loaded = read_front(db, batch, paper)
    if isinstance(loaded, Suggestion):
        return loaded
    snapshot, meta = loaded
    source = snapshot.files[0]
    pid = paper["id"]
    notes = [f"本地附件    {source.path}"]
    values = clean_fields(meta, BATCH_FIELDS["pdf"])
    if model_settings is not None:
        from core.model_review import model_fields

        pdf_doi, old_doi = valid_doi(meta.get("doi")), valid_doi(paper.get("doi"))
        if pdf_doi and old_doi and pdf_doi.casefold() != old_doi.casefold():
            return Suggestion(paper, {}, "附件 DOI 与原记录不符，未发送文本。")
        verified = model_fields(meta.get("text"), model_settings, notes=notes)
        if not verified:
            return Suggestion(paper, {}, "\n".join(notes))
        notes.append(_model_comparison(values, verified, meta.get("local_ocr")))
        values = verified
    if meta.get("doi_uncertain"):
        values.pop("doi", None)
        notes.append("DOI 存在歧义，未采用。")
    doi = (values.get("doi") or "").casefold()
    current = (valid_doi(paper.get("doi")) or "").casefold()
    if doi and current:
        if doi != current:
            return Suggestion(paper, {}, f"PDF 的 DOI（{doi}）与当前记录不符，请先核对附件。")
        values.pop("doi")
    elif doi:
        owner = db.get_paper_by_doi(doi)
        if owner and owner["id"] != pid:
            values.pop("doi")
            notes.append(f"DOI 已归属论文 #{owner['id']}，请在文献库检查中核对。")
    values = differences(paper, values)
    manual = set(values) if model_settings is not None else set()
    if titles_conflict(paper.get("title"), values.get("title")):
        manual.update(values)
        notes.append("PDF 题名与当前记录明显不符，请先核实附件，再逐项勾选。")
    # 模型核对只以发送的首页文字为依据，不沿用本机提取的文件名提示。
    if model_settings is None:
        for key, origin in (("filename_hints", "文件名"), ("ocr_fields", "本地 OCR")):
            keys = [k for k in values if k in (meta.get(key) or ())]
            if keys:
                manual.update(keys)
                notes.append(f"{'、'.join(LABELS[k] for k in keys)}取自{origin}，请手动核对。")
    if len(snapshot.files) > 1:
        manual.update(values)
        notes.append("存在多份附件，仅提取列表显示的首份 PDF，请逐项勾选。")
    if not values:
        notes.append("没有可更新的字段。" if meta.get("text") else "未提取到可用文字，请核对原件或尝试 OCR。")
    return PDFSuggestion(paper, values, "\n".join(notes), snapshot, frozenset(manual))


def exclude_duplicate_dois(results, *, online=False):
    """同批多个附件存在相同 DOI 时，不让第一次写入决定归属。"""
    counts = Counter(r.values["doi"].casefold() for r in results if "doi" in r.values)
    for i, result in enumerate(results):
        if "doi" in result.values and counts[result.values["doi"].casefold()] > 1:
            if online:
                results[i] = replace(result, values={}, note=result.note + "\n多条记录命中同一 DOI，已跳过，请先核对版本。")
                continue
            results[i] = replace(result, values={k: v for k, v in result.values.items() if k != "doi"},
                                 note=result.note + "\n本批多篇论文的 DOI 相同，已跳过 DOI。")


def check_files(batch, updates, reviewed):
    """按预览中的字段和附件验证实际勾选项，耗时的文件读取在写锁之外完成。"""
    sources = {r.paper["id"]: r for r in reviewed if isinstance(r, PDFSuggestion)}
    snapshots = []
    for pid, fields in updates.items():
        source = sources.get(pid)
        if (not source or source.snapshot.library != batch.library or source.snapshot.paper_id != pid
                or not fields.items() <= source.values.items()):
            raise ValueError("选中的字段或附件不属于本次 PDF 预览。")
        if source.snapshot.files:
            _verify_pdf(source.snapshot)
        snapshots.append(source.snapshot)
    return snapshots


def check_links(conn, db, snapshots, updates):
    for snapshot in snapshots:
        _check_snapshot(conn, db, snapshot)
    # SQLite 的唯一约束不包括 DOI 大小写、前缀及历史库中的多种 URL 写法。
    owners = {}
    for pid, fields in updates.items():
        if "doi" in fields:
            doi = fields["doi"].casefold()
            if doi in owners:
                raise ValueError("本批多篇论文的 DOI 相同，请先核对。")
            owners[doi] = pid
    if owners:
        for pid, raw in conn.execute("SELECT id, doi FROM papers WHERE doi IS NOT NULL"):
            doi = (valid_doi(raw) or "").casefold()
            if doi in owners and owners[doi] != pid:
                raise ValueError(f"DOI 已关联论文 #{pid}，已取消本批更新。")
