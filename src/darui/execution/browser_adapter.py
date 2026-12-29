"""Playwright persistent headless browser Instagram adapter (publish, native schedule, login).

All Instagram Web DOM selectors are loaded externally from ``config/ig_selectors.yaml``.
Login/2FA/CAPTCHA challenges are captured to ``.runtime/screenshots/auth_<ts>.png`` and
returned as ``PAUSED_AUTH_REQUIRED`` with no bypass attempts.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import os
import re
import subprocess  # nosec B404
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import yaml

from darui.core.guards import DomainGuard, human_jitter
from darui.core.templates import build_mention_segments
from darui.providers.ig_funnel import (
    DEFAULT_BROWSER_PROFILE_DIR,
    DEFAULT_RUNTIME_DIR,
    DEFAULT_SELECTORS_PATH,
    IG_HOME_URL,
    capture_auth_screenshot,
    detect_auth_required_page,
)

logger = logging.getLogger(__name__)

BrowserStatus = Literal["PUBLISHED", "SCHEDULED_ON_IG", "PAUSED_AUTH_REQUIRED", "FAILED"]

_AT_TOKEN_RE = re.compile(r"@([A-Za-z0-9._]+)")
_IG_POST_URL_RE = re.compile(r"https?://(?:www\.)?instagram\.com/(?:p|reel)/([A-Za-z0-9_-]+)/?")
_EXTRA_AUTH_URL_MARKERS: tuple[str, ...] = ("/accounts/suspended",)
_DATE_HINT_KEYWORDS: tuple[str, ...] = ("date", "日期")
_TIME_HINT_KEYWORDS: tuple[str, ...] = ("time", "時間", "時刻")
_PROFILE_DIR_MODE = 0o700
_SINGLETON_LOCK_NAMES: tuple[str, ...] = ("SingletonLock", "SingletonSocket", "SingletonCookie")
_USER_DATA_DIR_RE = re.compile(r"--user-data-dir=(?:\"([^\"]+)\"|'([^']+)'|(\S+))")
_TEXT_ONLY_SELECTOR_KEYS: frozenset[str] = frozenset({"profile_not_found_texts"})


@dataclass(frozen=True)
class ProfileHealReport:
    """Result returned by ``heal_stale_browser_profile_locks()``."""

    profile_dir: Path
    active_pids: tuple[int, ...] = ()
    removed_locks: tuple[str, ...] = ()
    skipped_reason: str | None = None


@dataclass(frozen=True)
class SelectorProbeEntry:
    """Single read-only probe entry inside ``SelectorAuditReport``."""

    key: str
    status: Literal["ok", "warn", "fail"]
    candidate_count: int
    matched_selector: str | None = None
    detail: str = ""


@dataclass(frozen=True)
class SelectorAuditReport:
    """Read-only selector health audit report (offline or live headless)."""

    ok: bool
    mode: Literal["offline", "live"]
    selectors_path: Path
    probes: list[SelectorProbeEntry]
    auth_required: bool = False
    detail: str = ""


@dataclass(frozen=True)
class BrowserPublishResult:
    """Result returned by ``InstagramBrowserAdapter`` publish or native-schedule actions."""

    status: BrowserStatus
    track_used: str
    ig_media_id: str | None = None
    ig_permalink: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    screenshot_path: Path | None = None


@dataclass(frozen=True)
class BrowserLoginResult:
    """Result returned by ``InstagramBrowserAdapter.interactive_login()``."""

    ok: bool
    profile_dir: Path
    message: str


@dataclass(frozen=True)
class BrowserSessionHealth:
    """Health summary for the persistent Playwright browser profile."""

    ok: bool
    profile_exists: bool
    logged_in: bool | None
    profile_dir: Path
    detail: str


def load_selector_map(selectors_path: Path | str = DEFAULT_SELECTORS_PATH) -> dict[str, list[str]]:
    """Load all Instagram Web DOM selector lists from ``config/ig_selectors.yaml`` (§4.6)."""
    target = Path(selectors_path)
    if not target.is_file():
        return {}
    raw = yaml.safe_load(target.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return {}
    selectors = raw.get("selectors")
    if not isinstance(selectors, dict):
        return {}
    result: dict[str, list[str]] = {}
    for key, value in selectors.items():
        if isinstance(value, list):
            result[str(key)] = [
                str(item) for item in value if isinstance(item, str) and item.strip()
            ]
    return result


def _option_matches_handle(raw_text: str, target_handle: str) -> bool:
    """Return ``True`` iff option text contains an exact case-insensitive handle match."""
    target = target_handle.lstrip("@").strip().lower()
    if not target or not raw_text:
        return False
    text = raw_text.strip()
    at_tokens = [match.group(1).lower() for match in _AT_TOKEN_RE.finditer(text)]
    if at_tokens:
        return target in at_tokens
    lines = [line.strip().lstrip("@").lower() for line in text.splitlines() if line.strip()]
    return target in lines


def _extract_post_permalink(url: str) -> tuple[str | None, str | None]:
    """Extract ``(media_id, permalink)`` if the page URL directly exposes a post/reel URL."""
    match = _IG_POST_URL_RE.search(url or "")
    if not match:
        return (None, None)
    return (match.group(1), match.group(0))


def _partition_datetime_selectors(selectors: Sequence[str]) -> tuple[list[str], list[str]]:
    """Split YAML ``schedule_datetime`` selectors into date and time groups."""
    date_sels: list[str] = []
    time_sels: list[str] = []
    for sel in selectors:
        lowered = sel.lower()
        if any(k in lowered for k in _DATE_HINT_KEYWORDS):
            date_sels.append(sel)
        elif any(k in lowered for k in _TIME_HINT_KEYWORDS):
            time_sels.append(sel)
    return (date_sels, time_sels)


def load_health_probe_keys(selectors_path: Path | str = DEFAULT_SELECTORS_PATH) -> list[str]:
    """Load ``health_probe_keys`` list from ``config/ig_selectors.yaml``."""
    target = Path(selectors_path)
    if not target.is_file():
        return []
    raw = yaml.safe_load(target.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        return []
    keys = raw.get("health_probe_keys")
    if not isinstance(keys, list):
        return []
    return [str(k).strip() for k in keys if isinstance(k, str) and k.strip()]


def _normalize_profile_path(raw: str | Path) -> str:
    """Normalize path across macOS ``/private`` symlink prefixes for exact comparison."""
    text = str(Path(raw).expanduser().resolve()).rstrip("/")
    if text.startswith("/private/"):
        text = text[len("/private") :]
    return text or "/"


def _default_ps_runner() -> str:
    """List running processes using a fixed argument vector (no shell)."""
    proc = subprocess.run(  # nosec B603 B607
        ["ps", "-ww", "-eo", "pid=,command="],
        capture_output=True,
        text=True,
        timeout=5,
        check=False,
    )
    return proc.stdout if proc.returncode == 0 else ""


def heal_stale_browser_profile_locks(
    profile_dir: Path | str,
    *,
    ps_runner: Callable[[], str] | None = None,
) -> ProfileHealReport:
    """Remove orphaned Chromium Singleton* lock files ONLY for this dedicated ``profile_dir``."""
    target = Path(profile_dir)
    if not target.is_dir():
        return ProfileHealReport(profile_dir=target, skipped_reason="profile_missing")

    norm_target = _normalize_profile_path(target)
    runner = ps_runner if ps_runner is not None else _default_ps_runner
    active_pids: list[int] = []
    try:
        ps_output = runner()
    except (OSError, subprocess.SubprocessError) as exc:
        logger.warning("Could not inspect processes for profile lock healing: %s", exc)
        return ProfileHealReport(profile_dir=target, skipped_reason="ps_unavailable")

    for line in ps_output.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        parts = stripped.split(None, 1)
        if len(parts) < 2:
            continue
        raw_pid, cmdline = parts
        if not raw_pid.isdigit():
            continue
        match = _USER_DATA_DIR_RE.search(cmdline)
        if match is None:
            continue
        raw_dir = match.group(1) or match.group(2) or match.group(3) or ""
        if not raw_dir:
            continue
        if _normalize_profile_path(raw_dir) == norm_target:
            active_pids.append(int(raw_pid))

    if active_pids:
        return ProfileHealReport(
            profile_dir=target,
            active_pids=tuple(active_pids),
            skipped_reason="active_browser_process",
        )

    removed: list[str] = []
    for lock_name in _SINGLETON_LOCK_NAMES:
        lock_path = target / lock_name
        if os.path.lexists(lock_path):
            try:
                lock_path.unlink()
                removed.append(lock_name)
                logger.warning("Removed stale Chromium lock file: %s", lock_path)
            except OSError as exc:
                logger.warning("Failed to remove stale lock %s: %s", lock_path, exc)

    return ProfileHealReport(
        profile_dir=target,
        active_pids=(),
        removed_locks=tuple(removed),
    )


def _ensure_profile_dir(profile_dir: Path) -> None:
    profile_dir.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(profile_dir, _PROFILE_DIR_MODE)
    except OSError:
        logger.debug("Could not tighten permissions on profile_dir=%s", profile_dir)


def _profile_has_content(profile_dir: Path) -> bool:
    if not profile_dir.is_dir():
        return False
    try:
        return any(profile_dir.iterdir())
    except OSError:
        return False


async def _has_session_cookie(context: Any) -> bool:
    """Return True iff ``context`` holds a non-empty Instagram ``sessionid`` cookie."""
    cookies_fn = getattr(context, "cookies", None)
    if not callable(cookies_fn):
        return True
    try:
        cookies = await cookies_fn([IG_HOME_URL])
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        logger.debug("Could not inspect browser cookies: %s", exc)
        return False
    for cookie in cookies or ():
        if (
            isinstance(cookie, dict)
            and str(cookie.get("name") or "") == "sessionid"
            and bool(str(cookie.get("value") or "").strip())
        ):
            return True
    return False


class InstagramBrowserAdapter:
    """Drives Instagram Web via Playwright persistent context (headless by default)."""

    def __init__(
        self,
        *,
        profile_dir: Path | str = DEFAULT_BROWSER_PROFILE_DIR,
        headless: bool = True,
        selectors_path: Path | str = DEFAULT_SELECTORS_PATH,
        runtime_dir: Path | str = DEFAULT_RUNTIME_DIR,
        timezone_name: str = "Asia/Taipei",
        action_timeout_ms: int = 15_000,
        viewport_width: int = 1280,
        viewport_height: int = 900,
        playwright_factory: Any | None = None,
        page_factory: Callable[[], Awaitable[Any]] | None = None,
        jitter_fn: Callable[[float, float], Awaitable[None]] = human_jitter,
        now_fn: Callable[[], dt.datetime] | None = None,
        domain_guard: DomainGuard | None = None,
    ) -> None:
        self._profile_dir = Path(profile_dir)
        self._headless = bool(headless)
        self._selectors_path = Path(selectors_path)
        self._runtime_dir = Path(runtime_dir)
        self._timezone_name = timezone_name
        self._action_timeout_ms = int(action_timeout_ms)
        self._viewport_width = int(viewport_width)
        self._viewport_height = int(viewport_height)
        self._playwright_factory = playwright_factory
        self._page_factory = page_factory
        self._jitter = jitter_fn
        self._now_fn = now_fn
        self._domain_guard = domain_guard or DomainGuard()

    @property
    def profile_dir(self) -> Path:
        return self._profile_dir

    @property
    def headless(self) -> bool:
        return self._headless

    def _selectors(self) -> dict[str, list[str]]:
        return load_selector_map(self._selectors_path)

    def _get_playwright_factory(self) -> Any:
        if self._playwright_factory is None:
            from playwright.async_api import async_playwright

            return async_playwright
        return self._playwright_factory

    async def _check_auth_challenge(self, page: Any, *, track: str) -> BrowserPublishResult | None:
        """Detect login, 2FA, suspension, or CAPTCHA challenge without bypassing."""
        current_url = str(getattr(page, "url", "") or "").lower()
        extra_hit = any(marker in current_url for marker in _EXTRA_AUTH_URL_MARKERS)
        if extra_hit or await detect_auth_required_page(page):
            now = self._now_fn() if self._now_fn is not None else None
            shot_path = await capture_auth_screenshot(page, self._runtime_dir, now=now)
            return BrowserPublishResult(
                status="PAUSED_AUTH_REQUIRED",
                track_used=track,
                error_code="PAUSED_AUTH_REQUIRED",
                error_message="Instagram 要求人工登入、2FA 或 CAPTCHA 驗證，已截圖並暫停執行（請先執行 darui browser login）",
                screenshot_path=shot_path,
            )
        return None

    async def _find_first_visible(
        self,
        root: Any,
        selectors: Sequence[str],
        *,
        allow_hidden: bool = False,
    ) -> Any | None:
        for sel in selectors:
            try:
                loc = root.locator(sel).first
                if await loc.count() <= 0:
                    continue
                if allow_hidden or await loc.is_visible():
                    return loc
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Browser selector probe failed (%s): %s", sel, exc)
        return None

    async def _find_matching_option(
        self,
        page: Any,
        option_selectors: Sequence[str],
        handle: str,
    ) -> Any | None:
        for sel in option_selectors:
            try:
                loc = page.locator(sel)
                count = await loc.count()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.debug("Browser option selector probe failed (%s): %s", sel, exc)
                continue
            for idx in range(count):
                opt = loc.nth(idx)
                try:
                    if not await opt.is_visible():
                        continue
                    text = str(await opt.inner_text() or "")
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.debug("Browser option inspect failed (%s[%d]): %s", sel, idx, exc)
                    continue
                if _option_matches_handle(text, handle):
                    return opt
        return None

    async def _type_caption(
        self,
        page: Any,
        caption_box: Any,
        caption: str,
        mention_mode: Literal["typeahead", "plain"],
        option_selectors: Sequence[str],
    ) -> None:
        await caption_box.click()
        await self._jitter(0.6, 1.5)
        if not caption:
            return

        segments = build_mention_segments(caption)
        has_mentions = any(kind == "mention" for kind, _ in segments)
        if mention_mode == "plain" or not has_mentions:
            await page.keyboard.insert_text(caption)
            await self._jitter(0.6, 1.5)
            return

        for kind, segment in segments:
            if kind == "text":
                await page.keyboard.insert_text(segment)
                continue
            await page.keyboard.insert_text(segment)
            matched = await self._find_matching_option(page, option_selectors, segment)
            if matched is not None:
                await matched.click()
            else:
                await page.keyboard.press("Escape")
        await self._jitter(0.6, 1.5)

    async def _apply_photo_tags(
        self,
        page: Any,
        selectors: dict[str, list[str]],
        handles: Sequence[str],
    ) -> None:
        if not handles:
            return
        tag_btn = await self._find_first_visible(page, selectors.get("tag_people_button", ()))
        if tag_btn is not None:
            await tag_btn.click()
            await self._jitter(0.6, 1.5)

        tag_input_selectors = selectors.get("tag_input", ())
        option_selectors = selectors.get("mention_options", ())
        for raw_handle in handles:
            handle = raw_handle.lstrip("@").strip()
            if not handle:
                continue
            tag_input = await self._find_first_visible(page, tag_input_selectors)
            if tag_input is None:
                logger.debug("Browser tag_input not visible; skipping remaining photo tags")
                return
            await tag_input.click()
            await page.keyboard.insert_text(handle)
            matched = await self._find_matching_option(page, option_selectors, handle)
            if matched is not None:
                await matched.click()
            else:
                await page.keyboard.press("Escape")
            await self._jitter(0.6, 1.5)

    async def _apply_collaborator(
        self,
        page: Any,
        selectors: dict[str, list[str]],
        collaborator: str | None,
    ) -> None:
        if not collaborator:
            return
        handle = collaborator.lstrip("@").strip()
        if not handle:
            return
        collab_btn = await self._find_first_visible(page, selectors.get("collaborator_button", ()))
        if collab_btn is not None:
            await collab_btn.click()
            await self._jitter(0.6, 1.5)

        collab_input = await self._find_first_visible(page, selectors.get("collaborator_input", ()))
        if collab_input is None:
            return
        await collab_input.click()
        await page.keyboard.insert_text(handle)
        matched = await self._find_matching_option(
            page, selectors.get("mention_options", ()), handle
        )
        if matched is not None:
            await matched.click()
            await self._jitter(0.6, 1.5)
            done_btn = await self._find_first_visible(
                page, selectors.get("collaborator_done_button", ())
            )
            if done_btn is not None:
                await done_btn.click()
                await self._jitter(0.6, 1.5)
        else:
            await page.keyboard.press("Escape")

    async def _configure_schedule(
        self,
        page: Any,
        selectors: dict[str, list[str]],
        schedule_at: dt.datetime,
    ) -> BrowserPublishResult | None:
        adv_btn = await self._find_first_visible(page, selectors.get("advanced_settings", ()))
        if adv_btn is not None:
            await adv_btn.click()
            await self._jitter(0.6, 1.5)

        toggle = await self._find_first_visible(page, selectors.get("schedule_toggle", ()))
        if toggle is None:
            return BrowserPublishResult(
                status="FAILED",
                track_used="ig_native",
                error_code="IG_NATIVE_UNAVAILABLE",
                error_message="找不到 Instagram 原生排程開關（schedule_toggle）",
            )
        await toggle.click()
        await self._jitter(0.6, 1.5)

        tz_aware = (
            schedule_at.replace(tzinfo=dt.timezone.utc)
            if schedule_at.tzinfo is None
            else schedule_at
        )
        local_dt = tz_aware.astimezone(ZoneInfo(self._timezone_name))
        date_sels, time_sels = _partition_datetime_selectors(
            selectors.get("schedule_datetime", ())
        )
        date_input = await self._find_first_visible(page, date_sels)
        if date_input is not None:
            await date_input.fill(local_dt.strftime("%Y-%m-%d"))
            await self._jitter(0.6, 1.5)

        time_input = await self._find_first_visible(page, time_sels)
        if time_input is not None:
            await time_input.fill(local_dt.strftime("%H:%M"))
            await self._jitter(0.6, 1.5)
        return None

    async def _run_with_page(
        self,
        page: Any,
        *,
        media_paths: Sequence[Path],
        caption: str,
        mention_mode: Literal["typeahead", "plain"],
        collaborator: str | None,
        photo_tags: Sequence[str],
        schedule_at: dt.datetime | None,
        track: str,
    ) -> BrowserPublishResult:
        selectors = self._selectors()
        home_url = self._domain_guard.check(IG_HOME_URL)

        if "instagram.com" not in str(getattr(page, "url", "") or ""):
            await page.goto(home_url, wait_until="domcontentloaded", timeout=self._action_timeout_ms)
            await self._jitter(0.6, 1.5)

        auth_pause = await self._check_auth_challenge(page, track=track)
        if auth_pause is not None:
            return auth_pause

        create_btn = await self._find_first_visible(page, selectors.get("create_button", ()))
        if create_btn is None:
            return BrowserPublishResult(
                status="FAILED",
                track_used=track,
                error_code="BROWSER_SELECTOR_NOT_FOUND",
                error_message="找不到建立貼文按鈕（create_button）",
            )
        await create_btn.click()
        await self._jitter(0.6, 1.5)

        post_submenu = await self._find_first_visible(page, selectors.get("post_submenu", ()))
        if post_submenu is not None:
            await post_submenu.click()
            await self._jitter(0.6, 1.5)

        file_input = await self._find_first_visible(
            page, selectors.get("file_input", ()), allow_hidden=True
        )
        if file_input is None:
            return BrowserPublishResult(
                status="FAILED",
                track_used=track,
                error_code="BROWSER_SELECTOR_NOT_FOUND",
                error_message="找不到檔案上傳欄位（file_input）",
            )
        await file_input.set_input_files([str(p) for p in media_paths])
        await self._jitter(0.6, 1.5)

        next_selectors = selectors.get("next_button", ())
        for _ in range(2):
            next_btn = await self._find_first_visible(page, next_selectors)
            if next_btn is None:
                break
            await next_btn.click()
            await self._jitter(0.6, 1.5)

        await self._apply_photo_tags(page, selectors, photo_tags)

        caption_box = await self._find_first_visible(page, selectors.get("caption_input", ()))
        if caption_box is not None:
            await self._type_caption(
                page,
                caption_box,
                caption,
                mention_mode,
                selectors.get("mention_options", ()),
            )

        await self._apply_collaborator(page, selectors, collaborator)

        auth_pause = await self._check_auth_challenge(page, track=track)
        if auth_pause is not None:
            return auth_pause

        if schedule_at is not None:
            sched_err = await self._configure_schedule(page, selectors, schedule_at)
            if sched_err is not None:
                return sched_err
            submit_btn = await self._find_first_visible(
                page, selectors.get("schedule_button", ())
            )
            if submit_btn is None:
                return BrowserPublishResult(
                    status="FAILED",
                    track_used=track,
                    error_code="BROWSER_SELECTOR_NOT_FOUND",
                    error_message="找不到排程送出按鈕（schedule_button）",
                )
            await submit_btn.click()
            await self._jitter(0.6, 1.5)

            auth_pause = await self._check_auth_challenge(page, track=track)
            if auth_pause is not None:
                return auth_pause

            toast = await self._find_first_visible(
                page,
                selectors.get("schedule_success_toast", ()),
            )
            if toast is None:
                return BrowserPublishResult(
                    status="FAILED",
                    track_used=track,
                    error_code="BROWSER_SUBMIT_UNCONFIRMED",
                    error_message="未偵測到 IG 原生排程成功提示",
                )
            return BrowserPublishResult(
                status="SCHEDULED_ON_IG",
                track_used="ig_native",
                ig_media_id=None,
                ig_permalink=None,
            )

        share_btn = await self._find_first_visible(page, selectors.get("share_button", ()))
        if share_btn is None:
            return BrowserPublishResult(
                status="FAILED",
                track_used=track,
                error_code="BROWSER_SELECTOR_NOT_FOUND",
                error_message="找不到發布按鈕（share_button）",
            )
        await share_btn.click()
        await self._jitter(0.6, 1.5)

        auth_pause = await self._check_auth_challenge(page, track=track)
        if auth_pause is not None:
            return auth_pause

        toast = await self._find_first_visible(page, selectors.get("publish_success_toast", ()))
        if toast is None:
            return BrowserPublishResult(
                status="FAILED",
                track_used=track,
                error_code="BROWSER_SUBMIT_UNCONFIRMED",
                error_message="未偵測到發布成功提示（publish_success_toast）",
            )
        media_id, permalink = _extract_post_permalink(str(getattr(page, "url", "") or ""))
        return BrowserPublishResult(
            status="PUBLISHED",
            track_used="headless_browser",
            ig_media_id=media_id,
            ig_permalink=permalink,
        )

    async def _execute(
        self,
        *,
        media_paths: Sequence[Path],
        caption: str,
        mention_mode: Literal["typeahead", "plain"],
        collaborator: str | None,
        photo_tags: Sequence[str],
        schedule_at: dt.datetime | None,
        track: str,
    ) -> BrowserPublishResult:
        if self._page_factory is not None:
            page = await self._page_factory()
            return await self._run_with_page(
                page,
                media_paths=media_paths,
                caption=caption,
                mention_mode=mention_mode,
                collaborator=collaborator,
                photo_tags=photo_tags,
                schedule_at=schedule_at,
                track=track,
            )

        _ensure_profile_dir(self._profile_dir)
        heal_stale_browser_profile_locks(self._profile_dir)
        factory = self._get_playwright_factory()
        async with factory() as pw:
            context = await pw.chromium.launch_persistent_context(
                user_data_dir=str(self._profile_dir),
                channel="chromium",
                headless=self._headless,
                viewport={"width": self._viewport_width, "height": self._viewport_height},
            )
            try:
                page = context.pages[0] if context.pages else await context.new_page()
                return await self._run_with_page(
                    page,
                    media_paths=media_paths,
                    caption=caption,
                    mention_mode=mention_mode,
                    collaborator=collaborator,
                    photo_tags=photo_tags,
                    schedule_at=schedule_at,
                    track=track,
                )
            finally:
                await context.close()

    async def publish_post(
        self,
        *,
        media_paths: Sequence[Path],
        caption: str,
        mention_mode: Literal["typeahead", "plain"] = "typeahead",
        collaborator: str | None = None,
        photo_tags: Sequence[str] = (),
    ) -> BrowserPublishResult:
        """Immediately publish a post via Playwright headless browser."""
        return await self._execute(
            media_paths=media_paths,
            caption=caption,
            mention_mode=mention_mode,
            collaborator=collaborator,
            photo_tags=photo_tags,
            schedule_at=None,
            track="headless_browser",
        )

    async def schedule_native_post(
        self,
        *,
        media_paths: Sequence[Path],
        caption: str,
        schedule_at: dt.datetime,
        mention_mode: Literal["typeahead", "plain"] = "typeahead",
        collaborator: str | None = None,
        photo_tags: Sequence[str] = (),
    ) -> BrowserPublishResult:
        """Schedule a post natively on Instagram via Playwright headless browser."""
        return await self._execute(
            media_paths=media_paths,
            caption=caption,
            mention_mode=mention_mode,
            collaborator=collaborator,
            photo_tags=photo_tags,
            schedule_at=schedule_at,
            track="ig_native",
        )

    async def interactive_login(
        self,
        *,
        timeout_seconds: int = 300,
        poll_interval_seconds: float = 2.0,
    ) -> BrowserLoginResult:
        """Launch a headed persistent browser so the user can manually log into Instagram."""
        _ensure_profile_dir(self._profile_dir)
        heal_stale_browser_profile_locks(self._profile_dir)
        home_url = self._domain_guard.check(IG_HOME_URL)
        selectors = self._selectors()
        logged_in_selectors = [
            *selectors.get("create_button", ()),
            *selectors.get("search_nav", ()),
        ]

        factory = self._get_playwright_factory()
        deadline = asyncio.get_running_loop().time() + max(5, int(timeout_seconds))

        async with factory() as pw:
            context = await pw.chromium.launch_persistent_context(
                user_data_dir=str(self._profile_dir),
                channel="chromium",
                headless=False,
                viewport={"width": self._viewport_width, "height": self._viewport_height},
            )
            try:
                page = context.pages[0] if context.pages else await context.new_page()
                await page.goto(
                    home_url,
                    wait_until="domcontentloaded",
                    timeout=self._action_timeout_ms,
                )
                while asyncio.get_running_loop().time() < deadline:
                    is_auth_page = await detect_auth_required_page(page)
                    if not is_auth_page:
                        marker = await self._find_first_visible(page, logged_in_selectors)
                        if marker is not None and await _has_session_cookie(context):
                            return BrowserLoginResult(
                                ok=True,
                                profile_dir=self._profile_dir,
                                message="Instagram 登入成功，已將 session 保存至瀏覽器設定檔。",
                            )
                    await asyncio.sleep(poll_interval_seconds)
            finally:
                await context.close()

        return BrowserLoginResult(
            ok=False,
            profile_dir=self._profile_dir,
            message=f"等待登入逾時（{timeout_seconds} 秒），請重新執行 darui browser login。",
        )

    async def _probe_live_page(
        self,
        page: Any,
        context: Any | None,
        *,
        home_url: str,
        logged_in_selectors: Sequence[str],
        hydration_timeout_seconds: float,
        poll_interval_seconds: float,
    ) -> BrowserSessionHealth:
        if "instagram.com" not in str(getattr(page, "url", "") or ""):
            await page.goto(
                home_url,
                wait_until="domcontentloaded",
                timeout=self._action_timeout_ms,
            )

        deadline = asyncio.get_running_loop().time() + max(0.0, float(hydration_timeout_seconds))
        interval = max(0.01, float(poll_interval_seconds))
        while True:
            if await detect_auth_required_page(page):
                return BrowserSessionHealth(
                    ok=False,
                    profile_exists=True,
                    logged_in=False,
                    profile_dir=self._profile_dir,
                    detail="Session 已失效或需要驗證，請重新執行：darui browser login",
                )
            has_cookie = await _has_session_cookie(context) if context is not None else True
            marker = await self._find_first_visible(page, logged_in_selectors)
            if marker is not None and has_cookie:
                return BrowserSessionHealth(
                    ok=True,
                    profile_exists=True,
                    logged_in=True,
                    profile_dir=self._profile_dir,
                    detail="無頭瀏覽器登入態有效",
                )
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                if not has_cookie:
                    return BrowserSessionHealth(
                        ok=False,
                        profile_exists=True,
                        logged_in=False,
                        profile_dir=self._profile_dir,
                        detail="未偵測到 Instagram sessionid Cookie，請重新執行：darui browser login",
                    )
                return BrowserSessionHealth(
                    ok=False,
                    profile_exists=True,
                    logged_in=False,
                    profile_dir=self._profile_dir,
                    detail="未偵測到登入後導覽元素，請執行：darui browser login",
                )
            await asyncio.sleep(min(interval, remaining))

    async def check_session_health(
        self,
        *,
        probe_live: bool = False,
        hydration_timeout_seconds: float = 8.0,
        poll_interval_seconds: float = 0.5,
    ) -> BrowserSessionHealth:
        """Check whether the persistent browser profile exists and optionally probe IG live."""
        exists = _profile_has_content(self._profile_dir)
        if not exists:
            return BrowserSessionHealth(
                ok=False,
                profile_exists=False,
                logged_in=False,
                profile_dir=self._profile_dir,
                detail="尚未初始化瀏覽器登入設定檔，請先執行：darui browser login",
            )
        if not probe_live:
            return BrowserSessionHealth(
                ok=True,
                profile_exists=True,
                logged_in=None,
                profile_dir=self._profile_dir,
                detail=f"瀏覽器設定檔已存在（{self._profile_dir}）；可加 --live 實測登入態",
            )

        home_url = self._domain_guard.check(IG_HOME_URL)
        selectors = self._selectors()
        logged_in_selectors = [
            *selectors.get("create_button", ()),
            *selectors.get("search_nav", ()),
        ]
        try:
            if self._page_factory is not None:
                page = await self._page_factory()
                return await self._probe_live_page(
                    page,
                    None,
                    home_url=home_url,
                    logged_in_selectors=logged_in_selectors,
                    hydration_timeout_seconds=hydration_timeout_seconds,
                    poll_interval_seconds=poll_interval_seconds,
                )

            heal_stale_browser_profile_locks(self._profile_dir)
            factory = self._get_playwright_factory()
            async with factory() as pw:
                context = await pw.chromium.launch_persistent_context(
                    user_data_dir=str(self._profile_dir),
                    channel="chromium",
                    headless=self._headless,
                    viewport={"width": self._viewport_width, "height": self._viewport_height},
                )
                try:
                    page = context.pages[0] if context.pages else await context.new_page()
                    return await self._probe_live_page(
                        page,
                        context,
                        home_url=home_url,
                        logged_in_selectors=logged_in_selectors,
                        hydration_timeout_seconds=hydration_timeout_seconds,
                        poll_interval_seconds=poll_interval_seconds,
                    )
                finally:
                    await context.close()
        except Exception as exc:
            return BrowserSessionHealth(
                ok=False,
                profile_exists=True,
                logged_in=False,
                profile_dir=self._profile_dir,
                detail=f"無頭瀏覽器探測失敗：{exc}",
            )

    async def _probe_selectors_on_page(
        self,
        page: Any,
        *,
        home_url: str,
        selectors: dict[str, list[str]],
        keys: Sequence[str],
        hydration_timeout_seconds: float,
        poll_interval_seconds: float,
    ) -> SelectorAuditReport:
        if "instagram.com" not in str(getattr(page, "url", "") or ""):
            await page.goto(
                home_url,
                wait_until="domcontentloaded",
                timeout=self._action_timeout_ms,
            )

        logged_in_markers = [
            *selectors.get("create_button", ()),
            *selectors.get("search_nav", ()),
        ]
        deadline = asyncio.get_running_loop().time() + max(0.0, float(hydration_timeout_seconds))
        interval = max(0.01, float(poll_interval_seconds))
        while True:
            if await detect_auth_required_page(page):
                return SelectorAuditReport(
                    ok=False,
                    mode="live",
                    selectors_path=self._selectors_path,
                    probes=[],
                    auth_required=True,
                    detail="Session 已失效或需要登入驗證，請先執行：darui browser login",
                )
            if await self._find_first_visible(page, logged_in_markers) is not None:
                break
            remaining = deadline - asyncio.get_running_loop().time()
            if remaining <= 0:
                break
            await asyncio.sleep(min(interval, remaining))

        probes: list[SelectorProbeEntry] = []
        for key in keys:
            candidates = selectors.get(key, [])
            if not candidates:
                probes.append(
                    SelectorProbeEntry(
                        key=key,
                        status="fail",
                        candidate_count=0,
                        detail="config/ig_selectors.yaml 缺少候選清單",
                    )
                )
                continue
            if key in _TEXT_ONLY_SELECTOR_KEYS:
                probes.append(
                    SelectorProbeEntry(
                        key=key,
                        status="ok",
                        candidate_count=len(candidates),
                        detail="文字比對規則已載入",
                    )
                )
                continue

            matched: str | None = None
            for sel in candidates:
                try:
                    if await page.locator(sel).first.count() > 0:
                        matched = sel
                        break
                except asyncio.CancelledError:
                    raise
                except Exception as exc:
                    logger.debug("Read-only selector probe error (%s): %s", sel, exc)

            if matched is not None:
                probes.append(
                    SelectorProbeEntry(
                        key=key,
                        status="ok",
                        candidate_count=len(candidates),
                        matched_selector=matched,
                        detail="唯讀探測命中",
                    )
                )
                continue

            if key == "search_input":
                nav_match: str | None = None
                for sel in selectors.get("search_nav", []):
                    try:
                        if await page.locator(sel).first.count() > 0:
                            nav_match = sel
                            break
                    except asyncio.CancelledError:
                        raise
                    except Exception as exc:
                        logger.debug("Read-only search_nav probe error (%s): %s", sel, exc)
                if nav_match is not None:
                    probes.append(
                        SelectorProbeEntry(
                            key=key,
                            status="ok",
                            candidate_count=len(candidates),
                            matched_selector=nav_match,
                            detail="首頁搜尋入口 (search_nav) 正常（未展開抽屜）",
                        )
                    )
                else:
                    probes.append(
                        SelectorProbeEntry(
                            key=key,
                            status="warn",
                            candidate_count=len(candidates),
                            detail="未命中 search_input 或 search_nav，請確認語系或 selector 是否漂移",
                        )
                    )
            elif key == "create_button":
                probes.append(
                    SelectorProbeEntry(
                        key=key,
                        status="fail",
                        candidate_count=len(candidates),
                        detail="未命中 create_button（疑似 IG 側欄改版漂移）",
                    )
                )
            else:
                probes.append(
                    SelectorProbeEntry(
                        key=key,
                        status="warn",
                        candidate_count=len(candidates),
                        detail="即時頁面未命中候選 selector",
                    )
                )

        ok = all(p.status == "ok" for p in probes)
        detail = "Selector 唯讀巡檢通過" if ok else "偵測到 Selector 漂移或缺失"
        return SelectorAuditReport(
            ok=ok,
            mode="live",
            selectors_path=self._selectors_path,
            probes=probes,
            auth_required=False,
            detail=detail,
        )

    async def check_selectors_readonly(
        self,
        *,
        live: bool = False,
        probe_keys: Sequence[str] | None = None,
        hydration_timeout_seconds: float = 8.0,
        poll_interval_seconds: float = 0.5,
    ) -> SelectorAuditReport:
        """Read-only selector health audit (0 clicks, 0 writes) in offline or live headless mode."""
        selectors = self._selectors()
        keys = list(probe_keys) if probe_keys is not None else load_health_probe_keys(self._selectors_path)
        if not keys:
            return SelectorAuditReport(
                ok=False,
                mode="live" if live else "offline",
                selectors_path=self._selectors_path,
                probes=[],
                detail="找不到 health_probe_keys",
            )

        if not live:
            probes: list[SelectorProbeEntry] = []
            for key in keys:
                candidates = selectors.get(key, [])
                if candidates:
                    probes.append(
                        SelectorProbeEntry(
                            key=key,
                            status="ok",
                            candidate_count=len(candidates),
                            detail=f"已載入 {len(candidates)} 組候選 selector",
                        )
                    )
                else:
                    probes.append(
                        SelectorProbeEntry(
                            key=key,
                            status="fail",
                            candidate_count=0,
                            detail="候選 selector 清單為空",
                        )
                    )
            ok = all(p.status == "ok" for p in probes)
            return SelectorAuditReport(
                ok=ok,
                mode="offline",
                selectors_path=self._selectors_path,
                probes=probes,
                detail="離線設定檢查通過" if ok else "離線設定缺少關鍵 selector",
            )

        home_url = self._domain_guard.check(IG_HOME_URL)
        try:
            if self._page_factory is not None:
                page = await self._page_factory()
                return await self._probe_selectors_on_page(
                    page,
                    home_url=home_url,
                    selectors=selectors,
                    keys=keys,
                    hydration_timeout_seconds=hydration_timeout_seconds,
                    poll_interval_seconds=poll_interval_seconds,
                )

            _ensure_profile_dir(self._profile_dir)
            heal_stale_browser_profile_locks(self._profile_dir)
            factory = self._get_playwright_factory()
            async with factory() as pw:
                context = await pw.chromium.launch_persistent_context(
                    user_data_dir=str(self._profile_dir),
                    channel="chromium",
                    headless=self._headless,
                    viewport={"width": self._viewport_width, "height": self._viewport_height},
                )
                try:
                    page = context.pages[0] if context.pages else await context.new_page()
                    return await self._probe_selectors_on_page(
                        page,
                        home_url=home_url,
                        selectors=selectors,
                        keys=keys,
                        hydration_timeout_seconds=hydration_timeout_seconds,
                        poll_interval_seconds=poll_interval_seconds,
                    )
                finally:
                    await context.close()
        except Exception as exc:
            return SelectorAuditReport(
                ok=False,
                mode="live",
                selectors_path=self._selectors_path,
                probes=[],
                detail=f"Selector 即時巡檢失敗：{exc}",
            )
