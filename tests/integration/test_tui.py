"""Textual Pilot integration tests for DaruiUpdater 4-view TUI (FR-10).

Covers: AC-36, AC-37, AC-38, EC-56..EC-62, NFR-03, NFR-08.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import json
import os
import stat
from pathlib import Path
from typing import Any

import pytest
import yaml
from PIL import Image
from textual.widgets import Checkbox, ContentSwitcher, DataTable, Input, OptionList, Static

from darui.core.exif_reader import ExifSummary
from darui.core.inbox_scanner import InboxBatch
from darui.core.schemas import ExecutionOptions, PostPayload
from darui.execution.router import stage_job
from darui.providers.base import SearchItem, SearchResponse, SearchScope
from darui.storage.db import connect_db, init_db
from darui.storage.history import record_publish
from darui.execution.browser_adapter import BrowserSessionHealth
from darui.tui.app import (
    ConfirmTokenModal,
    DaruiApp,
    HelpModal,
    IgSearchModal,
    ScheduleConfirmModal,
    StageResultModal,
    draft_path_for_batch,
    load_draft,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
CALENDAR_PATH = REPO_ROOT / "config" / "events_calendar.yaml"
TEMPLATES_DIR = REPO_ROOT / "templates"
SELECTORS_PATH = REPO_ROOT / "config" / "ig_selectors.yaml"


def _make_media(tmp_path: Path, batch_name: str = "CWT74_Day1_Alice", count: int = 1) -> list[Path]:
    folder = tmp_path / "media_inbox" / batch_name
    folder.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for idx in range(count):
        img = folder / f"img_{idx:02d}.jpg"
        img.write_bytes(b"\xff\xd8\xff\xe0" + f"fake-{idx}".encode("utf-8"))
        paths.append(img)
    return paths


def _make_batch(
    batch_id: str,
    media_paths: list[Path],
    *,
    coser_handle: str | None = "alice_cos",
    event_code: str = "CWT74",
    day_num: int = 1,
    year: int = 2026,
    month_abbr: str = "Dec.",
    day: int = 12,
    extra_hashtags: list[str] | None = None,
    work_name: str | None = "Frieren",
    character_name: str | None = "Frieren",
    already_posted: bool = False,
    warnings: list[str] | None = None,
    errors: list[dict[str, str]] | None = None,
    exif_date: dt.date | None = None,
) -> InboxBatch:
    merged: dict[str, Any] = {
        "template_id": "ig_cosplay_event_v1",
        "coser_handle": coser_handle,
        "year": year,
        "month_abbr": month_abbr,
        "day": day,
        "event_code": event_code,
        "day_num": day_num,
        "work_name": work_name,
        "character_name": character_name,
        "extra_hashtags": list(extra_hashtags) if extra_hashtags is not None else [],
        "collaborator": "yaru_tsukumo",
        "photo_tag_scope": "first",
        "schedule_mode": "local_queue",
        "aspect_ratio": "original",
    }
    target_date = exif_date if exif_date is not None else dt.date(year, 12, day)
    per_file = {p.name: target_date for p in media_paths}
    fp = hashlib.sha256(batch_id.encode("utf-8")).hexdigest()
    req_prompts = [k for k in ("coser_handle",) if not merged.get(k)]
    return InboxBatch(
        batch_id=batch_id,
        media_paths=media_paths,
        fingerprint_sha256=fp,
        exif_summary=ExifSummary(
            shot_date=target_date,
            shot_date_min=target_date,
            shot_date_max=target_date,
            per_file_dates=per_file,
            orientations={"portrait"},
        ),
        query_tokens=["Alice", "愛麗絲"],
        warnings=list(warnings or []),
        errors=list(errors or []),
        merged_fields=merged,
        already_posted=already_posted,
        required_prompts=req_prompts,
        is_blocked=bool(errors),
    )


class _StubSearchProvider:
    def __init__(self, responses: dict[SearchScope, SearchResponse]) -> None:
        self._responses = responses
        self.calls: list[tuple[str, SearchScope]] = []

    async def search(
        self,
        query: str,
        scope: SearchScope,
        *,
        expand_remote: bool = False,
    ) -> SearchResponse:
        self.calls.append((query, scope))
        return self._responses.get(scope, SearchResponse(status="ok", items=[]))


class _ControlledTimer:
    """Deterministic fake clock/sleep registry for AC-37 / NFR-03 debounce tests."""

    def __init__(self) -> None:
        self.now: float = 0.0
        self._waiters: list[tuple[float, asyncio.Future[None]]] = []

    async def sleep(self, delay: float) -> None:
        target = self.now + max(0.0, delay)
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[None] = loop.create_future()
        self._waiters.append((target, fut))
        try:
            await fut
        except asyncio.CancelledError:
            self._waiters = [(t, f) for t, f in self._waiters if f is not fut]
            raise

    async def advance(self, delta: float) -> None:
        self.now += delta
        ready = [(t, f) for t, f in self._waiters if t <= self.now + 1e-9]
        self._waiters = [(t, f) for t, f in self._waiters if t > self.now + 1e-9]
        for _t, fut in ready:
            if not fut.done():
                fut.set_result(None)
        await asyncio.sleep(0)
        await asyncio.sleep(0)


def _count_rows(db_path: Path, table: str) -> int:
    if not db_path.is_file():
        return 0
    conn = connect_db(db_path)
    try:
        row = conn.execute(f"SELECT COUNT(*) AS c FROM {table}").fetchone()
        return int(row["c"]) if row else 0
    finally:
        conn.close()


def _widget_text(widget: Static) -> str:
    return str(widget.render())


def _base_app(
    tmp_path: Path,
    *,
    batches: list[InboxBatch] | None = None,
    search_provider: Any | None = None,
    sleep_fn: Any = asyncio.sleep,
    browser_health_probe: Any | None = None,
    selector_probe: Any | None = None,
    now_fn: Any = None,
    confirm_callback: Any | None = None,
) -> DaruiApp:
    runtime = tmp_path / ".runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    db_path = runtime / "darui.db"
    init_db(db_path)
    inbox_dir = tmp_path / "media_inbox"
    inbox_dir.mkdir(parents=True, exist_ok=True)
    return DaruiApp(
        inbox_dir=inbox_dir,
        runtime_dir=runtime,
        db_path=db_path,
        calendar_path=CALENDAR_PATH,
        templates_dir=TEMPLATES_DIR,
        known_handles_path=tmp_path / "config" / "known_handles.local.yaml",
        selectors_path=SELECTORS_PATH,
        profile_dir=runtime / "browser_profile",
        launch_agents_dir=tmp_path / "LaunchAgents",
        browser_health_probe=browser_health_probe,
        search_provider=search_provider,
        confirm_callback=confirm_callback,
        sleep_fn=sleep_fn,
        selector_probe=selector_probe,
        batches=batches,
        now_fn=now_fn,
    )


async def test_ac36_ig_search_modal_writes_draft_without_at_and_saves_memory_0600(
    tmp_path: Path,
) -> None:
    """AC-36: [S] modal normalizes handle (strips '@'), writes hashed 0o600 draft & memory."""
    batch_id = "場次A/子資料夾_愛麗絲"
    media = _make_media(tmp_path, "sub_a", 1)
    batch = _make_batch(batch_id, media, coser_handle=None)
    provider = _StubSearchProvider(
        {
            "ig_handle": SearchResponse(
                status="ok",
                items=[
                    SearchItem(
                        value="@alice_cosplay",
                        label="[IG-XHR] @alice_cosplay",
                        source="browser_xhr",
                        score=0.95,
                    )
                ],
            )
        }
    )
    app = _base_app(tmp_path, batches=[batch], search_provider=provider)

    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.press("s")
        await pilot.pause()
        assert isinstance(app.screen, IgSearchModal)

        results = app.screen.query_one("#ig-search-results", OptionList)
        assert results.option_count == 1
        assert "browser_xhr" in str(results.get_option_at_index(0).prompt)
        assert "0.95" in str(results.get_option_at_index(0).prompt)

        checkbox = app.screen.query_one("#ig-save-memory", Checkbox)
        checkbox.value = True
        results.focus()
        await pilot.pause()
        await pilot.press("enter")
        await pilot.pause()

        assert not isinstance(app.screen, IgSearchModal)
        handle_input = app.query_one("#input-coser_handle", Input)
        assert handle_input.value == "alice_cosplay"
        assert "@" not in handle_input.value

        # Verify hashed draft path & 0o600 permissions
        draft_file = draft_path_for_batch(app.drafts_dir, batch_id)
        expected_hash = hashlib.sha256(batch_id.encode("utf-8")).hexdigest()[:12]
        assert draft_file.name == f"{expected_hash}.json"
        assert draft_file.is_file()
        assert stat.S_IMODE(draft_file.stat().st_mode) == 0o600
        saved_draft = load_draft(app.drafts_dir, batch_id)
        assert saved_draft is not None
        assert saved_draft["coser_handle"] == "alice_cosplay"

        # Verify known_handles.local.yaml saved with alias & 0o600
        mem_path = app.known_handles_path
        assert mem_path.is_file()
        assert stat.S_IMODE(mem_path.stat().st_mode) == 0o600
        mem_data = yaml.safe_load(mem_path.read_text(encoding="utf-8"))
        assert mem_data["handles"][0]["handle"] == "alice_cosplay"
        assert "Alice 愛麗絲" in mem_data["handles"][0]["aliases"]


async def test_ac37_ec61_nfr03_debounce_300ms_exclusive_cancellation(
    tmp_path: Path,
) -> None:
    """AC-37, EC-61, NFR-03: 600ms in-flight cancelled; 4 keys @80ms collapse to 1 call at +300ms."""
    media = _make_media(tmp_path)
    batch = _make_batch("CWT74_Day1_Alice", media)
    timer = _ControlledTimer()
    cancelled_queries: list[str] = []
    started_queries: list[str] = []

    class _SlowSearchProvider:
        async def search(
            self,
            query: str,
            scope: SearchScope,
            *,
            expand_remote: bool = False,
        ) -> SearchResponse:
            started_queries.append(query)
            try:
                await timer.sleep(0.6)
            except asyncio.CancelledError:
                cancelled_queries.append(query)
                raise
            return SearchResponse(
                status="ok",
                items=[
                    SearchItem(
                        value=f"{query}_result",
                        label=f"[Bangumi] {query}_result",
                        source="bangumi",
                        score=0.9,
                    )
                ],
            )

    app = _base_app(
        tmp_path,
        batches=[batch],
        search_provider=_SlowSearchProvider(),
        sleep_fn=timer.sleep,
    )
    assert app.debounce_seconds == pytest.approx(0.3)

    async with app.run_test(size=(100, 32)) as pilot:
        work_input = app.query_one("#input-work_name", Input)
        work_input.value = "init"
        await pilot.pause()
        await timer.advance(0.3)  # triggers first 600ms in-flight request
        await pilot.pause()
        assert started_queries == ["init"]

        # 4 rapid key updates spaced 80ms apart while "init" is still running
        for key in ("f", "fr", "fri", "frie"):
            work_input.value = key
            await pilot.pause()
            await timer.advance(0.08)
            await pilot.pause()

        # First in-flight request must have been cancelled; no new call yet
        assert "init" in cancelled_queries
        assert started_queries == ["init"]

        # Advance remaining debounce time so last input reaches 300ms
        await timer.advance(0.25)
        await pilot.pause()
        assert started_queries == ["init", "frie"]

        # Finish the coalesced 600ms request
        await timer.advance(0.6)
        await pilot.pause()
        sug_list = app.query_one("#suggestion-list", OptionList)
        assert sug_list.has_class("visible")
        assert sug_list.option_count == 1
        assert "frie_result" in str(sug_list.get_option_at_index(0).prompt)


async def test_ac38_stage_blocked_when_validation_fails_zero_db_rows(tmp_path: Path) -> None:
    """AC-38: pressing [P] with missing coser_handle blocks stage & writes 0 rows to DB."""
    media = _make_media(tmp_path)
    batch = _make_batch("CWT74_Day1_Missing", media, coser_handle=None)
    app = _base_app(tmp_path, batches=[batch])

    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.press("p")
        await pilot.pause()

        assert not isinstance(app.screen, StageResultModal)
        lights = _widget_text(app.query_one("#validation-lights", Static))
        assert "RED" in lights
        assert "coser_handle" in lights
        assert _count_rows(app.db_path, "approval_tokens") == 0
        assert _count_rows(app.db_path, "schedule_jobs") == 0


async def test_stage_succeeds_when_valid_creates_token_and_modal(tmp_path: Path) -> None:
    """Valid batch staged via [P] opens StageResultModal and inserts 1 job + 1 token."""
    media = _make_media(tmp_path)
    batch = _make_batch("CWT74_Day1_Valid", media, coser_handle="alice_cos")
    app = _base_app(tmp_path, batches=[batch])

    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.press("v")
        await pilot.pause()
        lights = _widget_text(app.query_one("#validation-lights", Static))
        assert "GREEN" in lights

        await pilot.press("p")
        await pilot.pause()
        assert isinstance(app.screen, ScheduleConfirmModal)
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, StageResultModal)
        assert _count_rows(app.db_path, "approval_tokens") == 1
        assert _count_rows(app.db_path, "schedule_jobs") == 1


async def test_ec56_empty_inbox_shows_guidance_without_crash(tmp_path: Path) -> None:
    """EC-56: empty media_inbox renders guidance text with path and never crashes."""
    app = _base_app(tmp_path, batches=None)
    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()
        empty = app.query_one("#empty-state", Static)
        assert not empty.has_class("hidden")
        text = _widget_text(empty)
        assert "EC-56" in text
        assert str(app.inbox_dir) in text
        assert app.query_one("#batch-list", OptionList).has_class("hidden")


async def test_ec57_over_500_batches_and_2200_char_caption(tmp_path: Path) -> None:
    """EC-57: >500 batches load smoothly in OptionList and ~2200 char preview renders."""
    media = _make_media(tmp_path, "bulk", 11)
    batches = [
        _make_batch(
            f"batch_{i:04d}",
            media,
            warnings=["carousel_over_10_warning"] if i == 0 else [],
            already_posted=(i == 1),
            errors=[{"code": "ERR", "message": "bad"}] if i == 2 else [],
            work_name=("W" * 120),
            character_name=("C" * 120),
            extra_hashtags=[f"#tag{n}_{'x' * 50}" for n in range(25)],
        )
        for i in range(520)
    ]
    app = _base_app(tmp_path, batches=batches)
    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()
        batch_list = app.query_one("#batch-list", OptionList)
        assert batch_list.option_count == 520
        assert "[~]" in str(batch_list.get_option_at_index(0).prompt)
        assert "[x]" in str(batch_list.get_option_at_index(1).prompt)
        assert "[!]" in str(batch_list.get_option_at_index(2).prompt)
        header_text = _widget_text(app.query_one("#preview-header", Static))
        assert "/2200" in header_text


async def test_ec58_non_numeric_input_shows_red_light_and_blocks_stage(tmp_path: Path) -> None:
    """EC-58: typing non-numeric text into year shows red light and blocks [P]."""
    media = _make_media(tmp_path)
    batch = _make_batch("CWT74_Day1_NumCheck", media)
    app = _base_app(tmp_path, batches=[batch])

    async with app.run_test(size=(100, 32)) as pilot:
        year_input = app.query_one("#input-year", Input)
        year_input.value = "abcd"
        await pilot.pause()

        assert year_input.has_class("-invalid")
        lights = _widget_text(app.query_one("#validation-lights", Static))
        assert "RED" in lights
        assert "INVALID_TYPE" in lights

        await pilot.press("p")
        await pilot.pause()
        assert not isinstance(app.screen, StageResultModal)
        assert _count_rows(app.db_path, "approval_tokens") == 0


async def test_ec59_suggestion_timeout_shows_degraded_banner_without_freeze(
    tmp_path: Path,
) -> None:
    """EC-59: debounced search timeout displays degraded_sources warning and keeps UI responsive."""
    media = _make_media(tmp_path)
    batch = _make_batch("CWT74_Day1_Timeout", media)

    class _TimeoutProvider:
        async def search(
            self,
            query: str,
            scope: SearchScope,
            *,
            expand_remote: bool = False,
        ) -> SearchResponse:
            raise TimeoutError("simulated timeout")

    app = _base_app(
        tmp_path,
        batches=[batch],
        search_provider=_TimeoutProvider(),
        sleep_fn=lambda _d: asyncio.sleep(0),
    )

    async with app.run_test(size=(100, 32)) as pilot:
        app.query_one("#input-character_name", Input).value = "Fern"
        await pilot.pause()
        await asyncio.sleep(0.05)
        await pilot.pause()

        banner = _widget_text(app.query_one("#status-banner", Static))
        assert "degraded_sources" in banner
        # UI remains interactive after degraded search
        await pilot.press("question_mark")
        await pilot.pause()
        assert isinstance(app.screen, HelpModal)


async def test_ec60_deleted_batch_folder_triggers_scan_media_missing_and_refresh(
    tmp_path: Path,
) -> None:
    """EC-60: deleting batch media folder during operation shows SCAN_MEDIA_MISSING and refreshes."""
    media = _make_media(tmp_path, "CWT74_Vanish", 1)
    folder = media[0].parent
    batch = _make_batch("CWT74_Vanish", media)
    app = _base_app(tmp_path, batches=[batch])

    async with app.run_test(size=(100, 32)) as pilot:
        assert app.current_batch is not None
        # Simulate external deletion during operation
        for p in media:
            p.unlink()
        folder.rmdir()
        app._injected_batches = None  # allow live rescan

        await pilot.press("p")
        await pilot.pause()
        banner = _widget_text(app.query_one("#status-banner", Static))
        assert "SCAN_MEDIA_MISSING" in banner
        assert _count_rows(app.db_path, "approval_tokens") == 0
        assert app.query_one("#batch-list", OptionList).option_count == 0


async def test_ec62_resize_below_80x24_shows_min_size_overlay(tmp_path: Path) -> None:
    """EC-62: terminal smaller than 80x24 shows minimum size overlay warning."""
    app = _base_app(tmp_path, batches=[])
    async with app.run_test(size=(100, 32)) as pilot:
        overlay = app.query_one("#min-size-overlay", Static)
        assert not overlay.has_class("visible")

        await pilot.resize_terminal(70, 20)
        await pilot.pause()
        assert overlay.has_class("visible")
        text = _widget_text(overlay)
        assert "80×24" in text

        await pilot.resize_terminal(90, 28)
        await pilot.pause()
        assert not overlay.has_class("visible")


async def test_queue_view_shows_jobs_history_and_supports_cancel_and_retry(tmp_path: Path) -> None:
    """[Q] view renders schedule_jobs (incl. SCHEDULED_ON_IG) & publish_history (repost_seq), cancel & retry."""
    media = _make_media(tmp_path, "CWT74_Queue", 1)
    app = _base_app(tmp_path, batches=[])

    payload = PostPayload(
        coser_handle="alice_cos",
        year=2026,
        month_abbr="Aug.",
        day=22,
        event_code="CWT74",
        day_num=1,
        media_paths=media,
    )
    staged = stage_job(
        payload,
        ExecutionOptions(),
        db_path=app.db_path,
        fingerprint_sha256="fp_queue_001",
        templates_dir=TEMPLATES_DIR,
        batch_id="CWT74_Queue",
    )
    # Also insert a SCHEDULED_ON_IG row and a publish_history entry with repost_seq=2
    conn = connect_db(app.db_path)
    try:
        conn.execute(
            """
            INSERT INTO schedule_jobs (
                job_id, batch_id, fingerprint_sha256, payload_json, execution_options_json,
                payload_sha256, schedule_mode, scheduled_at_utc, status, retry_count,
                max_retries, created_at_utc, updated_at_utc
            ) VALUES (?, ?, ?, ?, ?, ?, 'ig_native', '2026-08-25T10:00:00Z', 'SCHEDULED_ON_IG', 0, 3, '2026-08-20T00:00:00Z', '2026-08-20T00:00:00Z')
            """,
            (
                "job_ig_native_1",
                "CWT74_Native",
                "fp_native_1",
                json.dumps(payload.model_dump(mode="json")),
                json.dumps(ExecutionOptions().model_dump(mode="json")),
                "sha_native",
            ),
        )
        conn.commit()
    finally:
        conn.close()

    record_publish(
        app.db_path,
        fingerprint_sha256="fp_hist_1",
        job_id="job_old_1",
        batch_id="CWT74_Hist",
        coser_handle="bob_cos",
        event_code="CWT74",
        ig_media_id="media_1",
    )
    record_publish(
        app.db_path,
        fingerprint_sha256="fp_hist_1",
        job_id="job_old_2",
        batch_id="CWT74_Hist",
        coser_handle="bob_cos",
        event_code="CWT74",
        ig_media_id="media_2",
    )

    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.press("q")
        await pilot.pause()
        assert app.query_one("#view-switcher", ContentSwitcher).current == "view-queue"

        jobs_table = app.query_one("#jobs-table", DataTable)
        hist_table = app.query_one("#history-table", DataTable)
        assert jobs_table.row_count == 2
        statuses = {str(jobs_table.get_row_at(r)[3]) for r in range(jobs_table.row_count)}
        assert "SCHEDULED_ON_IG" in statuses
        assert "PENDING_APPROVAL" in statuses

        assert hist_table.row_count == 2
        seqs = {str(hist_table.get_row_at(r)[3]) for r in range(hist_table.row_count)}
        assert seqs == {"1", "2"}

        # Cancel the PENDING_APPROVAL job, then retry it back to PENDING_APPROVAL
        pending_row = next(
            i for i, j in enumerate(app._jobs_cache) if j["job_id"] == staged.job_id
        )
        jobs_table.move_cursor(row=pending_row)
        await pilot.press("c")
        await pilot.pause()
        assert any(
            j["job_id"] == staged.job_id and j["status"] == "CANCELLED"
            for j in app._jobs_cache
        )

        pending_row = next(
            i for i, j in enumerate(app._jobs_cache) if j["job_id"] == staged.job_id
        )
        jobs_table.move_cursor(row=pending_row)
        await pilot.press("r")
        await pilot.pause()
        assert any(
            j["job_id"] == staged.job_id and j["status"] == "PENDING_APPROVAL"
            for j in app._jobs_cache
        )


async def test_health_view_reports_browser_profile_selectors_and_worker_plist(
    tmp_path: Path,
) -> None:
    """[H] view reports Playwright headless browser status, selectors, and worker plist."""
    agents_dir = tmp_path / "LaunchAgents"
    agents_dir.mkdir(parents=True, exist_ok=True)
    (agents_dir / "com.daruiupdater.worker.plist").write_text("<plist/>", encoding="utf-8")

    async def _browser_probe() -> BrowserSessionHealth:
        return BrowserSessionHealth(
            ok=True,
            profile_exists=True,
            logged_in=True,
            profile_dir=tmp_path / ".runtime" / "browser_profile",
            detail="無頭瀏覽器登入態有效",
        )

    async def _sel_probe(key: str, selectors: list[str]) -> Any:
        return "warn" if key == "create_button" else "ok"

    app = _base_app(
        tmp_path,
        batches=[],
        browser_health_probe=_browser_probe,
        selector_probe=_sel_probe,
    )
    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.press("h")
        await pilot.pause()
        await asyncio.sleep(0.05)
        await pilot.pause()

        assert app.query_one("#view-switcher", ContentSwitcher).current == "view-health"
        sections = [
            _widget_text(app.query_one("#health-browser-section", Static)),
            _widget_text(app.query_one("#health-selectors-section", Static)),
            _widget_text(app.query_one("#health-launchd-section", Static)),
        ]
        combined = "\n".join(sections)

        assert "Playwright 無頭瀏覽器" in combined
        assert "無頭瀏覽器登入態有效" in combined
        assert "search_input" in combined
        assert "create_button" in combined
        assert "profile_not_found_texts" in combined
        assert "[WARN] create_button" in combined
        assert "com.daruiupdater.worker.plist：[OK] 已安裝" in combined


async def test_additional_tui_flows_modal_cancel_suggestion_pick_and_queue_errors(
    tmp_path: Path,
) -> None:
    """Cover edit focus, suggestion selection, batch switch, modal cancel/timeout, and IG-native cancel guard."""
    media_a = _make_media(tmp_path, "BatchA", 1)
    media_b = _make_media(tmp_path, "BatchB", 1)
    batch_a = _make_batch("BatchA", media_a, coser_handle="alice_cos", work_name="OldWork")
    batch_b = _make_batch("BatchB", media_b, coser_handle="bob_cos", work_name="OtherWork")

    class _MixedProvider:
        def __init__(self) -> None:
            self.fail_ig = False

        async def search(
            self,
            query: str,
            scope: SearchScope,
            *,
            expand_remote: bool = False,
        ) -> SearchResponse:
            if scope == "ig_handle":
                if self.fail_ig:
                    raise TimeoutError("ig timeout")
                return SearchResponse(
                    status="auth_required",
                    items=[],
                    degraded_sources=["browser_xhr"],
                    warnings=["login_required"],
                )
            return SearchResponse(
                status="ok",
                items=[
                    SearchItem(
                        value="Sousou no Frieren",
                        label="[Bangumi] Sousou no Frieren",
                        source="bangumi",
                        score=0.92,
                    )
                ],
                degraded_sources=["moegirl"],
            )

    provider = _MixedProvider()
    app = _base_app(
        tmp_path,
        batches=[batch_a, batch_b],
        search_provider=provider,
        sleep_fn=lambda _d: asyncio.sleep(0),
    )

    async with app.run_test(size=(100, 32)) as pilot:
        # [E] focuses coser_handle
        await pilot.press("e")
        await pilot.pause()
        assert app.focused is app.query_one("#input-coser_handle", Input)

        # Suggestion pick updates work_name and shows degraded_sources warning
        app.query_one("#input-work_name", Input).value = "Frieren"
        await pilot.pause()
        await asyncio.sleep(0.05)
        await pilot.pause()
        banner = _widget_text(app.query_one("#status-banner", Static))
        assert "moegirl" in banner
        sug_list = app.query_one("#suggestion-list", OptionList)
        assert sug_list.option_count == 1
        sug_list.highlighted = 0
        sug_list.action_select()
        await pilot.pause()
        assert app.query_one("#input-work_name", Input).value == "Sousou no Frieren"

        # Switch batch via OptionList highlight
        batch_list = app.query_one("#batch-list", OptionList)
        batch_list.highlighted = 1
        await pilot.pause()
        assert app.query_one("#input-coser_handle", Input).value == "bob_cos"

        # Open IG modal with auth_required status, then cancel
        batch_list.focus()
        await pilot.pause()
        await pilot.press("s")
        await pilot.pause()
        assert isinstance(app.screen, IgSearchModal)
        modal_status = _widget_text(app.screen.query_one("#ig-search-status", Static))
        assert "auth_required" in modal_status
        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, IgSearchModal)

        # Open IG modal with timeout
        provider.fail_ig = True
        batch_list.focus()
        await pilot.press("s")
        await pilot.pause()
        assert isinstance(app.screen, IgSearchModal)
        assert "timeout" in _widget_text(app.screen.query_one("#ig-search-status", Static))
        await pilot.click("#btn-ig-cancel")
        await pilot.pause()

        # Help modal open & close button
        batch_list.focus()
        await pilot.press("question_mark")
        await pilot.pause()
        assert isinstance(app.screen, HelpModal)
        await pilot.click("#btn-help-close")
        await pilot.pause()
        assert not isinstance(app.screen, HelpModal)

        # Queue cancel on empty DB shows warning cleanly
        batch_list.focus()
        await pilot.press("q")
        await pilot.pause()
        await pilot.press("c")
        await pilot.pause()
        assert "尚未選取任務" in _widget_text(app.query_one("#status-banner", Static))
        await pilot.click("#btn-queue-back")
        await pilot.pause()
        assert app.query_one("#view-switcher", ContentSwitcher).current == "view-inbox"

        # Stage modal opens & closes cleanly
        await pilot.press("p")
        await pilot.pause()
        assert isinstance(app.screen, ScheduleConfirmModal)
        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, StageResultModal)
        await pilot.click("#btn-stage-close")
        await pilot.pause()
        assert not isinstance(app.screen, StageResultModal)


async def test_on_mount_initializes_empty_db_schema(tmp_path: Path) -> None:
    """Hotfix: DaruiApp.on_mount initializes schema when SQLite DB file exists with 0 tables."""
    runtime = tmp_path / ".runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    db_path = runtime / "darui.db"
    connect_db(db_path).close()

    inbox_dir = tmp_path / "media_inbox"
    inbox_dir.mkdir(parents=True, exist_ok=True)
    app = DaruiApp(
        inbox_dir=inbox_dir,
        runtime_dir=runtime,
        db_path=db_path,
        calendar_path=CALENDAR_PATH,
        templates_dir=TEMPLATES_DIR,
        known_handles_path=tmp_path / "config" / "known_handles.local.yaml",
        selectors_path=SELECTORS_PATH,
        profile_dir=runtime / "browser_profile",
        launch_agents_dir=tmp_path / "LaunchAgents",
        batches=[],
    )

    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()

    conn = connect_db(db_path)
    try:
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'table'"
        ).fetchall()
        table_names = {str(row["name"]) for row in rows}
    finally:
        conn.close()

    assert "publish_history" in table_names
    assert "schedule_jobs" in table_names


async def test_hotfix_draft_save_triggered_only_by_ctrl_s(tmp_path: Path) -> None:
    """Hotfix: editing form fields does not auto-save; Ctrl+S saves 0o600 draft even inside Input."""
    media_a = _make_media(tmp_path, "save_ctrl_s_a", 1)
    media_b = _make_media(tmp_path, "save_ctrl_s_b", 1)
    batch_a = _make_batch("batch_a", media_a, coser_handle="alice_cos", work_name="OldWork")
    batch_b = _make_batch("batch_b", media_b, coser_handle="bob_cos", work_name="BobWork")

    app = _base_app(tmp_path, batches=[batch_a, batch_b])
    draft_a = draft_path_for_batch(app.drafts_dir, batch_a.batch_id)
    draft_b = draft_path_for_batch(app.drafts_dir, batch_b.batch_id)

    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()
        assert not draft_a.exists()
        assert not draft_b.exists()

        app.query_one("#input-coser_handle", Input).focus()
        app.query_one("#input-coser_handle", Input).value = "@edited_coser"
        work_input = app.query_one("#input-work_name", Input)
        work_input.value = "UpdatedWork"
        app.query_one("#input-extra_hashtags", Input).value = "#tagA #tagB"
        await pilot.pause()

        assert not draft_a.exists()

        work_input.focus()
        await pilot.pause()
        await pilot.press("ctrl+s")
        await pilot.pause()

        assert draft_a.is_file()
        assert stat.S_IMODE(draft_a.stat().st_mode) == 0o600
        saved_a = load_draft(app.drafts_dir, batch_a.batch_id)
        assert saved_a is not None
        assert saved_a["coser_handle"] == "edited_coser"
        assert saved_a["work_name"] == "UpdatedWork"
        assert saved_a["extra_hashtags"] == ["#tagA", "#tagB"]
        assert "已儲存草稿" in _widget_text(app.query_one("#status-banner", Static))

        batch_list = app.query_one("#batch-list", OptionList)
        batch_list.highlighted = 1
        await pilot.pause()
        assert not draft_b.exists()

        batch_list.highlighted = 0
        await pilot.pause()
        assert app.query_one("#input-coser_handle", Input).value == "edited_coser"
        assert app.query_one("#input-work_name", Input).value == "UpdatedWork"
        assert app.query_one("#input-extra_hashtags", Input).value == "#tagA #tagB"


async def test_hotfix_draft_save_no_batch_warns(tmp_path: Path) -> None:
    """Hotfix: Ctrl+S with no batch selected shows warning banner instead of crashing."""
    app = _base_app(tmp_path, batches=[])

    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()
        await pilot.press("ctrl+s")
        await pilot.pause()
        assert "尚未選取批次" in _widget_text(app.query_one("#status-banner", Static))


async def test_hotfix_queue_and_history_display_utc8(tmp_path: Path) -> None:
    """Hotfix: Queue and History views display timestamps converted from UTC to UTC+8."""
    media = _make_media(tmp_path, "utc8_display", 1)
    app = _base_app(tmp_path, batches=[])
    payload = PostPayload(
        template_id="ig_cosplay_event_v1",
        coser_handle="alice_cos",
        year=2026,
        month_abbr="Dec.",
        day=28,
        event_code="CWT74",
        day_num=1,
        media_paths=media,
    )
    stage_job(
        payload,
        ExecutionOptions(),
        db_path=app.db_path,
        fingerprint_sha256="f" * 64,
        templates_dir=TEMPLATES_DIR,
        batch_id="utc8_batch",
        now=dt.datetime(2026, 12, 28, 4, 30, 0, tzinfo=dt.timezone.utc),
    )
    record_publish(
        app.db_path,
        fingerprint_sha256="f" * 64,
        job_id="job_utc8_hist",
        batch_id="utc8_batch",
        coser_handle="alice_cos",
        event_code="CWT74",
        ig_media_id="123456",
        published_at="2026-12-28T16:05:00Z",
    )

    async with app.run_test(size=(120, 32)) as pilot:
        await pilot.pause()
        await pilot.press("q")
        await pilot.pause()

        jobs_table = app.query_one("#jobs-table", DataTable)
        job_cols = [str(col.label) for col in jobs_table.columns.values()]
        assert "Scheduled (UTC+8)" in job_cols
        sched_col = job_cols.index("Scheduled (UTC+8)")
        assert jobs_table.get_row_at(0)[sched_col] == "2026-12-28 12:30:00"

        history_table = app.query_one("#history-table", DataTable)
        hist_cols = [str(col.label) for col in history_table.columns.values()]
        assert "Published (UTC+8)" in hist_cols
        pub_col = hist_cols.index("Published (UTC+8)")
        assert history_table.get_row_at(0)[pub_col] == "2026-12-29 00:05:00"


async def test_feat_schedule_confirm_blank_defaults_to_now_plus_30m(tmp_path: Path) -> None:
    """Feature: ScheduleConfirmModal starts blank and empty submit defaults to now + 30 min."""
    media = _make_media(tmp_path, "sched_default", 1)
    batch = _make_batch("CWT74_Day1_SchedDefault", media, coser_handle="alice_cos")
    fixed_now = dt.datetime(2026, 12, 28, 4, 0, 0, tzinfo=dt.timezone.utc)
    app = _base_app(tmp_path, batches=[batch], now_fn=lambda: fixed_now)

    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()
        await pilot.press("p")
        await pilot.pause()
        assert isinstance(app.screen, ScheduleConfirmModal)
        assert app.screen.query_one("#schedule-time-input", Input).value == ""

        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, StageResultModal)

    conn = connect_db(app.db_path)
    try:
        row = conn.execute("SELECT scheduled_at_utc FROM schedule_jobs LIMIT 1").fetchone()
        assert row is not None
        assert row["scheduled_at_utc"] == "2026-12-28T04:30:00Z"
    finally:
        conn.close()


async def test_feat_schedule_confirm_manual_utc8_time_converts_to_utc(tmp_path: Path) -> None:
    """Feature: manual UTC+8 schedule time is converted to UTC before staging."""
    media = _make_media(tmp_path, "sched_manual", 1)
    batch = _make_batch("CWT74_Day1_SchedManual", media, coser_handle="alice_cos")
    fixed_now = dt.datetime(2026, 12, 28, 4, 0, 0, tzinfo=dt.timezone.utc)
    app = _base_app(tmp_path, batches=[batch], now_fn=lambda: fixed_now)

    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()
        await pilot.press("p")
        await pilot.pause()
        assert isinstance(app.screen, ScheduleConfirmModal)
        app.screen.query_one("#schedule-time-input", Input).value = "2026-12-29 20:15"
        await pilot.click("#btn-schedule-confirm")
        await pilot.pause()
        assert isinstance(app.screen, StageResultModal)

    conn = connect_db(app.db_path)
    try:
        row = conn.execute("SELECT scheduled_at_utc FROM schedule_jobs LIMIT 1").fetchone()
        assert row is not None
        assert row["scheduled_at_utc"] == "2026-12-29T12:15:00Z"
    finally:
        conn.close()


async def test_feat_schedule_confirm_invalid_past_and_cancel_writes_nothing(tmp_path: Path) -> None:
    """Feature: invalid format/past time keep modal open; Esc cancels without DB writes."""
    media = _make_media(tmp_path, "sched_invalid", 1)
    batch = _make_batch("CWT74_Day1_SchedInvalid", media, coser_handle="alice_cos")
    fixed_now = dt.datetime(2026, 12, 28, 4, 0, 0, tzinfo=dt.timezone.utc)
    app = _base_app(tmp_path, batches=[batch], now_fn=lambda: fixed_now)

    async with app.run_test(size=(100, 32)) as pilot:
        await pilot.pause()
        await pilot.press("p")
        await pilot.pause()
        assert isinstance(app.screen, ScheduleConfirmModal)

        app.screen.query_one("#schedule-time-input", Input).value = "not-a-date"
        await pilot.click("#btn-schedule-confirm")
        await pilot.pause()
        assert isinstance(app.screen, ScheduleConfirmModal)
        err_text = _widget_text(app.screen.query_one("#schedule-confirm-error", Static))
        assert "格式" in err_text

        # 2026-12-28 11:00 UTC+8 is 2026-12-28 03:00 UTC (1h before fixed_now)
        # Wait for Textual Button's -active click animation to clear before clicking again.
        await pilot.pause(0.3)
        app.screen.query_one("#schedule-time-input", Input).value = "2026-12-28 11:00"
        await pilot.click("#btn-schedule-confirm")
        await pilot.pause()
        assert isinstance(app.screen, ScheduleConfirmModal)
        err_text = _widget_text(app.screen.query_one("#schedule-confirm-error", Static))
        assert "晚於" in err_text

        await pilot.press("escape")
        await pilot.pause()
        assert not isinstance(app.screen, ScheduleConfirmModal)
        assert "取消" in _widget_text(app.query_one("#status-banner", Static))
        assert _count_rows(app.db_path, "approval_tokens") == 0
        assert _count_rows(app.db_path, "schedule_jobs") == 0


def _make_real_jpeg(tmp_path: Path, batch_name: str, filename: str = "photo_01.jpg") -> list[Path]:
    folder = tmp_path / "media_inbox" / batch_name
    folder.mkdir(parents=True, exist_ok=True)
    img_path = folder / filename
    img = Image.new("RGB", (64, 80), color=(180, 120, 200))
    img.save(img_path, format="JPEG")
    return [img_path]


async def test_tui_dry_run_immediate_confirm_transitions_to_dry_run_done(tmp_path: Path) -> None:
    """Dry-Run checkbox + '立即核可' transitions job to DRY_RUN_DONE, consumes token, writes 0 history."""
    media = _make_real_jpeg(tmp_path, "CWT74_Day1_DryRun")
    batch = _make_batch("CWT74_Day1_DryRun", media, coser_handle="alice_cos")
    fixed_now = dt.datetime(2026, 12, 28, 4, 0, 0, tzinfo=dt.timezone.utc)
    runtime = tmp_path / ".runtime"
    app = _base_app(
        tmp_path,
        batches=[batch],
        now_fn=lambda: fixed_now,
    )

    async with app.run_test(size=(120, 32)) as pilot:
        await pilot.pause()
        await pilot.press("p")
        await pilot.pause()
        assert isinstance(app.screen, ScheduleConfirmModal)

        app.screen.query_one("#schedule-dry-run", Checkbox).value = True
        await pilot.click("#btn-schedule-confirm")
        await pilot.pause()
        assert isinstance(app.screen, StageResultModal)

        await pilot.pause(0.3)
        await pilot.click("#btn-stage-confirm")
        await pilot.pause(0.5)
        assert not isinstance(app.screen, StageResultModal)
        banner = _widget_text(app.query_one("#status-banner", Static))
        assert "DRY_RUN_DONE" in banner

    conn = connect_db(app.db_path)
    try:
        job_row = conn.execute("SELECT status, track_used FROM schedule_jobs LIMIT 1").fetchone()
        assert job_row is not None
        assert job_row["status"] == "DRY_RUN_DONE"
        assert job_row["track_used"] == "dry_run"

        tok_row = conn.execute("SELECT used_at_utc FROM approval_tokens LIMIT 1").fetchone()
        assert tok_row is not None
        assert tok_row["used_at_utc"] is not None
    finally:
        conn.close()

    assert _count_rows(app.db_path, "publish_history") == 0


async def test_tui_queue_manual_approve_wrong_token_then_correct_token(tmp_path: Path) -> None:
    """Close StageResultModal -> Queue [A] -> wrong token stays open & redacted -> right token SCHEDULED."""
    media = _make_media(tmp_path, "CWT74_Day1_ManualApprove", 1)
    batch = _make_batch("CWT74_Day1_ManualApprove", media, coser_handle="alice_cos")
    fixed_now = dt.datetime(2026, 12, 28, 4, 0, 0, tzinfo=dt.timezone.utc)
    app = _base_app(tmp_path, batches=[batch], now_fn=lambda: fixed_now)

    async with app.run_test(size=(120, 32)) as pilot:
        await pilot.pause()
        await pilot.press("p")
        await pilot.pause()
        assert isinstance(app.screen, ScheduleConfirmModal)

        await pilot.press("enter")
        await pilot.pause()
        assert isinstance(app.screen, StageResultModal)
        confirm_token = app.screen._result.confirm_token
        job_id = app.screen._result.job_id

        # Dismiss without approving
        await pilot.click("#btn-stage-close")
        await pilot.pause()
        assert not isinstance(app.screen, StageResultModal)

        # Open Queue view and press [A]
        await pilot.press("q")
        await pilot.pause()
        assert app.query_one("#view-switcher", ContentSwitcher).current == "view-queue"
        await pilot.press("a")
        await pilot.pause()
        assert isinstance(app.screen, ConfirmTokenModal)

        wrong_token = "WRONG_SECRET_TOKEN_123456"
        app.screen.query_one("#confirm-token-input", Input).value = wrong_token
        await pilot.click("#btn-confirm-token-submit")
        await pilot.pause(0.3)
        assert isinstance(app.screen, ConfirmTokenModal)
        err_text = _widget_text(app.screen.query_one("#confirm-token-error", Static))
        assert "TOKEN_NOT_FOUND" in err_text
        assert wrong_token not in err_text

        # Now submit the real token
        await pilot.pause(0.3)
        app.screen.query_one("#confirm-token-input", Input).value = confirm_token
        await pilot.click("#btn-confirm-token-submit")
        await pilot.pause(0.3)
        assert not isinstance(app.screen, ConfirmTokenModal)
        banner = _widget_text(app.query_one("#status-banner", Static))
        assert "SCHEDULED" in banner
        assert confirm_token not in banner

        jobs_table = app.query_one("#jobs-table", DataTable)
        assert jobs_table.row_count == 1
        assert jobs_table.get_row_at(0)[0] == job_id
        assert jobs_table.get_row_at(0)[3] == "SCHEDULED"

    conn = connect_db(app.db_path)
    try:
        tok_row = conn.execute("SELECT used_at_utc FROM approval_tokens LIMIT 1").fetchone()
        assert tok_row is not None
        assert tok_row["used_at_utc"] is not None
    finally:
        conn.close()


async def test_tui_queue_approve_non_pending_shows_warning_no_db_write(tmp_path: Path) -> None:
    """Pressing [A] on a non-PENDING_APPROVAL job shows warning banner without modal or DB changes."""
    media = _make_media(tmp_path, "CWT74_Day1_NonPending", 1)
    fixed_now = dt.datetime(2026, 12, 28, 4, 0, 0, tzinfo=dt.timezone.utc)
    app = _base_app(tmp_path, batches=[], now_fn=lambda: fixed_now)

    payload = PostPayload(
        coser_handle="alice_cos",
        year=2026,
        month_abbr="Dec.",
        day=12,
        event_code="CWT74",
        day_num=1,
        media_paths=media,
        schedule_at="2026-12-28T06:00:00Z",
    )
    staged = stage_job(
        payload,
        ExecutionOptions(),
        db_path=app.db_path,
        fingerprint_sha256="fp_non_pending_001",
        templates_dir=TEMPLATES_DIR,
        batch_id="CWT74_Day1_NonPending",
        now=fixed_now,
    )
    # Transition job out of PENDING_APPROVAL to CANCELLED
    conn = connect_db(app.db_path)
    try:
        conn.execute(
            "UPDATE schedule_jobs SET status = 'CANCELLED' WHERE job_id = ?",
            (staged.job_id,),
        )
        conn.commit()
    finally:
        conn.close()

    async with app.run_test(size=(120, 32)) as pilot:
        await pilot.press("q")
        await pilot.pause()
        await pilot.press("a")
        await pilot.pause()
        assert not isinstance(app.screen, ConfirmTokenModal)
        banner = _widget_text(app.query_one("#status-banner", Static))
        assert "PENDING_APPROVAL" in banner
        assert "CANCELLED" in banner

    conn = connect_db(app.db_path)
    try:
        tok_row = conn.execute("SELECT used_at_utc FROM approval_tokens LIMIT 1").fetchone()
        assert tok_row is not None
        assert tok_row["used_at_utc"] is None
        job_row = conn.execute("SELECT status FROM schedule_jobs WHERE job_id = ?", (staged.job_id,)).fetchone()
        assert job_row is not None
        assert job_row["status"] == "CANCELLED"
    finally:
        conn.close()


async def test_v062_tui_staggered_schedule_prefills_manual_confirm_modal(tmp_path: Path) -> None:
    """v0.6.2: [B] previews staggered schedule and steps through ScheduleConfirmModal pre-filled."""
    from darui.tui.app import StaggeredScheduleModal

    media_a = _make_real_jpeg(tmp_path, "CWT74_Stagger_A")
    media_b = _make_real_jpeg(tmp_path, "CWT74_Stagger_B")
    batch_a = _make_batch("CWT74_Stagger_A", media_a, coser_handle="alice_cos")
    batch_b = _make_batch("CWT74_Stagger_B", media_b, coser_handle="alice_cos")
    fixed_now = dt.datetime(2026, 12, 29, 8, 0, 0, tzinfo=dt.timezone.utc)  # 16:00 UTC+8
    app = _base_app(tmp_path, batches=[batch_a, batch_b], now_fn=lambda: fixed_now)

    async with app.run_test(size=(120, 34)) as pilot:
        await pilot.pause()
        await pilot.press("b")
        await pilot.pause()
        assert isinstance(app.screen, StaggeredScheduleModal)

        app.screen.query_one("#stagger-start-input", Input).value = "2026-12-30 12:00"
        app.screen.query_one("#stagger-interval-input", Input).value = "6"
        await pilot.pause()
        preview_text = _widget_text(app.screen.query_one("#stagger-preview", Static))
        assert "2026-12-30 12:00" in preview_text
        assert "2026-12-30 18:00" in preview_text

        await pilot.click("#btn-stagger-confirm")
        await pilot.pause()
        assert isinstance(app.screen, ScheduleConfirmModal)
        assert app.screen.query_one("#schedule-time-input", Input).value == "2026-12-30 12:00"

        # Cancelling aborts remaining queue cleanly without writing jobs
        await pilot.click("#btn-schedule-cancel")
        await pilot.pause()
        assert not isinstance(app.screen, ScheduleConfirmModal)
        assert _count_rows(app.db_path, "schedule_jobs") == 0


async def test_v062_tui_health_live_selector_audit_button(tmp_path: Path) -> None:
    """v0.6.2: [H] live selector audit button calls check_selectors_readonly(live=True)."""
    from darui.execution.browser_adapter import SelectorAuditReport, SelectorProbeEntry

    class _AuditBrowser:
        async def check_session_health(self, *, probe_live: bool = False) -> BrowserSessionHealth:
            return BrowserSessionHealth(
                ok=True,
                profile_exists=True,
                logged_in=None,
                profile_dir=tmp_path / "p",
                detail="ok",
            )

        async def check_selectors_readonly(self, *, live: bool = False) -> SelectorAuditReport:
            assert live is True
            return SelectorAuditReport(
                ok=False,
                mode="live",
                selectors_path=SELECTORS_PATH,
                probes=[
                    SelectorProbeEntry(
                        key="create_button",
                        status="fail",
                        candidate_count=5,
                        detail="drifted",
                    )
                ],
                detail="偵測到漂移",
            )

    app = _base_app(tmp_path, batches=[])
    app._browser_adapter = _AuditBrowser()  # type: ignore[assignment]
    async with app.run_test(size=(110, 32)) as pilot:
        await pilot.press("h")
        await pilot.pause()
        await pilot.click("#btn-check-selectors-live")
        await pilot.pause(0.2)
        text = _widget_text(app.query_one("#health-selectors-section", Static))
        assert "[FAIL] create_button" in text
        assert "偵測到漂移" in text


async def test_v063_tui_ctrl_r_rescans_inbox_from_disk_and_keeps_selection(tmp_path: Path) -> None:
    """v0.6.3: Ctrl+R rescans media_inbox from disk even inside Input and keeps current batch_id."""
    _make_real_jpeg(tmp_path, "CWT74_Day1_BatchA")
    app = _base_app(tmp_path, batches=None)

    async with app.run_test(size=(120, 32)) as pilot:
        await pilot.pause()
        assert len(app._batches) == 1
        assert app.current_batch is not None
        assert app.current_batch.batch_id == "CWT74_Day1_BatchA"

        _make_real_jpeg(tmp_path, "CWT74_Day1_BatchB")
        app.query_one("#input-coser_handle", Input).focus()
        await pilot.pause()
        await pilot.press("ctrl+r")
        await pilot.pause()

        assert len(app._batches) == 2
        assert app.current_batch is not None
        assert app.current_batch.batch_id == "CWT74_Day1_BatchA"
        assert "已重新整理收件匣（2 個批次）" in _widget_text(app.query_one("#status-banner", Static))


async def test_v063_tui_f5_refreshes_queue_and_health_views(tmp_path: Path) -> None:
    """v0.6.3: F5 reloads queue from SQLite and Ctrl+R re-probes health view."""
    media = _make_real_jpeg(tmp_path, "CWT74_Day1_RefreshQ")
    probe_calls = 0

    async def _counting_health_probe() -> BrowserSessionHealth:
        nonlocal probe_calls
        probe_calls += 1
        return BrowserSessionHealth(
            ok=True,
            profile_exists=True,
            logged_in=None,
            profile_dir=tmp_path / ".runtime" / "browser_profile",
            detail="ok",
        )

    app = _base_app(tmp_path, batches=[], browser_health_probe=_counting_health_probe)

    async with app.run_test(size=(120, 32)) as pilot:
        await pilot.pause()
        await pilot.press("q")
        await pilot.pause()
        jobs_table = app.query_one("#jobs-table", DataTable)
        assert jobs_table.row_count == 0

        payload = PostPayload(
            template_id="ig_cosplay_event_v1",
            coser_handle="alice_cos",
            year=2026,
            month_abbr="Dec.",
            day=29,
            event_code="CWT74",
            day_num=1,
            media_paths=media,
        )
        stage_job(
            payload,
            ExecutionOptions(),
            db_path=app.db_path,
            fingerprint_sha256="a" * 64,
            templates_dir=TEMPLATES_DIR,
            batch_id="refresh_q_batch",
            now=dt.datetime(2026, 12, 29, 8, 0, 0, tzinfo=dt.timezone.utc),
        )
        await pilot.press("f5")
        await pilot.pause()
        assert jobs_table.row_count == 1
        assert "已重新整理佇列與發佈歷史" in _widget_text(app.query_one("#status-banner", Static))

        await pilot.press("h")
        await pilot.pause(0.2)
        calls_before = probe_calls
        await pilot.press("ctrl+r")
        await pilot.pause(0.2)
        assert probe_calls == calls_before + 1
        assert "已重新整理系統健康狀態" in _widget_text(app.query_one("#status-banner", Static))


async def test_v063_tui_help_modal_documents_refresh_shortcut(tmp_path: Path) -> None:
    """v0.6.3: HelpModal documents Ctrl+R / F5 refresh shortcut."""
    app = _base_app(tmp_path, batches=[])

    async with app.run_test(size=(110, 32)) as pilot:
        await pilot.pause()
        await pilot.press("question_mark")
        await pilot.pause()
        assert isinstance(app.screen, HelpModal)
        modal_text = "\n".join(_widget_text(w) for w in app.screen.query(Static))
        assert "Ctrl+R" in modal_text
        assert "F5" in modal_text





