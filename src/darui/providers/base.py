"""Shared search provider types, Protocol, scoring, and SQLite search_cache helpers (FR-05, §4.7)."""

from __future__ import annotations

import datetime as dt
import json
import math
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

from rapidfuzz import fuzz

from darui.storage.db import connect_db, format_utc, init_db, parse_utc, transaction

SearchScope = Literal["ig_handle", "work", "character"]
SearchSource = Literal[
    "local_memory",
    "official_api",
    "cdp_xhr",
    "cdp_dom",
    "bangumi",
    "wiki",
    "moegirl",
]
SearchStatus = Literal["ok", "auth_required", "error"]

SOURCE_TAGS: dict[SearchSource, str] = {
    "local_memory": "歷史",
    "official_api": "API",
    "cdp_xhr": "IG-XHR",
    "cdp_dom": "IG-DOM",
    "bangumi": "Bangumi",
    "wiki": "Wiki",
    "moegirl": "Moegirl",
}

_SOURCE_PRIORITY: dict[SearchSource, int] = {
    "local_memory": 0,
    "official_api": 1,
    "cdp_xhr": 2,
    "cdp_dom": 3,
    "bangumi": 4,
    "wiki": 5,
    "moegirl": 6,
}

MAX_QUERY_LENGTH = 100
DEFAULT_CACHE_TTL_SECONDS = 900


def clamp_score(score: float) -> float:
    """Clamp a score to ``[0.0, 1.0]`` (non-finite values become ``0.0``)."""
    if not isinstance(score, (int, float)) or isinstance(score, bool):
        return 0.0
    value = float(score)
    if not math.isfinite(value):
        return 0.0
    if value < 0.0:
        return 0.0
    if value > 1.0:
        return 1.0
    return value


def wratio_score(query: str, candidate: str) -> float:
    """Return normalized RapidFuzz ``WRatio / 100.0`` score in ``[0.0, 1.0]``."""
    q = query.strip().lower()
    c = candidate.strip().lower()
    if not q or not c:
        return 0.0
    return clamp_score(float(fuzz.WRatio(q, c)) / 100.0)


def format_search_label(source: SearchSource, display_text: str) -> str:
    """Format ``SearchItem.label`` as ``[source_tag] display_text`` per FR-05."""
    tag = SOURCE_TAGS[source]
    return f"[{tag}] {display_text}"


def normalize_search_query(
    query: str,
    *,
    max_length: int = MAX_QUERY_LENGTH,
) -> tuple[str, list[str]]:
    """Strip and enforce max query length (EC-22, EC-23)."""
    cleaned = query.strip() if isinstance(query, str) else ""
    if not cleaned:
        return ("", [])
    if len(cleaned) > max_length:
        return (cleaned[:max_length], ["QUERY_TRUNCATED"])
    return (cleaned, [])


@dataclass(frozen=True)
class SearchItem:
    """Normalized search candidate shared across all providers (§4.7)."""

    value: str
    label: str
    source: SearchSource
    score: float
    needs_confirm: bool = True
    meta: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "score", clamp_score(self.score))

    def to_cache_dict(self) -> dict[str, Any]:
        return {
            "value": self.value,
            "label": self.label,
            "source": self.source,
            "score": self.score,
            "needs_confirm": self.needs_confirm,
            "meta": self.meta,
        }

    @classmethod
    def from_cache_dict(cls, data: dict[str, Any]) -> SearchItem:
        return cls(
            value=str(data["value"]),
            label=str(data["label"]),
            source=data["source"],
            score=float(data["score"]),
            needs_confirm=bool(data.get("needs_confirm", True)),
            meta=dict(data.get("meta") or {}),
        )


@dataclass
class SearchResponse:
    """Unified search response envelope returned by all providers (§4.7)."""

    status: SearchStatus = "ok"
    items: list[SearchItem] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    degraded_sources: list[str] = field(default_factory=list)
    screenshot_path: Path | None = None


@runtime_checkable
class SearchProvider(Protocol):
    """Unified asynchronous search provider Protocol (FR-05)."""

    async def search(
        self,
        query: str,
        scope: SearchScope,
        *,
        expand_remote: bool = False,
    ) -> SearchResponse:
        """Execute a search for ``query`` in ``scope``."""
        ...


def dedupe_and_sort_items(items: Sequence[SearchItem]) -> list[SearchItem]:
    """Deduplicate by ``(source, value.lower())`` keeping highest score, then sort descending."""
    best_by_key: dict[tuple[SearchSource, str], SearchItem] = {}
    for item in items:
        key = (item.source, item.value.strip().lower())
        existing = best_by_key.get(key)
        if existing is None or item.score > existing.score:
            best_by_key[key] = item
    return sorted(
        best_by_key.values(),
        key=lambda item: (
            -item.score,
            _SOURCE_PRIORITY.get(item.source, 99),
            item.value.lower(),
        ),
    )


def build_cache_key(scope: SearchScope, source: str, query: str) -> str:
    """Build SQLite ``search_cache`` key per FR-05: ``{scope}:{source}:{query.strip().lower()}``."""
    return f"{scope}:{source}:{query.strip().lower()}"


def read_search_cache(
    db_path: Path | str | None,
    cache_key: str,
    *,
    now: dt.datetime | None = None,
) -> list[SearchItem] | None:
    """Read non-expired ``SearchItem`` list from SQLite ``search_cache``."""
    if db_path is None:
        return None
    path = Path(db_path)
    if not path.exists():
        return None
    current_utc = dt.datetime.now(dt.timezone.utc) if now is None else now
    if current_utc.tzinfo is None:
        current_utc = current_utc.replace(tzinfo=dt.timezone.utc)
    else:
        current_utc = current_utc.astimezone(dt.timezone.utc)

    conn: sqlite3.Connection | None = None
    try:
        conn = connect_db(path)
        row = conn.execute(
            "SELECT results_json, expires_at_utc FROM search_cache WHERE cache_key = ?",
            (cache_key,),
        ).fetchone()
    except sqlite3.Error:
        return None
    finally:
        if conn is not None:
            conn.close()

    if row is None:
        return None
    try:
        expires_at = parse_utc(str(row["expires_at_utc"]))
        if expires_at <= current_utc:
            return None
        payload = json.loads(str(row["results_json"]))
        if not isinstance(payload, list):
            return None
        return [SearchItem.from_cache_dict(entry) for entry in payload]
    except (ValueError, KeyError, TypeError, json.JSONDecodeError):
        return None


def write_search_cache(
    db_path: Path | str | None,
    cache_key: str,
    source: str,
    items: Sequence[SearchItem],
    *,
    ttl_seconds: int = DEFAULT_CACHE_TTL_SECONDS,
    now: dt.datetime | None = None,
) -> None:
    """Persist search results into SQLite ``search_cache`` with TTL (default 900s)."""
    if db_path is None:
        return
    path = Path(db_path)
    if not path.exists():
        init_db(path, now=now)
    current_utc = dt.datetime.now(dt.timezone.utc) if now is None else now
    if current_utc.tzinfo is None:
        current_utc = current_utc.replace(tzinfo=dt.timezone.utc)
    else:
        current_utc = current_utc.astimezone(dt.timezone.utc)
    expires_at = format_utc(current_utc + dt.timedelta(seconds=max(1, int(ttl_seconds))))
    serialized = json.dumps([item.to_cache_dict() for item in items], ensure_ascii=False)

    conn = connect_db(path)
    try:
        with transaction(conn, immediate=True):
            conn.execute(
                """
                INSERT INTO search_cache (cache_key, source, results_json, expires_at_utc)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(cache_key) DO UPDATE SET
                    source = excluded.source,
                    results_json = excluded.results_json,
                    expires_at_utc = excluded.expires_at_utc
                """,
                (cache_key, source, serialized, expires_at),
            )
    finally:
        conn.close()
