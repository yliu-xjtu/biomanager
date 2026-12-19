"""仅在新证书入库前补齐能与原件交叉核实的专利号和发明人。"""
import re
from itertools import accumulate

from core.names import is_organization
from core.patent_batch import _key, _valid_names
from core.patent_fields import (
    _layout_text,
    _number_conflicts,
    checked_number,
    inventor_candidates,
    number_key,
    ocr_number,
    parse,
    uncertain_names,
)
from core.patent_glyphs import confirms_one_character

_IDS = {"patent_number", "grant_number"}


def _same_certificate(fields, cloud):
    shared = set()
    for key in _IDS:
        first, second = number_key(fields.get(key)), number_key(cloud.get(key))
        if first and second:
            if first != second:
                return False
            shared.add(key)
    title = _key(fields.get("title"))
    other = _key(cloud.get("title"))
    if title and other and title != other:
        return False
    # 双方都没有可对照的编号时，要求题名、日期和权利人中的其它证据。
    if shared:
        return True
    return bool(title and title == other and cloud.get("patent_number") and any(
        _key(fields.get(k)) and _key(fields[k]) == _key(cloud.get(k))
        for k in ("grant_date", "application_date", "patentee")
    ))


def _boundaries(names):
    return set(accumulate(map(len, names.split(";"))))


def _only_adds_separators(names, proposed):
    return (isinstance(proposed, str) and _valid_names(proposed)
            and proposed.replace(";", "") == names.replace(";", "")
            and _boundaries(names) <= _boundaries(proposed))


def _split(names, readings, services):
    """大模型只接收发明人栏，不传地址。逐字核实姓名顺序和原有分隔。"""
    if (not services.can_model or not uncertain_names(names) or len(names) > 290
            or not re.fullmatch(r"[\u3400-\u9fff;]+", names) or is_organization(names)):
        return None, False
    proposed = services.model("发明人：" + names).get("inventors")
    if not _only_adds_separators(names, proposed):
        return None, False
    for text in readings:
        front = re.split(r"申请\s*(?:日\s*)?时", _layout_text(text), maxsplit=1)[0]
        m = re.search(r"(?:发\s*明\s*人|设\s*计\s*人)[:\s]+([\u3400-\u9fff;,、 \t]+)", front)
        if m and re.sub(r"[;,、 \t]+", ";", m[1].strip(";,、 \t")) == proposed:
            return proposed, True
    return proposed, False


def _confirm_names(candidates, cloud, readings, services):
    # 同一 OCR 文字再经模型解释并不构成新的证据。多个名单不拼接、不投票。
    options = set(candidates)
    if cloud:
        options.add(cloud)
    if len(options) == 1:
        names = next(iter(options))
        if _valid_names(names):
            return names, bool(candidates and cloud)
        proposal, verified = _split(names, readings, services)
        return proposal, bool(candidates and verified)
    if cloud and _valid_names(cloud):
        if len(candidates) == 1 and _only_adds_separators(candidates[0], cloud):
            # 分别让模型切分本机的连写原文和 OCR 读取原图，两者需与明确的分隔符一致。
            proposal, verified = _split(candidates[0], readings, services)
            return cloud, verified and proposal == cloud
        verified = all(map(_valid_names, candidates)) and confirms_one_character(
            getattr(services, "path", None), cloud, candidates
        )
        return cloud, verified
    return next((names for names in candidates if _valid_names(names)), None), False


def improve_patent(result, services):
    """返回仅供新记录使用的补空字段。编号冲突时不混用同次任务的其他结果。"""
    if result.get("type") != "patent":
        return {}
    fields = result.get("data") or {}
    warnings = set(result.get("review_fields") or ())
    raw = result.get("raw_text") or ""
    number = fields.get("patent_number")
    if (warnings & _IDS or _number_conflicts((raw,)) or (number and not checked_number(number))):
        services.problem("专利编号有冲突或校验失败，请核对证书")
        return {}
    need_names = not fields.get("inventors")
    if not need_names and number:
        return {}
    candidates = result.get("inventor_candidates") or inventor_candidates(raw)
    changes = {}
    cloud_names = None
    text = services.ocr() if services.can_ocr else ""
    if text and not text.startswith("[OCR "):
        cloud = parse(text)
        checked = ocr_number(text)
        if _number_conflicts((raw, text)) or (cloud["patent_number"] and not checked):
            services.problem("在线识别的专利编号冲突或校验失败，请核对原件")
            return {}
        cloud["patent_number"] = checked
        if not _same_certificate(fields, cloud):
            services.problem("在线识别无法与当前证书对应，请核对原件")
            return {}
        if not number and cloud["patent_number"]:
            changes["patent_number"] = cloud["patent_number"]
        cloud_names = cloud.get("inventors")
    if need_names:
        names, verified = _confirm_names(candidates, cloud_names, (raw, text), services)
        if verified:
            changes["inventors"] = names
        else:
            if names:
                services.offer("inventors", names)
            services.problem("发明人缺失")
    if not number and "patent_number" not in changes:
        services.problem("专利号缺失")
    return changes
