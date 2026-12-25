"""Chrome CDP :9222 Instagram publishing and native-scheduling adapter (FR-07 #5, EC-42).

All Instagram Web DOM selectors are loaded externally from ``config/ig_selectors.yaml``;
no hardcoded UI selectors live in this module. Login/2FA/CAPTCHA challenges are captured
to ``.runtime/screenshots/auth_<ts>.png`` and returned as ``PAUSED_AUTH_REQUIRED`` with
no bypass attempts.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import logging
import re
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from zoneinfo import ZoneInfo

import yaml

from darui.core.guards import DomainGuard, human_jitter, validate_cdp_endpoint
from darui.core.templates import build_mention_segments
from darui.providers.ig_funnel import (
    DEFAULT_CDP_ENDPOINT,
    DEFAULT_RUNTIME_DIR,
    DEFAULT_SELECTORS_PATH,
    IG_HOME_URL,
    capture_auth_screenshot,
    detect_auth_required_page,
)

logger = logging.getLogger(__name__)

CdpStatus = Literal["PUBLISHED", "SCHEDULED_ON_IG", "PAUSED_AUTH_REQUIRED", "FAILED"]

_AT_TOKEN_RE = re.compile(r"@([A-Za-z0-9._]+)")
_IG_POST_URL_RE = re.compile(r"https?://(?:www\.)?instagram\.com/(?:p|reel)/([A-Za-z0-9_-]+)/?")
_EXTRA_AUTH_URL_MARKERS: tuple[str, ...] = ("/accounts/suspended",)
_DATE_HINT_KEYWORDS: tuple[str, ...] = ("date", "日期")
_TIME_HINT_KEYWORDS: tuple[str, ...] = ("time", "時間", "時刻")


@dataclass(frozen=True)
class CdpPublishResult:
    """Result returned by ``InstagramCdpAdapter`` publish or native-schedule actions."""

    status: CdpStatus
    track_used: str
    ig_media_id: str | None = None
    ig_permalink: str | None = None
    error_code: str | None = None
    error_message: str | None = None
    screenshot_path: Path | None = None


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


class InstagramCdpAdapter:
    """Drives Instagram Web over Chrome CDP ``:9222`` using externalized YAML selectors."""

    def __init__(
        self,
        *,
        endpoint: str = DEFAULT_CDP_ENDPOINT,
        selectors_path: Path | str = DEFAULT_SELECTORS_PATH,
        runtime_dir: Path | str = DEFAULT_RUNTIME_DIR,
        timezone_name: str = "Asia/Taipei",
        action_timeout_ms: int = 5000,
        playwright_factory: Any | None = None,
        page_factory: Callable[[], Awaitable[Any]] | None = None,
        jitter_fn: Callable[[float, float], Awaitable[None]] = human_jitter,
        now_fn: Callable[[], dt.datetime] | None = None,
        domain_guard: DomainGuard | None = None,
    ) -> None:
        self._endpoint = validate_cdp_endpoint(endpoint)
        self._selectors_path = Path(selectors_path)
        self._runtime_dir = Path(runtime_dir)
        self._timezone_name = timezone_name
        self._action_timeout_ms = int(action_timeout_ms)
        self._playwright_factory = playwright_factory
        self._page_factory = page_factory
        self._jitter = jitter_fn
        self._now_fn = now_fn
        self._domain_guard = domain_guard or DomainGuard()

    @property
    def endpoint(self) -> str:
        """Validated localhost Chrome DevTools Protocol endpoint."""
        return self._endpoint

    def _selectors(self) -> dict[str, list[str]]:
        return load_selector_map(self._selectors_path)

    async def _check_auth_challenge(self, page: Any, *, track: str) -> CdpPublishResult | None:
        """Detect login, 2FA, suspension, or CAPTCHA challenge without bypassing (EC-42)."""
        current_url = str(getattr(page, "url", "") or "").lower()
        extra_hit = any(marker in current_url for marker in _EXTRA_AUTH_URL_MARKERS)
        if extra_hit or await detect_auth_required_page(page):
            now = self._now_fn() if self._now_fn is not None else None
            shot_path = await capture_auth_screenshot(page, self._runtime_dir, now=now)
            return CdpPublishResult(
                status="PAUSED_AUTH_REQUIRED",
                track_used=track,
                error_code="PAUSED_AUTH_REQUIRED",
                error_message="Instagram 要求人工登入、2FA 或 CAPTCHA 驗證，已截圖並暫停執行",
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
                logger.debug("CDP selector probe failed (%s): %s", sel, exc)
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
                logger.debug("CDP option selector probe failed (%s): %s", sel, exc)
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
                    logger.debug("CDP option inspect failed (%s[%d]): %s", sel, idx, exc)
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
                logger.debug("CDP tag_input not visible; skipping remaining photo tags")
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
    ) -> CdpPublishResult | None:
        adv_btn = await self._find_first_visible(page, selectors.get("advanced_settings", ()))
        if adv_btn is not None:
            await adv_btn.click()
            await self._jitter(0.6, 1.5)

        toggle = await self._find_first_visible(page, selectors.get("schedule_toggle", ()))
        if toggle is None:
            return CdpPublishResult(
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
    ) -> CdpPublishResult:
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
            return CdpPublishResult(
                status="FAILED",
                track_used=track,
                error_code="CDP_SELECTOR_NOT_FOUND",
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
            return CdpPublishResult(
                status="FAILED",
                track_used=track,
                error_code="CDP_SELECTOR_NOT_FOUND",
                error_message="找不到檔案上傳欄位（file_input）",
            )
        await file_input.set_input_files([str(p) for p in media_paths])
        await self._jitter(0.6, 1.5)

        # Advance Create wizard steps (crop -> edit -> caption) when Next buttons exist.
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
            ) or await self._find_first_visible(page, selectors.get("share_button", ()))
            if submit_btn is None:
                return CdpPublishResult(
                    status="FAILED",
                    track_used=track,
                    error_code="CDP_SELECTOR_NOT_FOUND",
                    error_message="找不到排程送出按鈕（schedule_button）",
                )
            await submit_btn.click()
            await self._jitter(0.6, 1.5)

            auth_pause = await self._check_auth_challenge(page, track=track)
            if auth_pause is not None:
                return auth_pause

            toast = await self._find_first_visible(
                page,
                (*selectors.get("schedule_success_toast", ()), *selectors.get("publish_success_toast", ())),
            )
            if toast is None:
                return CdpPublishResult(
                    status="FAILED",
                    track_used=track,
                    error_code="CDP_SUBMIT_UNCONFIRMED",
                    error_message="未偵測到 IG 原生排程成功提示",
                )
            return CdpPublishResult(
                status="SCHEDULED_ON_IG",
                track_used="ig_native",
                ig_media_id=None,
                ig_permalink=None,
            )

        share_btn = await self._find_first_visible(page, selectors.get("share_button", ()))
        if share_btn is None:
            return CdpPublishResult(
                status="FAILED",
                track_used=track,
                error_code="CDP_SELECTOR_NOT_FOUND",
                error_message="找不到發布按鈕（share_button）",
            )
        await share_btn.click()
        await self._jitter(0.6, 1.5)

        auth_pause = await self._check_auth_challenge(page, track=track)
        if auth_pause is not None:
            return auth_pause

        toast = await self._find_first_visible(page, selectors.get("publish_success_toast", ()))
        if toast is None:
            return CdpPublishResult(
                status="FAILED",
                track_used=track,
                error_code="CDP_SUBMIT_UNCONFIRMED",
                error_message="未偵測到發布成功提示（publish_success_toast）",
            )
        media_id, permalink = _extract_post_permalink(str(getattr(page, "url", "") or ""))
        return CdpPublishResult(
            status="PUBLISHED",
            track_used="cdp_fallback",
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
    ) -> CdpPublishResult:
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
                await page.close()

    async def publish_post(
        self,
        *,
        media_paths: Sequence[Path],
        caption: str,
        mention_mode: Literal["typeahead", "plain"] = "typeahead",
        collaborator: str | None = None,
        photo_tags: Sequence[str] = (),
    ) -> CdpPublishResult:
        """Immediately publish a post via Chrome CDP ``:9222`` (``cdp_fallback`` track)."""
        return await self._execute(
            media_paths=media_paths,
            caption=caption,
            mention_mode=mention_mode,
            collaborator=collaborator,
            photo_tags=photo_tags,
            schedule_at=None,
            track="cdp_fallback",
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
    ) -> CdpPublishResult:
        """Schedule a post natively on Instagram via Chrome CDP ``:9222`` (``ig_native`` track)."""
        return await self._execute(
            media_paths=media_paths,
            caption=caption,
            mention_mode=mention_mode,
            collaborator=collaborator,
            photo_tags=photo_tags,
            schedule_at=schedule_at,
            track="ig_native",
        )
