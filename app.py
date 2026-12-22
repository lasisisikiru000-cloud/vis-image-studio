"""VIS Image Studio 2.0 — multi-source documentary image research and packaging."""
from __future__ import annotations

import copy
import hashlib
import html
import io
import ipaddress
import json
import math
import os
import re
import shutil
import socket
import statistics
import tempfile
import threading
import time
import uuid
import warnings
import zipfile
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import urljoin, urlsplit, urlunsplit, unquote

import requests
from PIL import Image, UnidentifiedImageError
from fastapi import BackgroundTasks, FastAPI, File, HTTPException, UploadFile
from fastapi.responses import FileResponse, HTMLResponse, StreamingResponse
from starlette.background import BackgroundTask
from pydantic import BaseModel, Field

APP_VERSION = "2.0.0"
BASE_DIR = Path(__file__).resolve().parent
MAX_TXT_BYTES = 1_000_000
MAX_VIS_PER_JOB = 100
MAX_IMAGES_PER_ZIP = 100
MAX_IMAGE_BYTES = 25 * 1024 * 1024
MAX_TOTAL_ZIP_BYTES = 500 * 1024 * 1024
MAX_IMAGE_PIXELS = 80_000_000
MAX_REDIRECTS = 5
PHASH_DUPLICATE_THRESHOLD = 8
MIN_RECOMMENDATION_SCORE = 15

OPENVERSE_API = "https://api.openverse.org/v1/images/"
COMMONS_API = "https://commons.wikimedia.org/w/api.php"
LOC_API = "https://www.loc.gov/photos/"
USER_AGENT = "VIS-Image-Studio/2.0.0 (documentary image research; respectful API access)"

app = FastAPI(
    title="VIS Image Studio",
    version=APP_VERSION,
    description="Multi-source image research, unique-image allocation and verified ZIP packaging.",
)


class ParseBody(BaseModel):
    text: str = Field(default="", max_length=MAX_TXT_BYTES)


class VisRequest(BaseModel):
    vis: str = Field(min_length=5, max_length=12)
    request: str = Field(min_length=2, max_length=1000)


class SearchBody(BaseModel):
    query: str = Field(min_length=2, max_length=500)
    page_size: int = Field(default=12, ge=1, le=20)


class ResearchBody(BaseModel):
    requests: List[VisRequest] = Field(min_length=1, max_length=MAX_VIS_PER_JOB)
    candidates_per_vis: int = Field(default=8, ge=1, le=12)


class ZipItem(BaseModel):
    vis: str
    image_url: str = Field(min_length=8, max_length=3000)
    source_page: str = ""
    thumbnail: str = ""
    title: str = ""
    creator: str = ""
    license: str = ""
    license_url: str = ""
    provider: str = ""
    classification: str = "Unverified candidate"


class ZipBody(BaseModel):
    expected_vis: List[str] = Field(min_length=1, max_length=MAX_IMAGES_PER_ZIP)
    items: List[ZipItem] = Field(min_length=1, max_length=MAX_IMAGES_PER_ZIP)


VIS_RE = re.compile(
    r"^\s*(VIS[-_ ]?\d{1,4})\s*(?:(?:Image\s+request)\s*:|[|:—–-])?\s*(.*?)\s*$",
    re.IGNORECASE,
)
STOP_WORDS = {
    "a", "an", "and", "are", "as", "at", "be", "by", "for", "from", "in", "into",
    "is", "it", "of", "on", "or", "the", "to", "with", "show", "showing", "image",
    "photo", "photograph", "picture", "visual", "illustration", "depict", "depicting",
    "scene", "view", "relevant", "authentic", "contextual", "alternative", "request",
}
FILLER_PHRASES = (
    "image request:", "photo of", "photograph of", "picture of", "image of", "visual of",
    "showing", "show", "illustration of", "a photograph of", "a photo of",
)
ALLOWED_CLASSIFICATIONS = {
    "Unverified candidate",
    "Authentic image — identity verified by human",
    "Contextual alternative — not the missing person",
}


class ProviderError(RuntimeError):
    def __init__(self, provider: str, message: str):
        super().__init__(message)
        self.provider = provider
        self.message = message


# Provider-level throttling and short-lived search cache. These are process-local by design.
PROVIDER_CONFIG = {
    "Openverse": {"min_interval": 3.1, "default_cooldown": 90},
    "Wikimedia Commons": {"min_interval": 1.0, "default_cooldown": 60},
    "Library of Congress": {"min_interval": 1.0, "default_cooldown": 60},
}
_PROVIDER_LOCK = threading.Lock()
_PROVIDER_SLOT_LOCKS = {name: threading.Lock() for name in PROVIDER_CONFIG}
_PROVIDER_STATE: Dict[str, Dict[str, Any]] = {
    name: {"last_request": 0.0, "cooldown_until": 0.0, "last_status": "Ready", "last_error": ""}
    for name in PROVIDER_CONFIG
}
_SEARCH_CACHE: Dict[str, Dict[str, Any]] = {}
_CACHE_LOCK = threading.Lock()
_CACHE_TTL = 15 * 60
_JOBS: Dict[str, Dict[str, Any]] = {}
_JOBS_LOCK = threading.Lock()


def normalize_vis(value: str) -> str:
    match = re.fullmatch(r"VIS[-_ ]?(\d{1,4})", (value or "").strip(), re.IGNORECASE)
    if not match:
        raise ValueError(f"Invalid VIS identifier: {value}")
    return f"VIS-{match.group(1)}"


def parse_vis(text: str) -> Dict[str, Any]:
    rows: List[Dict[str, str]] = []
    seen = set()
    duplicates: List[str] = []
    ignored = 0
    for raw_line in (text or "").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        match = VIS_RE.match(line)
        if not match:
            if re.search(r"\bVIS[-_ ]?\d{1,4}\b", line, re.IGNORECASE):
                ignored += 1
            continue
        try:
            vis = normalize_vis(match.group(1))
        except ValueError:
            ignored += 1
            continue
        request = match.group(2).strip()
        request = re.sub(r"^image\s+request\s*:\s*", "", request, flags=re.IGNORECASE).strip()
        if not request:
            ignored += 1
            continue
        if vis in seen:
            duplicates.append(vis)
            continue
        rows.append({"vis": vis, "request": request})
        seen.add(vis)
    return {"requests": rows, "duplicates": duplicates, "ignored_lines": ignored}


def _provider_snapshot() -> Dict[str, Dict[str, Any]]:
    now = time.monotonic()
    result = {}
    with _PROVIDER_LOCK:
        for name, state in _PROVIDER_STATE.items():
            remaining = max(0, int(state["cooldown_until"] - now))
            result[name] = {
                "status": "Cooling down" if remaining else state["last_status"],
                "cooldown_seconds": remaining,
                "last_error": state["last_error"],
            }
    return result


def _set_provider_status(provider: str, status: str, error: str = "", cooldown: int = 0) -> None:
    with _PROVIDER_LOCK:
        state = _PROVIDER_STATE[provider]
        state["last_status"] = status
        state["last_error"] = error[:300]
        if cooldown:
            state["cooldown_until"] = max(state["cooldown_until"], time.monotonic() + cooldown)


def _provider_slot(provider: str) -> None:
    config = PROVIDER_CONFIG[provider]
    # A separate slot lock per provider keeps one slow source from blocking the others.
    with _PROVIDER_SLOT_LOCKS[provider]:
        with _PROVIDER_LOCK:
            state = _PROVIDER_STATE[provider]
            now = time.monotonic()
            remaining = state["cooldown_until"] - now
            if remaining > 0:
                raise ProviderError(provider, f"Provider is cooling down for about {int(remaining)} seconds.")
            wait = config["min_interval"] - (now - state["last_request"])
        if wait > 0:
            time.sleep(wait)
        with _PROVIDER_LOCK:
            _PROVIDER_STATE[provider]["last_request"] = time.monotonic()


def _retry_after_seconds(response: requests.Response, default: int) -> int:
    raw = response.headers.get("Retry-After", "").strip()
    try:
        return max(30, min(3600, int(raw)))
    except (TypeError, ValueError):
        return default


def _provider_json(provider: str, url: str, params: Dict[str, Any]) -> Dict[str, Any]:
    _provider_slot(provider)
    last_error = "Unknown provider error"
    for attempt in range(2):
        try:
            response = requests.get(
                url,
                params=params,
                headers={"User-Agent": USER_AGENT, "Accept": "application/json"},
                timeout=(6, 18),
            )
            if response.status_code == 429:
                cooldown = _retry_after_seconds(response, PROVIDER_CONFIG[provider]["default_cooldown"])
                _set_provider_status(provider, "Rate limited", f"HTTP 429; retry after about {cooldown}s", cooldown)
                raise ProviderError(provider, f"Rate limit reached; retry after about {cooldown} seconds.")
            if response.status_code == 403:
                _set_provider_status(provider, "Access restricted", "HTTP 403", 300)
                raise ProviderError(provider, "Provider refused access (HTTP 403); it will be rested before another attempt.")
            if response.status_code >= 500:
                last_error = f"HTTP {response.status_code}"
                if attempt == 0:
                    time.sleep(1.0)
                    continue
                _set_provider_status(provider, "Temporarily unavailable", last_error, 30)
                raise ProviderError(provider, f"Provider returned {last_error}.")
            if not response.ok:
                _set_provider_status(provider, "Search error", f"HTTP {response.status_code}")
                raise ProviderError(provider, f"Provider returned HTTP {response.status_code}.")
            try:
                data = response.json()
            except ValueError as exc:
                _set_provider_status(provider, "Invalid response", "Response was not valid JSON", 20)
                raise ProviderError(provider, "Provider returned an invalid JSON response.") from exc
            _set_provider_status(provider, "Available")
            return data
        except ProviderError:
            raise
        except requests.RequestException as exc:
            last_error = exc.__class__.__name__
            if attempt == 0:
                time.sleep(1.0)
                continue
            _set_provider_status(provider, "Network error", last_error, 20)
            raise ProviderError(provider, f"Network request failed ({last_error}).") from exc
    raise ProviderError(provider, last_error)


def _safe_web_url(value: str) -> str:
    value = (value or "").strip()
    if value.startswith("//"):
        value = "https:" + value
    parsed = urlsplit(value)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return ""
    return value


def _strip_html(value: Any) -> str:
    if isinstance(value, list):
        value = " ".join(str(x) for x in value)
    if isinstance(value, dict):
        value = value.get("value") or value.get("label") or ""
    text = re.sub(r"<[^>]*>", " ", str(value or ""))
    return re.sub(r"\s+", " ", html.unescape(text)).strip()


def _commons_search(query: str, page_size: int) -> List[Dict[str, Any]]:
    data = _provider_json(
        "Wikimedia Commons",
        COMMONS_API,
        {
            "action": "query",
            "format": "json",
            "generator": "search",
            "gsrsearch": query,
            "gsrnamespace": 6,
            "gsrlimit": min(20, max(1, page_size)),
            "prop": "imageinfo",
            "iiprop": "url|size|mime|extmetadata",
            "iiurlwidth": 800,
        },
    )
    pages = (data.get("query") or {}).get("pages") or {}
    results = []
    for page in pages.values():
        info_list = page.get("imageinfo") or []
        if not info_list:
            continue
        info = info_list[0]
        mime = str(info.get("mime") or "")
        if mime and not mime.startswith("image/"):
            continue
        metadata = info.get("extmetadata") or {}
        title = str(page.get("title") or "Untitled Wikimedia Commons image")
        source_page = _safe_web_url(info.get("descriptionurl") or "")
        if not source_page:
            source_page = "https://commons.wikimedia.org/wiki/" + title.replace(" ", "_")
        image_url = _safe_web_url(info.get("url") or "")
        thumbnail = _safe_web_url(info.get("thumburl") or info.get("url") or "")
        for candidate_url in (image_url, thumbnail):
            parsed_candidate_url = urlsplit(candidate_url)
            host_candidate_url = (parsed_candidate_url.hostname or "").lower()
            if parsed_candidate_url.scheme == "http" and (host_candidate_url.endswith("wikimedia.org") or host_candidate_url.endswith("wikipedia.org")):
                upgraded = urlunsplit(parsed_candidate_url._replace(scheme="https"))
                if candidate_url == image_url:
                    image_url = upgraded
                if candidate_url == thumbnail:
                    thumbnail = upgraded
        if not image_url:
            continue
        results.append({
            "title": title,
            "thumbnail": thumbnail or image_url,
            "image_url": image_url,
            "source_page": source_page,
            "creator": _strip_html(metadata.get("Artist")) or str(info.get("user") or "Unknown"),
            "license": _strip_html(metadata.get("LicenseShortName")) or "Check source page",
            "license_url": _safe_web_url(_strip_html(metadata.get("LicenseUrl"))),
            "provider": "Wikimedia Commons",
            "width": info.get("width"),
            "height": info.get("height"),
            "description": _strip_html(metadata.get("ImageDescription")),
            "source_id": str(page.get("pageid") or title),
        })
    return results


def _openverse_search(query: str, page_size: int) -> List[Dict[str, Any]]:
    data = _provider_json(
        "Openverse",
        OPENVERSE_API,
        {"q": query, "page_size": min(20, max(1, page_size)), "mature": "false"},
    )
    results = []
    for item in data.get("results") or []:
        image_url = _safe_web_url(item.get("url") or "")
        if not image_url or urlsplit(image_url).scheme != "https":
            continue
        thumbnail = _safe_web_url(item.get("thumbnail") or "") or image_url
        source_page = _safe_web_url(item.get("foreign_landing_url") or item.get("detail_url") or "")
        if not source_page:
            continue
        results.append({
            "title": item.get("title") or "Untitled image",
            "thumbnail": thumbnail,
            "image_url": image_url,
            "source_page": source_page,
            "creator": item.get("creator") or "Unknown",
            "license": item.get("license") or "Not stated",
            "license_url": _safe_web_url(item.get("license_url") or ""),
            "provider": "Openverse",
            "width": item.get("width"),
            "height": item.get("height"),
            "description": " ".join(str(x) for x in (item.get("tags") or [])[:12]),
            "source_id": str(item.get("id") or image_url),
        })
    return results


def _loc_image_size(url: str) -> int:
    fragment = urlsplit(url).fragment
    match = re.search(r"(?:^|&)w=(\d+)", fragment)
    if match:
        return int(match.group(1))
    # LOC commonly uses a trailing _v variant for its largest available image.
    if re.search(r"_v\.(?:jpg|jpeg|png|tif|tiff)$", url, re.IGNORECASE):
        return 100_000
    match = re.search(r"_(\d{3,5})(?:px)?\.(?:jpg|jpeg|png|tif|tiff)$", url, re.IGNORECASE)
    return int(match.group(1)) if match else 0


def _loc_search(query: str, page_size: int) -> List[Dict[str, Any]]:
    data = _provider_json(
        "Library of Congress",
        LOC_API,
        {"q": query, "fo": "json", "c": min(25, max(1, page_size)), "at": "results,pagination"},
    )
    results = []
    for item in data.get("results") or []:
        image_values = item.get("image_url") or []
        if isinstance(image_values, str):
            image_values = [image_values]
        image_values = [u for u in image_values if isinstance(u, str) and u.strip()]
        if not image_values:
            continue
        image_url = max(image_values, key=_loc_image_size)
        if not any(_loc_image_size(value) for value in image_values):
            image_url = image_values[-1]
        image_url = _safe_web_url(image_url)
        if not image_url:
            continue
        parsed_image_url = urlsplit(image_url)
        if parsed_image_url.scheme == "http" and (parsed_image_url.hostname or "").lower().endswith("loc.gov"):
            image_url = urlunsplit(parsed_image_url._replace(scheme="https"))
        image_url = urlunsplit(urlsplit(image_url)._replace(fragment=""))
        source_page = _safe_web_url(item.get("id") or item.get("url") or "")
        if source_page.startswith("http://"):
            source_page = "https://" + source_page[len("http://"):]
        if not source_page:
            continue
        title = _strip_html(item.get("title")) or "Library of Congress photograph"
        description = _strip_html(item.get("description") or item.get("summary") or "")
        creator = _strip_html(item.get("contributor") or item.get("contributors") or "Unknown")
        rights = _strip_html(item.get("rights") or item.get("rights_advisory") or "Check source page")
        size_match = re.search(r"_(\d{3,5})\.(?:jpg|jpeg|png|tif|tiff)$", image_url, re.IGNORECASE)
        width = int(size_match.group(1)) if size_match else None
        results.append({
            "title": title,
            "thumbnail": image_url,
            "image_url": image_url,
            "source_page": source_page,
            "creator": creator,
            "license": rights,
            "license_url": "",
            "provider": "Library of Congress",
            "width": width,
            "height": None,
            "description": description,
            "source_id": str(item.get("id") or image_url),
        })
    return results


def _tokens(value: str) -> List[str]:
    return [t for t in re.findall(r"[a-z0-9]+", (value or "").lower()) if len(t) > 1 and t not in STOP_WORDS]


def _candidate_identity(image_url: str) -> str:
    parsed = urlsplit(image_url or "")
    host = (parsed.hostname or "").lower()
    path = unquote(parsed.path or "").rstrip("/")
    # Ignore query strings for duplicate identity; retain the original URL for retrieval.
    raw = f"{host}{path}"
    return hashlib.sha256(raw.encode("utf-8", "ignore")).hexdigest()


def _score_candidate(query: str, candidate: Dict[str, Any]) -> int:
    query_tokens = set(_tokens(query))
    if not query_tokens:
        return 0
    title_tokens = set(_tokens(str(candidate.get("title") or "")))
    body_tokens = set(_tokens(" ".join([
        str(candidate.get("description") or ""),
        str(candidate.get("creator") or ""),
        str(candidate.get("provider") or ""),
    ])))
    all_tokens = title_tokens | body_tokens
    overlap = len(query_tokens & all_tokens)
    title_overlap = len(query_tokens & title_tokens)
    coverage = overlap / len(query_tokens)
    title_coverage = title_overlap / len(query_tokens)
    score = coverage * 72 + title_coverage * 18
    try:
        pixels = int(candidate.get("width") or 0) * int(candidate.get("height") or 0)
        if pixels >= 2_000_000:
            score += 10
        elif pixels >= 500_000:
            score += 6
        elif pixels >= 100_000:
            score += 3
    except (TypeError, ValueError):
        pass
    return max(0, min(100, round(score)))


def _cache_key(query: str, page_size: int) -> str:
    return hashlib.sha256(f"{query.strip().lower()}|{page_size}".encode()).hexdigest()


def _search_all(query: str, page_size: int = 12) -> Dict[str, Any]:
    key = _cache_key(query, page_size)
    now = time.time()
    with _CACHE_LOCK:
        cached = _SEARCH_CACHE.get(key)
        if cached and now - cached["created"] < _CACHE_TTL:
            result = copy.deepcopy(cached["data"])
            result["cached"] = True
            return result

    adapters = {
        "Openverse": _openverse_search,
        "Wikimedia Commons": _commons_search,
        "Library of Congress": _loc_search,
    }
    all_results: List[Dict[str, Any]] = []
    provider_results: Dict[str, Dict[str, Any]] = {}
    with ThreadPoolExecutor(max_workers=3) as executor:
        futures = {executor.submit(fn, query, page_size): name for name, fn in adapters.items()}
        for future in as_completed(futures):
            name = futures[future]
            try:
                found = future.result()
                provider_results[name] = {"status": "Available", "count": len(found), "error": ""}
                all_results.extend(found)
            except ProviderError as exc:
                provider_results[name] = {"status": "Unavailable", "count": 0, "error": exc.message}
            except Exception as exc:
                provider_results[name] = {"status": "Error", "count": 0, "error": exc.__class__.__name__}

    merged: Dict[str, Dict[str, Any]] = {}
    for candidate in all_results:
        identity = _candidate_identity(candidate.get("image_url") or "")
        if not identity:
            continue
        candidate["identity_key"] = identity
        candidate["match_score"] = _score_candidate(query, candidate)
        existing = merged.get(identity)
        if existing is None or candidate["match_score"] > existing["match_score"]:
            merged[identity] = candidate
    results = sorted(
        merged.values(),
        key=lambda item: (item.get("match_score", 0), int(item.get("width") or 0) * int(item.get("height") or 0)),
        reverse=True,
    )
    payload = {
        "query": query,
        "count": len(results),
        "results": results[: max(1, min(30, page_size * 2))],
        "providers": provider_results,
        "notice": "Search results are candidates. A person’s identity and documentary relevance must be confirmed by a human.",
        "cached": False,
    }
    with _CACHE_LOCK:
        _SEARCH_CACHE[key] = {"created": now, "data": copy.deepcopy(payload)}
        if len(_SEARCH_CACHE) > 300:
            oldest = sorted(_SEARCH_CACHE.items(), key=lambda pair: pair[1]["created"])[:50]
            for old_key, _ in oldest:
                _SEARCH_CACHE.pop(old_key, None)
    return payload


def _fallback_query(query: str) -> str:
    cleaned = query
    for phrase in FILLER_PHRASES:
        cleaned = re.sub(re.escape(phrase), " ", cleaned, flags=re.IGNORECASE)
    tokens = _tokens(cleaned)
    # Keep the original order, remove duplicates, and limit the fallback to meaningful terms.
    ordered = []
    for token in tokens:
        if token not in ordered:
            ordered.append(token)
    return " ".join(ordered[:12]).strip()


def _merge_search_results(first: Dict[str, Any], second: Dict[str, Any]) -> Dict[str, Any]:
    merged = {}
    for item in (first.get("results") or []) + (second.get("results") or []):
        key = item.get("identity_key") or _candidate_identity(item.get("image_url") or "")
        if key not in merged or item.get("match_score", 0) > merged[key].get("match_score", 0):
            merged[key] = item
    return {
        "results": sorted(merged.values(), key=lambda item: item.get("match_score", 0), reverse=True),
        "providers": {**(first.get("providers") or {}), **(second.get("providers") or {})},
    }


def _allocate_unique_recommendations(
    requests_list: List[Dict[str, str]],
    raw_results: Dict[str, List[Dict[str, Any]]],
    candidates_per_vis: int,
) -> List[Dict[str, Any]]:
    # Maximum-cardinality bipartite matching: if two VIS requests share a top
    # candidate, the algorithm can move the earlier VIS to its next-best image.
    ranked: Dict[str, List[Dict[str, Any]]] = {}
    for request in requests_list:
        vis = request["vis"]
        seen_for_vis = set()
        candidates = sorted(raw_results.get(vis, []), key=lambda item: item.get("match_score", 0), reverse=True)
        ranked[vis] = []
        for candidate in candidates:
            key = candidate.get("identity_key") or _candidate_identity(candidate.get("image_url") or "")
            if key and key not in seen_for_vis:
                seen_for_vis.add(key)
                ranked[vis].append(candidate)

    candidate_owner: Dict[str, str] = {}
    assigned: Dict[str, Dict[str, Any]] = {}

    def try_assign(vis: str, visited: set) -> bool:
        for candidate in ranked.get(vis, []):
            if int(candidate.get("match_score") or 0) < MIN_RECOMMENDATION_SCORE:
                continue
            key = candidate.get("identity_key") or _candidate_identity(candidate.get("image_url") or "")
            if key in visited:
                continue
            visited.add(key)
            previous_owner = candidate_owner.get(key)
            if previous_owner is None or try_assign(previous_owner, visited):
                candidate_owner[key] = vis
                assigned[vis] = candidate
                return True
        return False

    # Process constrained VIS requests first, then allow augmenting paths to
    # preserve coverage when another VIS has only one available candidate.
    ordered_vis = sorted(
        [request["vis"] for request in requests_list],
        key=lambda vis: (len(ranked.get(vis, [])), -max([c.get("match_score", 0) for c in ranked.get(vis, [])] or [0])),
    )
    for vis in ordered_vis:
        try_assign(vis, set())

    assigned_keys = {key: vis for key, vis in candidate_owner.items()}
    alternative_owner: Dict[str, tuple] = {}
    for request in requests_list:
        vis = request["vis"]
        for candidate in ranked.get(vis, []):
            key = candidate.get("identity_key") or _candidate_identity(candidate.get("image_url") or "")
            if key in assigned_keys:
                continue
            current = alternative_owner.get(key)
            score = int(candidate.get("match_score") or 0)
            if current is None or score > current[0]:
                alternative_owner[key] = (score, vis, candidate)

    final = []
    for request in requests_list:
        vis = request["vis"]
        recommended = assigned.get(vis)
        candidates = []
        if recommended:
            candidates.append({**recommended, "recommended": True})
        alternatives = [
            candidate for key, (_, owner, candidate) in alternative_owner.items() if owner == vis
        ]
        alternatives.sort(key=lambda item: item.get("match_score", 0), reverse=True)
        candidates.extend({**candidate, "recommended": False} for candidate in alternatives)
        candidates = candidates[:candidates_per_vis]
        final.append({
            "vis": vis,
            "request": request["request"],
            "status": "CANDIDATE_FOUND" if recommended else "NO_UNIQUE_CANDIDATE",
            "recommended_identity_key": recommended.get("identity_key") if recommended else None,
            "candidates": candidates,
            "candidate_count": len(candidates),
        })
    return final


def _job_update(job_id: str, **updates: Any) -> None:
    with _JOBS_LOCK:
        if job_id in _JOBS:
            _JOBS[job_id].update(copy.deepcopy(updates))
            _JOBS[job_id]["updated_unix"] = int(time.time())


def _run_research_job(job_id: str, requests_list: List[Dict[str, str]], candidates_per_vis: int) -> None:
    try:
        _job_update(job_id, status="running", message="Searching approved image collections…")
        raw_results: Dict[str, List[Dict[str, Any]]] = {}
        provider_rollup: Dict[str, Dict[str, Any]] = {}
        for index, request in enumerate(requests_list, start=1):
            vis = request["vis"]
            _job_update(
                job_id,
                completed=index - 1,
                current_vis=vis,
                message=f"Researching {vis} ({index} of {len(requests_list)})…",
            )
            first = _search_all(request["request"], page_size=max(12, candidates_per_vis * 2))
            combined = first
            if not (first.get("results") or []):
                fallback = _fallback_query(request["request"])
                if fallback and fallback.lower() != request["request"].strip().lower():
                    second = _search_all(fallback, page_size=max(12, candidates_per_vis * 2))
                    combined = _merge_search_results(first, second)
            raw_results[vis] = (combined.get("results") or [])[:30]
            for provider, details in (combined.get("providers") or {}).items():
                previous = provider_rollup.get(provider, {"status": "Available", "searches": 0, "errors": []})
                previous["searches"] += 1
                if details.get("status") != "Available":
                    previous["status"] = details.get("status") or "Unavailable"
                    if details.get("error") and details["error"] not in previous["errors"]:
                        previous["errors"].append(details["error"])
                provider_rollup[provider] = previous
            _job_update(
                job_id,
                completed=index,
                current_vis=vis,
                partial_counts={**{k: len(v) for k, v in raw_results.items()}},
            )

        final_results = _allocate_unique_recommendations(requests_list, raw_results, candidates_per_vis)
        found = sum(1 for item in final_results if item["status"] == "CANDIDATE_FOUND")
        _job_update(
            job_id,
            status="completed",
            completed=len(requests_list),
            current_vis=None,
            results=final_results,
            provider_summary=provider_rollup,
            coverage={"found": found, "total": len(requests_list), "unresolved": len(requests_list) - found},
            message=f"Research complete: {found} of {len(requests_list)} VIS requests have a unique recommended candidate.",
        )
    except Exception as exc:
        _job_update(job_id, status="failed", error=exc.__class__.__name__, message="Research job stopped unexpectedly. You can start it again.")


def _validate_public_https_url(url: str) -> str:
    parsed = urlsplit((url or "").strip())
    if parsed.scheme.lower() != "https" or not parsed.hostname:
        raise ValueError("Only public HTTPS image URLs are allowed.")
    if parsed.username or parsed.password:
        raise ValueError("URLs containing embedded credentials are not allowed.")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("Invalid URL port.") from exc
    if port not in (None, 443):
        raise ValueError("Only standard HTTPS destinations are allowed.")
    host = parsed.hostname.rstrip(".").lower()
    if host in {"localhost", "localhost.localdomain"} or host.endswith(".local"):
        raise ValueError("Local network destinations are not allowed.")
    try:
        direct_ip = ipaddress.ip_address(host)
        addresses = [direct_ip]
    except ValueError:
        try:
            records = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
            addresses = [ipaddress.ip_address(record[4][0]) for record in records]
        except OSError as exc:
            raise ValueError("Image host could not be resolved.") from exc
    if not addresses or any(not address.is_global for address in addresses):
        raise ValueError("Private or non-public network destinations are not allowed.")
    return urlunsplit(("https", parsed.netloc, parsed.path or "/", parsed.query, ""))


def _request_image_response(url: str) -> requests.Response:
    """Fetch once, with one bounded retry for transient network/5xx failures."""
    last_error = "Image download failed."
    for attempt in range(2):
        try:
            response = requests.get(
                url,
                headers={"User-Agent": USER_AGENT, "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8"},
                timeout=(10, 30),
                stream=True,
                allow_redirects=False,
            )
        except requests.RequestException as exc:
            last_error = f"Image download failed ({exc.__class__.__name__})."
            if attempt == 0:
                time.sleep(1.0)
                continue
            raise ValueError(last_error) from exc
        if response.status_code == 429:
            retry_after_raw = response.headers.get("Retry-After", "").strip()
            response.close()
            try:
                retry_after = int(retry_after_raw)
            except (TypeError, ValueError):
                retry_after = None
            if attempt == 0 and retry_after is not None and 0 < retry_after <= 5:
                time.sleep(retry_after)
                continue
            suffix = f" Retry-After: {retry_after_raw} seconds." if retry_after_raw else " Retry later or use another candidate."
            raise ValueError("Image server rate-limited the download (HTTP 429)." + suffix)
        if 500 <= response.status_code <= 599:
            response.close()
            if attempt == 0:
                time.sleep(1.0)
                continue
            raise ValueError(f"Image server returned HTTP {response.status_code} after one retry.")
        return response
    raise ValueError(last_error)


def safe_download(url: str) -> Dict[str, Any]:
    current_url = _validate_public_https_url(url)
    content = bytearray()
    response = None
    for redirect_count in range(MAX_REDIRECTS + 1):
        response = _request_image_response(current_url)
        if response.is_redirect or response.is_permanent_redirect:
            location = response.headers.get("Location")
            response.close()
            if not location or redirect_count >= MAX_REDIRECTS:
                raise ValueError("Image URL exceeded the allowed redirect limit.")
            current_url = _validate_public_https_url(urljoin(current_url, location))
            continue
        break

    if response is None:
        raise ValueError("Image server returned no response.")
    try:
        if not response.ok:
            raise ValueError(f"Image server returned HTTP {response.status_code}.")
        content_type = (response.headers.get("Content-Type") or "").lower()
        if any(blocked in content_type for blocked in ("text/html", "application/json", "text/plain", "application/xml")):
            raise ValueError(f"URL returned a webpage or text, not an image ({content_type}).")
        content_length = response.headers.get("Content-Length")
        if content_length:
            try:
                if int(content_length) > MAX_IMAGE_BYTES:
                    raise ValueError("Image exceeds the 25 MB limit.")
            except ValueError as exc:
                if "25 MB" in str(exc):
                    raise
        for chunk in response.iter_content(64 * 1024):
            if chunk:
                content.extend(chunk)
                if len(content) > MAX_IMAGE_BYTES:
                    raise ValueError("Image exceeds the 25 MB limit.")
    finally:
        response.close()

    if not content:
        raise ValueError("Image download was empty.")
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("error", Image.DecompressionBombWarning)
            Image.MAX_IMAGE_PIXELS = MAX_IMAGE_PIXELS
            image = Image.open(io.BytesIO(content))
            image.verify()
            image = Image.open(io.BytesIO(content))
            width, height = image.size
            image_format = (image.format or "").upper()
            if width < 1 or height < 1 or width * height > MAX_IMAGE_PIXELS:
                raise ValueError("Image dimensions exceed the safe processing limit.")
    except (UnidentifiedImageError, OSError, Image.DecompressionBombError, Image.DecompressionBombWarning) as exc:
        raise ValueError("Downloaded file is not a safe, valid image.") from exc
    extension = {"JPEG": "jpg", "PNG": "png", "WEBP": "webp", "GIF": "gif", "TIFF": "tif", "BMP": "bmp"}.get(image_format)
    if not extension:
        raise ValueError(f"Unsupported image format: {image_format or 'unknown'}.")
    return {
        "content": bytes(content),
        "extension": extension,
        "width": width,
        "height": height,
        "format": image_format,
        "final_url": current_url,
        "content_type": content_type,
    }


def perceptual_hash(content: bytes) -> str:
    """Compute a compact 64-bit pHash using Pillow and a small pure-Python DCT."""
    with Image.open(io.BytesIO(content)) as source:
        pixels = list(source.convert("L").resize((32, 32), Image.Resampling.LANCZOS).tobytes())
    n = 32
    low = 8
    cos_table = [
        [math.cos(((2 * x + 1) * u * math.pi) / (2 * n)) for x in range(n)]
        for u in range(low)
    ]
    coefficients = []
    for v in range(low):
        for u in range(low):
            total = 0.0
            cu = cos_table[u]
            cv = cos_table[v]
            for y in range(n):
                row_offset = y * n
                cy = cv[y]
                for x in range(n):
                    total += pixels[row_offset + x] * cu[x] * cy
            coefficients.append(total)
    median = statistics.median(coefficients[1:])
    bits = 0
    for value in coefficients[1:]:
        bits = (bits << 1) | (1 if value > median else 0)
    return f"{bits:016x}"


def _hash_distance(first: str, second: str) -> int:
    return (int(first, 16) ^ int(second, 16)).bit_count()


def _validate_zip_coverage(expected_vis: List[str], items: List[ZipItem]) -> List[Dict[str, Any]]:
    issues = []
    try:
        expected = [normalize_vis(x) for x in expected_vis]
    except ValueError as exc:
        return [{"type": "invalid_expected_vis", "message": str(exc)}]
    if len(set(expected)) != len(expected):
        issues.append({"type": "duplicate_expected_vis", "message": "The TXT contains duplicate VIS identifiers."})
    actual = [item.vis for item in items]
    try:
        actual = [normalize_vis(x) for x in actual]
    except ValueError as exc:
        return issues + [{"type": "invalid_item_vis", "message": str(exc)}]
    if len(actual) != len(set(actual)):
        issues.append({"type": "duplicate_vis_selection", "message": "Only one image may be assigned to each VIS."})
    missing = sorted(set(expected) - set(actual))
    extra = sorted(set(actual) - set(expected))
    if missing:
        issues.append({"type": "missing_vis", "vis": missing, "message": "Every VIS must have one selected image."})
    if extra:
        issues.append({"type": "unexpected_vis", "vis": extra, "message": "An image was assigned to a VIS not present in the TXT."})
    if len(items) != len(expected):
        issues.append({"type": "coverage_count", "message": f"Expected {len(expected)} images, received {len(items)}."})
    for item in items:
        if item.classification not in ALLOWED_CLASSIFICATIONS:
            issues.append({"type": "invalid_classification", "vis": item.vis, "message": "Unknown image classification."})
        if not _safe_web_url(item.source_page):
            issues.append({"type": "missing_source_page", "vis": item.vis, "message": "A valid original source-page URL is required for every image."})
    return issues


@app.get("/", response_class=HTMLResponse)
def home():
    return (BASE_DIR / "index.html").read_text(encoding="utf-8")


@app.get("/assets/app.js")
def app_js():
    return FileResponse(BASE_DIR / "app.js", media_type="application/javascript")


@app.get("/assets/style.css")
def app_css():
    return FileResponse(BASE_DIR / "style.css", media_type="text/css")


@app.get("/version")
def version():
    return {
        "version": APP_VERSION,
        "service": "VIS Image Studio",
        "features": [
            "three-source image search",
            "automatic all-VIS research",
            "unique candidate allocation",
            "exact and perceptual duplicate checks",
            "all-or-nothing complete ZIP",
            "source and verification manifest",
        ],
    }


@app.get("/healthz")
def healthz():
    return {"status": "ok", "version": APP_VERSION}


@app.get("/providers")
def providers():
    return {"providers": _provider_snapshot()}


@app.post("/parse")
def parse(body: ParseBody):
    return parse_vis(body.text)


@app.post("/upload-txt")
async def upload_txt(file: UploadFile = File(...)):
    if not (file.filename or "").lower().endswith(".txt"):
        raise HTTPException(400, "Please upload a .txt file.")
    raw = await file.read(MAX_TXT_BYTES + 1)
    if len(raw) > MAX_TXT_BYTES:
        raise HTTPException(413, "TXT file is too large (1 MB maximum).")
    text = raw.decode("utf-8-sig", errors="replace")
    return {"text": text, **parse_vis(text)}


@app.post("/search-images")
def search_images(body: SearchBody):
    result = _search_all(body.query, body.page_size)
    result["provider_status"] = _provider_snapshot()
    return result


@app.post("/research-jobs")
def create_research_job(body: ResearchBody, background_tasks: BackgroundTasks):
    request_rows = []
    seen = set()
    for item in body.requests:
        try:
            vis = normalize_vis(item.vis)
        except ValueError as exc:
            raise HTTPException(400, str(exc)) from exc
        if vis in seen:
            raise HTTPException(400, f"Duplicate VIS identifier: {vis}. Each VIS must appear once.")
        if len(item.request.strip()) < 2:
            raise HTTPException(400, f"{vis} has no usable image request.")
        seen.add(vis)
        request_rows.append({"vis": vis, "request": item.request.strip()})
    job_id = uuid.uuid4().hex
    job = {
        "job_id": job_id,
        "status": "queued",
        "created_unix": int(time.time()),
        "updated_unix": int(time.time()),
        "completed": 0,
        "total": len(request_rows),
        "current_vis": None,
        "results": [],
        "message": "Research job queued.",
    }
    with _JOBS_LOCK:
        if len(_JOBS) > 40:
            old_jobs = sorted(_JOBS.items(), key=lambda pair: pair[1].get("updated_unix", 0))[:10]
            for old_id, _ in old_jobs:
                _JOBS.pop(old_id, None)
        _JOBS[job_id] = job
    background_tasks.add_task(_run_research_job, job_id, request_rows, body.candidates_per_vis)
    return {"job_id": job_id, "status": "queued", "total": len(request_rows), "message": job["message"]}


@app.get("/research-jobs/{job_id}")
def get_research_job(job_id: str):
    with _JOBS_LOCK:
        job = _JOBS.get(job_id)
        if not job:
            raise HTTPException(404, "Research session was not found. It may have expired after a server restart.")
        return copy.deepcopy(job)


@app.post("/download-zip")
def download_zip(body: ZipBody):
    if len(body.items) > MAX_IMAGES_PER_ZIP:
        raise HTTPException(400, "Maximum 100 images per complete ZIP.")
    issues = _validate_zip_coverage(body.expected_vis, body.items)
    if issues:
        raise HTTPException(422, detail={"message": "The complete ZIP quality gate was not passed.", "issues": issues})

    temp_dir = tempfile.mkdtemp(prefix="vis-image-studio-")
    prepared = []
    download_issues = []
    seen_url_keys: Dict[str, str] = {}
    seen_sha: Dict[str, str] = {}
    seen_phash: List[tuple] = []
    total_image_bytes = 0

    try:
        for item in body.items:
            vis = normalize_vis(item.vis)
            identity = _candidate_identity(item.image_url)
            if identity in seen_url_keys:
                download_issues.append({
                    "type": "duplicate_url",
                    "vis": vis,
                    "also_assigned_to": seen_url_keys[identity],
                    "message": "This image URL has already been assigned to another VIS.",
                })
                continue
            seen_url_keys[identity] = vis
            try:
                downloaded = safe_download(item.image_url)
                content = downloaded["content"]
                sha = hashlib.sha256(content).hexdigest()
                if sha in seen_sha:
                    download_issues.append({
                        "type": "exact_duplicate",
                        "vis": vis,
                        "also_assigned_to": seen_sha[sha],
                        "message": "The downloaded file is identical to an image already assigned to another VIS.",
                    })
                    continue
                phash = perceptual_hash(content)
                near_match = None
                for previous_vis, previous_hash in seen_phash:
                    if _hash_distance(phash, previous_hash) <= PHASH_DUPLICATE_THRESHOLD:
                        near_match = previous_vis
                        break
                if near_match:
                    download_issues.append({
                        "type": "visual_duplicate",
                        "vis": vis,
                        "also_assigned_to": near_match,
                        "message": "This image is visually too similar to an image already assigned to another VIS.",
                    })
                    continue
                if total_image_bytes + len(content) > MAX_TOTAL_ZIP_BYTES:
                    download_issues.append({
                        "type": "zip_size_limit",
                        "vis": vis,
                        "message": "The complete image package would exceed the 500 MB safety limit. Use smaller source files or split the project.",
                    })
                    continue

                filename = f"{vis}.{downloaded['extension']}"
                image_path = os.path.join(temp_dir, filename)
                with open(image_path, "wb") as image_file:
                    image_file.write(content)
                total_image_bytes += len(content)
                seen_sha[sha] = vis
                seen_phash.append((vis, phash))
                prepared.append({
                    "vis": vis,
                    "temp_path": image_path,
                    "extension": downloaded["extension"],
                    "width": downloaded["width"],
                    "height": downloaded["height"],
                    "format": downloaded["format"],
                    "bytes": len(content),
                    "sha256": sha,
                    "perceptual_hash": phash,
                    "final_url": downloaded["final_url"],
                    "submitted_url": item.image_url,
                    "content_type": downloaded["content_type"],
                    "source_page": item.source_page,
                    "title": item.title,
                    "creator": item.creator,
                    "license": item.license,
                    "license_url": item.license_url,
                    "provider": item.provider,
                    "classification": item.classification,
                    "identity_verified_by_human": item.classification == "Authentic image — identity verified by human",
                })
                del content
            except Exception as exc:
                download_issues.append({
                    "type": "download_failed",
                    "vis": vis,
                    "message": str(exc)[:300],
                    "image_url": item.image_url,
                    "source_page": item.source_page,
                })

        if download_issues or len(prepared) != len(body.expected_vis):
            raise HTTPException(
                422,
                detail={
                    "message": "No ZIP was created. Every VIS needs one valid, unique image. Fix the listed VIS requests and try again.",
                    "issues": download_issues,
                    "verified_count": len(prepared),
                    "expected_count": len(body.expected_vis),
                    "downloaded_image_bytes": total_image_bytes,
                },
            )

        prepared.sort(key=lambda item: int(item["vis"].split("-")[1]))
        created = int(time.time())
        manifest_items = []
        zip_path = os.path.join(temp_dir, "VIS_Image_Studio_2.0.0_complete.zip")
        with zipfile.ZipFile(zip_path, "w") as archive:
            for item in prepared:
                filename = f"{item['vis']}.{item['extension']}"
                archive.write(item["temp_path"], filename, compress_type=zipfile.ZIP_STORED)
                manifest_items.append({
                    "vis": item["vis"],
                    "status": "DOWNLOADED_AND_FILE_VERIFIED",
                    "file": filename,
                    "format": item["format"],
                    "dimensions": f"{item['width']}x{item['height']}",
                    "bytes": item["bytes"],
                    "sha256": item["sha256"],
                    "perceptual_hash": item["perceptual_hash"],
                    "image_url": item["final_url"],
                    "submitted_image_url": item["submitted_url"],
                    "source_page": item["source_page"],
                    "title": item["title"],
                    "creator": item["creator"],
                    "license": item["license"],
                    "license_url": item["license_url"],
                    "provider": item["provider"],
                    "classification": item["classification"],
                    "identity_verified_by_human": item["identity_verified_by_human"],
                    "file_integrity_checked": True,
                    "note": "File validity is checked automatically. Identity and documentary meaning are not verified by AI.",
                })
            manifest = {
                "application": "VIS Image Studio",
                "app_version": APP_VERSION,
                "created_unix": created,
                "complete_coverage": True,
                "expected_vis_count": len(body.expected_vis),
                "downloaded_image_count": len(prepared),
                "unique_images": True,
                "duplicate_images_detected": 0,
                "perceptual_duplicate_hamming_threshold": PHASH_DUPLICATE_THRESHOLD,
                "image_bytes_preserved": True,
                "total_image_bytes": total_image_bytes,
                "identity_verification": "Human review only; the application does not identify people from appearance.",
                "items": manifest_items,
            }
            archive.writestr("manifest.json", json.dumps(manifest, indent=2, ensure_ascii=False), compress_type=zipfile.ZIP_DEFLATED)
            quality_report = {
                "quality_gate": "PASSED",
                "coverage": f"{len(prepared)}/{len(body.expected_vis)}",
                "one_image_per_vis": True,
                "duplicate_images": 0,
                "perceptual_duplicate_hamming_threshold": PHASH_DUPLICATE_THRESHOLD,
                "invalid_image_files": 0,
                "missing_vis": [],
                "total_image_bytes": total_image_bytes,
                "notes": [
                    "Every expected VIS has exactly one downloaded image.",
                    "Exact SHA-256 and perceptual duplicate checks passed.",
                    "Original downloaded image bytes were preserved; images were not resized or recompressed.",
                    "Authenticity and relevance still require human documentary review.",
                ],
            }
            archive.writestr("quality_report.json", json.dumps(quality_report, indent=2), compress_type=zipfile.ZIP_DEFLATED)
            archive.writestr(
                "README.txt",
                "VIS Image Studio 2.0 complete image package\n\n"
                "Every expected VIS has one unique downloaded image.\n"
                "See manifest.json for image URLs, original source pages, attribution and file checks.\n"
                "See quality_report.json for the final quality gate.\n\n"
                "Important: a valid image file is not proof of identity or documentary relevance.\n"
                "Only classify a photograph as the missing person after independent human verification.\n",
                compress_type=zipfile.ZIP_DEFLATED,
            )

        zip_file = open(zip_path, "rb")

        def cleanup_package() -> None:
            try:
                zip_file.close()
            finally:
                shutil.rmtree(temp_dir, ignore_errors=True)

        return StreamingResponse(
            zip_file,
            media_type="application/zip",
            headers={
                "Content-Disposition": 'attachment; filename="VIS_Image_Studio_2.0.0_complete.zip"',
                "X-VIS-Complete": "true",
            },
            background=BackgroundTask(cleanup_package),
        )
    except HTTPException:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise
    except Exception as exc:
        shutil.rmtree(temp_dir, ignore_errors=True)
        raise HTTPException(500, f"ZIP creation failed safely ({exc.__class__.__name__}).") from exc
