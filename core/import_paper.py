"""新论文首次入库前按需核对题头，结果不包含用于归并的 DOI 或链接。"""
import re
from collections import defaultdict

from core.byline import plain_header, split_byline
from core.doi import valid_doi
from core.extractor import (
    _front_lines,
    _usable_title,
    extract_authors_from_ocr,
    extract_doi_from_text,
    extract_title_from_ocr,
    extract_venue_from_text,
    extract_year_from_text,
)
from core.metadata import BATCH_FIELDS, LABELS, clean_fields
from core.model_review import LIMIT, _verified
from core.names import is_organization
from core.publisher_front import _IMPRINT
from core.resolver import normalize_title, titles_conflict
from core.smart_review import (
    _CONTINUATION,
    _SOLO,
    _byline_issue,
    _equivalent,
    _names,
    _prefer_complete,
    issues,
)


def _clean(values):
    row = clean_fields(values, BATCH_FIELDS["model"])
    for key, reason in issues(row).items():
        if reason != _SOLO:
            row.pop(key, None)
    if "authors" in row:
        names = _names(row["authors"])
        if (not all(names) or len(names) != len(set(names)) or len(names) > 100
                or any(is_organization(name) or _byline_issue(name) != _SOLO for name in names)):
            row.pop("authors")
    return row


def _read(text):
    if not text:
        return {}
    venue = extract_venue_from_text(text)
    year = extract_year_from_text(text)
    # 期刊卷页行有别于会刊名称。不要把整行“刊名 卷 (年) 页码”写到刊物栏。
    for line in list(_front_lines(text))[:10]:
        if imprint := _IMPRINT.fullmatch(line):
            venue, year = imprint[1], int(imprint[4])
            text = text.replace(line, "", 1)
            break
    return _clean({"title": extract_title_from_ocr(text), "authors": extract_authors_from_ocr(text),
                   "year": year, "venue": venue})


def _doi_conflict(*values):
    return len({doi.casefold() for raw in values if (doi := valid_doi(raw))}) > 1


def _candidate_names(original):
    # 机构脚注或“等”不能掩盖仍然可知的第一作者。
    if _byline_issue(original) in ("", _SOLO):
        return _names(original)
    raw = re.split(r"\s*(?:,?\s+et al\b|等$|…|\.{3})", original or "", flags=re.IGNORECASE)[0]
    return _names("; ".join(split_byline(raw)))


def _compare(fields, needed, readings, pdf, model_input):
    """按字段归并，来源冲突、题名续行未配对及只有单份 OCR 的结果只进入核对区。"""
    chosen, sources, pending = {}, defaultdict(set), {}
    for key in needed:
        options = [(source, row[key]) for source, row in readings.items() if key in row]
        if not options:
            continue
        agreed = _prefer_complete(key, options)
        if agreed is None:
            # 不拼接或按票数选择不同的名单。优先显示可供人工比较的完整候选。
            alternatives = [v for _, v in options if _equivalent(key, fields.get(key)) != _equivalent(key, v)]
            if alternatives:
                pending[key] = max(alternatives, key=lambda v: len(_equivalent(key, v)))
            continue
        for source, value in options:
            if _equivalent(key, value) == agreed:
                chosen.setdefault(key, value)
                sources[key].add(source)

    original = normalize_title(fields.get("title"))
    title = chosen.get("title") or fields.get("title")
    full = normalize_title(title)
    displaced = needed.get("authors") == _CONTINUATION
    joined = displaced and (full == normalize_title(original + " " + fields["authors"])
                            or (full == original and full.endswith(normalize_title(fields["authors"]))))
    previous = _candidate_names(fields.get("authors"))
    names = _names(chosen.get("authors"))
    prefix = bool(previous and names[:len(previous)] == previous)
    compatible = (not fields.get("authors") or prefix or joined)
    # 模型对 OCR 文本的重复解读不算作第二份原件。必须有独立的题名和首作者作为锚点。
    context = {**chosen, "title": title, "authors": chosen.get("authors", "").split(";")}
    proof = _verified(context, pdf[:LIMIT]) if pdf else {}
    verified_title = bool(full and "title" in proof)
    ocr_title = normalize_title(readings.get("ocr", {}).get("title"))
    anchored = bool(original and original == full == ocr_title and _usable_title(title))
    changes = {}
    solo = False
    for key, value in chosen.items():
        from_index = "index" in sources[key]
        same_page = key in proof and _equivalent(key, proof[key]) == _equivalent(key, value)
        confirmed = from_index or (verified_title and same_page)
        if key == "authors":
            solo = len(names) == 1 and from_index and compatible
            # 署名必须保持原有次序。单一读数中的 OCR 错字不能由模型臆改。
            if anchored and prefix and model_input == "ocr" and {"ocr", "model"} <= sources[key]:
                confirmed = True
            confirmed = confirmed and compatible and (solo or len(names) > 1)
        if key == "title" and _usable_title(fields.get(key) or ""):
            confirmed = confirmed and (joined or full.startswith(original + " "))
        if _equivalent(key, value) != _equivalent(key, fields.get(key)):
            (changes if confirmed else pending)[key] = value
    if displaced and not (joined and "authors" in changes and ("title" in changes or full == original)):
        for key in ("authors", "title"):
            if key in changes:
                pending[key] = changes.pop(key)
    return changes, pending, solo


def improve_paper(meta, fields, services):
    """首页文字 → 公开索引 → 授权的云服务。每个服务每份新文件至多调用一次。"""
    needed = issues(fields)
    if not needed:
        return {}
    text = plain_header(meta.get("text") or "")
    ids = (fields.get("doi"), meta.get("doi"), extract_doi_from_text(text))
    title = fields.get("title")
    if meta.get("doi_uncertain") or _doi_conflict(*ids) or titles_conflict(title, meta.get("title")):
        services.problem("论文标识或题名存在冲突，请核对原件。")
        return {}
    if needed.get("authors") == _CONTINUATION:
        needed["title"] = "题名续行"
    pdf = "" if meta.get("local_ocr") else text
    readings = {}
    local = _read(text)
    if not titles_conflict(title, local.get("title")):
        readings["local"] = local
    if pdf and meta.get("authors") != fields.get("authors"):
        readings["metadata"] = _clean({"authors": meta.get("authors")})

    def evaluate(model_input=None):
        changes, pending, solo = _compare(fields, needed, readings, pdf, model_input)
        unresolved = issues({**fields, **changes})
        if solo:
            unresolved.pop("authors", None)
        return changes, pending, solo, bool(unresolved or pending)

    changes, pending, solo, more = evaluate()
    if more:
        index = services.index()
        if index:
            if _doi_conflict(*ids, index.get("doi")) or titles_conflict(title, index.get("title")):
                services.problem("索引中的题名或 DOI 与原件不同，请核对。")
                return {}
            readings["index"] = _clean(index)
            changes, pending, solo, more = evaluate()
    ocr = ""
    if more and services.can_ocr:
        result = services.ocr()
        if result and not result.startswith("[OCR "):
            result = plain_header(result)
            row = _read(result)
            if _doi_conflict(*ids, extract_doi_from_text(result)) or titles_conflict(title, row.get("title")):
                services.problem("在线 OCR 的题名或 DOI 与原件不符。")
            else:
                ocr = result
                readings["ocr"] = row
                changes, pending, solo, more = evaluate()
    if more and services.can_model and (ocr or text).strip():
        source = (ocr or text)[:LIMIT]
        model = _clean(services.model(source) or {})
        if not titles_conflict(title, model.get("title")):
            readings["model"] = model
            changes, pending, solo, more = evaluate("ocr" if ocr else "local")
        else:
            services.problem("模型识别的题名与当前论文不符。")
    if solo:
        services.solo_verified = True
    for key, value in pending.items():
        services.offer(key, value)
    if pending:
        services.problem("以下字段需核对原文：" + "、".join(LABELS[k] for k in pending))
    return changes
