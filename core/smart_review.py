"""发现可疑题录，按用户授权交叉核对。结果仅供预览，不自动写入。"""
import re
from dataclasses import dataclass, field
from datetime import date

from core.doi import valid_doi
from core.extractor import _usable_title, extract_doi_from_text, extract_title_from_ocr
from core.local_review import PDFSuggestion, _verify_pdf, read_front
from core.metadata import BATCH_FIELDS, LABELS, Suggestion, clean_fields, empty
from core.names import author_key, author_keys
from core.resolver import normalize_title, titles_conflict


@dataclass(frozen=True)
class SmartOptions:
    online: bool = False
    model: dict | None = field(default=None, repr=False)
    reread: bool = True
    manual: bool = False


_CONTINUATION = "作者疑似题名续行"
_SOLO = "仅一位署名，请确认是否独著"
_TITLE_PART = re.compile(
    r"^(?:based on|hidden in|using |for (?:the |a )?|via |with |toward[s]? |"
    r"a (?:new |novel |survey )|基于|一种|面向)"
    r"|\b(?:estimator|learning|detection|network|attacks?|analysis|systems?|schemes?)\b"
    r"|(?:方法|算法|研究|系统|模型|技术)$", re.IGNORECASE)
_CUT = re.compile(r"(?:\.{3}|…|[:：]|[-–]|\b(?:and|from|via|for|of|in|using|based on))\s*$", re.IGNORECASE)
_VENUE = re.compile(r"^(?:https?://|www\.|journal homepage|contents lists available|unknown$|未知$)", re.IGNORECASE)


def _names(value):
    return author_keys(value)


def _byline_issue(value):
    if empty(value):
        return "作者缺失"
    if re.search(r"@|(?:^|[ ,])(?:member|fellow|et al\.?|ieee)\b|(?:等|…|\.\.\.)$|大学|学院|\bUniversity\b",
                 value, re.IGNORECASE):
        return "署名含机构、身份标记或省略"
    if re.search(r"[^;；、\s]\s*[;；、]\s*[^;；、\s]", value):
        return ""
    if not author_key(value):
        return "作者缺失"
    if _TITLE_PART.search(value) or _CUT.search(value):
        return _CONTINUATION
    if len(_names(value)) < 2:
        return _SOLO
    return ""


def patent_issues(patent):
    from core.patent_fields import uncertain_names
    result = {}
    inventors = str(patent.get("inventors") or "").strip()
    if not inventors:
        result["inventors"] = "发明人缺失"
    elif uncertain_names(inventors):
        result["inventors"] = "发明人疑似连写"
    if empty(patent.get("patent_number")):
        result["patent_number"] = "专利号缺失"
    return result


def issues(paper):
    """只读取列表已有字段，筛选本身无需打开附件或联网。"""
    result = {}
    title = str(paper.get("title") or "").strip()
    if not _usable_title(title) or _CUT.search(title):
        result["title"] = "题名缺失或疑似截断"
    reason = _byline_issue(str(paper.get("authors") or "").strip())
    if reason:
        result["authors"] = reason
    year = str(paper.get("year") or "").strip()
    if not re.fullmatch(r"[12][0-9]{3}", year) or int(year) > date.today().year + 1:
        result["year"] = "年份缺失或异常"
    venue = str(paper.get("venue") or "").strip()
    if not venue or _VENUE.search(venue):
        result["venue"] = "缺少有效期刊或会议"
    return result


def _equivalent(key, value):
    if key == "authors":
        return _names(value)
    if key in ("title", "venue"):
        return normalize_title(value)
    return str(value).strip().casefold()


def _prefer_complete(key, candidates):
    """仅在作者顺序相同、或题名前缀完整吻合时采用较长结果。"""
    keys = [_equivalent(key, v) for _, v in candidates]
    longest = max(keys, key=len)
    if key in ("authors", "title") and all(k == longest[:len(k)] for k in keys):
        return longest
    return keys[0] if len(set(keys)) == 1 else None


def _combine(paper, readings, notes):
    values, sources, conflicts = {}, {}, []
    current = _names(paper.get("authors"))
    weak = _byline_issue(paper.get("authors") or "")
    for key in BATCH_FIELDS["smart"]:
        candidates = [(origin, row[key]) for origin, row in readings if row.get(key)]
        if key == "authors":
            candidates = [(s, v) for s, v in candidates if _byline_issue(v) in ("", _SOLO)]
        elif key == "year":
            candidates = [(s, v) for s, v in candidates if v <= date.today().year + 1]
        elif key == "title":
            candidates = [(s, v) for s, v in candidates if _usable_title(v) and not _CUT.search(v)]
        elif key == "venue":
            candidates = [(s, v) for s, v in candidates if not _VENUE.search(v)]
        if not candidates:
            continue
        pick = _prefer_complete(key, candidates)
        if pick is None:
            conflicts.append(LABELS[key])
            continue
        if not empty(paper.get(key)) and pick == _equivalent(key, paper[key]):
            continue
        if (key == "authors" and current and weak in ("", _SOLO)
                and (len(pick) <= len(current) or current != pick[:len(current)])):
            conflicts.append("作者或顺序")
            continue
        if key == "title" and _usable_title(paper.get(key) or ""):
            original = normalize_title(paper[key])
            if original.startswith(pick):
                continue
        for source, value in candidates:
            if _equivalent(key, value) == pick:
                values.setdefault(key, value)
                sources.setdefault(source, []).append(LABELS[key])
    if conflicts:
        notes.append("来源不一致，保留原值：" + "、".join(conflicts))
    notes.extend(f"{source} · {'、'.join(keys)}" for source, keys in sources.items())
    return values


def _local_fields(meta):
    fields = clean_fields(meta, BATCH_FIELDS["smart"])
    for key in meta.get("filename_hints") or ():
        fields.pop(key, None)
    if meta.get("doi_uncertain") or "doi" in (meta.get("ocr_fields") or ()) or meta.get("local_ocr"):
        fields.pop("doi", None)
    return fields


def _byline_from_text(text):
    from core.extractor import extract_authors_from_ocr
    authors = extract_authors_from_ocr(text)
    if authors and not _byline_issue(authors):
        return clean_fields({"authors": authors}, ("authors",))
    return {}


@dataclass(frozen=True)
class SmartSuggestion(PDFSuggestion):
    @property
    def defaults(self):
        # 重复 DOI 等后续校验有可能已经撤回了某些建议。
        return set(self.values) - self.manual


def _reliable(paper, snapshot, meta, readings, online, values):
    """判据依赖可复核的原文和索引。模型自报置信度、OCR 次数不作为依据。"""
    from core.model_review import LIMIT, _verified
    from core.resolver import _useful_title

    if not values or len(snapshot.files) > 1 or meta.get("doi_uncertain"):
        return set()
    current = _useful_title(paper.get("title"))
    title = values.get("title") or paper.get("title")
    full = _useful_title(title)
    misplaced = bool(current and _byline_issue(paper.get("authors") or "") == _CONTINUATION
                     and full == normalize_title(current + " " + paper["authors"]))
    # 只允许补空、按原顺序扩展首位作者，或把误放的题名后半句和正确署名一起恢复。
    allowed = {key for key in ("year", "venue", "authors") if empty(paper.get(key))}
    if misplaced and {"title", "authors"} <= values.keys():
        allowed.update(("title", "authors"))
    if "authors" in values:
        before, after = _names(paper.get("authors")), _names(values["authors"])
        if (len(before) == 1 and _byline_issue(paper.get("authors")) == _SOLO
                and len(after) > 1 and after[:1] == before):
            allowed.add("authors")
        if not all(after) or len(set(after)) < len(after) or len(after) < 2:
            allowed.discard("authors")
    original_doi = valid_doi(paper.get("doi"))
    local_doi = valid_doi(meta.get("doi"))
    same_doi = bool(original_doi and local_doi and not meta.get("local_ocr")
                    and original_doi.casefold() == local_doi.casefold())
    if not (same_doi or (current and full and (current == full or misplaced))):
        return set()
    text = meta.get("text") or ""
    # 文字层中的题头必须实际出现完整题名、按顺序出现每一个作者。
    fields = {**values, "title": title, "authors": (values.get("authors") or "").split(";")}
    if not fields.get("venue"):
        fields["venue"] = paper.get("venue")
    proof = _verified(fields, text[:LIMIT]) if text and not meta.get("local_ocr") else {}
    pdf_match = bool(same_doi or (full and full == _useful_title(proof.get("title"))))
    online_match = bool(online and full and full == _useful_title(online.values.get("title")))
    disputed = getattr(online, "disputed", ())
    trusted = set()
    for key in allowed.intersection(values).difference(disputed):
        chosen = _equivalent(key, values[key])
        sources = {s for s, row in readings if row.get(key) and _equivalent(key, row[key]) == chosen}
        index = online_match and "联网" in sources
        on_page = pdf_match and key in proof and _equivalent(key, proof[key]) == chosen
        # 出版社版式解析与题头原文互证，或公开索引与 PDF 相符。
        layout = bool(pdf_match and meta.get("layout") and not meta.get("local_ocr") and "PDF" in sources)
        confirmed = index and (key in getattr(online, "corroborated", ()) or on_page or layout)
        confirmed |= index and key in getattr(online, "doi_preferred", ())
        if key == "authors":
            confirmed |= on_page and bool(layout or {"大模型", "首页署名"} & sources)
        elif key == "title":
            confirmed |= on_page and bool(layout or "大模型" in sources)
        elif key in ("year", "venue"):
            confirmed |= bool(layout and (on_page or "authors" in proof))
            confirmed |= on_page and {"大模型", "PDF"} <= sources
        if confirmed:
            trusted.add(key)
    if misplaced and not {"title", "authors"} <= trusted:
        trusted.difference_update(("title", "authors"))
    return trusted


def suggest_smart(db, batch, paper, options, *, cancelled=lambda: False):
    """只向明确选择的服务发送必要字段，单个服务失败时保留其它来源的结果。"""
    from core.local_ocr import local_ocr_page
    from core.model_review import model_fields
    from core.online_review import suggest_online

    options = options or SmartOptions()
    problems = issues(paper)
    if not problems and not options.manual:
        return Suggestion(paper, {}, "未发现需要核对的字段，未联网。")
    loaded = read_front(db, batch, paper, allow_unattached=True)
    if isinstance(loaded, Suggestion):
        return loaded
    snapshot, meta = loaded
    notes = ["、".join(problems.values()) if problems else "按选择核对完整题录。"]
    local = _local_fields(meta)
    doi = valid_doi(paper.get("doi"))
    if not empty(paper.get("doi")) and not doi:
        return Suggestion(paper, {}, "当前 DOI 格式有误，请先核实。未联网。")
    if doi and local.get("doi") and doi.casefold() != local["doi"].casefold():
        return Suggestion(paper, {}, "PDF 与当前 DOI 不符，未联网。请先核对附件。")
    if _usable_title(paper.get("title") or "") and titles_conflict(paper.get("title"), local.get("title")):
        return Suggestion(paper, {}, "PDF 题名明显不符，未联网。请先核对附件。")
    if not snapshot.files:
        notes.append("未关联 PDF，仅能按原题录联网查询。")
    if len(snapshot.files) > 1:
        notes.append("仅核对列表显示的第一份 PDF。")
    if doi:
        local.pop("doi", None)
    elif local.get("doi"):
        owner = db.get_paper_by_doi(local["doi"])
        if owner and owner["id"] != paper["id"]:
            return Suggestion(paper, {}, f"附件 DOI 已归属论文 #{owner['id']}，请检查重复版本。")
    text = meta.get("text") or ""
    readings = [("本地 OCR" if meta.get("local_ocr") else "PDF", local)]
    if ("authors" in problems and _byline_issue(local.get("authors")) and text
            and (byline := _byline_from_text(text))):
        readings.append(("首页署名", byline))
    if (snapshot.files and "authors" in problems and options.reread and not meta.get("local_ocr")
            and all(_byline_issue(row.get("authors")) for _, row in readings) and not cancelled()):
        path = _verify_pdf(snapshot)
        try:
            ocr = local_ocr_page(str(path))
        except (OSError, ValueError, RuntimeError):
            notes.append("本地 OCR 不可用，保留文字层结果。")
            ocr = ""
        if ocr and not ocr.startswith("[OCR "):
            reference = doi or local.get("doi")
            seen = extract_doi_from_text(ocr)
            if ((seen and reference and seen.casefold() != reference.casefold())
                    or titles_conflict(local.get("title") or paper.get("title"), extract_title_from_ocr(ocr))):
                notes.append("OCR 复读的题名或 DOI 不符，已忽略。")
            else:
                if reread := _byline_from_text(ocr):
                    readings.append(("本地 OCR", reread))
                if not text.strip():
                    text = ocr
    online = None
    if options.online and not cancelled():
        # 查询只使用用户已看到的题名或能从文字层核实的 DOI，不上传 OCR 或模型猜测。
        query = dict(paper, doi=doi or local.get("doi"))
        try:
            online = suggest_online(db, query, include_matches=True)
        except (OSError, ValueError, RuntimeError, TypeError, KeyError):
            notes.append("联网查询失败，保留本地结果。")
        else:
            if online.values:
                readings.append(("联网", clean_fields(online.values, BATCH_FIELDS["smart"])))
            notes.append(online.note.replace("\n", " "))
    if options.model and text.strip() and not cancelled():
        # 本地或索引已补全、且没有冲突时，无需再发送首页文字。
        found = _combine(paper, readings, [])
        trusted = _reliable(paper, snapshot, meta, readings, online, found)
        if issues({**paper, **found}) or ("authors" in found and "authors" not in trusted):
            _verify_pdf(snapshot)
            try:
                model = model_fields(text, options.model, notes=notes)
            except (OSError, ValueError, RuntimeError, TypeError, KeyError):
                notes.append("模型不可用，保留其它来源的结果。")
            else:
                if model and not titles_conflict(local.get("title") or paper.get("title"), model.get("title")):
                    readings.append(("大模型", clean_fields(model, BATCH_FIELDS["model"])))
                elif model:
                    notes.append("模型题名与原文不符，已忽略模型建议。")
        else:
            notes.append("已有依据补齐可疑字段，未调用模型。")
    values = _combine(paper, readings, notes)
    if not values:
        notes.append("未找到可可靠补充的字段。")
    trusted = _reliable(paper, snapshot, meta, readings, online, values)
    if trusted:
        notes.append("已勾选可靠项：" + "、".join(LABELS[k] for k in values if k in trusted))
    return SmartSuggestion(paper, values, "\n".join(notes), snapshot, frozenset(values.keys() - trusted))
