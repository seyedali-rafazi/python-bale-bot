# services/translator.py

import asyncio
import hashlib
import importlib.util
import json
import os
import logging
import threading
from dotenv import load_dotenv
try:
    from deep_translator import GoogleTranslator, MyMemoryTranslator
except ImportError:
    GoogleTranslator = None
    MyMemoryTranslator = None

logger = logging.getLogger(__name__)

load_dotenv()
PROXY = os.getenv("PROXY")
_DIRECT_PROXIES = {"http": "", "https": ""}
_HAS_SOCKS = importlib.util.find_spec("socks") is not None
if PROXY and PROXY.lower().startswith("socks") and not _HAS_SOCKS:
    logger.warning(
        "PROXY is set to a SOCKS URL (%s) but PySocks is not installed; "
        "translator will connect directly. Install PySocks (`pip install PySocks`) to enable SOCKS.",
        PROXY.split("://", 1)[0],
    )
    proxies = dict(_DIRECT_PROXIES)
else:
    # If no proxy is provided in .env, explicitly pass empty strings to avoid inheriting broken system proxies
    proxies = {"http": PROXY, "https": PROXY} if PROXY else dict(_DIRECT_PROXIES)

# Cached translator instances
cached_translators = {}
if GoogleTranslator is not None:
    try:
        cached_translators = {
            ("fa", "en"): GoogleTranslator(source="fa", target="en", proxies=proxies),
            ("en", "fa"): GoogleTranslator(source="en", target="fa", proxies=proxies),
        }
    except Exception:
        cached_translators = {}


_MYMEMORY_LANG_MAP = {
    "fa": "fa-IR",
    "en": "en-GB",
    "ar": "ar-SA",
    "fr": "fr-FR",
    "de": "de-DE",
    "es": "es-ES",
    "ru": "ru-RU",
    "tr": "tr-TR",
}
_cached_mymemory: dict[tuple[str, str], object] = {}
_translator_lock = threading.Lock()
_TRANSLATE_SEMAPHORE = asyncio.Semaphore(max(2, int(os.getenv("TRANSLATE_MAX_CONCURRENT", "8"))))
_inflight_translations: dict[str, asyncio.Task] = {}


def _lang_code_mymemory(lang: str) -> str:
    return _MYMEMORY_LANG_MAP.get(lang.lower(), lang)


def _translation_cache_key(source_lang: str, target_lang: str, clean_text: str) -> str:
    text_hash = hashlib.md5(clean_text.encode("utf-8")).hexdigest()
    return f"tr:{source_lang}:{target_lang}:{text_hash}"


_gtx_thread_local = threading.local()


def _google_gtx_translate_sync(
    source_lang: str, target_lang: str, clean_text: str
) -> str | None:
    """Fast, reliable Google Translate GTX JSON endpoint (supports sl=auto and long POST payloads)."""
    url = "https://translate.googleapis.com/translate_a/single"
    params = {
        "client": "gtx",
        "sl": (source_lang or "auto").lower(),
        "tl": (target_lang or "fa").lower(),
        "dt": "t",
    }

    def _parse_gtx_json(data) -> str | None:
        if isinstance(data, list) and data and isinstance(data[0], list):
            translated = "".join(
                str(seg[0]) for seg in data[0] if isinstance(seg, list) and seg and seg[0]
            ).strip()
            return translated or None
        return None

    # Prefer primp (browser TLS fingerprint avoids Google 429 on VPS IPs)
    try:
        import primp

        client = getattr(_gtx_thread_local, "primp_client", None)
        if client is None:
            client = primp.Client(impersonate="random", timeout=12.0)
            _gtx_thread_local.primp_client = client
        resp = client.post(url, params=params, data={"q": clean_text})
        if resp.status_code == 200:
            translated = _parse_gtx_json(resp.json())
            if translated:
                return translated
    except Exception as e:
        logger.debug("Google GTX (primp) failed: %s", e)

    # Fallback to httpx / requests
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/131.0.0.0 Safari/537.36"
        )
    }
    try:
        import httpx

        with httpx.Client(timeout=12.0, headers=headers) as hclient:
            resp = hclient.post(url, params=params, data={"q": clean_text})
            if resp.status_code == 200:
                translated = _parse_gtx_json(resp.json())
                if translated:
                    return translated
    except Exception as e:
        logger.warning("Google GTX translation failed: %s", e)
    return None


def _is_valid_mymemory_result(result: str | None) -> bool:
    if not result:
        return False
    upper = str(result).upper()
    bad_markers = (
        "MYMEMORY WARNING:",
        "IS AN INVALID SOURCE LANGUAGE",
        "IS AN INVALID TARGET LANGUAGE",
        "QUERY LENGTH LIMIT EXCEEDED",
        "PLEASE SELECT TWO DISTINCT LANGUAGES",
    )
    return not any(marker in upper for marker in bad_markers)


def _translate_sync_no_cache(source_lang: str, target_lang: str, clean_text: str) -> str | None:
    """Execute blocking translation providers without redundant sync Redis I/O."""
    translated_result = None

    # 1. Try Google Translate GTX API first (fast, supports auto-detect, avoids /m 429)
    translated_result = _google_gtx_translate_sync(source_lang, target_lang, clean_text)

    # 2. Fallback to deep-translator GoogleTranslator
    if not translated_result and GoogleTranslator is not None:
        try:
            with _translator_lock:
                translator = cached_translators.get((source_lang, target_lang))
                if not translator:
                    translator = GoogleTranslator(
                        source=source_lang, target=target_lang, proxies=proxies
                    )
                    cached_translators[(source_lang, target_lang)] = translator
            result = translator.translate(clean_text)
            if result and not str(result).startswith("Server Error:"):
                translated_result = result
            else:
                logger.warning("Google translator returned server error or empty result, trying fallback...")
        except Exception as e:
            logger.warning("Google translation failed: %s, trying fallback...", e)

    # 3. Fallback to MyMemory Translator (never pass 'auto' since MyMemory rejects it)
    if not translated_result and MyMemoryTranslator is not None and len(clean_text) <= 500:
        try:
            effective_src = "en" if (source_lang or "").lower() == "auto" else source_lang
            s = _lang_code_mymemory(effective_src)
            t = _lang_code_mymemory(target_lang)
            if s != t:
                with _translator_lock:
                    fallback_translator = _cached_mymemory.get((s, t))
                    if not fallback_translator:
                        fallback_translator = MyMemoryTranslator(source=s, target=t, proxies=proxies)
                        _cached_mymemory[(s, t)] = fallback_translator
                result = fallback_translator.translate(clean_text)
                if _is_valid_mymemory_result(result):
                    translated_result = result
        except Exception as e:
            logger.error("MyMemory fallback translation failed: %s", e)

    return translated_result


def translate_text(source_lang: str, target_lang: str, text: str) -> str:
    if not text or not text.strip():
        return "❌ لطفاً متنی برای ترجمه وارد کنید."

    clean_text = text.strip()
    cache_key = f"bale:cache:{_translation_cache_key(source_lang, target_lang, clean_text)}"
    sync_redis = None
    try:
        from services.redis_client import get_sync_redis
        sync_redis = get_sync_redis()
        if sync_redis is not None:
            cached_val = sync_redis.get(cache_key)
            if cached_val:
                try:
                    decoded = json.loads(cached_val)
                    if isinstance(decoded, str) and decoded:
                        return decoded
                except Exception:
                    return cached_val
    except Exception:
        pass

    translated_result = _translate_sync_no_cache(source_lang, target_lang, clean_text)

    if translated_result:
        # Cache translation for 30 days using the same JSON format as cache_service
        if sync_redis is not None:
            try:
                sync_redis.set(cache_key, json.dumps(translated_result, ensure_ascii=False), ex=86400 * 30)
            except Exception:
                pass
        return translated_result

    return "❌ خطا در ترجمه! لطفاً کمی بعد دوباره تلاش کنید."


_ORIG_TRANSLATE_TEXT = translate_text


async def async_translate_text(source_lang: str, target_lang: str, text: str) -> str:
    """Async translation: checks async Redis/local cache first without consuming a thread or double-hitting Redis."""
    if not text or not text.strip():
        return "❌ لطفاً متنی برای ترجمه وارد کنید."

    clean_text = text.strip()
    from services.cache_service import cache_get, cache_set

    sub_key = _translation_cache_key(source_lang, target_lang, clean_text)
    cached = await cache_get(sub_key)
    if isinstance(cached, str) and cached:
        return cached

    existing = _inflight_translations.get(sub_key)
    if existing is not None and not existing.done():
        return await asyncio.shield(existing)

    async def _do_translate() -> str:
        async with _TRANSLATE_SEMAPHORE:
            try:
                if translate_text is not _ORIG_TRANSLATE_TEXT:
                    result = await asyncio.wait_for(
                        asyncio.to_thread(
                            translate_text, source_lang, target_lang, clean_text
                        ),
                        timeout=20.0,
                    )
                else:
                    translated = await asyncio.wait_for(
                        asyncio.to_thread(
                            _translate_sync_no_cache, source_lang, target_lang, clean_text
                        ),
                        timeout=20.0,
                    )
                    result = translated or "❌ خطا در ترجمه! لطفاً کمی بعد دوباره تلاش کنید."
            except asyncio.TimeoutError:
                logger.warning("Translation timed out after 20s (%s->%s)", source_lang, target_lang)
                return "❌ خطا در ترجمه! لطفاً کمی بعد دوباره تلاش کنید."

        if result and not result.startswith("❌"):
            await cache_set(sub_key, result, ttl_sec=86400 * 30)
        return result

    task = asyncio.create_task(_do_translate())
    _inflight_translations[sub_key] = task

    def _cleanup(done_task: asyncio.Task) -> None:
        if _inflight_translations.get(sub_key) is done_task:
            _inflight_translations.pop(sub_key, None)
        if not done_task.cancelled():
            try:
                done_task.exception()
            except Exception:
                pass

    task.add_done_callback(_cleanup)
    return await asyncio.shield(task)
