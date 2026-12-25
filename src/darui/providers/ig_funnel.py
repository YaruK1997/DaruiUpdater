"""Instagram 3-layer search funnel: L1 local memory -> L2 Business Discovery -> L3 CDP (FR-05)."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import re
from pathlib import Path
from typing import Any, Protocol
from urllib.parse import urlparse

import httpx
import yaml

from darui.core.guards import DomainGuard, validate_cdp_endpoint
from darui.core.schemas import HANDLE_PATTERN, DaruiError
from darui.providers.base import (
    DEFAULT_CACHE_TTL_SECONDS,
    SearchItem,
    SearchResponse,
    SearchScope,
    build_cache_key,
    dedupe_and_sort_items,
    format_search_label,
    normalize_search_query,
    read_search_cache,
    wratio_score,
    write_search_cache,
)
from darui.storage.known_handles import KnownHandlesStore

logger = logging.getLogger(__name__)

DEFAULT_TOKEN_PATH = Path(".runtime/ig_api_token.json")
DEFAULT_RUNTIME_DIR = Path(".runtime")
DEFAULT_SELECTORS_PATH = Path("config/ig_selectors.yaml")
DEFAULT_CDP_ENDPOINT = "http://127.0.0.1:9222"
USER_AGENT = "DaruiUpdater/0.1 (local-personal-tool)"
IG_HOME_URL = "https://www.instagram.com/"
GRAPH_API_VERSION = "v22.0"

_AUTH_URL_MARKERS = ("/accounts/login", "/challenge/", "/two_factor")
_AUTH_DOM_SELECTORS = ('input[name="verificationCode"]', 'iframe[src*="captcha"]')
_TOPSEARCH_URL_RE = re.compile(r"/(?:api/v1/)?web/search/topsearch/")
_RESERVED_IG_PATHS: frozenset[str] = frozenset(
    {
        "explore",
        "reels",
        "direct",
        "accounts",
        "p",
        "stories",
        "tv",
        "tags",
        "locations",
        "developer",
        "about",
        "legal",
        "directory",
    }
)


def load_ig_selectors(path: Path | str = DEFAULT_SELECTORS_PATH) -> dict[str, list[str]]:
    """Load externalized Instagram DOM selectors from ``config/ig_selectors.yaml`` (§4.6)."""
    target = Path(path)
    if not target.exists():
        return {"search_input": [], "search_result_items": []}
    raw = yaml.safe_load(target.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return {"search_input": [], "search_result_items": []}
    selectors = raw.get("selectors")
    if not isinstance(selectors, dict):
        return {"search_input": [], "search_result_items": []}
    result: dict[str, list[str]] = {}
    for key in ("search_input", "search_result_items"):
        value = selectors.get(key)
        if isinstance(value, list):
            result[key] = [str(item) for item in value if isinstance(item, str) and item.strip()]
        else:
            result[key] = []
    return result


def parse_topsearch_payload(query: str, payload: Any) -> list[SearchItem]:
    """Parse IG ``topsearch`` XHR JSON into normalized ``SearchItem`` list (FR-05)."""
    if not isinstance(payload, dict):
        raise ValueError("topsearch payload must be a JSON object")
    users = payload.get("users")
    if not isinstance(users, list):
        raise ValueError("topsearch payload missing 'users' list")

    items: list[SearchItem] = []
    for entry in users:
        if not isinstance(entry, dict):
            continue
        user_obj = entry.get("user")
        if not isinstance(user_obj, dict):
            continue
        username = str(user_obj.get("username") or "").strip().removeprefix("@")
        if not username:
            continue
        full_name = str(user_obj.get("full_name") or "").strip()
        is_verified = bool(user_obj.get("is_verified", False))
        score = max(
            wratio_score(query, username),
            wratio_score(query, full_name) if full_name else 0.0,
        )
        display = f"@{username} ({full_name})" if full_name else f"@{username}"
        items.append(
            SearchItem(
                value=username,
                label=format_search_label("cdp_xhr", display),
                source="cdp_xhr",
                score=score,
                needs_confirm=True,
                meta={"full_name": full_name, "is_verified": is_verified},
            )
        )
    return dedupe_and_sort_items(items)


def parse_dom_search_entries(query: str, entries: list[dict[str, str]]) -> list[SearchItem]:
    """Parse extracted DOM search drawer entries into ``cdp_dom`` ``SearchItem`` list."""
    items: list[SearchItem] = []
    for entry in entries:
        href = str(entry.get("href") or "").strip()
        text = str(entry.get("text") or "").strip()
        if not href:
            continue
        parsed_path = urlparse(href).path.strip("/")
        if not parsed_path or "/" in parsed_path:
            continue
        username = parsed_path.removeprefix("@").strip()
        if not username or username.lower() in _RESERVED_IG_PATHS:
            continue
        if not HANDLE_PATTERN.match(username):
            continue
        score = max(
            wratio_score(query, username),
            wratio_score(query, text) if text else 0.0,
        )
        display = f"@{username} ({text})" if text and text.lower() != username.lower() else f"@{username}"
        items.append(
            SearchItem(
                value=username,
                label=format_search_label("cdp_dom", display),
                source="cdp_dom",
                score=score,
                needs_confirm=True,
                meta={"raw_text": text},
            )
        )
    return dedupe_and_sort_items(items)


def load_business_discovery_credentials(
    token_path: Path | str | None,
) -> tuple[str, str] | None:
    """Read optional ``(fb_graph_token, fb_ig_user_id)`` from ``.runtime/ig_api_token.json``."""
    if token_path is None:
        return None
    path = Path(token_path)
    if not path.exists():
        return None
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(raw, dict):
        return None
    token = raw.get("fb_graph_token")
    user_id = raw.get("fb_ig_user_id")
    if isinstance(token, str) and token.strip() and isinstance(user_id, str) and user_id.strip():
        return (token.strip(), user_id.strip())
    return None


def _is_auth_required_url(url: str) -> bool:
    lowered = (url or "").lower()
    return any(marker in lowered for marker in _AUTH_URL_MARKERS)


async def detect_auth_required_page(page: Any) -> bool:
    """Detect login, 2FA, or CAPTCHA challenge without attempting any bypass (FR-05, AC-21)."""
    current_url = str(getattr(page, "url", "") or "")
    if _is_auth_required_url(current_url):
        return True
    for selector in _AUTH_DOM_SELECTORS:
        try:
            locator = page.locator(selector)
            if await locator.count() > 0:
                return True
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.debug("Auth DOM selector probe failed (%s): %s", selector, exc)
    return False


async def capture_auth_screenshot(
    page: Any,
    runtime_dir: Path,
    *,
    now: dt.datetime | None = None,
) -> Path:
    """Save auth challenge screenshot to ``.runtime/screenshots/auth_<YYYYMMDDTHHMMSSZ>.png``."""
    ts = (
        dt.datetime.now(dt.timezone.utc)
        if now is None
        else (
            now.replace(tzinfo=dt.timezone.utc)
            if now.tzinfo is None
            else now.astimezone(dt.timezone.utc)
        )
    ).strftime("%Y%m%dT%H%M%SZ")
    shots_dir = Path(runtime_dir) / "screenshots"
    shots_dir.mkdir(parents=True, exist_ok=True)
    shot_path = shots_dir / f"auth_{ts}.png"
    await page.screenshot(path=str(shot_path))
    return shot_path


class IgCdpSearchBackend(Protocol):
    """Injectable L3 Chrome CDP search backend Protocol."""

    async def search(self, query: str) -> SearchResponse:
        """Run L3 IG search and return ``SearchResponse``."""
        ...


class PlaywrightIgCdpBackend:
    """Real Chrome CDP ``:9222`` search backend with XHR primary and DOM fallback (FR-05)."""

    def __init__(
        self,
        *,
        endpoint: str = DEFAULT_CDP_ENDPOINT,
        selectors_path: Path | str = DEFAULT_SELECTORS_PATH,
        runtime_dir: Path | str = DEFAULT_RUNTIME_DIR,
        timeout_ms: int = 5000,
        domain_guard: DomainGuard | None = None,
        playwright_factory: Any | None = None,
    ) -> None:
        self._endpoint = validate_cdp_endpoint(endpoint)
        self._selectors_path = Path(selectors_path)
        self._runtime_dir = Path(runtime_dir)
        self._timeout_ms = int(timeout_ms)
        self._domain_guard = domain_guard or DomainGuard()
        self._playwright_factory = playwright_factory

    async def search(self, query: str) -> SearchResponse:
        self._domain_guard.check(IG_HOME_URL)
        if self._playwright_factory is None:
            from playwright.async_api import async_playwright

            factory = async_playwright
        else:
            factory = self._playwright_factory

        async with factory() as pw:
            browser = await pw.chromium.connect_over_cdp(self._endpoint)
            context = browser.contexts[0] if browser.contexts else await browser.new_context()
            page = await context.new_page()
            try:
                return await self._search_with_page(page, query)
            finally:
                await page.close()

    async def _search_with_page(self, page: Any, query: str) -> SearchResponse:
        timeout_sec = max(0.05, self._timeout_ms / 1000.0)
        await page.goto(IG_HOME_URL, wait_until="domcontentloaded", timeout=self._timeout_ms)

        if await detect_auth_required_page(page):
            shot_path = await capture_auth_screenshot(page, self._runtime_dir)
            return SearchResponse(
                status="auth_required",
                items=[],
                warnings=["AUTH_REQUIRED"],
                degraded_sources=[],
                screenshot_path=shot_path,
            )

        selectors = load_ig_selectors(self._selectors_path)
        input_locator = None
        for sel in selectors.get("search_input", []):
            candidate = page.locator(sel).first
            try:
                if await candidate.count() > 0:
                    input_locator = candidate
                    break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("IG search_input selector probe failed (%s): %s", sel, exc)

        xhr_future: asyncio.Future[Any] = asyncio.get_running_loop().create_future()

        def _on_response(response: Any) -> None:
            if xhr_future.done():
                return
            url = str(getattr(response, "url", "") or "")
            if _TOPSEARCH_URL_RE.search(url):
                xhr_future.set_result(response)

        page.on("response", _on_response)
        try:
            if input_locator is not None:
                await input_locator.fill(query)

            if await detect_auth_required_page(page):
                shot_path = await capture_auth_screenshot(page, self._runtime_dir)
                return SearchResponse(
                    status="auth_required",
                    items=[],
                    warnings=["AUTH_REQUIRED"],
                    degraded_sources=[],
                    screenshot_path=shot_path,
                )

            try:
                xhr_response = await asyncio.wait_for(xhr_future, timeout=timeout_sec)
                xhr_payload = await xhr_response.json()
                xhr_items = parse_topsearch_payload(query, xhr_payload)
                return SearchResponse(status="ok", items=xhr_items)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.warning("IG L3 XHR topsearch failed, falling back to DOM: %s", exc)
        finally:
            remove_listener = getattr(page, "remove_listener", None)
            if callable(remove_listener):
                remove_listener("response", _on_response)

        if await detect_auth_required_page(page):
            shot_path = await capture_auth_screenshot(page, self._runtime_dir)
            return SearchResponse(
                status="auth_required",
                items=[],
                warnings=["AUTH_REQUIRED"],
                degraded_sources=["cdp_xhr"],
                screenshot_path=shot_path,
            )

        dom_entries = await self._extract_dom_entries(page, selectors.get("search_result_items", []))
        dom_items = parse_dom_search_entries(query, dom_entries)
        return SearchResponse(
            status="ok",
            items=dom_items,
            warnings=[],
            degraded_sources=["cdp_xhr"],
            screenshot_path=None,
        )

    async def _extract_dom_entries(
        self,
        page: Any,
        result_selectors: list[str],
    ) -> list[dict[str, str]]:
        entries: list[dict[str, str]] = []
        for selector in result_selectors:
            try:
                locator = page.locator(selector)
                count = await locator.count()
                if count == 0:
                    continue
                for idx in range(min(count, 20)):
                    node = locator.nth(idx)
                    href = await node.get_attribute("href")
                    text = await node.inner_text()
                    entries.append({"href": str(href or ""), "text": str(text or "")})
                if entries:
                    break
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("IG DOM result selector probe failed (%s): %s", selector, exc)
        return entries


class IgFunnelProvider:
    """3-layer Instagram handle search funnel: L1 memory -> L2 official API -> L3 CDP."""

    def __init__(
        self,
        memory_store: KnownHandlesStore,
        *,
        db_path: Path | str | None = None,
        token_path: Path | str | None = DEFAULT_TOKEN_PATH,
        enable_business_discovery: bool = False,
        external_timeout_ms: int = 5000,
        cache_ttl_seconds: int = DEFAULT_CACHE_TTL_SECONDS,
        l1_min_score: float = 0.70,
        cdp_backend: IgCdpSearchBackend | None = None,
        http_client: httpx.AsyncClient | None = None,
        domain_guard: DomainGuard | None = None,
        dry_run: bool = False,
    ) -> None:
        self._memory = memory_store
        self._db_path = db_path
        self._token_path = token_path
        self._enable_business_discovery = bool(enable_business_discovery)
        self._timeout_sec = max(0.05, external_timeout_ms / 1000.0)
        self._cache_ttl_seconds = int(cache_ttl_seconds)
        self._l1_min_score = float(l1_min_score)
        self._cdp_backend = cdp_backend
        self._http_client = http_client
        self._domain_guard = domain_guard or DomainGuard()
        self._dry_run = dry_run

    async def search(
        self,
        query: str,
        scope: SearchScope = "ig_handle",
        *,
        expand_remote: bool = False,
    ) -> SearchResponse:
        normalized, warnings = normalize_search_query(query)
        if not normalized:
            return SearchResponse(status="ok", items=[], warnings=warnings)

        # L1: Always executed locally.
        l1_items = self._memory.search_handles(normalized, min_score=self._l1_min_score)
        if not expand_remote:
            return SearchResponse(
                status="ok",
                items=dedupe_and_sort_items(l1_items),
                warnings=warnings,
            )

        degraded_sources: list[str] = []

        # L2: Optional Meta Business Discovery API.
        if self._enable_business_discovery and HANDLE_PATTERN.match(normalized):
            creds = load_business_discovery_credentials(self._token_path)
            if creds is not None:
                l2_items, l2_degraded = await self._search_l2_business_discovery(
                    normalized,
                    fb_graph_token=creds[0],
                    fb_ig_user_id=creds[1],
                )
                if l2_items:
                    return SearchResponse(
                        status="ok",
                        items=dedupe_and_sort_items([*l1_items, *l2_items]),
                        warnings=warnings,
                        degraded_sources=degraded_sources,
                    )
                if l2_degraded:
                    degraded_sources.append("official_api")

        # L3: Check SQLite search_cache (cdp_xhr first, then cdp_dom).
        xhr_cache_key = build_cache_key("ig_handle", "cdp_xhr", normalized)
        dom_cache_key = build_cache_key("ig_handle", "cdp_dom", normalized)
        cached_xhr = read_search_cache(self._db_path, xhr_cache_key)
        if cached_xhr is not None:
            return SearchResponse(
                status="ok",
                items=dedupe_and_sort_items([*l1_items, *cached_xhr]),
                warnings=warnings,
                degraded_sources=degraded_sources,
            )
        cached_dom = read_search_cache(self._db_path, dom_cache_key)
        if cached_dom is not None:
            return SearchResponse(
                status="ok",
                items=dedupe_and_sort_items([*l1_items, *cached_dom]),
                warnings=warnings,
                degraded_sources=degraded_sources,
            )

        # L3: Invoke CDP backend on cache miss.
        if self._cdp_backend is None:
            degraded_sources.append("cdp_xhr")
            return SearchResponse(
                status="ok",
                items=dedupe_and_sort_items(l1_items),
                warnings=warnings,
                degraded_sources=degraded_sources,
            )

        try:
            l3_response = await self._cdp_backend.search(normalized)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning("IG L3 CDP search failed: %s", exc)
            degraded_sources.append("cdp_xhr")
            return SearchResponse(
                status="ok",
                items=dedupe_and_sort_items(l1_items),
                warnings=warnings,
                degraded_sources=degraded_sources,
            )

        warnings.extend(l3_response.warnings)
        for src in l3_response.degraded_sources:
            if src not in degraded_sources:
                degraded_sources.append(src)

        if l3_response.status == "auth_required":
            return SearchResponse(
                status="auth_required",
                items=[],
                warnings=warnings,
                degraded_sources=degraded_sources,
                screenshot_path=l3_response.screenshot_path,
            )

        if l3_response.status == "ok" and l3_response.items:
            xhr_items = [item for item in l3_response.items if item.source == "cdp_xhr"]
            dom_items = [item for item in l3_response.items if item.source == "cdp_dom"]
            if xhr_items:
                write_search_cache(
                    self._db_path,
                    xhr_cache_key,
                    "cdp_xhr",
                    xhr_items,
                    ttl_seconds=self._cache_ttl_seconds,
                )
            elif dom_items:
                write_search_cache(
                    self._db_path,
                    dom_cache_key,
                    "cdp_dom",
                    dom_items,
                    ttl_seconds=self._cache_ttl_seconds,
                )

        return SearchResponse(
            status=l3_response.status,
            items=dedupe_and_sort_items([*l1_items, *l3_response.items]),
            warnings=warnings,
            degraded_sources=degraded_sources,
            screenshot_path=l3_response.screenshot_path,
        )

    async def _search_l2_business_discovery(
        self,
        query: str,
        *,
        fb_graph_token: str,
        fb_ig_user_id: str,
    ) -> tuple[list[SearchItem], bool]:
        url = (
            f"https://graph.facebook.com/{GRAPH_API_VERSION}/{fb_ig_user_id}"
            f"?fields=business_discovery.username({query}){{username,name,followers_count}}"
        )
        try:
            checked_url = self._domain_guard.check(url, dry_run=self._dry_run)
        except DaruiError as exc:
            logger.warning("IG L2 Business Discovery URL blocked by DomainGuard: %s", exc.code)
            return ([], True)

        headers = {
            "Authorization": f"Bearer {fb_graph_token}",
            "User-Agent": USER_AGENT,
        }
        try:
            if self._http_client is not None:
                response = await self._http_client.get(
                    checked_url, headers=headers, timeout=self._timeout_sec
                )
            else:
                async with httpx.AsyncClient(timeout=self._timeout_sec) as client:
                    response = await client.get(checked_url, headers=headers)
        except asyncio.CancelledError:
            raise
        except httpx.HTTPError as exc:
            logger.warning("IG L2 Business Discovery HTTP error: %s", exc.__class__.__name__)
            return ([], True)

        if response.status_code in (401, 403, 404) or response.status_code >= 400:
            return ([], True)

        try:
            payload = response.json()
        except ValueError:
            return ([], True)

        if not isinstance(payload, dict) or "error" in payload:
            return ([], True)
        discovery = payload.get("business_discovery")
        if not isinstance(discovery, dict):
            return ([], True)
        username = str(discovery.get("username") or "").strip().removeprefix("@")
        if not username:
            return ([], True)
        name = str(discovery.get("name") or "").strip()
        followers_count = discovery.get("followers_count")
        display = f"@{username} ({name})" if name else f"@{username}"
        item = SearchItem(
            value=username,
            label=format_search_label("official_api", display),
            source="official_api",
            score=1.0,
            needs_confirm=True,
            meta={"name": name, "followers_count": followers_count},
        )
        write_search_cache(
            self._db_path,
            build_cache_key("ig_handle", "official_api", query),
            "official_api",
            [item],
            ttl_seconds=self._cache_ttl_seconds,
        )
        return ([item], False)
