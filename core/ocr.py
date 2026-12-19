import base64
import json
import logging

import requests

from core.settings import read_preferences

logger = logging.getLogger(__name__)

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
    except:
        return '', ''

def ocr_pdf_page(pdf_path: str, page_num: int = 0) -> str:
    ocr_url, ocr_key = get_ocr_config()
    
    if not ocr_key or not ocr_url:
        logger.warning("OCR API not configured")
        return "[OCR Error] OCR 未配置，请在 设置 → 扫描设置 中配置OCR服务"

    try:
        import fitz
        with fitz.open(pdf_path) as doc:
            if not 0 <= page_num < len(doc):
                return f"[OCR Error] 页码超出范围 (共 {len(doc)} 页)"
            page = doc[page_num]
            pix = page.get_pixmap(matrix=fitz.Matrix(2, 2))
            img_bytes = pix.tobytes()

        img_base64 = base64.b64encode(img_bytes).decode('ascii')

        headers = {
            "Authorization": f"token {ocr_key}",
            "Content-Type": "application/json"
        }

        payload = {
            "file": img_base64,
            "fileType": 1
        }

        from core.proxy import get_proxies
        proxies = get_proxies()
        response = requests.post(
            ocr_url,
            json=payload,
            headers=headers,
            timeout=60,
            proxies=proxies
        )

        logger.info(f"OCR响应状态码: {response.status_code}")

        if response.status_code != 200:
            return f"[OCR Error] HTTP {response.status_code}，请检查服务配置或稍后重试"

        result = response.json()

        if "result" in result:
            texts = []
            for item in result.get("result", {}).get("layoutParsingResults", []):
                text = item.get("markdown", {}).get("text", "")
                if text:
                    texts.append(text)
            if texts:
                return "\n\n".join(texts)
            return "[OCR Warning] 未识别到文本"
        if "error" in result:
            return "[OCR Error] OCR 服务返回错误，请检查服务配置"
        return "[OCR Warning] OCR 响应格式不受支持"

    except requests.exceptions.Timeout:
        logger.error("OCR请求超时")
        return "[OCR Error] 请求超时 (60秒)"
    except json.JSONDecodeError:
        logger.error("OCR响应解析失败")
        return "[OCR Error] 服务未返回有效的 JSON"
    except requests.exceptions.RequestException as exc:
        # 网络异常中可能包含认证参数、代理地址或完整的服务 URL。
        logger.error("OCR网络请求失败：%s", type(exc).__name__)
        return "[OCR Error] 网络请求失败，请检查连接和代理设置"
    except Exception as exc:
        logger.error("OCR处理失败：%s", type(exc).__name__)
        return "[OCR Error] 无法识别文件，请检查文件及服务配置"

def extract_text_via_ocr(pdf_path: str, page_num: int = 0) -> str:
    return ocr_pdf_page(pdf_path, page_num)

def is_ocr_configured() -> bool:
    """检查OCR是否已配置"""
    url, key = get_ocr_config()
    return bool(url and key)
