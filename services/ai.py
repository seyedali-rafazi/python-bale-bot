# services/ai.py

import os
import io
import asyncio
import logging
import urllib.parse
import aiohttp

from dotenv import load_dotenv
from gtts import gTTS

from telethon import TelegramClient

from services.http_client import get_http_session

load_dotenv()

logger = logging.getLogger(__name__)

OCR_SPACE_API_KEY = os.getenv("OCR_SPACE_API_KEY")
GROQ_API_KEY = (os.getenv("groq_api") or os.getenv("GROQ_API_KEY") or "").strip()
GROQ_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-20b").strip()
GROQ_API_URL = "https://api.groq.com/openai/v1/chat/completions"
GROQ_MODELS_URL = "https://api.groq.com/openai/v1/models"
_PREFERRED_GROQ_MODELS = (
    "openai/gpt-oss-20b",
    "openai/gpt-oss-120b",
    "qwen/qwen3.8-27b",
    "llama-3.3-70b-versatile",
    "llama-3.1-8b-instant",
    "meta-llama/llama-4-scout-17b-16e-instruct",
    "qwen/qwen3-32b",
    "gemma2-9b-it",
    "mixtral-8x7b-32768",
)
_EXCLUDED_MODEL_PREFIXES = (
    "whisper",
    "playai",
    "distil-whisper",
    "canopylabs/",
    "meta-llama/llama-guard",
    "meta-llama/llama-prompt-guard",
)
_EXCLUDED_MODEL_SUBSTRINGS = ("guard", "tts", "orpheus", "whisper")
_resolved_groq_model: str | None = None

API_ID = int(os.getenv("API_ID", 0))
API_HASH = os.getenv("API_HASH")
SESSION_NAME = os.getenv("AI_SESSION_NAME", "ai_session")
AI_RESPONSE_TIMEOUT_SEC = max(10.0, float(os.getenv("AI_RESPONSE_TIMEOUT_SEC", "28")))

# =========================================================
# TELETHON (shared session for Telegram downloads)
# =========================================================

_ai_client: TelegramClient | None = None

_ai_client_lock = asyncio.Lock()

_TTS_SEMAPHORE = asyncio.Semaphore(max(2, int(os.getenv("TTS_MAX_CONCURRENT", "4"))))
_IMAGE_GEN_SEMAPHORE = asyncio.Semaphore(max(1, int(os.getenv("IMAGE_GEN_MAX_CONCURRENT", "3"))))

_ai_connected = False


def _build_ai_client() -> TelegramClient:

    return TelegramClient(
        SESSION_NAME,
        API_ID,
        API_HASH,
    )


async def init_ai_client():

    global _ai_client, _ai_connected

    async with _ai_client_lock:
        if _ai_client is None:
            _ai_client = _build_ai_client()

        if not _ai_connected:
            await asyncio.wait_for(_ai_client.connect(), timeout=20.0)

            if not await asyncio.wait_for(_ai_client.is_user_authorized(), timeout=15.0):
                raise Exception("Telethon account is not authorized")

            _ai_connected = True

            logger.info("✅ AI Telethon connected")


async def close_ai_client():

    global _ai_client, _ai_connected

    async with _ai_client_lock:
        if _ai_client:
            try:
                await asyncio.wait_for(_ai_client.disconnect(), timeout=10.0)

            except Exception:
                logger.exception("close_ai_client failed")

        _ai_client = None
        _ai_connected = False


async def _ensure_ai_client() -> TelegramClient:
    global _ai_connected

    if _ai_client is not None and _ai_connected and _ai_client.is_connected():
        return _ai_client

    await init_ai_client()

    if _ai_client is None:
        raise RuntimeError("AI client not initialized")

    if not _ai_client.is_connected():
        async with _ai_client_lock:
            if not _ai_client.is_connected():
                await asyncio.wait_for(_ai_client.connect(), timeout=20.0)
                if not await asyncio.wait_for(_ai_client.is_user_authorized(), timeout=15.0):
                    _ai_connected = False
                    raise RuntimeError("Telethon account is not authorized")
                _ai_connected = True

    return _ai_client


async def get_telethon_client() -> TelegramClient:
    """Shared Telethon session (AI + Telegram channel/message downloads)."""
    return await _ensure_ai_client()


# =========================================================
# AI CHAT (GROQ)
# =========================================================

_prefer_groq_proxy: bool = bool(os.getenv("GROQ_PROXY", "").strip())


def _get_groq_proxy() -> str | None:
    proxy = (
        os.getenv("GROQ_PROXY")
        or os.getenv("PROXY")
        or os.getenv("HTTPS_PROXY")
        or os.getenv("HTTP_PROXY")
        or ""
    ).strip()
    return proxy or None


def _primp_groq_request_sync(
    method: str,
    url: str,
    headers: dict,
    payload: dict | None,
    proxy: str,
    timeout_sec: float,
) -> tuple[int, str, dict | None]:
    import primp

    client = primp.Client(proxy=proxy, timeout=timeout_sec)
    if method == "GET":
        resp = client.get(url, headers=headers, timeout=timeout_sec)
    else:
        resp = client.post(url, headers=headers, json=payload, timeout=timeout_sec)
    status = int(resp.status_code)
    body_text = resp.text or ""
    body_json = None
    if status == 200:
        try:
            body_json = resp.json()
        except Exception:
            body_json = None
    return status, body_text, body_json


async def _groq_http_request(
    method: str,
    url: str,
    headers: dict,
    payload: dict | None = None,
    timeout_sec: float = AI_RESPONSE_TIMEOUT_SEC,
) -> tuple[int, str, dict | None]:
    """Send a Groq API request with automatic proxy (WARP/SOCKS5/HTTP) fallback on geo-block/network errors."""
    global _prefer_groq_proxy
    proxy = _get_groq_proxy()

    async def _via_direct() -> tuple[int, str, dict | None]:
        session = await get_http_session()
        req_timeout = aiohttp.ClientTimeout(total=timeout_sec)
        if method == "GET":
            ctx = session.get(url, headers=headers, timeout=req_timeout)
        else:
            ctx = session.post(url, json=payload, headers=headers, timeout=req_timeout)
        async with ctx as resp:
            status = int(resp.status)
            if status == 200:
                return status, "", await resp.json()
            return status, await resp.text(), None

    async def _via_proxy() -> tuple[int, str, dict | None]:
        assert proxy is not None
        return await asyncio.wait_for(
            asyncio.to_thread(
                _primp_groq_request_sync,
                method,
                url,
                headers,
                payload,
                proxy,
                timeout_sec,
            ),
            timeout=timeout_sec + 2.0,
        )

    if _prefer_groq_proxy and proxy:
        try:
            return await _via_proxy()
        except Exception as exc:
            logger.warning("Groq proxy request failed (%s: %s); trying direct fallback", type(exc).__name__, exc)
            return await _via_direct()

    try:
        status, body_text, body_json = await _via_direct()
        # Groq blocks Iranian IPs with HTTP 403; auto-switch to configured proxy (e.g. WARP SOCKS5)
        if status == 403 and proxy:
            logger.warning("Groq direct request returned 403; retrying via proxy %s", proxy)
            try:
                p_status, p_text, p_json = await _via_proxy()
                if p_status != 403:
                    _prefer_groq_proxy = True
                return p_status, p_text, p_json
            except Exception as p_exc:
                logger.warning("Groq proxy retry after 403 failed (%s: %s)", type(p_exc).__name__, p_exc)
        return status, body_text, body_json
    except Exception as exc:
        if proxy:
            logger.warning("Groq direct request error (%s: %s); retrying via proxy %s", type(exc).__name__, exc, proxy)
            p_status, p_text, p_json = await _via_proxy()
            if p_status == 200:
                _prefer_groq_proxy = True
            return p_status, p_text, p_json
        raise


async def _discover_groq_model(headers: dict, failed_model: str) -> str | None:
    """Query Groq /models to pick an available chat model if the configured one is unavailable."""
    try:
        status, _, data = await _groq_http_request(
            "GET",
            GROQ_MODELS_URL,
            headers=headers,
            timeout_sec=10.0,
        )
        if status != 200 or not isinstance(data, dict):
            return None
    except Exception:
        return None

    available = [
        m.get("id", "")
        for m in (data.get("data") or [])
        if m.get("id")
        and m.get("id") != failed_model
        and not m.get("id", "").lower().startswith(_EXCLUDED_MODEL_PREFIXES)
        and not any(sub in m.get("id", "").lower() for sub in _EXCLUDED_MODEL_SUBSTRINGS)
    ]
    if not available:
        return None

    avail_set = set(available)
    for candidate in _PREFERRED_GROQ_MODELS:
        if candidate in avail_set:
            return candidate
    return available[0]


async def ask_chatbot(text: str) -> str:
    global _resolved_groq_model

    api_key = (GROQ_API_KEY or os.getenv("groq_api") or os.getenv("GROQ_API_KEY") or "").strip()
    if not api_key:
        logger.error("Groq API key (groq_api / GROQ_API_KEY) is not configured")
        return "❌ کلید API هوش مصنوعی تنظیم نشده است."

    model = _resolved_groq_model or GROQ_MODEL
    headers = {
        "Authorization": f"Bearer {api_key}",
        "Content-Type": "application/json",
    }
    messages = [
        {
            "role": "system",
            "content": (
                "You are a helpful AI assistant. Respond directly and clearly "
                "in the same language as the user (e.g., Persian if the user writes in Persian), "
                "without unnecessary greetings."
            ),
        },
        {"role": "user", "content": text},
    ]

    try:
        for attempt in range(2):
            payload = {
                "model": model,
                "messages": messages,
                "temperature": 0.7,
            }
            status, err_body, data = await _groq_http_request(
                "POST",
                GROQ_API_URL,
                headers=headers,
                payload=payload,
                timeout_sec=AI_RESPONSE_TIMEOUT_SEC,
            )
            if status == 429:
                return "⛔ محدودیت درخواست Groq. لطفاً چند لحظه بعد دوباره تلاش کنید."
            if status == 401:
                logger.error("Groq API returned 401 Unauthorized: %s", err_body[:200])
                return "❌ خطا در احراز هویت کلید AI."
            model_issue = status == 404 or (
                status == 400
                and any(
                    marker in err_body.lower()
                    for marker in ("decommissioned", "model_not_found", "does not exist")
                )
            )
            if model_issue and attempt == 0:
                logger.warning("Groq model '%s' unavailable (%s): %s", model, status, err_body[:200])
                fallback_model = await _discover_groq_model(headers, model)
                if fallback_model:
                    logger.info("Switching Groq chatbot model from '%s' to '%s'", model, fallback_model)
                    _resolved_groq_model = fallback_model
                    model = fallback_model
                    continue
                return "❌ مدل هوش مصنوعی در دسترس نیست."
            if status != 200:
                logger.warning("Groq API returned status %s: %s", status, err_body[:300])
                return "❌ خطا در ارتباط با AI."

            choices = (data or {}).get("choices") or []
            if choices:
                content = (choices[0].get("message") or {}).get("content") or ""
                content = content.strip()
                if content:
                    return content
            return "❌ پاسخی از هوش مصنوعی دریافت نشد."

        return "❌ خطا در ارتباط با AI."

    except asyncio.TimeoutError:
        return "⏳ زمان پاسخ AI تمام شد."

    except Exception:
        logger.exception("ask_chatbot failed")
        return "❌ خطا در ارتباط با AI."


# =========================================================
# OCR
# =========================================================


async def perform_ocr(image_bytes: bytes) -> str:

    try:
        data = aiohttp.FormData()

        data.add_field("apikey", OCR_SPACE_API_KEY)

        data.add_field("language", "ara")

        data.add_field(
            "filename",
            image_bytes,
            filename="image.jpg",
            content_type="image/jpeg",
        )

        timeout = aiohttp.ClientTimeout(total=25)

        session = await get_http_session()

        async with session.post(
            "https://api.ocr.space/parse/image",
            data=data,
            timeout=timeout,
        ) as response:
            if response.status != 200:
                logger.warning("OCR HTTP status %s", response.status)
                return "❌ خطا در سرویس OCR."
            result = await response.json()

        if result.get("IsErroredOnProcessing"):
            return "❌ خطا در OCR."

        parsed_results = result.get("ParsedResults")

        if parsed_results and len(parsed_results) > 0:
            text = parsed_results[0].get("ParsedText", "")

            if text.strip():
                return text

            return "❌ متنی پیدا نشد."

        return "❌ پاسخ OCR نامعتبر بود."

    except asyncio.TimeoutError:
        return "❌ سرور OCR دیر پاسخ داد."

    except Exception:
        logger.exception("perform_ocr failed")

        return "❌ خطا در OCR."


# =========================================================
# TTS
# =========================================================


def _sync_tts(text: str):

    lang = "fa" if any("\u0600" <= c <= "\u06ff" for c in text) else "en"

    tts = gTTS(
        text=text,
        lang=lang,
        slow=False,
    )

    fp = io.BytesIO()

    tts.write_to_fp(fp)

    fp.seek(0)

    return fp


async def text_to_speech(text: str):

    try:
        async with _TTS_SEMAPHORE:
            return await asyncio.to_thread(
                _sync_tts,
                text,
            )

    except Exception:
        logger.exception("text_to_speech failed")

        return None


# =========================================================
# IMAGE
# =========================================================


async def generate_image(prompt: str):

    try:
        encoded_prompt = urllib.parse.quote(prompt)

        url = (
            f"https://image.pollinations.ai/prompt/{encoded_prompt}"
            f"?width=1024&height=1024&nologo=true"
        )

        timeout = aiohttp.ClientTimeout(total=40)

        session = await get_http_session()

        async with _IMAGE_GEN_SEMAPHORE:
            async with session.get(
                url,
                timeout=timeout,
            ) as response:
                if response.status != 200:
                    return None

                max_image_bytes = 25 * 1024 * 1024
                cl = response.headers.get("Content-Length")
                if cl and cl.isdigit() and int(cl) > max_image_bytes:
                    logger.warning("generate_image response too large: %s bytes", cl)
                    return None

                fp = io.BytesIO()
                total_len = 0
                async for chunk in response.content.iter_chunked(65536):
                    total_len += len(chunk)
                    if total_len > max_image_bytes:
                        logger.warning("generate_image stream exceeded %s bytes", max_image_bytes)
                        fp.close()
                        return None
                    fp.write(chunk)

        fp.seek(0)

        return fp

    except asyncio.TimeoutError:
        logger.error("generate_image timeout")

        return None

    except Exception:
        logger.exception("generate_image failed")

        return None
