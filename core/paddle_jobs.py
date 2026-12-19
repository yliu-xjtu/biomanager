"""AI Studio 异步任务。只提交内存中的一张首页图片，不上传原文件或下载图片附件。"""
import json
import re
import time
from urllib.parse import urlsplit

import requests

JOB_URL = "https://paddleocr.aistudio-app.com/api/v2/ocr/jobs"
JOB_MODELS = ("PaddleOCR-VL-1.8", "PP-OCRv6", "PP-StructureV3")
_JOB_HOST = urlsplit(JOB_URL).hostname
_POLL_SECONDS = 5
_MAX_POLLS = 30
_TIMEOUT = _POLL_SECONDS * _MAX_POLLS
_MAX_BYTES = 16 * 1024 * 1024


def is_job_url(url):
    """兼容旧设置可能只填到 /ocr 的情形。提交时一律使用官方完整地址。"""
    if not isinstance(url, str) or not url.isprintable():
        return False
    try:
        target = urlsplit(url)
    except ValueError:
        return False
    return (target.scheme == "https" and target.netloc.lower() in (_JOB_HOST, _JOB_HOST + ":443")
            and target.path.rstrip("/") in ("/api/v2/ocr", "/api/v2/ocr/jobs")
            and not target.query and not target.fragment)


class JobError(Exception):
    """只向界面传递固定状态码，避免回显服务端原文、文件内容和签名下载地址。"""


def _data(response):
    try:
        body = response.json()
    except ValueError:
        body = None
    if not isinstance(body, dict):
        raise JobError(str(response.status_code) if response.status_code != 200 else "format")
    code = body.get("code", body.get("errorCode", 0))
    if type(code) not in (int, str):
        raise JobError("format")
    if code not in (0, "0"):
        raise JobError(str(code) if str(code).isdigit() else str(response.status_code))
    if response.status_code != 200:
        raise JobError(str(response.status_code))
    if not isinstance(body.get("data"), dict):
        raise JobError("format")
    return body["data"]


def _remaining(deadline):
    left = deadline - time.monotonic()
    if left <= 0:
        raise requests.Timeout()
    return min(left, 30)


def _result(url, proxies, deadline):
    # AI Studio 返回带临时签名的 BOS 链接。只信任百度对象存储域名，不跟随重定向。
    try:
        target = urlsplit(url) if isinstance(url, str) and url.isprintable() else None
        valid = (target and target.scheme == "https" and not target.fragment
                 and re.fullmatch(r"(?:[a-z0-9-]+\.)+bcebos\.com(?::443)?", target.netloc.lower())
                 and target.path not in ("", "/") and "\\" not in url)
    except ValueError:
        valid = False
    if not valid:
        raise JobError("result_url")

    # 不复用认证请求的 headers，显式阻止 requests 为下载域名自动添加 netrc 凭据。
    response = requests.get(url, stream=True, allow_redirects=False, proxies=proxies,
                            timeout=_remaining(deadline), auth=lambda request: request)
    try:
        if response.status_code != 200:
            raise JobError("download")
        raw = bytearray()
        for chunk in response.iter_content(chunk_size=64 * 1024):
            _remaining(deadline)
            if len(raw) + len(chunk) > _MAX_BYTES:
                raise JobError("oversize")
            raw.extend(chunk)
    finally:
        response.close()
    try:
        return [json.loads(line) for line in raw.decode("utf-8-sig").split("\n") if line.strip()]
    except (ValueError, RecursionError):
        raise JobError("format") from None


def run_job(image, key, model, proxies):
    options = {"useDocOrientationClassify": False, "useDocUnwarping": False}
    options["useTextlineOrientation" if model == "PP-OCRv6" else "useChartRecognition"] = False
    headers = {"Authorization": f"bearer {key}"}
    deadline = time.monotonic() + _TIMEOUT
    job = _data(requests.post(
        JOB_URL, headers=headers, data={"model": model, "optionalPayload": json.dumps(options)},
        files={"file": ("page.png", image, "image/png")}, allow_redirects=False,
        timeout=_remaining(deadline), proxies=proxies,
    ))
    job_id = job.get("jobId")
    if not isinstance(job_id, str) or not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", job_id):
        raise JobError("format")

    # 不重复 POST，避免重复扣费。轮询次数与时间均设上限。
    for _ in range(_MAX_POLLS):
        info = _data(requests.get(
            f"{JOB_URL}/{job_id}", headers=headers, allow_redirects=False,
            timeout=_remaining(deadline), proxies=proxies,
        ))
        if info.get("jobId", job_id) != job_id:
            raise JobError("format")
        state = info.get("state")
        if state == "done":
            links = info.get("resultUrl")
            return _result(links.get("jsonUrl") if isinstance(links, dict) else None, proxies, deadline)
        if state == "failed":
            raise JobError("11003")
        if state not in ("pending", "running"):
            raise JobError("format")
        time.sleep(min(_POLL_SECONDS, _remaining(deadline)))
    raise requests.Timeout()
