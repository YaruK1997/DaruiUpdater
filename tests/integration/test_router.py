"""Integration tests for two-phase approval and headless browser router (FR-07, v0.6.0)."""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from darui.core.schemas import DaruiError, ExecutionOptions, PostPayload
from darui.execution.browser_adapter import BrowserPublishResult
from darui.execution.router import (
    compute_staggered_schedule,
    confirm_job,
    execute_job,
    stage_job,
)
from darui.storage.db import connect_db, format_utc, init_db

REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATES_DIR = REPO_ROOT / "templates"


def _make_media(tmp_path: Path, count: int = 1, batch: str = "CWT74_R") -> list[Path]:
    folder = tmp_path / "media_inbox" / batch
    folder.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for idx in range(count):
        p = folder / f"img_{idx:02d}.jpg"
        Image.new("RGB", (64, 80), color=(60 + idx * 20, 120, 190)).save(p, format="JPEG")
        paths.append(p)
    return paths


class _FakeBrowser:
    def __init__(self, result: BrowserPublishResult) -> None:
        self._result = result
        self.calls: list[dict[str, Any]] = []

    async def publish_post(self, **kwargs: Any) -> BrowserPublishResult:
        self.calls.append({"mode": "publish", **kwargs})
        return self._result

    async def schedule_native_post(self, **kwargs: Any) -> BrowserPublishResult:
        self.calls.append({"mode": "schedule", **kwargs})
        return self._result


def test_staggered_schedule_and_matrix_validation(tmp_path: Path) -> None:
    now = dt.datetime(2026, 12, 29, 0, 0, tzinfo=dt.timezone.utc)
    start = now + dt.timedelta(hours=1)
    assigned = compute_staggered_schedule(
        ["B_02", "B_01"],
        start,
        2.0,
        schedule_mode="local_queue",
        now=now,
    )
    assert assigned["B_01"] == format_utc(start)
    assert assigned["B_02"] == format_utc(start + dt.timedelta(hours=2))

    # Reject past schedule_at for local_queue
    db_path = tmp_path / "darui.db"
    init_db(db_path)
    media = _make_media(tmp_path)
    past_payload = PostPayload(
        coser_handle="alice_cos",
        year=2026,
        month_abbr="Dec.",
        day=12,
        event_code="CWT74",
        day_num=1,
        media_paths=media,
        schedule_at=format_utc(now - dt.timedelta(hours=1)),
    )
    with pytest.raises(DaruiError) as exc_past:
        stage_job(
            past_payload,
            ExecutionOptions(dry_run=False),
            db_path=db_path,
            fingerprint_sha256="a" * 64,
            templates_dir=TEMPLATES_DIR,
            now=now,
        )
    assert exc_past.value.code == "SCHEDULE_TIME_IN_PAST"


@pytest.mark.asyncio
async def test_dry_run_skips_browser_and_history(tmp_path: Path) -> None:
    runtime = tmp_path / ".runtime"
    db_path = runtime / "darui.db"
    init_db(db_path)
    media = _make_media(tmp_path)
    now = dt.datetime(2026, 12, 29, 0, 0, tzinfo=dt.timezone.utc)
    payload = PostPayload(
        coser_handle="alice_cos",
        year=2026,
        month_abbr="Dec.",
        day=12,
        event_code="CWT74",
        day_num=1,
        media_paths=media,
        schedule_at=format_utc(now + dt.timedelta(hours=1)),
    )
    staged = stage_job(
        payload,
        ExecutionOptions(dry_run=True),
        db_path=db_path,
        fingerprint_sha256="b" * 64,
        templates_dir=TEMPLATES_DIR,
        now=now,
    )
    fake_browser = _FakeBrowser(BrowserPublishResult(status="PUBLISHED", track_used="headless_browser"))
    res = await confirm_job(
        staged.job_id,
        staged.confirm_token,
        db_path=db_path,
        browser_adapter=fake_browser,  # type: ignore[arg-type]
        runtime_root=runtime,
        inbox_root=tmp_path / "media_inbox",
        templates_dir=TEMPLATES_DIR,
        now=now,
    )
    assert res.status == "DRY_RUN_DONE"
    assert res.track_used == "dry_run"
    assert fake_browser.calls == []
    assert not (runtime / "prepared" / staged.job_id).exists()

    conn = connect_db(db_path)
    try:
        cnt = conn.execute("SELECT COUNT(*) AS c FROM publish_history").fetchone()
        assert int(cnt["c"]) == 0
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_ig_native_schedule_and_auth_pause(tmp_path: Path) -> None:
    runtime = tmp_path / ".runtime"
    db_path = runtime / "darui.db"
    init_db(db_path)
    media = _make_media(tmp_path)
    now = dt.datetime(2026, 12, 29, 0, 0, tzinfo=dt.timezone.utc)
    target = format_utc(now + dt.timedelta(hours=3))

    payload = PostPayload(
        coser_handle="alice_cos",
        year=2026,
        month_abbr="Dec.",
        day=12,
        event_code="CWT74",
        day_num=1,
        media_paths=media,
        schedule_mode="ig_native",
        schedule_at=target,
    )
    staged = stage_job(
        payload,
        ExecutionOptions(dry_run=False),
        db_path=db_path,
        fingerprint_sha256="c" * 64,
        templates_dir=TEMPLATES_DIR,
        now=now,
    )
    fake_browser = _FakeBrowser(
        BrowserPublishResult(status="SCHEDULED_ON_IG", track_used="ig_native")
    )
    res = await confirm_job(
        staged.job_id,
        staged.confirm_token,
        db_path=db_path,
        browser_adapter=fake_browser,  # type: ignore[arg-type]
        runtime_root=runtime,
        inbox_root=tmp_path / "media_inbox",
        templates_dir=TEMPLATES_DIR,
        now=now,
    )
    assert res.status == "SCHEDULED_ON_IG"
    assert fake_browser.calls[0]["mode"] == "schedule"

    # Auth pause does not retry.
    staged2 = stage_job(
        payload.model_copy(update={"schedule_mode": "local_queue"}),
        ExecutionOptions(dry_run=False),
        db_path=db_path,
        fingerprint_sha256="d" * 64,
        templates_dir=TEMPLATES_DIR,
        now=now,
    )
    auth_browser = _FakeBrowser(
        BrowserPublishResult(
            status="PAUSED_AUTH_REQUIRED",
            track_used="headless_browser",
            error_code="PAUSED_AUTH_REQUIRED",
            error_message="login required",
        )
    )
    await confirm_job(
        staged2.job_id,
        staged2.confirm_token,
        db_path=db_path,
        browser_adapter=auth_browser,  # type: ignore[arg-type]
        runtime_root=runtime,
        inbox_root=tmp_path / "media_inbox",
        templates_dir=TEMPLATES_DIR,
        now=now,
    )
    res2 = await execute_job(
        staged2.job_id,
        db_path=db_path,
        browser_adapter=auth_browser,  # type: ignore[arg-type]
        runtime_root=runtime,
        inbox_root=tmp_path / "media_inbox",
        templates_dir=TEMPLATES_DIR,
        now=now,
    )
    assert res2.status == "PAUSED_AUTH_REQUIRED"


@pytest.mark.asyncio
async def test_transient_browser_error_retries_with_backoff(tmp_path: Path) -> None:
    runtime = tmp_path / ".runtime"
    db_path = runtime / "darui.db"
    init_db(db_path)
    media = _make_media(tmp_path)
    now = dt.datetime(2026, 12, 29, 0, 0, tzinfo=dt.timezone.utc)
    payload = PostPayload(
        coser_handle="alice_cos",
        year=2026,
        month_abbr="Dec.",
        day=12,
        event_code="CWT74",
        day_num=1,
        media_paths=media,
        schedule_at=format_utc(now + dt.timedelta(minutes=10)),
    )
    staged = stage_job(
        payload,
        ExecutionOptions(dry_run=False),
        db_path=db_path,
        fingerprint_sha256="e" * 64,
        templates_dir=TEMPLATES_DIR,
        now=now,
    )
    flaky_browser = _FakeBrowser(
        BrowserPublishResult(
            status="FAILED",
            track_used="headless_browser",
            error_code="BROWSER_SUBMIT_UNCONFIRMED",
            error_message="toast not visible",
        )
    )
    await confirm_job(
        staged.job_id,
        staged.confirm_token,
        db_path=db_path,
        browser_adapter=flaky_browser,  # type: ignore[arg-type]
        runtime_root=runtime,
        inbox_root=tmp_path / "media_inbox",
        templates_dir=TEMPLATES_DIR,
        now=now,
    )
    res = await execute_job(
        staged.job_id,
        db_path=db_path,
        browser_adapter=flaky_browser,  # type: ignore[arg-type]
        runtime_root=runtime,
        inbox_root=tmp_path / "media_inbox",
        templates_dir=TEMPLATES_DIR,
        now=now,
    )
    assert res.status == "SCHEDULED"

    conn = connect_db(db_path)
    try:
        row = conn.execute(
            "SELECT status, retry_count, scheduled_at_utc FROM schedule_jobs WHERE job_id = ?",
            (staged.job_id,),
        ).fetchone()
        assert row["status"] == "SCHEDULED"
        assert int(row["retry_count"]) == 1
        assert row["scheduled_at_utc"] == format_utc(now + dt.timedelta(seconds=300))
    finally:
        conn.close()
