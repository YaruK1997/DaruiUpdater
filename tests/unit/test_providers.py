"""Unit tests for KnownHandlesStore and CompositeSearchProvider (FR-05, AC-17..AC-21, EC-22..EC-28, NFR-02, NFR-03)."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import os
import stat
import threading
import time
from pathlib import Path
from typing import Any

import httpx
import pytest

from darui.core.guards import DomainGuard
from darui.core.schemas import DaruiError
from darui.providers import (
    CompositeSearchProvider,
    ExternalWikiProvider,
    IgFunnelProvider,
    PlaywrightIgCdpBackend,
    SearchItem,
    SearchProvider,
    SearchResponse,
    SOURCE_TAGS,
    USER_AGENT,
    build_cache_key,
    clamp_score,
    dedupe_and_sort_items,
    format_search_label,
    load_ig_selectors,
    normalize_search_query,
    parse_dom_search_entries,
    parse_topsearch_payload,
    read_search_cache,
    wratio_score,
    write_search_cache,
)
from darui.storage.db import connect_db, init_db
from darui.storage.known_handles import KnownHandlesData, KnownHandlesStore, HandleRecord


class _FakeLocator:
    def __init__(self, items: list[dict[str, Any]] | None = None) -> None:
        self._items = list(items or [])
        self.filled: list[str] = []

    @property
    def first(self) -> _FakeLocator:
        return self

    def nth(self, idx: int) -> _FakeLocator:
        return _FakeLocator([self._items[idx]])

    async def count(self) -> int:
        return len(self._items)

    async def fill(self, value: str) -> None:
        self.filled.append(value)

    async def get_attribute(self, name: str) -> str | None:
        if not self._items:
            return None
        return self._items[0].get(name)

    async def inner_text(self) -> str:
        if not self._items:
            return ""
        return str(self._items[0].get("text", ""))


class _FakeResponse:
    def __init__(self, url: str, payload: Any, *, raise_json: bool = False) -> None:
        self.url = url
        self._payload = payload
        self._raise_json = raise_json

    async def json(self) -> Any:
        if self._raise_json:
            raise ValueError("broken json")
        return self._payload


class _FakePage:
    def __init__(
        self,
        *,
        url: str = "https://www.instagram.com/",
        locators: dict[str, _FakeLocator] | None = None,
        xhr_response: _FakeResponse | None = None,
    ) -> None:
        self.url = url
        self._locators = locators or {}
        self._xhr_response = xhr_response
        self._listeners: dict[str, list[Any]] = {}
        self.screenshots: list[str] = []
        self.closed = False

    async def goto(self, url: str, **kwargs: Any) -> None:
        return None

    def locator(self, selector: str) -> _FakeLocator:
        return self._locators.get(selector, _FakeLocator([]))

    def on(self, event: str, handler: Any) -> None:
        self._listeners.setdefault(event, []).append(handler)
        if event == "response" and self._xhr_response is not None:
            handler(self._xhr_response)

    def remove_listener(self, event: str, handler: Any) -> None:
        handlers = self._listeners.get(event, [])
        if handler in handlers:
            handlers.remove(handler)

    async def screenshot(self, *, path: str) -> None:
        self.screenshots.append(path)
        Path(path).write_bytes(b"\x89PNG\r\n\x1a\n")

    async def close(self) -> None:
        self.closed = True


class _FakeContext:
    def __init__(self, page: _FakePage) -> None:
        self._page = page

    async def new_page(self) -> _FakePage:
        return self._page


class _FakeBrowser:
    def __init__(self, page: _FakePage) -> None:
        self.contexts = [_FakeContext(page)]


class _FakeChromium:
    def __init__(self, page: _FakePage) -> None:
        self._page = page

    async def connect_over_cdp(self, endpoint: str) -> _FakeBrowser:
        return _FakeBrowser(self._page)


class _FakePlaywrightCM:
    def __init__(self, page: _FakePage) -> None:
        self.chromium = _FakeChromium(page)

    async def __aenter__(self) -> _FakePlaywrightCM:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None


class _MockCdpBackend:
    def __init__(self, response: SearchResponse | BaseException) -> None:
        self._response = response
        self.calls: list[str] = []

    async def search(self, query: str) -> SearchResponse:
        self.calls.append(query)
        if isinstance(self._response, BaseException):
            raise self._response
        return self._response


def _write_token_file(path: Path, token: str | None, user_id: str | None) -> Path:
    path.write_text(
        json.dumps(
            {
                "access_token": "ig-token",
                "ig_user_id": "123",
                "expires_at_utc": "2027-02-23T12:00:00Z",
                "fb_graph_token": token,
                "fb_ig_user_id": user_id,
            }
        ),
        encoding="utf-8",
    )
    os.chmod(path, 0o600)
    return path


def test_base_helpers_and_source_tags() -> None:
    """Verify FR-05 source tags, score clamping, query normalization, and dedupe sorting."""
    assert SOURCE_TAGS == {
        "local_memory": "歷史",
        "official_api": "API",
        "cdp_xhr": "IG-XHR",
        "cdp_dom": "IG-DOM",
        "bangumi": "Bangumi",
        "wiki": "Wiki",
        "moegirl": "Moegirl",
    }
    assert format_search_label("local_memory", "@yite_cos") == "[歷史] @yite_cos"
    assert format_search_label("official_api", "@demo") == "[API] @demo"
    assert format_search_label("cdp_xhr", "@demo") == "[IG-XHR] @demo"
    assert format_search_label("cdp_dom", "@demo") == "[IG-DOM] @demo"
    assert format_search_label("bangumi", "芙莉蓮") == "[Bangumi] 芙莉蓮"
    assert format_search_label("wiki", "芙莉蓮") == "[Wiki] 芙莉蓮"
    assert format_search_label("moegirl", "芙莉蓮") == "[Moegirl] 芙莉蓮"

    assert clamp_score(-0.5) == 0.0
    assert clamp_score(1.5) == 1.0
    assert clamp_score(float("nan")) == 0.0
    assert clamp_score(True) == 0.0  # type: ignore[arg-type]
    assert wratio_score("", "abc") == 0.0
    assert wratio_score("乙醚", "乙醚") == 1.0

    assert normalize_search_query("   ") == ("", [])
    trunc, warns = normalize_search_query("a" * 120)
    assert len(trunc) == 100
    assert warns == ["QUERY_TRUNCATED"]

    items = [
        SearchItem(value="Frieren", label="[Wiki] Frieren", source="wiki", score=0.7),
        SearchItem(value="frieren", label="[Wiki] frieren", source="wiki", score=0.9),
        SearchItem(value="Frieren", label="[Bangumi] Frieren", source="bangumi", score=0.85),
    ]
    sorted_items = dedupe_and_sort_items(items)
    assert len(sorted_items) == 2
    assert sorted_items[0].source == "wiki"
    assert sorted_items[0].score == 0.9
    assert sorted_items[1].source == "bangumi"
    assert isinstance(CompositeSearchProvider(), SearchProvider)


def test_search_cache_ttl_and_key_format(tmp_path: Path) -> None:
    """Verify SQLite search_cache key formula, TTL=900s hit/expiry, and corrupt JSON handling."""
    db_path = tmp_path / "darui.db"
    assert read_search_cache(db_path, "ig_handle:cdp_xhr:demo") is None

    key = build_cache_key("ig_handle", "cdp_xhr", " Demo_Coser ")
    assert key == "ig_handle:cdp_xhr:demo_coser"
    base_time = dt.datetime(2026, 12, 25, 12, 0, 0, tzinfo=dt.timezone.utc)
    item = SearchItem(
        value="demo_coser",
        label="[IG-XHR] @demo_coser",
        source="cdp_xhr",
        score=0.95,
        needs_confirm=True,
        meta={"is_verified": True},
    )
    write_search_cache(db_path, key, "cdp_xhr", [item], ttl_seconds=900, now=base_time)

    hit = read_search_cache(db_path, key, now=base_time + dt.timedelta(seconds=899))
    assert hit is not None
    assert len(hit) == 1
    assert hit[0].value == "demo_coser"

    expired = read_search_cache(db_path, key, now=base_time + dt.timedelta(seconds=900))
    assert expired is None

    conn = connect_db(db_path)
    try:
        conn.execute(
            "INSERT INTO search_cache (cache_key, source, results_json, expires_at_utc) VALUES (?, ?, ?, ?)",
            ("bad:key", "cdp_xhr", "not-json", "2099-01-01T00:00:00Z"),
        )
    finally:
        conn.close()
    assert read_search_cache(db_path, "bad:key") is None


def test_known_handles_missing_and_corrupt_ec26(tmp_path: Path) -> None:
    """EC-26: missing known_handles.local.yaml returns empty L1 results and creates 0o600 on write."""
    mem_path = tmp_path / "known_handles.local.yaml"
    store = KnownHandlesStore(mem_path)
    assert store.search_handles("乙醚") == []
    assert store.search_works("葬送的芙莉蓮") == []
    assert store.search_characters("芙莉蓮") == []

    store.upsert_handle("yite_cos", aliases=["乙醚", "yite"], default_hashtags=["#cosplay"])
    assert mem_path.exists()
    assert stat.S_IMODE(mem_path.stat().st_mode) == 0o600

    # Corrupt YAML gracefully degrades to empty data on read.
    bad_path = tmp_path / "bad.yaml"
    bad_path.write_text(":::invalid: [yaml", encoding="utf-8")
    assert KnownHandlesStore(bad_path).load().handles == []


def test_known_handles_concurrent_writes_ec27(tmp_path: Path) -> None:
    """EC-27: concurrent updates via flock + tempfile + os.replace preserve all entries at 0o600."""
    mem_path = tmp_path / "known_handles.local.yaml"
    store = KnownHandlesStore(mem_path)
    errors: list[BaseException] = []

    def _worker(idx: int) -> None:
        try:
            store.upsert_handle(f"coser_{idx:02d}", aliases=[f"alias_{idx}"])
            store.record_work_character(work=f"Work {idx}", character=f"Char {idx}")
        except BaseException as exc:  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=_worker, args=(i,)) for i in range(10)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    data = store.load()
    assert len(data.handles) == 10
    assert len(data.works) == 10
    assert len(data.characters) == 10
    assert stat.S_IMODE(mem_path.stat().st_mode) == 0o600


def test_known_handles_permission_denied_ec28(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """EC-28: unwritable memory store raises DaruiError with MEMORY_PERMISSION_DENIED."""
    mem_path = tmp_path / "known_handles.local.yaml"
    store = KnownHandlesStore(mem_path)

    def _deny_mkstemp(*args: Any, **kwargs: Any) -> Any:
        raise PermissionError("read-only")

    monkeypatch.setattr("darui.storage.known_handles.tempfile.mkstemp", _deny_mkstemp)
    with pytest.raises(DaruiError) as exc_info:
        store.save(KnownHandlesData(handles=[HandleRecord(handle="demo")]))
    assert exc_info.value.code == "MEMORY_PERMISSION_DENIED"


def test_known_handles_upsert_update_and_read_permission(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Cover updating an existing handle, empty upsert error, and read PermissionError (EC-28)."""
    mem_path = tmp_path / "known_handles.local.yaml"
    store = KnownHandlesStore(mem_path)
    store.upsert_handle("yite_cos", aliases=["乙醚"], default_hashtags=["#cos"])
    updated = store.upsert_handle("yite_cos", aliases=["乙醚", "yite"], default_hashtags=["#tw"])
    assert updated.aliases == ["乙醚", "yite"]
    assert updated.default_hashtags == ["#cos", "#tw"]

    with pytest.raises(DaruiError) as exc_invalid:
        store.upsert_handle("   ")
    assert exc_invalid.value.code == "INVALID_HANDLE"

    def _deny_read(*args: Any, **kwargs: Any) -> str:
        raise PermissionError("denied")

    monkeypatch.setattr(Path, "read_text", _deny_read)
    with pytest.raises(DaruiError) as exc_perm:
        store.load()
    assert exc_perm.value.code == "MEMORY_PERMISSION_DENIED"


@pytest.mark.asyncio
async def test_ac17_nfr02_l1_hit_zero_remote_under_50ms(tmp_path: Path) -> None:
    """AC-17 & NFR-02: L1 local memory hit returns local_memory in <=50ms with 0 HTTP/CDP calls."""
    mem_path = tmp_path / "known_handles.local.yaml"
    store = KnownHandlesStore(mem_path)
    store.upsert_handle("yite_cos", aliases=["乙醚", "yite"])

    http_calls = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return httpx.Response(500)

    cdp = _MockCdpBackend(SearchResponse(status="ok", items=[]))
    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        funnel = IgFunnelProvider(
            store,
            db_path=tmp_path / "darui.db",
            http_client=client,
            cdp_backend=cdp,
        )
        start = time.perf_counter()
        resp = await funnel.search("乙醚", scope="ig_handle", expand_remote=False)
        elapsed_ms = (time.perf_counter() - start) * 1000.0

    assert resp.status == "ok"
    assert http_calls == 0
    assert cdp.calls == []
    assert len(resp.items) == 1
    item = resp.items[0]
    assert item.source == "local_memory"
    assert item.value == "yite_cos"
    assert item.needs_confirm is True
    assert 0.0 <= item.score <= 1.0
    assert item.label.startswith("[歷史] ")
    assert elapsed_ms <= 50.0


@pytest.mark.asyncio
async def test_ac18_l2_skip_to_l3_and_cache_order(tmp_path: Path) -> None:
    """AC-18: without fb_graph_token, skip L2 -> call L3 XHR -> persist search_cache (TTL 900s)."""
    db_path = init_db(tmp_path / "darui.db")
    store = KnownHandlesStore(tmp_path / "known_handles.local.yaml")
    token_path = _write_token_file(tmp_path / "ig_api_token.json", token=None, user_id=None)

    http_calls = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return httpx.Response(200, json={})

    cdp_item = SearchItem(
        value="demo_coser",
        label="[IG-XHR] @demo_coser",
        source="cdp_xhr",
        score=0.98,
        needs_confirm=True,
    )
    cdp = _MockCdpBackend(SearchResponse(status="ok", items=[cdp_item]))

    async with httpx.AsyncClient(transport=httpx.MockTransport(_handler)) as client:
        funnel = IgFunnelProvider(
            store,
            db_path=db_path,
            token_path=token_path,
            enable_business_discovery=True,
            http_client=client,
            cdp_backend=cdp,
        )
        first = await funnel.search("demo_coser", scope="ig_handle", expand_remote=True)
        second = await funnel.search("demo_coser", scope="ig_handle", expand_remote=True)

    assert http_calls == 0
    assert cdp.calls == ["demo_coser"]  # second call served from search_cache
    assert first.status == "ok"
    assert first.items[0].source == "cdp_xhr"
    assert second.items[0].source == "cdp_xhr"
    assert read_search_cache(db_path, build_cache_key("ig_handle", "cdp_xhr", "demo_coser")) is not None


@pytest.mark.asyncio
async def test_ac18_l2_business_discovery_bearer_hit_and_degrade(tmp_path: Path) -> None:
    """AC-18: L2 uses Authorization: Bearer header; hit returns official_api score=1.0; 401 degrades to L3."""
    db_path = init_db(tmp_path / "darui.db")
    store = KnownHandlesStore(tmp_path / "known_handles.local.yaml")
    token_path = _write_token_file(tmp_path / "ig_api_token.json", token="secret-fb-tok", user_id="999")
    captured_headers: list[str] = []
    captured_urls: list[str] = []

    def _ok_handler(request: httpx.Request) -> httpx.Response:
        captured_headers.append(request.headers.get("Authorization", ""))
        captured_urls.append(str(request.url))
        return httpx.Response(
            200,
            json={
                "business_discovery": {
                    "username": "demo_coser",
                    "name": "Demo Coser",
                    "followers_count": 12345,
                }
            },
        )

    cdp = _MockCdpBackend(SearchResponse(status="ok", items=[]))
    async with httpx.AsyncClient(transport=httpx.MockTransport(_ok_handler)) as client:
        funnel = IgFunnelProvider(
            store,
            db_path=db_path,
            token_path=token_path,
            enable_business_discovery=True,
            http_client=client,
            cdp_backend=cdp,
        )
        resp = await funnel.search("demo_coser", scope="ig_handle", expand_remote=True)

    assert captured_headers == ["Bearer secret-fb-tok"]
    assert "access_token=" not in captured_urls[0]
    assert cdp.calls == []
    assert resp.items[0].source == "official_api"
    assert resp.items[0].score == 1.0
    assert resp.items[0].needs_confirm is True
    assert resp.items[0].label.startswith("[API] ")

    # 401/190 silently degrades to L3 and records official_api in degraded_sources.
    def _auth_fail(request: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"error": {"code": 190}})

    dom_item = SearchItem(
        value="demo_coser",
        label="[IG-DOM] @demo_coser",
        source="cdp_dom",
        score=0.9,
        needs_confirm=True,
    )
    write_search_cache(
        db_path,
        build_cache_key("ig_handle", "cdp_dom", "demo_coser"),
        "cdp_dom",
        [dom_item],
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(_auth_fail)) as client:
        funnel_fallback = IgFunnelProvider(
            store,
            db_path=db_path,
            token_path=token_path,
            enable_business_discovery=True,
            http_client=client,
            cdp_backend=_MockCdpBackend(SearchResponse(status="ok", items=[])),
        )
        fallback_resp = await funnel_fallback.search(
            "demo_coser", scope="ig_handle", expand_remote=True
        )

    assert "official_api" in fallback_resp.degraded_sources
    assert fallback_resp.items[0].source == "cdp_dom"


@pytest.mark.asyncio
async def test_ac19_composite_concurrent_work_and_character_search(tmp_path: Path) -> None:
    """AC-19 & NFR-03: CompositeSearchProvider merges [歷史], [Bangumi], [Wiki], [Moegirl] sorted by score."""
    mem_path = tmp_path / "known_handles.local.yaml"
    store = KnownHandlesStore(mem_path)
    store.record_work_character(work="葬送的芙莉蓮", character="芙莉蓮")
    seen_agents: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        seen_agents.append(request.headers.get("User-Agent", ""))
        url = str(request.url)
        if "api.bgm.tv/search/subject/" in url:
            return httpx.Response(
                200,
                json={
                    "list": [
                        {"id": 400602, "name": "葬送のフリーレン", "name_cn": "葬送的芙莉蓮"},
                    ]
                },
            )
        if "api.bgm.tv/v0/search/characters" in url:
            return httpx.Response(
                200,
                json={"data": [{"id": 115206, "name": "芙莉蓮"}]},
            )
        if "zh.wikipedia.org" in url:
            return httpx.Response(
                200,
                json=["葬送的芙莉蓮", ["葬送的芙莉蓮"], ["日本漫畫"], ["https://zh.wikipedia.org/wiki/test"]],
            )
        if "zh.moegirl.org.cn" in url:
            return httpx.Response(
                200,
                json=["葬送的芙莉蓮", ["葬送的芙莉蓮"], ["作品"], ["https://zh.moegirl.org.cn/test"]],
            )
        return httpx.Response(404)

    transport = httpx.MockTransport(_handler)
    ext = ExternalWikiProvider(db_path=tmp_path / "darui.db", transport=transport)
    comp = CompositeSearchProvider(memory_store=store, external_wiki=ext)

    work_resp = await comp.search("葬送的芙莉蓮", scope="work")
    assert work_resp.status == "ok"
    assert work_resp.degraded_sources == []
    prefixes = {item.label.split("]")[0] + "]" for item in work_resp.items}
    assert prefixes == {"[歷史]", "[Bangumi]", "[Wiki]", "[Moegirl]"}
    scores = [item.score for item in work_resp.items]
    assert scores == sorted(scores, reverse=True)
    assert all(agent == USER_AGENT for agent in seen_agents)

    char_resp = await comp.search("芙莉蓮", scope="character")
    assert char_resp.status == "ok"
    char_prefixes = {item.label.split("]")[0] + "]" for item in char_resp.items}
    assert {"[歷史]", "[Bangumi]", "[Wiki]", "[Moegirl]"}.issubset(char_prefixes)


@pytest.mark.asyncio
async def test_ac20_ec25_external_timeout_503_no_retry_and_cancelled(tmp_path: Path) -> None:
    """AC-20, EC-25, NFR-03: Bangumi 503/timeout degrades without retry; CancelledError propagates."""
    bangumi_attempts = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal bangumi_attempts
        url = str(request.url)
        if "api.bgm.tv" in url:
            bangumi_attempts += 1
            return httpx.Response(503)
        if "zh.wikipedia.org" in url:
            return httpx.Response(200, json=["q", ["葬送的芙莉蓮"], [""], [""]])
        if "zh.moegirl.org.cn" in url:
            raise httpx.ReadTimeout("timeout")
        return httpx.Response(404)

    ext = ExternalWikiProvider(transport=httpx.MockTransport(_handler))
    resp = await ext.search("葬送的芙莉蓮", scope="work")
    assert resp.status == "ok"
    assert bangumi_attempts == 1  # no retry
    assert "bangumi" in resp.degraded_sources
    assert "moegirl" in resp.degraded_sources
    assert [i.source for i in resp.items] == ["wiki"]

    # CancelledError must propagate (never swallowed into degraded_sources).
    def _cancel_handler(request: httpx.Request) -> httpx.Response:
        raise asyncio.CancelledError()

    ext_cancel = ExternalWikiProvider(transport=httpx.MockTransport(_cancel_handler))
    with pytest.raises(asyncio.CancelledError):
        await ext_cancel.search("葬送的芙莉蓮", scope="work")


@pytest.mark.asyncio
async def test_ac21_ec28_cdp_auth_required_login_and_captcha(tmp_path: Path) -> None:
    """AC-21 & EC-28: login URL or captcha iframe stops immediately, saves auth_*.png, returns auth_required."""
    selectors_path = Path(__file__).resolve().parents[2] / "config" / "ig_selectors.yaml"
    assert load_ig_selectors(selectors_path)["search_input"]

    login_page = _FakePage(url="https://www.instagram.com/accounts/login/")
    backend_login = PlaywrightIgCdpBackend(
        selectors_path=selectors_path,
        runtime_dir=tmp_path,
        playwright_factory=lambda: _FakePlaywrightCM(login_page),
    )
    login_resp = await backend_login.search("demo_coser")
    assert login_resp.status == "auth_required"
    assert login_resp.screenshot_path is not None
    assert login_resp.screenshot_path.exists()
    assert login_resp.screenshot_path.name.startswith("auth_")
    assert login_resp.screenshot_path.suffix == ".png"
    assert login_page.closed is True

    captcha_page = _FakePage(
        url="https://www.instagram.com/",
        locators={'iframe[src*="captcha"]': _FakeLocator([{"src": "captcha"}])},
    )
    backend_captcha = PlaywrightIgCdpBackend(
        selectors_path=selectors_path,
        runtime_dir=tmp_path,
        playwright_factory=lambda: _FakePlaywrightCM(captcha_page),
    )
    store = KnownHandlesStore(tmp_path / "known_handles.local.yaml")
    funnel = IgFunnelProvider(store, cdp_backend=backend_captcha)
    captcha_resp = await funnel.search("demo_coser", scope="ig_handle", expand_remote=True)
    assert captcha_resp.status == "auth_required"
    assert captcha_resp.screenshot_path is not None
    assert captcha_resp.screenshot_path.exists()


@pytest.mark.asyncio
async def test_ec24_cdp_xhr_primary_and_dom_fallback(tmp_path: Path) -> None:
    """EC-24: malformed XHR JSON falls back to DOM search drawer using config/ig_selectors.yaml."""
    selectors_path = Path(__file__).resolve().parents[2] / "config" / "ig_selectors.yaml"
    selectors = load_ig_selectors(selectors_path)
    first_input_sel = selectors["search_input"][0]
    first_item_sel = selectors["search_result_items"][0]

    # Primary XHR success
    xhr_ok_page = _FakePage(
        locators={first_input_sel: _FakeLocator([{"tag": "input"}])},
        xhr_response=_FakeResponse(
            "https://www.instagram.com/api/v1/web/search/topsearch/?query=yite",
            {
                "users": [
                    {"user": {"username": "yite_cos", "full_name": "乙醚", "is_verified": True}}
                ]
            },
        ),
    )
    xhr_backend = PlaywrightIgCdpBackend(
        selectors_path=selectors_path,
        runtime_dir=tmp_path,
        timeout_ms=200,
        playwright_factory=lambda: _FakePlaywrightCM(xhr_ok_page),
    )
    xhr_resp = await xhr_backend.search("yite")
    assert xhr_resp.status == "ok"
    assert xhr_resp.degraded_sources == []
    assert xhr_resp.items[0].source == "cdp_xhr"
    assert xhr_resp.items[0].meta["is_verified"] is True

    # Malformed XHR -> DOM fallback
    dom_page = _FakePage(
        locators={
            first_input_sel: _FakeLocator([{"tag": "input"}]),
            first_item_sel: _FakeLocator(
                [
                    {"href": "/explore/", "text": "Explore"},
                    {"href": "/demo_coser/", "text": "Demo Coser"},
                ]
            ),
        },
        xhr_response=_FakeResponse(
            "https://www.instagram.com/web/search/topsearch/?query=demo",
            {"unexpected": True},
        ),
    )
    dom_backend = PlaywrightIgCdpBackend(
        selectors_path=selectors_path,
        runtime_dir=tmp_path,
        timeout_ms=200,
        playwright_factory=lambda: _FakePlaywrightCM(dom_page),
    )
    dom_resp = await dom_backend.search("demo_coser")
    assert dom_resp.status == "ok"
    assert "cdp_xhr" in dom_resp.degraded_sources
    assert len(dom_resp.items) == 1
    assert dom_resp.items[0].source == "cdp_dom"
    assert dom_resp.items[0].value == "demo_coser"


@pytest.mark.asyncio
async def test_ec22_ec23_composite_empty_and_truncated(tmp_path: Path) -> None:
    """EC-22: empty query returns [] with zero remote calls; EC-23: >100 chars sets QUERY_TRUNCATED."""
    store = KnownHandlesStore(tmp_path / "known_handles.local.yaml")
    http_calls = 0

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal http_calls
        http_calls += 1
        return httpx.Response(200, json=["q", [], [], []])

    ext = ExternalWikiProvider(transport=httpx.MockTransport(_handler))
    cdp = _MockCdpBackend(SearchResponse(status="ok", items=[]))
    funnel = IgFunnelProvider(store, cdp_backend=cdp)
    comp = CompositeSearchProvider(memory_store=store, ig_funnel=funnel, external_wiki=ext)

    empty_resp = await comp.search("   ", scope="work")
    assert empty_resp.status == "ok"
    assert empty_resp.items == []
    assert empty_resp.warnings == []
    assert http_calls == 0
    assert cdp.calls == []

    long_resp = await comp.search("x" * 150, scope="ig_handle", expand_remote=True)
    assert "QUERY_TRUNCATED" in long_resp.warnings
    assert len(cdp.calls[0]) == 100


def test_parsers_and_domain_guard_rejections() -> None:
    """Cover malformed topsearch/DOM inputs and DomainGuard URL check."""
    with pytest.raises(ValueError):
        parse_topsearch_payload("q", "not-a-dict")
    with pytest.raises(ValueError):
        parse_topsearch_payload("q", {"no_users": []})

    parsed_dom = parse_dom_search_entries(
        "demo",
        [
            {"href": "", "text": "empty"},
            {"href": "/p/abc123/", "text": "post"},
            {"href": "/accounts/", "text": "reserved"},
            {"href": "/valid_user/", "text": "Valid"},
        ],
    )
    assert [item.value for item in parsed_dom] == ["valid_user"]
    assert DomainGuard().check("https://api.bgm.tv/v0/search/characters").startswith("https://")


@pytest.mark.asyncio
async def test_composite_error_propagation_and_degradation(tmp_path: Path) -> None:
    """Cover CompositeSearchProvider exception, warning merge, and CancelledError propagation."""
    store = KnownHandlesStore(tmp_path / "known_handles.local.yaml")

    class _BoomStore(KnownHandlesStore):
        def search(self, query: str, scope: Any, *, min_score: float | None = None) -> list[SearchItem]:
            raise RuntimeError("disk boom")

    class _BoomWiki(ExternalWikiProvider):
        async def search(self, query: str, scope: Any, *, expand_remote: bool = False) -> SearchResponse:
            raise RuntimeError("wiki boom")

    comp_boom = CompositeSearchProvider(
        memory_store=_BoomStore(tmp_path / "m.yaml"),
        external_wiki=_BoomWiki(),
    )
    resp = await comp_boom.search("frieren", scope="work")
    assert resp.status == "ok"
    assert set(resp.degraded_sources) == {"local_memory", "bangumi", "wiki", "moegirl"}

    class _WarnWiki(ExternalWikiProvider):
        async def search(self, query: str, scope: Any, *, expand_remote: bool = False) -> SearchResponse:
            return SearchResponse(
                status="ok",
                items=[],
                warnings=["CUSTOM_WARN"],
                degraded_sources=["bangumi"],
            )

    comp_warn = CompositeSearchProvider(memory_store=store, external_wiki=_WarnWiki())
    warn_resp = await comp_warn.search("frieren", scope="work")
    assert "CUSTOM_WARN" in warn_resp.warnings
    assert warn_resp.degraded_sources == ["bangumi"]

    class _CancelStore(KnownHandlesStore):
        def search(self, query: str, scope: Any, *, min_score: float | None = None) -> list[SearchItem]:
            raise asyncio.CancelledError()

    comp_cancel = CompositeSearchProvider(
        memory_store=_CancelStore(tmp_path / "m.yaml"),
        external_wiki=ExternalWikiProvider(transport=httpx.MockTransport(lambda r: httpx.Response(200, json=["q", [], [], []]))),
    )
    with pytest.raises(asyncio.CancelledError):
        await comp_cancel.search("frieren", scope="work")


@pytest.mark.asyncio
async def test_external_wiki_malformed_and_ig_handle_scope(tmp_path: Path) -> None:
    """Cover malformed Bangumi/OpenSearch JSON, cache hits, ig_handle no-op, and DomainGuard block."""
    db_path = init_db(tmp_path / "darui.db")

    def _bad_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "api.bgm.tv" in url:
            return httpx.Response(200, json={"wrong": []})
        if "zh.wikipedia.org" in url:
            return httpx.Response(200, json="bad-opensearch")
        if "zh.moegirl.org.cn" in url:
            return httpx.Response(200, json=["q", ["", "Valid", 123], ["desc"], ["https://zh.moegirl.org.cn/Valid"]])
        return httpx.Response(404)

    ext = ExternalWikiProvider(db_path=db_path, transport=httpx.MockTransport(_bad_handler))
    assert (await ext.search("", scope="work")).items == []
    assert (await ext.search("demo", scope="ig_handle")).items == []

    resp = await ext.search("Valid", scope="work")
    assert "bangumi" in resp.degraded_sources
    assert "wiki" in resp.degraded_sources
    assert [i.value for i in resp.items] == ["Valid"]

    # Second call serves Moegirl from search_cache.
    resp_cached = await ext.search("Valid", scope="work")
    assert any(i.source == "moegirl" and i.value == "Valid" for i in resp_cached.items)

    # Character endpoint malformed JSON degrades cleanly.
    char_resp = await ext.search("Char", scope="character")
    assert "bangumi" in char_resp.degraded_sources

    # ExternalWikiProvider using injected http_client.
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda r: httpx.Response(200, json={"list": [{"id": 1, "name": "JP", "name_cn": "CN"}]})
            if "api.bgm.tv" in str(r.url)
            else httpx.Response(200, json=["q", ["CN"], [""], [""]])
        )
    ) as client:
        ext_client = ExternalWikiProvider(http_client=client)
        cli_resp = await ext_client.search("CN", scope="work")
        assert any(i.source == "bangumi" and i.value == "CN" for i in cli_resp.items)


@pytest.mark.asyncio
async def test_ig_funnel_edge_cases(tmp_path: Path) -> None:
    """Cover empty query, missing CDP backend, CDP exception, bad token JSON, and L2 edge branches."""
    db_path = init_db(tmp_path / "darui.db")
    store = KnownHandlesStore(tmp_path / "known_handles.local.yaml")

    funnel_no_cdp = IgFunnelProvider(store, db_path=db_path)
    assert (await funnel_no_cdp.search("   ")).items == []
    no_cdp_resp = await funnel_no_cdp.search("demo_coser", expand_remote=True)
    assert "cdp_xhr" in no_cdp_resp.degraded_sources

    funnel_boom_cdp = IgFunnelProvider(
        store,
        db_path=db_path,
        cdp_backend=_MockCdpBackend(RuntimeError("cdp disconnected")),
    )
    boom_resp = await funnel_boom_cdp.search("demo_coser", expand_remote=True)
    assert "cdp_xhr" in boom_resp.degraded_sources

    # Corrupt token JSON -> silently skips L2.
    bad_token = tmp_path / "bad_token.json"
    bad_token.write_text("{broken", encoding="utf-8")
    funnel_bad_tok = IgFunnelProvider(
        store,
        db_path=db_path,
        token_path=bad_token,
        enable_business_discovery=True,
        cdp_backend=_MockCdpBackend(SearchResponse(status="ok", items=[])),
    )
    assert (await funnel_bad_tok.search("demo_coser", expand_remote=True)).status == "ok"

    # L2 network error, invalid JSON, and error payload all degrade gracefully.
    tok = _write_token_file(tmp_path / "tok.json", token="tok", user_id="123")
    for handler in (
        lambda r: (_ for _ in ()).throw(httpx.ConnectError("down")),
        lambda r: httpx.Response(200, content=b"not-json"),
        lambda r: httpx.Response(200, json={"error": {"code": 190}}),
        lambda r: httpx.Response(200, json={"business_discovery": {"username": ""}}),
    ):
        async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
            f = IgFunnelProvider(
                store,
                db_path=db_path,
                token_path=tok,
                enable_business_discovery=True,
                http_client=client,
                cdp_backend=_MockCdpBackend(SearchResponse(status="ok", items=[])),
            )
            r = await f.search("demo_coser", expand_remote=True)
            assert "official_api" in r.degraded_sources

    # CancelledError from CDP backend must propagate.
    funnel_cancel = IgFunnelProvider(
        store,
        db_path=db_path,
        cdp_backend=_MockCdpBackend(asyncio.CancelledError()),
    )
    with pytest.raises(asyncio.CancelledError):
        await funnel_cancel.search("demo_coser", expand_remote=True)

    # load_ig_selectors missing file returns empty lists.
    assert load_ig_selectors(tmp_path / "missing_selectors.yaml") == {
        "search_input": [],
        "search_result_items": [],
    }
    # XHR JSON error triggers DOM fallback.
    selectors_path = Path(__file__).resolve().parents[2] / "config" / "ig_selectors.yaml"
    selectors = load_ig_selectors(selectors_path)
    page_err = _FakePage(
        locators={
            selectors["search_input"][0]: _FakeLocator([{"tag": "input"}]),
            selectors["search_result_items"][0]: _FakeLocator(
                [{"href": "/fallback_user/", "text": "Fallback"}]
            ),
        },
        xhr_response=_FakeResponse(
            "https://www.instagram.com/api/v1/web/search/topsearch/?q=x",
            None,
            raise_json=True,
        ),
    )
    backend = PlaywrightIgCdpBackend(
        selectors_path=selectors_path,
        runtime_dir=tmp_path,
        timeout_ms=100,
        playwright_factory=lambda: _FakePlaywrightCM(page_err),
    )
    dom_resp = await backend.search("fallback_user")
    assert "cdp_xhr" in dom_resp.degraded_sources
    assert dom_resp.items[0].value == "fallback_user"

    # Auth required after XHR step still captures screenshot.
    page_post_auth = _FakePage(
        url="https://www.instagram.com/two_factor",
        locators={},
    )
    backend_auth = PlaywrightIgCdpBackend(
        selectors_path=selectors_path,
        runtime_dir=tmp_path,
        timeout_ms=100,
        playwright_factory=lambda: _FakePlaywrightCM(page_post_auth),
    )
    auth_resp = await backend_auth.search("demo")
    assert auth_resp.status == "auth_required"

    # Malformed selector YAML and non-dict topsearch/DOM entries + DOM caching path.
    bad_sel = tmp_path / "bad_sel.yaml"
    bad_sel.write_text("- not-a-dict\n", encoding="utf-8")
    assert load_ig_selectors(bad_sel) == {"search_input": [], "search_result_items": []}
    bad_sel.write_text("selectors: []\n", encoding="utf-8")
    assert load_ig_selectors(bad_sel) == {"search_input": [], "search_result_items": []}

    parsed_ts = parse_topsearch_payload(
        "alpha",
        {"users": ["bad", {"user": "bad"}, {"user": {"username": ""}}, {"user": {"username": "alpha_cos"}}]},
    )
    assert [i.value for i in parsed_ts] == ["alpha_cos"]
    assert parse_dom_search_entries("q", [{"href": "/invalid handle!/", "text": "x"}]) == []

    # L3 returns cdp_dom items -> persisted under cdp_dom cache key.
    dom_only_item = SearchItem(
        value="dom_cached_user",
        label="[IG-DOM] @dom_cached_user",
        source="cdp_dom",
        score=0.92,
        needs_confirm=True,
    )
    funnel_dom_cache = IgFunnelProvider(
        store,
        db_path=db_path,
        cdp_backend=_MockCdpBackend(
            SearchResponse(status="ok", items=[dom_only_item], degraded_sources=["cdp_xhr"])
        ),
    )
    dom_cache_resp = await funnel_dom_cache.search("dom_cached_user", expand_remote=True)
    assert dom_cache_resp.items[0].source == "cdp_dom"
    assert read_search_cache(db_path, build_cache_key("ig_handle", "cdp_dom", "dom_cached_user")) is not None

    # L2 DomainGuard rejection degrades gracefully.
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda r: httpx.Response(200))) as client:
        funnel_guard = IgFunnelProvider(
            store,
            db_path=db_path,
            token_path=tok,
            enable_business_discovery=True,
            http_client=client,
            domain_guard=DomainGuard(allowed_domains=["example.com"]),
            cdp_backend=_MockCdpBackend(SearchResponse(status="ok", items=[])),
        )
        guard_resp = await funnel_guard.search("demo_coser", expand_remote=True)
        assert "official_api" in guard_resp.degraded_sources


def test_known_handles_extra_edge_branches(tmp_path: Path) -> None:
    """Cover non-dict YAML, blank/non-string aliases, min_score filtering, and search() dispatch."""
    p = tmp_path / "weird.yaml"
    p.write_text("- just\n- a\n- list\n", encoding="utf-8")
    assert KnownHandlesStore(p).load().handles == []

    p.write_text(
        "handles:\n"
        "  - not-a-dict\n"
        "  - handle: ''\n"
        "  - handle: '@alpha'\n"
        "    aliases: ['', 123, 'AlphaAlias']\n"
        "    default_hashtags: ['  ', '#tag']\n"
        "work_character_history:\n"
        "  works: ['Frieren']\n"
        "  characters: ['Fern']\n",
        encoding="utf-8",
    )
    store = KnownHandlesStore(p)
    data = store.load()
    assert len(data.handles) == 1
    assert data.handles[0].handle == "alpha"
    assert data.handles[0].aliases == ["AlphaAlias"]
    assert data.handles[0].default_hashtags == ["#tag"]
    assert store.search("", "ig_handle") == []
    assert store.search("zzz_no_match", "ig_handle") == []
    assert store.search("zzz_no_match", "work") == []
    assert store.search("Fern", "character")[0].value == "Fern"
    assert store.search("Frieren", "work")[0].value == "Frieren"

