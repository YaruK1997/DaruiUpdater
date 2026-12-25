"""CompositeSearchProvider merging IG funnel and concurrent Wiki/Bangumi search (FR-05)."""

from __future__ import annotations

import asyncio
import logging

from darui.providers.base import (
    MAX_QUERY_LENGTH,
    SearchItem,
    SearchResponse,
    SearchScope,
    dedupe_and_sort_items,
    normalize_search_query,
)
from darui.providers.external_wiki import ExternalWikiProvider
from darui.providers.ig_funnel import IgFunnelProvider
from darui.storage.known_handles import KnownHandlesStore

logger = logging.getLogger(__name__)


class CompositeSearchProvider:
    """Unified ``SearchProvider`` dispatching IG funnel or concurrent local+external search."""

    def __init__(
        self,
        *,
        memory_store: KnownHandlesStore | None = None,
        ig_funnel: IgFunnelProvider | None = None,
        external_wiki: ExternalWikiProvider | None = None,
        max_query_length: int = MAX_QUERY_LENGTH,
    ) -> None:
        self._memory = memory_store or KnownHandlesStore()
        self._ig_funnel = ig_funnel or IgFunnelProvider(self._memory)
        self._external_wiki = external_wiki or ExternalWikiProvider()
        self._max_query_length = int(max_query_length)

    async def _search_local_history(self, query: str, scope: SearchScope) -> list[SearchItem]:
        return self._memory.search(query, scope)

    async def search(
        self,
        query: str,
        scope: SearchScope,
        *,
        expand_remote: bool = False,
    ) -> SearchResponse:
        """Search across unified sources with empty-query short-circuit and truncation (EC-22, EC-23)."""
        normalized, warnings = normalize_search_query(
            query,
            max_length=self._max_query_length,
        )
        if not normalized:
            return SearchResponse(status="ok", items=[], warnings=[], degraded_sources=[])

        if scope == "ig_handle":
            response = await self._ig_funnel.search(
                normalized,
                scope="ig_handle",
                expand_remote=expand_remote,
            )
            merged_warnings = list(warnings)
            for warn in response.warnings:
                if warn not in merged_warnings:
                    merged_warnings.append(warn)
            return SearchResponse(
                status=response.status,
                items=dedupe_and_sort_items(response.items),
                warnings=merged_warnings,
                degraded_sources=list(response.degraded_sources),
                screenshot_path=response.screenshot_path,
            )

        local_outcome, ext_outcome = await asyncio.gather(
            self._search_local_history(normalized, scope),
            self._external_wiki.search(normalized, scope, expand_remote=expand_remote),
            return_exceptions=True,
        )

        items: list[SearchItem] = []
        merged_warnings = list(warnings)
        degraded_sources: list[str] = []

        if isinstance(local_outcome, asyncio.CancelledError):
            raise local_outcome
        if isinstance(local_outcome, BaseException):
            logger.warning("Local history search failed: %s", local_outcome.__class__.__name__)
            degraded_sources.append("local_memory")
        else:
            items.extend(local_outcome)

        if isinstance(ext_outcome, asyncio.CancelledError):
            raise ext_outcome
        if isinstance(ext_outcome, BaseException):
            logger.warning("External wiki search failed: %s", ext_outcome.__class__.__name__)
            for src in ("bangumi", "wiki", "moegirl"):
                if src not in degraded_sources:
                    degraded_sources.append(src)
        else:
            items.extend(ext_outcome.items)
            for warn in ext_outcome.warnings:
                if warn not in merged_warnings:
                    merged_warnings.append(warn)
            for src in ext_outcome.degraded_sources:
                if src not in degraded_sources:
                    degraded_sources.append(src)

        return SearchResponse(
            status="ok",
            items=dedupe_and_sort_items(items),
            warnings=merged_warnings,
            degraded_sources=degraded_sources,
            screenshot_path=None,
        )
