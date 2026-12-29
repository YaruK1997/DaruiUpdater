"""Unit tests for ``InstagramBrowserAdapter`` (publish, native schedule, login, health)."""

from __future__ import annotations

import datetime as dt
import stat
from pathlib import Path
from typing import Any

import pytest

from darui.execution.browser_adapter import (
    InstagramBrowserAdapter,
    _extract_post_permalink,
    _option_matches_handle,
    load_selector_map,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SELECTORS_PATH = REPO_ROOT / "config" / "ig_selectors.yaml"


class _FakeLocator:
    def __init__(
        self,
        *,
        visible: bool = True,
        text: str = "",
        on_click: Any = None,
        on_fill: Any = None,
        on_set_files: Any = None,
        items: list[_FakeLocator] | None = None,
    ) -> None:
        self._visible = visible
        self._text = text
        self._on_click = on_click
        self._on_fill = on_fill
        self._on_set_files = on_set_files
        self._items = items

    @property
    def first(self) -> _FakeLocator:
        if self._items:
            return self._items[0]
        return self

    async def count(self) -> int:
        if self._items is not None:
            return len(self._items)
        return 1

    async def is_visible(self) -> bool:
        return self._visible

    async def inner_text(self) -> str:
        return self._text

    def nth(self, idx: int) -> _FakeLocator:
        if self._items is not None:
            return self._items[idx]
        return self

    async def click(self) -> None:
        if self._on_click is not None:
            self._on_click()

    async def fill(self, value: str) -> None:
        if self._on_fill is not None:
            self._on_fill(value)

    async def set_input_files(self, files: list[str]) -> None:
        if self._on_set_files is not None:
            self._on_set_files(files)


class _EmptyLocator:
    @property
    def first(self) -> _EmptyLocator:
        return self

    async def count(self) -> int:
        return 0

    async def is_visible(self) -> bool:
        return False


class _FakeKeyboard:
    def __init__(self, log: list[str]) -> None:
        self._log = log

    async def insert_text(self, text: str) -> None:
        self._log.append(f"insert:{text}")

    async def press(self, key: str) -> None:
        self._log.append(f"press:{key}")


class _FakePage:
    def __init__(self, url: str, elements: dict[str, _FakeLocator], log: list[str]) -> None:
        self.url = url
        self._elements = elements
        self._log = log
        self.keyboard = _FakeKeyboard(log)
        self.screenshots: list[str] = []

    async def goto(self, url: str, wait_until: str = "domcontentloaded", timeout: int = 5000) -> None:
        self._log.append(f"goto:{url}")
        self.url = url

    def locator(self, selector: str) -> Any:
        return self._elements.get(selector, _EmptyLocator())

    async def screenshot(self, path: str) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_bytes(b"png")
        self.screenshots.append(path)


class _FakeContext:
    def __init__(
        self,
        page: _FakePage,
        cookies: list[dict[str, Any]] | None = None,
        on_cookies: Any = None,
    ) -> None:
        self.pages = [page]
        self.closed = False
        self._cookies = cookies if cookies is not None else [{"name": "sessionid", "value": "sess_ok"}]
        self._on_cookies = on_cookies

    async def new_page(self) -> _FakePage:
        return self.pages[0]

    async def cookies(self, urls: list[str] | None = None) -> list[dict[str, Any]]:
        if self._on_cookies is not None:
            return list(self._on_cookies())
        return list(self._cookies)

    async def close(self) -> None:
        self.closed = True


class _FakePlaywrightManager:
    def __init__(
        self,
        page: _FakePage,
        launches: list[dict[str, Any]],
        *,
        cookies: list[dict[str, Any]] | None = None,
        on_cookies: Any = None,
    ) -> None:
        self._page = page
        self._launches = launches
        self.context = _FakeContext(page, cookies=cookies, on_cookies=on_cookies)

    async def __aenter__(self) -> Any:
        return self

    async def __aexit__(self, *args: Any) -> None:
        return None

    @property
    def chromium(self) -> Any:
        outer = self

        class _Chromium:
            async def launch_persistent_context(self, **kwargs: Any) -> _FakeContext:
                outer._launches.append(kwargs)
                return outer.context

        return _Chromium()


async def _no_jitter(a: float, b: float) -> None:
    return None


def test_helpers_and_selector_loading() -> None:
    sel_map = load_selector_map(SELECTORS_PATH)
    assert "create_button" in sel_map
    assert "share_button" in sel_map
    assert _option_matches_handle("Alice (@alice_cos)", "alice_cos") is True
    assert _option_matches_handle("Alice (@alice_cos_2)", "alice_cos") is False
    assert _extract_post_permalink("https://www.instagram.com/p/AbC123/") == (
        "AbC123",
        "https://www.instagram.com/p/AbC123/",
    )


@pytest.mark.asyncio
async def test_headless_publish_post_persistent_context_0700(tmp_path: Path) -> None:
    log: list[str] = []
    uploaded: list[str] = []
    launches: list[dict[str, Any]] = []
    profile_dir = tmp_path / ".runtime" / "browser_profile"

    elements = {
        'svg[aria-label="New post"]': _FakeLocator(on_click=lambda: log.append("create")),
        'input[type="file"]': _FakeLocator(on_set_files=lambda f: uploaded.extend(f)),
        'button:has-text("Next")': _FakeLocator(on_click=lambda: log.append("next")),
        'div[role="textbox"][aria-label*="caption" i]': _FakeLocator(on_click=lambda: log.append("caption")),
        'button:has-text("Share")': _FakeLocator(
            on_click=lambda: (log.append("share"), setattr(page, "url", "https://www.instagram.com/p/DARUI42/"))
        ),
        'text="Your post has been shared."': _FakeLocator(),
    }
    page = _FakePage("https://www.instagram.com/", elements, log)
    adapter = InstagramBrowserAdapter(
        profile_dir=profile_dir,
        headless=True,
        selectors_path=SELECTORS_PATH,
        runtime_dir=tmp_path / ".runtime",
        playwright_factory=lambda: _FakePlaywrightManager(page, launches),
        jitter_fn=_no_jitter,
    )

    img = tmp_path / "img.jpg"
    img.write_bytes(b"jpg")
    res = await adapter.publish_post(
        media_paths=[img],
        caption="Hello cosplay",
        mention_mode="plain",
    )
    assert res.status == "PUBLISHED"
    assert res.track_used == "headless_browser"
    assert res.ig_media_id == "DARUI42"
    assert res.ig_permalink == "https://www.instagram.com/p/DARUI42/"
    assert uploaded == [str(img)]
    assert launches[0]["headless"] is True
    assert launches[0]["channel"] == "chromium"
    assert launches[0]["user_data_dir"] == str(profile_dir)
    assert stat.S_IMODE(profile_dir.stat().st_mode) == 0o700


@pytest.mark.asyncio
async def test_headless_auth_challenge_pauses_and_captures_screenshot(tmp_path: Path) -> None:
    log: list[str] = []
    page = _FakePage("https://www.instagram.com/accounts/login/", {}, log)
    adapter = InstagramBrowserAdapter(
        profile_dir=tmp_path / "profile",
        selectors_path=SELECTORS_PATH,
        runtime_dir=tmp_path / ".runtime",
        page_factory=lambda: _async_val(page),
        jitter_fn=_no_jitter,
        now_fn=lambda: dt.datetime(2026, 12, 29, 1, 2, 3, tzinfo=dt.timezone.utc),
    )
    res = await adapter.publish_post(media_paths=[], caption="x")
    assert res.status == "PAUSED_AUTH_REQUIRED"
    assert res.error_code == "PAUSED_AUTH_REQUIRED"
    assert res.screenshot_path is not None
    assert res.screenshot_path.exists()


async def _async_val(value: Any) -> Any:
    return value


@pytest.mark.asyncio
async def test_headless_schedule_native_post(tmp_path: Path) -> None:
    log: list[str] = []
    filled: list[str] = []
    elements = {
        'svg[aria-label="New post"]': _FakeLocator(on_click=lambda: log.append("create")),
        'input[type="file"]': _FakeLocator(on_set_files=lambda f: log.append(f"files:{len(f)}")),
        'button:has-text("Advanced settings")': _FakeLocator(on_click=lambda: log.append("adv")),
        'input[type="checkbox"][aria-label*="Schedule"]': _FakeLocator(on_click=lambda: log.append("toggle")),
        'input[type="date"]': _FakeLocator(on_fill=lambda v: filled.append(f"date:{v}")),
        'input[type="time"]': _FakeLocator(on_fill=lambda v: filled.append(f"time:{v}")),
        'button:text-is("Schedule")': _FakeLocator(on_click=lambda: log.append("schedule")),
        'text=/Your post has been scheduled/i': _FakeLocator(),
    }
    page = _FakePage("https://www.instagram.com/", elements, log)
    adapter = InstagramBrowserAdapter(
        profile_dir=tmp_path / "profile",
        selectors_path=SELECTORS_PATH,
        runtime_dir=tmp_path / ".runtime",
        page_factory=lambda: _async_val(page),
        jitter_fn=_no_jitter,
    )
    res = await adapter.schedule_native_post(
        media_paths=[tmp_path / "a.jpg"],
        caption="scheduled post",
        schedule_at=dt.datetime(2026, 12, 30, 10, 0, tzinfo=dt.timezone.utc),
    )
    assert res.status == "SCHEDULED_ON_IG"
    assert res.track_used == "ig_native"
    assert "date:2026-12-30" in filled
    assert "time:18:00" in filled  # Asia/Taipei UTC+8


@pytest.mark.asyncio
async def test_interactive_login_forces_headed_and_check_session_health(tmp_path: Path) -> None:
    profile_dir = tmp_path / "profile"
    launches: list[dict[str, Any]] = []
    elements = {'svg[aria-label="New post"]': _FakeLocator()}
    page = _FakePage("https://www.instagram.com/", elements, [])

    adapter = InstagramBrowserAdapter(
        profile_dir=profile_dir,
        headless=True,
        selectors_path=SELECTORS_PATH,
        runtime_dir=tmp_path / ".runtime",
        playwright_factory=lambda: _FakePlaywrightManager(page, launches),
        jitter_fn=_no_jitter,
    )

    health_empty = await adapter.check_session_health()
    assert health_empty.ok is False
    assert health_empty.profile_exists is False

    login_res = await adapter.interactive_login(timeout_seconds=10, poll_interval_seconds=0.01)
    assert login_res.ok is True
    assert launches[0]["headless"] is False
    assert launches[0]["channel"] == "chromium"

    # Simulate Chromium saving profile files.
    (profile_dir / "Cookies").write_bytes(b"sqlite")
    health_ok = await adapter.check_session_health(probe_live=True)
    assert health_ok.ok is True
    assert health_ok.logged_in is True
    assert launches[1]["channel"] == "chromium"


@pytest.mark.asyncio
async def test_interactive_login_waits_for_sessionid_cookie(tmp_path: Path) -> None:
    """interactive_login waits until Instagram writes a non-empty sessionid cookie."""
    profile_dir = tmp_path / "profile"
    launches: list[dict[str, Any]] = []
    elements = {'svg[aria-label="New post"]': _FakeLocator()}
    page = _FakePage("https://www.instagram.com/", elements, [])
    calls = {"n": 0}

    def _dynamic_cookies() -> list[dict[str, Any]]:
        calls["n"] += 1
        if calls["n"] < 3:
            return [{"name": "csrftoken", "value": "abc"}]
        return [{"name": "csrftoken", "value": "abc"}, {"name": "sessionid", "value": "real"}]

    adapter = InstagramBrowserAdapter(
        profile_dir=profile_dir,
        headless=True,
        selectors_path=SELECTORS_PATH,
        runtime_dir=tmp_path / ".runtime",
        playwright_factory=lambda: _FakePlaywrightManager(
            page, launches, on_cookies=_dynamic_cookies
        ),
        jitter_fn=_no_jitter,
    )
    login_res = await adapter.interactive_login(timeout_seconds=5, poll_interval_seconds=0.01)
    assert login_res.ok is True
    assert calls["n"] >= 3


@pytest.mark.asyncio
async def test_check_session_health_hydration_wait_and_root_login_detection(tmp_path: Path) -> None:
    """check_session_health waits for SPA hydration and detects login form on '/'."""
    profile_dir = tmp_path / "profile"
    profile_dir.mkdir(parents=True)
    (profile_dir / "Cookies").write_bytes(b"sqlite")

    # 1) Root '/' displaying div[aria-label="Log In"] immediately reports logged_in=False.
    login_page = _FakePage(
        "https://www.instagram.com/",
        {'div[aria-label="Log In"]': _FakeLocator()},
        [],
    )
    adapter_login = InstagramBrowserAdapter(
        profile_dir=profile_dir,
        selectors_path=SELECTORS_PATH,
        runtime_dir=tmp_path / ".runtime",
        playwright_factory=lambda: _FakePlaywrightManager(login_page, [], cookies=[]),
        jitter_fn=_no_jitter,
    )
    res_login = await adapter_login.check_session_health(
        probe_live=True, hydration_timeout_seconds=0.5, poll_interval_seconds=0.01
    )
    assert res_login.ok is False
    assert res_login.logged_in is False

    # 2) Delayed React hydration: nav marker appears on the 3rd probe.
    class _DelayedLocator(_FakeLocator):
        def __init__(self) -> None:
            super().__init__()
            self._checks = 0

        async def count(self) -> int:
            self._checks += 1
            return 1 if self._checks >= 3 else 0

    delayed_page = _FakePage(
        "https://www.instagram.com/",
        {'svg[aria-label="New post"]': _DelayedLocator()},
        [],
    )
    adapter_delayed = InstagramBrowserAdapter(
        profile_dir=profile_dir,
        selectors_path=SELECTORS_PATH,
        runtime_dir=tmp_path / ".runtime",
        playwright_factory=lambda: _FakePlaywrightManager(delayed_page, []),
        jitter_fn=_no_jitter,
    )
    res_delayed = await adapter_delayed.check_session_health(
        probe_live=True, hydration_timeout_seconds=1.0, poll_interval_seconds=0.01
    )
    assert res_delayed.ok is True
    assert res_delayed.logged_in is True

    # 3) Nav marker present but missing sessionid cookie -> reports missing cookie.
    ok_nav_page = _FakePage(
        "https://www.instagram.com/",
        {'svg[aria-label="New post"]': _FakeLocator()},
        [],
    )
    adapter_no_cookie = InstagramBrowserAdapter(
        profile_dir=profile_dir,
        selectors_path=SELECTORS_PATH,
        runtime_dir=tmp_path / ".runtime",
        playwright_factory=lambda: _FakePlaywrightManager(ok_nav_page, [], cookies=[]),
        jitter_fn=_no_jitter,
    )
    res_no_cookie = await adapter_no_cookie.check_session_health(
        probe_live=True, hydration_timeout_seconds=0.05, poll_interval_seconds=0.01
    )
    assert res_no_cookie.ok is False
    assert res_no_cookie.logged_in is False
    assert "sessionid" in res_no_cookie.detail


def test_heal_stale_browser_profile_locks(tmp_path: Path) -> None:
    """v0.6.2: Heal stale Singleton* locks (incl. broken symlink) only when no matching PID lives."""
    from darui.execution.browser_adapter import heal_stale_browser_profile_locks

    profile_dir = tmp_path / "browser_profile"
    profile_dir.mkdir(parents=True)
    lock_file = profile_dir / "SingletonLock"
    sock_link = profile_dir / "SingletonSocket"
    cookie_file = profile_dir / "SingletonCookie"
    lock_file.write_text("stale", encoding="utf-8")
    sock_link.symlink_to(tmp_path / "nonexistent.sock")
    cookie_file.write_text("123", encoding="utf-8")

    # 1) Personal Chrome using a different --user-data-dir must NOT block healing our profile.
    personal_ps = '12345 /Applications/Google Chrome.app/Contents/MacOS/Google Chrome --user-data-dir="/Users/yaru/Library/Application Support/Google/Chrome"\n'
    healed = heal_stale_browser_profile_locks(profile_dir, ps_runner=lambda: personal_ps)
    assert healed.active_pids == ()
    assert set(healed.removed_locks) == {"SingletonLock", "SingletonSocket", "SingletonCookie"}
    assert not lock_file.exists()
    assert not sock_link.is_symlink()
    assert not cookie_file.exists()

    # 2) Active PID matching our dedicated profile (even via /private prefix) prevents lock deletion.
    lock_file.write_text("active", encoding="utf-8")
    private_path = f"/private{profile_dir.resolve()}" if not str(profile_dir.resolve()).startswith("/private") else str(profile_dir.resolve())
    active_ps = f"67890 /path/to/chromium --user-data-dir={private_path} --headless=new\n"
    skipped = heal_stale_browser_profile_locks(profile_dir, ps_runner=lambda: active_ps)
    assert skipped.active_pids == (67890,)
    assert skipped.removed_locks == ()
    assert skipped.skipped_reason == "active_browser_process"
    assert lock_file.exists()


@pytest.mark.asyncio
async def test_check_selectors_readonly_offline_and_live(tmp_path: Path) -> None:
    """v0.6.2: Read-only selector audit supports offline, live OK (search_nav), drift, and auth_required."""
    profile_dir = tmp_path / "profile"
    adapter_offline = InstagramBrowserAdapter(
        profile_dir=profile_dir,
        selectors_path=SELECTORS_PATH,
        runtime_dir=tmp_path / ".runtime",
    )
    offline_rep = await adapter_offline.check_selectors_readonly(live=False)
    assert offline_rep.ok is True
    assert offline_rep.mode == "offline"
    assert len(offline_rep.probes) >= 3

    # Live OK: create_button present + search_nav present (search_input drawer closed)
    ok_page = _FakePage(
        "https://www.instagram.com/",
        {
            'svg[aria-label="New post"]': _FakeLocator(),
            'a[aria-label="Search"]': _FakeLocator(),
        },
        [],
    )
    adapter_ok = InstagramBrowserAdapter(
        profile_dir=profile_dir,
        selectors_path=SELECTORS_PATH,
        runtime_dir=tmp_path / ".runtime",
        page_factory=lambda: _async_val(ok_page),
    )
    ok_rep = await adapter_ok.check_selectors_readonly(
        live=True, hydration_timeout_seconds=0.05, poll_interval_seconds=0.01
    )
    assert ok_rep.ok is True
    assert ok_rep.auth_required is False

    # Live drift: create_button missing -> fail
    drift_page = _FakePage(
        "https://www.instagram.com/",
        {'a[aria-label="Search"]': _FakeLocator()},
        [],
    )
    adapter_drift = InstagramBrowserAdapter(
        profile_dir=profile_dir,
        selectors_path=SELECTORS_PATH,
        runtime_dir=tmp_path / ".runtime",
        page_factory=lambda: _async_val(drift_page),
    )
    drift_rep = await adapter_drift.check_selectors_readonly(
        live=True, hydration_timeout_seconds=0.05, poll_interval_seconds=0.01
    )
    assert drift_rep.ok is False
    by_key = {p.key: p for p in drift_rep.probes}
    assert by_key["create_button"].status == "fail"

    # Live auth challenge -> auth_required=True
    auth_page = _FakePage("https://www.instagram.com/accounts/login/", {}, [])
    adapter_auth = InstagramBrowserAdapter(
        profile_dir=profile_dir,
        selectors_path=SELECTORS_PATH,
        runtime_dir=tmp_path / ".runtime",
        page_factory=lambda: _async_val(auth_page),
    )
    auth_rep = await adapter_auth.check_selectors_readonly(
        live=True, hydration_timeout_seconds=0.05, poll_interval_seconds=0.01
    )
    assert auth_rep.ok is False
    assert auth_rep.auth_required is True
