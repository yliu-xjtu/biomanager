import base64
import logging
from urllib.parse import unquote, urlsplit

import requests

from core.settings import read_preferences

logger = logging.getLogger(__name__)

_URL = "请填写有效的 HTTPS 服务地址（API_URL）。"
_PAGE = "这是网页地址。请从所选模型的“API 调用示例”复制同步接口 API_URL 和配套 TOKEN。"
_ASYNC = "当前仅支持同步接口。请复制以 /ocr 或 /layout-parsing 结尾的 API_URL。"
_TOKEN = "请填写与 API_URL 配套的 TOKEN，无需添加 token 前缀。"
_FAILURE = "请检查在线 OCR 的服务地址、TOKEN 和网络连接。"
_NETWORK = "网络请求失败，请检查连接和代理设置。"
_TIMEOUT = "请求超时，请稍后重试。"
_FORMAT = "服务响应格式不符，请核对同步 OCR 接口地址。"
_EMPTY = "未识别到文本，请检查识别模型和图像是否清晰。"
_STATUS = {
    "401": "401 认证失败，请检查 TOKEN。",
    "403": "403 认证失败，请从同一模型的调用示例复制配套的 API_URL 和 TOKEN。",
    "404": "404 未找到服务，请核对完整的 API_URL。",
    "413": "413 图片过大，请降低图像分辨率或使用本地 OCR。",
    "422": "422 请求参数不符，请检查是否使用 PaddleOCR 同步接口。",
    "429": "429 请求受限，请检查当日额度或稍后重试。",
    "500": "500 服务异常，请稍后重试。",
    "503": "503 服务繁忙，请稍后重试。",
    "504": "504 网关超时，请稍后重试。",
}
_SAFE_FAILURES = {
    "[OCR Error] " + message: message
    for message in (_URL, _PAGE, _ASYNC, _TOKEN, _NETWORK, _TIMEOUT, _FORMAT, _FAILURE, *_STATUS.values())
}
_SAFE_FAILURES["[OCR Warning] " + _EMPTY] = _EMPTY


def safe_test_failure(result) -> str:
    """设置窗口只展示本地定义的完整提示，绝不拼接响应正文或异常详情。"""
    return _SAFE_FAILURES.get(result, _FAILURE) if isinstance(result, str) else _FAILURE


def cloud_config_error(url, key) -> str:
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
    if ("jobs" in path.split("/")
            or (host.endswith(".aistudio-app.com") and not path.endswith(("/ocr", "/layout-parsing")))):
        return _ASYNC
    if not isinstance(key, str) or not key or not key.isascii() or not key.isprintable() or " " in key:
        return _TOKEN
    return ""


def get_ocr_config():
    """从preferences.json获取OCR配置，如果没有则回退到config.py"""
    try:
        current = read_preferences().get('ocr_engines', {}).get('current', {})
        url = current.get('url', '').strip()
        key = current.get('key', '').strip()
        if url and key:
            return url, key
    except AttributeError:
        logger.warning("OCR 配置格式不正确")

    # 回退到config.py
    try:
        import config
        return config.OCR_API_URL, config.OCR_API_KEY
    except (ImportError, AttributeError):
        return '', ''


def ocr_mode():
    engines = read_preferences().get("ocr_engines")
    mode = engines.get("mode") if isinstance(engines, dict) else None
    if mode in ("local", "cloud"):
        return mode
    return "cloud" if all(get_ocr_config()) else "local"


def ocr_pdf_page(pdf_path: str, page_num: int = 0, *, cloud_config=None) -> str:
    """仅手动触发可以使用设置中指定的云端引擎。"""
    if cloud_config is None:
        from core.local_ocr import local_ocr_page
        return local_ocr_page(pdf_path, page_num)
    url, key = cloud_config
    problem = cloud_config_error(url, key)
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
    return cloud_ocr(image, url, key)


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
                return text or "[OCR Warning] " + _EMPTY
    return "[OCR Error] " + _FORMAT


def cloud_ocr(img_bytes, url, key):
    problem = cloud_config_error(url, key)
    if problem:
        return "[OCR Error] " + problem
    try:
        from core.proxy import get_proxies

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
