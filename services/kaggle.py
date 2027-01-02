# services/kaggle.py
"""
Kaggle API service using Kaggle REST API v1 directly via `primp`.

Benefits over the legacy `kaggle` Python SDK:
  - Supports both the new `KAGGLE_API_TOKEN` (`KGAT_...` Bearer token) and legacy
    `KAGGLE_USERNAME` + `KAGGLE_KEY` (Basic auth) without SDK version mismatches.
  - Native SOCKS5/HTTP proxy support (`KAGGLE_PROXY` / `PROXY`, e.g. Cloudflare WARP)
    with automatic fallback when Kaggle or `storage.googleapis.com` is geo-blocked.
  - Streams dataset ZIP archives directly to disk with zip-slip path validation.
"""

from __future__ import annotations

import asyncio
import base64
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import shutil
import threading
from typing import List, Tuple
import urllib.parse
import uuid
import zipfile

from dotenv import load_dotenv
import primp

from core.state_manager import StateCache
from services.zip_utils import _is_incompressible

load_dotenv()
logger = logging.getLogger(__name__)

# ──────────────────────────────────────────────────────────────────────────────
# Constants
# ──────────────────────────────────────────────────────────────────────────────
MAX_PART_BYTES = 49 * 1024 * 1024  # 49 MB per part (leave 1 MB margin for Bale)
KAGGLE_TEMP_BASE = "kaggle_temp"
KAGGLE_API_BASE = "https://www.kaggle.com/api/v1"
KAGGLE_MAX_DOWNLOAD_BYTES = int(
    os.getenv("KAGGLE_MAX_DOWNLOAD_BYTES", str(1024 * 1024 * 1024))
)  # 1 GB safety cap

_kaggle_search_cache = StateCache(max_capacity=200, default_ttl=600.0)
_KAGGLE_DOWNLOAD_SEMAPHORE = asyncio.Semaphore(
    max(1, int(os.getenv("KAGGLE_MAX_CONCURRENT", "2")))
)
_inflight_kaggle_search: dict[str, asyncio.Task] = {}

_prefer_kaggle_proxy: bool = bool(os.getenv("KAGGLE_PROXY", "").strip())
_proxy_lock = threading.Lock()


@dataclass
class KaggleDataset:
    ref: str
    title: str
    totalBytes: int | None = None


def _get_kaggle_proxy() -> str | None:
    proxy = (
        os.getenv("KAGGLE_PROXY")
        or os.getenv("PROXY")
        or os.getenv("HTTPS_PROXY")
        or os.getenv("HTTP_PROXY")
        or ""
    ).strip()
    return proxy or None


def _build_auth_headers() -> dict[str, str]:
    """Build Authorization header from KAGGLE_API_TOKEN (Bearer) or KAGGLE_USERNAME/KEY (Basic)."""
    token = (os.getenv("KAGGLE_API_TOKEN") or "").strip()
    if token:
        return {
            "Authorization": f"Bearer {token}",
            "Accept": "application/json",
        }

    username = (os.getenv("KAGGLE_USERNAME") or "").strip()
    key = (os.getenv("KAGGLE_KEY") or "").strip()
    if username and key:
        encoded = base64.b64encode(f"{username}:{key}".encode("utf-8")).decode("ascii")
        return {
            "Authorization": f"Basic {encoded}",
            "Accept": "application/json",
        }

    raise RuntimeError(
        "Kaggle credentials not configured: set KAGGLE_API_TOKEN (or KAGGLE_USERNAME + KAGGLE_KEY)."
    )


def _make_client(proxy: str | None, timeout_sec: float, *, follow_redirects: bool = True) -> primp.Client:
    kwargs: dict = {
        "timeout": timeout_sec,
        "follow_redirects": follow_redirects,
    }
    if proxy:
        kwargs["proxy"] = proxy
    return primp.Client(**kwargs)


def _request_with_proxy_fallback(
    url: str,
    *,
    params: dict | None = None,
    headers: dict | None = None,
    timeout_sec: float = 20.0,
    follow_redirects: bool = True,
    stream: bool = False,
):
    """Execute a GET request with automatic proxy fallback on geo-block (403) or network/TLS errors."""
    global _prefer_kaggle_proxy
    proxy = _get_kaggle_proxy()

    def _call(use_proxy: bool):
        client = _make_client(
            proxy if use_proxy else None,
            timeout_sec=timeout_sec,
            follow_redirects=follow_redirects,
        )
        return client.get(
            url,
            params=params,
            headers=headers,
            timeout=timeout_sec,
            stream=stream,
        )

    if _prefer_kaggle_proxy and proxy:
        try:
            resp = _call(True)
            if resp.status_code != 403:
                return resp
            logger.warning("[Kaggle] Proxy returned 403 for %s; trying direct", url)
        except Exception as exc:
            logger.warning("[Kaggle] Proxy request failed (%s: %s); trying direct", type(exc).__name__, exc)
        return _call(False)

    try:
        resp = _call(False)
        if resp.status_code == 403 and proxy:
            logger.warning("[Kaggle] Direct request returned 403; retrying via proxy %s", proxy)
            try:
                p_resp = _call(True)
                if p_resp.status_code != 403:
                    with _proxy_lock:
                        _prefer_kaggle_proxy = True
                return p_resp
            except Exception as p_exc:
                logger.warning("[Kaggle] Proxy retry after 403 failed (%s: %s)", type(p_exc).__name__, p_exc)
        return resp
    except Exception as exc:
        if proxy:
            logger.warning(
                "[Kaggle] Direct request error (%s: %s); retrying via proxy %s",
                type(exc).__name__,
                exc,
                proxy,
            )
            p_resp = _call(True)
            if p_resp.status_code < 400:
                with _proxy_lock:
                    _prefer_kaggle_proxy = True
            return p_resp
        raise


def _parse_dataset_items(raw_items: list, max_results: int) -> list[KaggleDataset]:
    out: list[KaggleDataset] = []
    for item in raw_items[:max_results]:
        if not isinstance(item, dict):
            continue
        ref = str(item.get("ref") or "").strip()
        if not ref:
            continue
        title = str(item.get("title") or ref).strip() or ref
        total_bytes = item.get("totalBytes")
        if total_bytes is not None:
            try:
                total_bytes = int(total_bytes)
            except (TypeError, ValueError):
                total_bytes = None
        out.append(KaggleDataset(ref=ref, title=title, totalBytes=total_bytes))
    return out


# ──────────────────────────────────────────────────────────────────────────────
# Search
# ──────────────────────────────────────────────────────────────────────────────
def _list_datasets_sync(params: dict, max_results: int = 8) -> list[KaggleDataset]:
    headers = _build_auth_headers()
    url = f"{KAGGLE_API_BASE}/datasets/list"
    resp = _request_with_proxy_fallback(
        url,
        params=params,
        headers=headers,
        timeout_sec=20.0,
    )
    if resp.status_code == 401:
        raise RuntimeError("Kaggle API authentication failed (401 Unauthorized). Check KAGGLE_API_TOKEN.")
    if resp.status_code != 200:
        raise RuntimeError(f"Kaggle API returned HTTP {resp.status_code}: {(resp.text or '')[:200]}")

    data = resp.json()
    if not isinstance(data, list):
        raise RuntimeError(f"Unexpected Kaggle API response type: {type(data).__name__}")
    return _parse_dataset_items(data, max_results)


def _search_datasets_sync(query: str, max_results: int = 8) -> list[KaggleDataset]:
    return _list_datasets_sync(
        {"search": query, "page": "1", "sortBy": "hottest"},
        max_results=max_results,
    )


def _list_popular_datasets_sync(max_results: int = 8) -> list[KaggleDataset]:
    return _list_datasets_sync(
        {"sortBy": "votes", "page": "1"},
        max_results=max_results,
    )


def _make_kaggle_cleanup(cache_key: str):
    def _cleanup(t: asyncio.Task) -> None:
        if _inflight_kaggle_search.get(cache_key) is t:
            _inflight_kaggle_search.pop(cache_key, None)
        if not t.cancelled():
            try:
                t.exception()
            except Exception:
                pass
    return _cleanup


async def search_datasets(query: str, max_results: int = 8) -> list[KaggleDataset]:
    """Async wrapper: search Kaggle datasets by keyword with 10-min L1 cache and singleflight dedup."""
    cache_key = f"s:{max_results}:{(query or '').strip().lower()}"
    cached = _kaggle_search_cache.get(cache_key)
    if cached is not None:
        return cached

    existing = _inflight_kaggle_search.get(cache_key)
    if existing is not None and not existing.done():
        return await asyncio.shield(existing)

    async def _fetch():
        res = await asyncio.wait_for(
            asyncio.to_thread(_search_datasets_sync, query, max_results),
            timeout=25.0,
        )
        if res:
            _kaggle_search_cache[cache_key] = res
        return res

    task = asyncio.create_task(_fetch())
    _inflight_kaggle_search[cache_key] = task
    task.add_done_callback(_make_kaggle_cleanup(cache_key))
    return await asyncio.shield(task)


async def list_popular_datasets(max_results: int = 8) -> list[KaggleDataset]:
    """Async wrapper: list most-voted datasets with 10-min L1 cache and singleflight dedup."""
    cache_key = f"pop:{max_results}"
    cached = _kaggle_search_cache.get(cache_key)
    if cached is not None:
        return cached

    existing = _inflight_kaggle_search.get(cache_key)
    if existing is not None and not existing.done():
        return await asyncio.shield(existing)

    async def _fetch():
        res = await asyncio.wait_for(
            asyncio.to_thread(_list_popular_datasets_sync, max_results),
            timeout=25.0,
        )
        if res:
            _kaggle_search_cache[cache_key] = res
        return res

    task = asyncio.create_task(_fetch())
    _inflight_kaggle_search[cache_key] = task
    task.add_done_callback(_make_kaggle_cleanup(cache_key))
    return await asyncio.shield(task)


# ──────────────────────────────────────────────────────────────────────────────
# Format helpers
# ──────────────────────────────────────────────────────────────────────────────
def format_dataset_size(dataset) -> str:
    """Return human-readable size string from dataset object."""
    try:
        size_bytes = dataset.totalBytes
        if size_bytes is None:
            return "نامشخص"
        if size_bytes < 1024:
            return f"{size_bytes} B"
        elif size_bytes < 1024 ** 2:
            return f"{size_bytes / 1024:.1f} KB"
        elif size_bytes < 1024 ** 3:
            return f"{size_bytes / 1024 ** 2:.1f} MB"
        else:
            return f"{size_bytes / 1024 ** 3:.1f} GB"
    except Exception:
        return "نامشخص"


def dataset_ref(dataset) -> str:
    """Return 'owner/name' reference string."""
    return f"{dataset.ref}"


# ──────────────────────────────────────────────────────────────────────────────
# Download
# ──────────────────────────────────────────────────────────────────────────────
def _safe_extract_zip(zip_path: str, dest_dir: str) -> None:
    """Extract ZIP archive safely, blocking path-traversal entries."""
    dest_root = Path(dest_dir).resolve()
    with zipfile.ZipFile(zip_path, "r") as zf:
        for member in zf.infolist():
            target_path = (dest_root / member.filename).resolve()
            if not str(target_path).startswith(str(dest_root)):
                raise RuntimeError(f"Unsafe ZIP entry path: {member.filename}")
        zf.extractall(dest_root)


def _download_dataset_sync(ref: str, dest_dir: str) -> str:
    """
    Downloads and unzips a Kaggle dataset to dest_dir using Kaggle REST API v1.
    Returns the path of the directory containing the unzipped files.
    """
    parts = [p.strip() for p in ref.strip("/").split("/") if p.strip()]
    if len(parts) != 2:
        raise ValueError(f"Invalid Kaggle dataset ref: {ref!r}")
    owner, slug = urllib.parse.quote(parts[0], safe=""), urllib.parse.quote(parts[1], safe="")

    headers = _build_auth_headers()
    api_url = f"{KAGGLE_API_BASE}/datasets/download/{owner}/{slug}"

    # Step 1: Ask Kaggle API for the signed GCS redirect URL (don't leak Bearer token to GCS)
    init_resp = _request_with_proxy_fallback(
        api_url,
        headers=headers,
        timeout_sec=25.0,
        follow_redirects=False,
    )
    if init_resp.status_code == 401:
        raise RuntimeError("Kaggle API authentication failed (401 Unauthorized).")
    if init_resp.status_code == 404:
        raise RuntimeError(f"Kaggle dataset not found: {ref}")
    if init_resp.status_code in (301, 302, 303, 307, 308):
        download_url = init_resp.headers.get("location") or init_resp.headers.get("Location")
        if not download_url:
            raise RuntimeError("Kaggle redirect response missing Location header.")
        download_headers = None
    elif init_resp.status_code == 200:
        download_url = None
        download_headers = None
    else:
        raise RuntimeError(
            f"Kaggle download API returned HTTP {init_resp.status_code}: {(init_resp.text or '')[:200]}"
        )

    Path(dest_dir).mkdir(parents=True, exist_ok=True)
    archive_path = os.path.join(dest_dir, "__kaggle_archive.zip")

    try:
        if download_url is None:
            content = init_resp.content or b""
            if len(content) > KAGGLE_MAX_DOWNLOAD_BYTES:
                raise RuntimeError("Kaggle dataset exceeds maximum allowed download size.")
            with open(archive_path, "wb") as fh:
                fh.write(content)
        else:
            # Step 2: Stream archive from GCS (with automatic proxy fallback if GCS is blocked)
            dl_resp = _request_with_proxy_fallback(
                download_url,
                headers=download_headers,
                timeout_sec=240.0,
                follow_redirects=True,
                stream=True,
            )
            if dl_resp.status_code != 200:
                raise RuntimeError(f"Kaggle archive download failed with HTTP {dl_resp.status_code}")

            total = 0
            with open(archive_path, "wb") as fh:
                for chunk in dl_resp.iter_bytes():
                    if not chunk:
                        continue
                    total += len(chunk)
                    if total > KAGGLE_MAX_DOWNLOAD_BYTES:
                        raise RuntimeError("Kaggle dataset exceeds maximum allowed download size.")
                    fh.write(chunk)

        if zipfile.is_zipfile(archive_path):
            _safe_extract_zip(archive_path, dest_dir)
            os.remove(archive_path)
        else:
            # Some single-file Kaggle datasets are returned raw rather than zipped
            fallback_name = f"{parts[1]}.dat"
            os.replace(archive_path, os.path.join(dest_dir, fallback_name))
    except BaseException:
        if os.path.exists(archive_path):
            try:
                os.remove(archive_path)
            except OSError:
                pass
        raise

    return dest_dir


async def download_dataset(ref: str, dest_dir: str) -> str:
    """Async wrapper: download and unzip a dataset under bounded concurrency."""
    async with _KAGGLE_DOWNLOAD_SEMAPHORE:
        return await asyncio.wait_for(
            asyncio.to_thread(_download_dataset_sync, ref, dest_dir),
            timeout=300.0,
        )


# ──────────────────────────────────────────────────────────────────────────────
# ZIP splitter — splits a directory of files into ≤49 MB parts
# ──────────────────────────────────────────────────────────────────────────────
def split_into_20mb_zips(src_dir: str, out_dir: str, base_name: str) -> List[str]:
    """
    Walk src_dir, collect all files, and pack them into sequential ZIP
    parts each no larger than MAX_PART_BYTES (49 MB).

    Returns a list of absolute paths to the created ZIP files.
    If the dataset is empty, returns an empty list.
    """
    Path(out_dir).mkdir(parents=True, exist_ok=True)

    # Gather all files with relative paths
    all_files: List[Tuple[str, str]] = []
    for root, _, files in os.walk(src_dir):
        for f in files:
            abs_path = os.path.join(root, f)
            rel_path = os.path.relpath(abs_path, src_dir)
            all_files.append((abs_path, rel_path))

    if not all_files:
        return []

    part_paths: List[str] = []
    part_num = 1
    current_zip_path = os.path.join(out_dir, f"{base_name}_part{part_num}.zip")
    current_zip = zipfile.ZipFile(current_zip_path, "w", zipfile.ZIP_DEFLATED)
    current_compressed_size = 0
    has_entries = False

    try:
        for abs_path, rel_path in all_files:
            file_size = os.path.getsize(abs_path)
            is_stored = _is_incompressible(abs_path) or abs_path.lower().endswith(".parquet")
            est_size = file_size if is_stored else int(file_size * 0.6)

            # Rotate to next ZIP part based on actual compressed bytes written + estimated addition
            if has_entries and (
                current_compressed_size >= int(MAX_PART_BYTES * 0.92)
                or current_compressed_size + est_size > MAX_PART_BYTES
            ):
                current_zip.close()
                part_paths.append(current_zip_path)
                part_num += 1
                current_zip_path = os.path.join(out_dir, f"{base_name}_part{part_num}.zip")
                current_zip = zipfile.ZipFile(current_zip_path, "w", zipfile.ZIP_DEFLATED)
                current_compressed_size = 0
                has_entries = False

            # Skip DEFLATE CPU burn on already-compressed media/archives
            compress_type = zipfile.ZIP_STORED if is_stored else zipfile.ZIP_DEFLATED
            current_zip.write(abs_path, rel_path, compress_type=compress_type)
            has_entries = True
            zinfo = current_zip.getinfo(rel_path.replace(os.sep, "/"))
            current_compressed_size += zinfo.compress_size
    finally:
        try:
            current_zip.close()
        except Exception:
            pass

    if has_entries:
        part_paths.append(current_zip_path)

    return part_paths


async def split_into_20mb_zips_async(
    src_dir: str, out_dir: str, base_name: str
) -> List[str]:
    """Async wrapper for split_into_20mb_zips under bounded concurrency."""
    async with _KAGGLE_DOWNLOAD_SEMAPHORE:
        return await asyncio.to_thread(split_into_20mb_zips, src_dir, out_dir, base_name)


# ──────────────────────────────────────────────────────────────────────────────
# Helpers
# ──────────────────────────────────────────────────────────────────────────────
def make_temp_dirs() -> Tuple[str, str]:
    """Create and return (download_dir, zip_output_dir) inside kaggle_temp/."""
    uid = uuid.uuid4().hex
    dl_dir = os.path.join(KAGGLE_TEMP_BASE, uid, "dl")
    zip_dir = os.path.join(KAGGLE_TEMP_BASE, uid, "zips")
    Path(dl_dir).mkdir(parents=True, exist_ok=True)
    Path(zip_dir).mkdir(parents=True, exist_ok=True)
    return dl_dir, zip_dir


def cleanup_temp(path: str) -> None:
    """Remove a temp directory tree silently."""
    try:
        parent = str(Path(path).parent)
        shutil.rmtree(parent, ignore_errors=True)
    except Exception:
        pass
