"""External Bangumi, Wikipedia, and Moegirl asynchronous search provider (FR-05, AC-19, AC-20)."""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any
from urllib.parse import quote

import httpx

from darui.core.guards import DomainGuard
from darui.core.schemas import DaruiError
from darui.providers.base import (
    DEFAULT_CACHE_TTL_SECONDS,
    SearchItem,
    SearchResponse,
    SearchScope,
    SearchSource,
    build_cache_key,
    dedupe_and_sort_items,
    format_search_label,
    normalize_search_query,
    read_search_cache,
    wratio_score,
    write_search_cache,
)

logger = logging.getLogger(__name__)

USER_AGENT = "DaruiUpdater/0.1 (local-personal-tool)"
DEFAULT_EXTERNAL_TIMEOUT_MS = 5000
MAX_EXTERNAL_RESULTS = 10


def _parse_bangumi_subjects(query: str, payload: Any) -> list[SearchItem]:
    if not isinstance(payload, dict):
        raise ValueError("Bangumi subject payload must be a dict")
    raw_list = payload.get("list")
    if not isinstance(raw_list, list):
        raise ValueError("Bangumi subject payload missing 'list'")
    items: list[SearchItem] = []
    for entry in raw_list[:MAX_EXTERNAL_RESULTS]:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        name_cn = str(entry.get("name_cn") or "").strip()
        title = name_cn or name
        if not title:
            continue
        display = f"{name_cn} ({name})" if name_cn and name and name_cn != name else title
        score = max(
            wratio_score(query, name_cn) if name_cn else 0.0,
            wratio_score(query, name) if name else 0.0,
        )
        items.append(
            SearchItem(
                value=title,
                label=format_search_label("bangumi", display),
                source="bangumi",
                score=score,
                needs_confirm=True,
                meta={"id": entry.get("id"), "name": name, "name_cn": name_cn},
            )
        )
    return items


def _parse_bangumi_characters(query: str, payload: Any) -> list[SearchItem]:
    if not isinstance(payload, dict):
        raise ValueError("Bangumi character payload must be a dict")
    raw_data = payload.get("data")
    if not isinstance(raw_data, list):
        raise ValueError("Bangumi character payload missing 'data'")
    items: list[SearchItem] = []
    for entry in raw_data[:MAX_EXTERNAL_RESULTS]:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        score = wratio_score(query, name)
        items.append(
            SearchItem(
                value=name,
                label=format_search_label("bangumi", name),
                source="bangumi",
                score=score,
                needs_confirm=True,
                meta={"id": entry.get("id"), "name": name},
            )
        )
    return items


def _parse_opensearch(
    query: str,
    source: SearchSource,
    payload: Any,
) -> list[SearchItem]:
    if not isinstance(payload, list) or len(payload) < 2 or not isinstance(payload[1], list):
        raise ValueError(f"{source} opensearch payload invalid")
    titles = payload[1]
    descriptions = payload[2] if len(payload) > 2 and isinstance(payload[2], list) else []
    urls = payload[3] if len(payload) > 3 and isinstance(payload[3], list) else []

    items: list[SearchItem] = []
    for idx, raw_title in enumerate(titles[:MAX_EXTERNAL_RESULTS]):
        if not isinstance(raw_title, str):
            continue
        title = raw_title.strip()
        if not title:
            continue
        meta: dict[str, Any] = {}
        if idx < len(descriptions) and isinstance(descriptions[idx], str):
            meta["description"] = descriptions[idx]
        if idx < len(urls) and isinstance(urls[idx], str):
            meta["url"] = urls[idx]
        items.append(
            SearchItem(
                value=title,
                label=format_search_label(source, title),
                source=source,
                score=wratio_score(query, title),
                needs_confirm=True,
                meta=meta,
            )
        )
    return items


class ExternalWikiProvider:
    """Concurrent fail-soft provider for Bangumi, Wikipedia, and Moegirl (no retry, 5s timeout)."""

    def __init__(
        self,
        *,
        db_path: Path | str | None = None,
        timeout_ms: int = DEFAULT_EXTERNAL_TIMEOUT_MS,
        cache_ttl_seconds: int = DEFAULT_CACHE_TTL_SECONDS,
        http_client: httpx.AsyncClient | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        domain_guard: DomainGuard | None = None,
        dry_run: bool = False,
    ) -> None:
        self._db_path = db_path
        self._timeout_sec = max(0.05, timeout_ms / 1000.0)
        self._cache_ttl_seconds = int(cache_ttl_seconds)
        self._http_client = http_client
        self._transport = transport
        self._domain_guard = domain_guard or DomainGuard()
        self._dry_run = dry_run

    async def search(
        self,
        query: str,
        scope: SearchScope,
        *,
        expand_remote: bool = False,
    ) -> SearchResponse:
        normalized, warnings = normalize_search_query(query)
        if not normalized:
            return SearchResponse(status="ok", items=[], warnings=warnings)
        if scope == "ig_handle":
            return SearchResponse(status="ok", items=[], warnings=warnings)

        if self._http_client is not None:
            return await self._search_all(normalized, scope, self._http_client, warnings)

        async with httpx.AsyncClient(
            timeout=self._timeout_sec,
            transport=self._transport,
        ) as client:
            return await self._search_all(normalized, scope, client, warnings)

    async def _search_all(
        self,
        query: str,
        scope: SearchScope,
        client: httpx.AsyncClient,
        warnings: list[str],
    ) -> SearchResponse:
        results = await asyncio.gather(
            self._query_bangumi(client, query, scope),
            self._query_opensearch(
                client,
                query,
                scope,
                source="wiki",
                url=(
                    "https://zh.wikipedia.org/w/api.php"
                    f"?action=opensearch&search={quote(query, safe='')}"
                    f"&limit={MAX_EXTERNAL_RESULTS}&format=json"
                ),
            ),
            self._query_opensearch(
                client,
                query,
                scope,
                source="moegirl",
                url=(
                    "https://zh.moegirl.org.cn/api.php"
                    f"?action=opensearch&search={quote(query, safe='')}"
                    f"&limit={MAX_EXTERNAL_RESULTS}&format=json"
                ),
            ),
            return_exceptions=True,
        )

        items: list[SearchItem] = []
        degraded_sources: list[str] = []
        source_names = ("bangumi", "wiki", "moegirl")

        for source_name, outcome in zip(source_names, results):
            if isinstance(outcome, asyncio.CancelledError):
                raise outcome
            if isinstance(outcome, BaseException):
                logger.warning("External search %s raised %s", source_name, outcome.__class__.__name__)
                degraded_sources.append(source_name)
                continue
            src_items, failed = outcome
            items.extend(src_items)
            if failed:
                degraded_sources.append(source_name)

        return SearchResponse(
            status="ok",
            items=dedupe_and_sort_items(items),
            warnings=warnings,
            degraded_sources=degraded_sources,
        )

    async def _query_bangumi(
        self,
        client: httpx.AsyncClient,
        query: str,
        scope: SearchScope,
    ) -> tuple[list[SearchItem], bool]:
        cache_key = build_cache_key(scope, "bangumi", query)
        cached = read_search_cache(self._db_path, cache_key)
        if cached is not None:
            return (cached, False)

        headers = {"User-Agent": USER_AGENT}
        try:
            if scope == "work":
                url = (
                    f"https://api.bgm.tv/search/subject/{quote(query, safe='')}"
                    f"?type=2&responseGroup=small&max_results={MAX_EXTERNAL_RESULTS}"
                )
                checked_url = self._domain_guard.check(url, dry_run=self._dry_run)
                response = await client.get(
                    checked_url, headers=headers, timeout=self._timeout_sec
                )
            else:
                url = "https://api.bgm.tv/v0/search/characters"
                checked_url = self._domain_guard.check(url, dry_run=self._dry_run)
                response = await client.post(
                    checked_url,
                    headers=headers,
                    json={"keyword": query, "limit": MAX_EXTERNAL_RESULTS},
                    timeout=self._timeout_sec,
                )
            if response.status_code >= 400:
                return ([], True)
            payload = response.json()
            items = (
                _parse_bangumi_subjects(query, payload)
                if scope == "work"
                else _parse_bangumi_characters(query, payload)
            )
        except asyncio.CancelledError:
            raise
        except (httpx.HTTPError, DaruiError, ValueError, TypeError) as exc:
            logger.warning("Bangumi search failed: %s", exc.__class__.__name__)
            return ([], True)

        write_search_cache(
            self._db_path,
            cache_key,
            "bangumi",
            items,
            ttl_seconds=self._cache_ttl_seconds,
        )
        return (items, False)

    async def _query_opensearch(
        self,
        client: httpx.AsyncClient,
        query: str,
        scope: SearchScope,
        *,
        source: SearchSource,
        url: str,
    ) -> tuple[list[SearchItem], bool]:
        cache_key = build_cache_key(scope, source, query)
        cached = read_search_cache(self._db_path, cache_key)
        if cached is not None:
            return (cached, False)

        try:
            checked_url = self._domain_guard.check(url, dry_run=self._dry_run)
            response = await client.get(
                checked_url,
                headers={"User-Agent": USER_AGENT},
                timeout=self._timeout_sec,
            )
            if response.status_code >= 400:
                return ([], True)
            payload = response.json()
            items = _parse_opensearch(query, source, payload)
        except asyncio.CancelledError:
            raise
        except (httpx.HTTPError, DaruiError, ValueError, TypeError) as exc:
            logger.warning("%s search failed: %s", source, exc.__class__.__name__)
            return ([], True)

        write_search_cache(
            self._db_path,
            cache_key,
            source,
            items,
            ttl_seconds=self._cache_ttl_seconds,
        )
        return (items, False)
