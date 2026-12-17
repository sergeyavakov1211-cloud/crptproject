"""Discovery + caching of Next.js Server Action IDs published by the rewards site.

The rewards site (`rewards.canopynetwork.org` and the testnet equivalent) is a
Next.js app where every server action is identified by a 40-50 hex hash baked
into the JS bundle at build time. Whenever the site is redeployed those hashes
rotate and any hard-coded value used by this bot starts returning HTTP 404 with
body "Server action not found.".

This module:

* Stores a per-process cache keyed by `rewards_base_url`. The cache has two
  layers: `discovered` (live values scraped from the bundle, considered fresh)
  and `fallback` (last-known-good values committed into the codebase, used only
  when the live scrape fails).
* Lazily scans the rewards homepage and its `/_next/static/chunks/*.js` files to
  extract the current `createServerReference("<id>", ..., "<name>")` mappings.
* Provides `resolve_action_id(name, ...)` that returns the freshest known id,
  scraping the bundle on demand and falling back to a caller-supplied default
  only when discovery yielded nothing.
* Exposes `invalidate_action_id(...)` which **only** drops the `discovered`
  layer, so a follow-up call forces a fresh scrape rather than re-using the
  stale fallback.

Other modules should call `resolve_action_id` instead of hard-coding a hash, and
on a 404 they should call `invalidate_action_id` then `force_refresh_action_id`
to guarantee a live re-scan and retry. That way a future redeploy auto-recovers
without code changes.
"""
from __future__ import annotations

import asyncio
import re
from typing import Any
from urllib.parse import urljoin

from utils.http import HttpClient


SERVER_REFERENCE_ID_NAME_RE = re.compile(
    r'createServerReference\)?\("([0-9a-f]{40,50})",[^)]{0,320}?"([A-Za-z0-9_]+)"\)',
    re.IGNORECASE,
)
SCRIPT_SRC_RE = re.compile(
    r"<script[^>]+src=[\"']([^\"']+\.js[^\"']*)[\"']",
    re.IGNORECASE,
)


# `_DISCOVERED[base_url][name] = action_id` (fresh, scraped from the live bundle)
_DISCOVERED: dict[str, dict[str, str]] = {}
# `_FALLBACKS[base_url][name] = action_id` (last-known-good hard-coded defaults)
_FALLBACKS: dict[str, dict[str, str]] = {}
_LOCKS: dict[str, asyncio.Lock] = {}


def _normalize_base_url(rewards_base_url: str) -> str:
    return str(rewards_base_url or "").strip().rstrip("/")


def _get_lock(base_url: str) -> asyncio.Lock:
    lock = _LOCKS.get(base_url)
    if lock is None:
        lock = asyncio.Lock()
        _LOCKS[base_url] = lock
    return lock


def get_cached_action_ids(rewards_base_url: str) -> dict[str, str]:
    """Return a `name -> action_id` view, with discovered values winning over fallbacks."""
    base_url = _normalize_base_url(rewards_base_url)
    merged = dict(_FALLBACKS.get(base_url, {}))
    merged.update(_DISCOVERED.get(base_url, {}))
    return merged


def prime_action_ids(rewards_base_url: str, mapping: dict[str, str]) -> None:
    """Register last-known-good fallbacks. Discovered values always take priority."""
    base_url = _normalize_base_url(rewards_base_url)
    bucket = _FALLBACKS.setdefault(base_url, {})
    for name, action_id in mapping.items():
        normalized_name = str(name or "").strip()
        normalized_id = str(action_id or "").strip().lower()
        if not normalized_name or not normalized_id:
            continue
        bucket[normalized_name] = normalized_id


def invalidate_action_id(rewards_base_url: str, name: str | None = None) -> None:
    """Drop *discovered* entries so the next `resolve_action_id` re-scrapes them.

    Hard-coded fallbacks are kept so we still have something to fall back on if
    a follow-up scrape fails (e.g. transient network error).
    """
    base_url = _normalize_base_url(rewards_base_url)
    bucket = _DISCOVERED.get(base_url)
    if not bucket:
        return
    if name is None:
        bucket.clear()
        return
    bucket.pop(str(name).strip(), None)


async def _fetch_bundle_action_ids(
    *,
    http: HttpClient,
    rewards_base_url: str,
    referer_url: str,
    max_chunks: int = 60,
    name_filter: set[str] | None = None,
) -> dict[str, str]:
    """Scrape the live rewards bundle and return all `name -> id` mappings."""
    base_url = _normalize_base_url(rewards_base_url)
    if not base_url:
        return {}

    referer = str(referer_url or "").strip() or f"{base_url}/"

    try:
        index_response = await http.request(
            "GET",
            f"{base_url}/",
            headers=http.build_headers(
                accept="text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                referer=referer,
            ),
            expected_statuses=(200,),
        )
    except Exception:  # noqa: BLE001 - discovery is best-effort
        return {}

    html_text = str(index_response.text or "")
    discovered: dict[str, str] = {}
    matches = SERVER_REFERENCE_ID_NAME_RE.findall(html_text)
    for action_id, action_name in matches:
        normalized_name = str(action_name).strip()
        normalized_id = str(action_id).strip().lower()
        if not normalized_name or not normalized_id:
            continue
        if name_filter is not None and normalized_name not in name_filter:
            continue
        discovered.setdefault(normalized_name, normalized_id)

    script_urls: list[str] = []
    seen_urls: set[str] = set()
    for src in SCRIPT_SRC_RE.findall(html_text):
        script_url = urljoin(f"{base_url}/", src)
        if "/_next/static/chunks/" not in script_url:
            continue
        if script_url in seen_urls:
            continue
        seen_urls.add(script_url)
        script_urls.append(script_url)

    for script_url in script_urls[:max_chunks]:
        if name_filter is not None and name_filter.issubset(discovered.keys()):
            break
        try:
            js_response = await http.request(
                "GET",
                script_url,
                headers=http.build_headers(
                    accept="*/*",
                    referer=f"{base_url}/",
                ),
                expected_statuses=(200,),
            )
        except Exception:  # noqa: BLE001
            continue
        for action_id, action_name in SERVER_REFERENCE_ID_NAME_RE.findall(str(js_response.text or "")):
            normalized_name = str(action_name).strip()
            normalized_id = str(action_id).strip().lower()
            if not normalized_name or not normalized_id:
                continue
            if name_filter is not None and normalized_name not in name_filter:
                continue
            discovered.setdefault(normalized_name, normalized_id)

    return discovered


async def refresh_action_ids(
    *,
    http: HttpClient,
    rewards_base_url: str,
    referer_url: str,
    name_filter: set[str] | None = None,
) -> dict[str, str]:
    """Force a re-scan of the rewards bundle and update the *discovered* layer."""
    base_url = _normalize_base_url(rewards_base_url)
    if not base_url:
        return {}

    discovered = await _fetch_bundle_action_ids(
        http=http,
        rewards_base_url=base_url,
        referer_url=referer_url,
        name_filter=name_filter,
    )
    if not discovered:
        return get_cached_action_ids(base_url)

    bucket = _DISCOVERED.setdefault(base_url, {})
    for name, action_id in discovered.items():
        bucket[name] = action_id
    return get_cached_action_ids(base_url)


async def resolve_action_id(
    *,
    name: str,
    http: HttpClient,
    rewards_base_url: str,
    referer_url: str,
    fallback: str | None = None,
    force_refresh: bool = False,
) -> str:
    """Return the freshest action id for `name`.

    Lookup order:
      1. cached *discovered* value (skipped when `force_refresh=True`)
      2. live bundle scrape (under a per-base-url lock)
      3. cached *fallback* value
      4. caller-supplied `fallback`
      5. `LookupError`
    """
    normalized_name = str(name or "").strip()
    if not normalized_name:
        raise ValueError("resolve_action_id requires a non-empty name.")

    base_url = _normalize_base_url(rewards_base_url)
    fallback_id = str(fallback or "").strip().lower()
    if fallback_id:
        prime_action_ids(base_url, {normalized_name: fallback_id})

    if not force_refresh:
        discovered = _DISCOVERED.get(base_url, {}).get(normalized_name)
        if discovered:
            return discovered

    lock = _get_lock(base_url)
    async with lock:
        if not force_refresh:
            discovered = _DISCOVERED.get(base_url, {}).get(normalized_name)
            if discovered:
                return discovered
        await refresh_action_ids(
            http=http,
            rewards_base_url=base_url,
            referer_url=referer_url,
            name_filter={normalized_name},
        )
        discovered = _DISCOVERED.get(base_url, {}).get(normalized_name)
        if discovered:
            return discovered

    fallback_cached = _FALLBACKS.get(base_url, {}).get(normalized_name)
    if fallback_cached:
        return fallback_cached
    if fallback_id:
        return fallback_id
    raise LookupError(
        f"Could not resolve rewards server action id for name={normalized_name!r}."
    )


def is_server_action_not_found_error(error: Any) -> bool:
    """Return True when an exception/text indicates a stale next-action header."""
    text = str(getattr(error, "args", [""])[0] if hasattr(error, "args") else error or "")
    if not text:
        text = str(error or "")
    lowered = text.lower()
    if "server action not found" in lowered:
        return True
    if "status 404" in lowered and "server action" in lowered:
        return True
    if "failed to find server action" in lowered:
        return True
    return False
