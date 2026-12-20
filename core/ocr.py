import base64
import logging
from urllib.parse import unquote, urlsplit

import requests

from core.i18n import tr
from core.paddle_jobs import JOB_MODELS, JOB_URL, JobError, is_job_url, run_job
from core.settings import read_preferences

logger = logging.getLogger(__name__)

_URL = "请填写有效的 HTTPS 服务地址（API_URL）。"
_PAGE = "这是网页地址。请改用百度异步接口，或从同步调用示例复制 API_URL 和配套 TOKEN。"
_ASYNC = "请选用百度异步任务的默认地址，或填写以 /ocr 或 /layout-parsing 结尾的同步接口地址。"
_MODEL = "请选择可用的百度 OCR 模型。"
_TOKEN = "请填写与 API_URL 配套的 TOKEN，无需添加 token 前缀。"
_FAILURE = "请检查在线 OCR 的服务地址、TOKEN 和网络连接。"
_NETWORK = "网络请求失败，请检查连接和代理设置。"
_TIMEOUT = "请求超时，请稍后重试。"
_FORMAT = "服务响应格式不符，请核对 OCR 接口地址和模型。"
_EMPTY = "未识别到文本，请检查识别模型和图像是否清晰。"
_IMAGE_ONLY = "服务只返回了标注图，没有可解析的文字。请切换版面解析模型或本地 OCR。"
_STATUS = {
    "400": "400 服务未接受请求，请检查模型和接口配置。",
    "401": "401 认证失败，请检查 TOKEN。",
    "403": "403 访问被拒绝，请检查 TOKEN、接口权限和可用额度。",
    "404": "404 未找到服务，请核对完整的 API_URL。",
    "413": "413 图片过大，请降低图像分辨率或使用本地 OCR。",
    "422": "422 请求参数不符，请检查 PaddleOCR 接口和模型。",
    "429": "429 请求受限，请检查当日额度或稍后重试。",
    "500": "500 服务异常，请稍后重试。",
    "503": "503 服务繁忙，请稍后重试。",
    "504": "504 网关超时，请稍后重试。",
    "10001": "10001 发送的图片为空，请检查附件。",
    "10003": "10003 图片过大，请尝试本地 OCR。",
    "10004": "10004 服务不支持此图片格式。",
    "10005": "10005 图片内容无法解析，请检查原件。",
    "10007": "10007 服务不支持所选模型，请换用其他模型再试。",
    "10008": "10008 模型参数有误，请检查模型配置。",
    "10010": "10010 任务队列已满，请稍后重试。",
    "11001": "11001 未找到识别任务，请重新发起。",
    "11002": "11002 任务已过期，请重新发起。",
    "11003": "11003 百度任务解析失败，请尝试其他模型或本地 OCR。",
    "12001": "12001 今日识别额度已用完，请检查配额或切换到本地 OCR。",
    "12002": "12002 查询过于频繁，请稍后重试。",
    "result_url": "未收到有效的百度对象存储链接，已停止下载。",
    "download": "下载识别结果失败，请检查网络或稍后重试。",
    "oversize": "识别结果超过大小限制，请尝试本地 OCR。",
    "format": _FORMAT,
}
_SAFE_FAILURES = {
    "[OCR Error] " + message: message
    for message in (_URL, _PAGE, _ASYNC, _MODEL, _TOKEN, _NETWORK, _TIMEOUT, _FORMAT, _FAILURE, *_STATUS.values())
}
_SAFE_FAILURES.update({"[OCR Warning] " + message: message for message in (_EMPTY, _IMAGE_ONLY)})


# Keep the internal error protocol stable. Translate only known local messages
# in the settings UI, never server response bodies or exception text.
_EN_MESSAGES = {
    _URL: "Enter a valid HTTPS service URL (API_URL).",
    _PAGE: "This is a web page. Use the Baidu async API or the matching API_URL and TOKEN from the sync example.",
    _ASYNC: "Use the default Baidu async URL or a sync API URL ending in /ocr or /layout-parsing.",
    _MODEL: "Choose an available Baidu OCR model.",
    _TOKEN: "Enter the TOKEN for this API_URL without a token prefix.",
    _FAILURE: "Check the OCR service URL, TOKEN and network connection.",
    _NETWORK: "Request failed. Check your connection and proxy settings.",
    _TIMEOUT: "Request timed out. Try again later.",
    _FORMAT: "Unexpected response. Check the OCR API URL and model.",
    _EMPTY: "No text recognized. Check the model and image quality.",
    _IMAGE_ONLY: "The service returned only an annotated image. Try a layout model or local OCR.",
    _STATUS["400"]: "400 Request rejected. Check the model and API settings.",
    _STATUS["401"]: "401 Authentication failed. Check your TOKEN.",
    _STATUS["403"]: "403 Access denied. Check your TOKEN, access rights and quota.",
    _STATUS["404"]: "404 Service not found. Check the full API_URL.",
    _STATUS["413"]: "413 Image too large. Reduce its resolution or use local OCR.",
    _STATUS["422"]: "422 Invalid request. Check the PaddleOCR API and model.",
    _STATUS["429"]: "429 Too many requests. Check your daily quota or try later.",
    _STATUS["500"]: "500 Service error. Try again later.",
    _STATUS["503"]: "503 Service busy. Try again later.",
    _STATUS["504"]: "504 Gateway timeout. Try again later.",
    _STATUS["10001"]: "10001 Empty image. Check the attachment.",
    _STATUS["10003"]: "10003 Image too large. Try local OCR.",
    _STATUS["10004"]: "10004 Unsupported image format.",
    _STATUS["10005"]: "10005 Could not read the image. Check the original.",
    _STATUS["10007"]: "10007 Unsupported model. Choose another model.",
    _STATUS["10008"]: "10008 Invalid model parameters. Check the model settings.",
    _STATUS["10010"]: "10010 Job queue full. Try again later.",
    _STATUS["11001"]: "11001 Job not found. Submit the job again.",
    _STATUS["11002"]: "11002 Job expired. Submit the job again.",
    _STATUS["11003"]: "11003 Baidu could not process the job. Try another model or local OCR.",
    _STATUS["12001"]: "12001 Daily limit reached. Check your quota or use local OCR.",
    _STATUS["12002"]: "12002 Too many status checks. Try again later.",
    _STATUS["result_url"]: "Invalid Baidu storage URL. Download stopped.",
    _STATUS["download"]: "Could not download results. Check your connection or try later.",
    _STATUS["oversize"]: "Result too large. Try local OCR.",
}


def display_ocr_message(message):
    if message not in _EN_MESSAGES:
        message = _FAILURE
    return tr(message, _EN_MESSAGES[message])


def safe_test_failure(result) -> str:
    """设置窗口只展示本地定义的完整提示，绝不拼接响应正文或异常详情。"""
    return _SAFE_FAILURES.get(result, _FAILURE) if isinstance(result, str) else _FAILURE


def cloud_config_error(url, key, model=None) -> str:
    """测试和实际上传共用。自建同步服务可以有自定义路径。"""
    if not isinstance(url, str) or not url.isprintable() or any(c.isspace() for c in url):
        return _URL
    try:
        target = urlsplit(url)
        host = (target.hostname or "").rstrip(".")
        if (target.scheme != "https" or not host or target.username is not None
                or target.port == 0 or "\\" in url or "%" in host):
            return _URL
    except ValueError:
        return _URL
    path = unquote(target.path).lower().rstrip("/")
    if host in ("aistudio.baidu.com", "ai.baidu.com", "www.paddleocr.ai", "paddleocr.ai"):
        return _PAGE
    if target.fragment:
        return _URL
    if is_job_url(url):
        if model is not None and model not in JOB_MODELS:
            return _MODEL
    elif ("jobs" in path.split("/") or model is not None
            or (host == "paddleocr.aistudio-app.com" and path.startswith("/api/v2/"))
            or (host.endswith(".aistudio-app.com") and not path.endswith(("/ocr", "/layout-parsing")))):
        return _ASYNC
    if not isinstance(key, str) or not key or not key.isascii() or not key.isprintable() or " " in key:
        return _TOKEN
    return ""


def get_cloud_config():
    """地址、令牌与模型必须来自同一次读取；不把旧同步服务的令牌发送到新接口。"""
    model = None
    url = key = ""
    try:
        current = read_preferences().get('ocr_engines', {}).get('current', {})
        url = current.get('url', '').strip()
        key = current.get('key', '').strip()
        model = current.get("model")
    except AttributeError:
        logger.warning("OCR 配置格式不正确")

    if not url and not key:
        try:
            import config
            url, key = config.OCR_API_URL, config.OCR_API_KEY
        except (ImportError, AttributeError):
            return "", ""
    if is_job_url(url):
        return JOB_URL, key, JOB_MODELS[0] if model is None else model
    return url, key


def get_ocr_config():
    """兼容只读取服务地址和令牌的调用方。"""
    return get_cloud_config()[:2]


def ocr_mode():
    engines = read_preferences().get("ocr_engines")
    mode = engines.get("mode") if isinstance(engines, dict) else None
    if mode in ("local", "cloud"):
        return mode
    return "cloud" if all(get_ocr_config()) else "local"


def ocr_pdf_page(pdf_path: str, page_num: int = 0, *, cloud_config=None) -> str:
    """默认本机识别。手动确认或导入已授权时，调用方显式传入云端配置。"""
    if cloud_config is None:
        from core.local_ocr import local_ocr_page
        return local_ocr_page(pdf_path, page_num)
    if not isinstance(cloud_config, (tuple, list)) or len(cloud_config) not in (2, 3):
        return "[OCR Error] " + _FAILURE
    problem = cloud_config_error(*cloud_config)
    if problem:
        return "[OCR Error] " + problem
    import fitz
    try:
        with fitz.open(pdf_path) as doc:
            if not 0 <= page_num < len(doc):
                return f"[OCR Error] 页码超出范围 (共 {len(doc)} 页)"
            # 有些扫描证书把原图像素数作为 PDF 点数，固定放大反而造成巨幅上传。
            page = doc[page_num]
            longest = max(page.rect.width, page.rect.height)
            scale = min(3, 3000 / max(longest, 1))
            image = page.get_pixmap(matrix=fitz.Matrix(scale, scale), alpha=False, annots=False).tobytes("png")
    except (OSError, ValueError, RuntimeError, TypeError, IndexError, fitz.mupdf.FzErrorBase) as exc:
        logger.error("OCR 页面读取失败：%s", type(exc).__name__)
        return "[OCR Error] 无法读取所选文件"
    return cloud_ocr(image, *cloud_config)


def _page_text(page):
    """优先按版面顺序读 Markdown，避免把同页的其他表示重复拼入。"""
    if not isinstance(page, dict):
        return ""
    markdown = page.get("markdown")
    text = markdown.get("text") if isinstance(markdown, dict) else None
    if isinstance(text, str) and text.strip():
        return text.strip()
    data = page.get("prunedResult")
    if not isinstance(data, dict):
        return ""
    blocks = data.get("parsing_res_list")
    if isinstance(blocks, list):
        lines = [item.get("block_content") for item in blocks if isinstance(item, dict)]
        text = "\n".join(line.strip() for line in lines if isinstance(line, str) and line.strip())
        if text:
            return text
    lines = data.get("rec_texts")
    if isinstance(lines, list):
        return "\n".join(line.strip() for line in lines if isinstance(line, str) and line.strip())
    return ""


def _response_text(body):
    if not isinstance(body, dict):
        return "[OCR Error] " + _FORMAT
    code = body.get("errorCode", body.get("code", 0))
    if type(code) not in (int, str):
        return "[OCR Error] " + _FORMAT
    if code not in (0, "0") or body.get("error"):
        return "[OCR Error] " + _STATUS.get(str(code), _FAILURE)
    result = body.get("result")
    if isinstance(result, dict):
        for field in ("layoutParsingResults", "ocrResults"):
            pages = result.get(field)
            if isinstance(pages, list):
                text = "\n\n".join(filter(None, map(_page_text, pages)))
                if not text and any(isinstance(p, dict) and p.get("ocrImage") and not p.get("prunedResult")
                                    for p in pages):
                    return "[OCR Warning] " + _IMAGE_ONLY
                return text or "[OCR Warning] " + _EMPTY
    return "[OCR Error] " + _FORMAT


def cloud_ocr(img_bytes, url, key, model=None):
    problem = cloud_config_error(url, key, model)
    if problem:
        return "[OCR Error] " + problem
    try:
        from core.proxy import get_proxies

        if is_job_url(url):
            records = run_job(img_bytes, key, model or JOB_MODELS[0], get_proxies())
            pages = []
            warning = "[OCR Warning] " + _EMPTY
            for record in records:
                content = _response_text(record)
                if content.startswith("[OCR Error]"):
                    return content
                if content.startswith("[OCR Warning]"):
                    warning = content
                else:
                    pages.append(content)
            return "\n\n".join(pages) or warning

        response = requests.post(
            url,
            allow_redirects=False,
            json={"file": base64.b64encode(img_bytes).decode("ascii"), "fileType": 1},
            headers={"Authorization": f"token {key}", "Content-Type": "application/json"},
            timeout=60,
            proxies=get_proxies(),
        )
        status = response.status_code
        if type(status) is int and 100 <= status <= 599:
            logger.info("OCR 响应状态码 %d", status)
        if status != 200:
            return "[OCR Error] " + _STATUS.get(str(status), _FAILURE)
        try:
            body = response.json()
        except ValueError:
            return "[OCR Error] " + _FORMAT
        return _response_text(body)
    except JobError as exc:
        return "[OCR Error] " + _STATUS.get(str(exc), _FAILURE)
    except requests.Timeout:
        return "[OCR Error] " + _TIMEOUT
    except requests.RequestException:
        # 网络异常可能包含认证参数、代理地址和查询字符串。
        return "[OCR Error] " + _NETWORK
    except (TypeError, ValueError, RuntimeError, OSError):
        return "[OCR Error] " + _FAILURE


def extract_text_via_ocr(pdf_path: str, page_num: int = 0) -> str:
    return ocr_pdf_page(pdf_path, page_num)


def is_ocr_configured() -> bool:
    if ocr_mode() == "cloud":
        return all(get_ocr_config())
    from core.local_ocr import find_tessdata
    return find_tessdata() is not None
