"""Integration tests for scheduler worker, retry/cancel, launchd worker plist, and CLI (v0.6.0)."""

from __future__ import annotations

import datetime as dt
import json
import plistlib
import sys
import types
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from darui.cli import main as cli_main
from darui.core.schemas import ExecutionOptions, PostPayload
from darui.execution.browser_adapter import BrowserPublishResult
from darui.execution.router import confirm_job, stage_job
from darui.scheduler import (
    WORKER_INTERVAL_SECONDS,
    WORKER_LABEL,
    build_worker_plist,
    cancel_job,
    claim_due_jobs,
    classify_error_retryability,
    compute_worker_exit_code,
    install_launchd_plists,
    recycle_crashed_ig_native_jobs,
    retry_job,
    run_due_jobs,
)
from darui.storage.db import connect_db, format_utc, init_db

REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATES_DIR = REPO_ROOT / "templates"


def _make_media(tmp_path: Path, batch: str = "CWT74_S") -> list[Path]:
    folder = tmp_path / "media_inbox" / batch
    folder.mkdir(parents=True, exist_ok=True)
    p = folder / "img_01.jpg"
    Image.new("RGB", (64, 80), color=(90, 140, 200)).save(p, format="JPEG")
    return [p]


class _FakeBrowser:
    def __init__(self, status: str = "PUBLISHED", error_code: str | None = None) -> None:
        self._status = status
        self._error_code = error_code

    async def publish_post(self, **kwargs: Any) -> BrowserPublishResult:
        return BrowserPublishResult(
            status=self._status,  # type: ignore[arg-type]
            track_used="headless_browser",
            ig_media_id="SCH_1" if self._status == "PUBLISHED" else None,
            ig_permalink="https://www.instagram.com/p/SCH_1/" if self._status == "PUBLISHED" else None,
            error_code=self._error_code,
            error_message="err" if self._error_code else None,
        )

    async def schedule_native_post(self, **kwargs: Any) -> BrowserPublishResult:
        return BrowserPublishResult(status="SCHEDULED_ON_IG", track_used="ig_native")


@pytest.mark.asyncio
async def test_claim_run_due_and_exit_code_priority(tmp_path: Path) -> None:
    runtime = tmp_path / ".runtime"
    db_path = runtime / "darui.db"
    init_db(db_path)
    media = _make_media(tmp_path)
    now = dt.datetime(2026, 12, 29, 1, 0, tzinfo=dt.timezone.utc)

    payload = PostPayload(
        coser_handle="alice_cos",
        year=2026,
        month_abbr="Dec.",
        day=12,
        event_code="CWT74",
        day_num=1,
        media_paths=media,
        schedule_at=format_utc(now + dt.timedelta(seconds=30)),
    )
    staged = stage_job(
        payload,
        ExecutionOptions(dry_run=False),
        db_path=db_path,
        fingerprint_sha256="1" * 64,
        templates_dir=TEMPLATES_DIR,
        now=now,
    )
    await confirm_job(
        staged.job_id,
        staged.confirm_token,
        db_path=db_path,
        runtime_root=runtime,
        templates_dir=TEMPLATES_DIR,
        now=now,
    )

    # Not due yet at `now`
    claimed_early, _ = claim_due_jobs(db_path, now=now)
    assert claimed_early == []

    # Due 2 minutes later
    report = await run_due_jobs(
        db_path=db_path,
        browser_adapter=_FakeBrowser("PUBLISHED"),  # type: ignore[arg-type]
        runtime_root=runtime,
        inbox_root=tmp_path / "media_inbox",
        templates_dir=TEMPLATES_DIR,
        now=now + dt.timedelta(minutes=2),
    )
    assert report.claimed_count == 1
    assert report.exit_code == 0
    assert report.results[0].status == "PUBLISHED"

    assert classify_error_retryability("PAUSED_AUTH_REQUIRED") == "auth_pause"
    assert classify_error_retryability("FAILED_MEDIA_MISSING") == "media_missing"
    assert compute_worker_exit_code([]) == 0


def test_cancel_retry_and_recycle_ig_native(tmp_path: Path) -> None:
    db_path = tmp_path / "darui.db"
    init_db(db_path)
    media = _make_media(tmp_path)
    now = dt.datetime(2026, 12, 29, 1, 0, tzinfo=dt.timezone.utc)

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
        ExecutionOptions(dry_run=False),
        db_path=db_path,
        fingerprint_sha256="2" * 64,
        templates_dir=TEMPLATES_DIR,
        now=now,
    )
    cancel_job(staged.job_id, db_path=db_path, now=now)

    retried = retry_job(
        staged.job_id,
        db_path=db_path,
        templates_dir=TEMPLATES_DIR,
        now=now,
    )
    assert retried.job_id == staged.job_id
    assert retried.confirm_token

    # Simulate crashed ig_native job
    expired_lease = format_utc(now - dt.timedelta(minutes=10))
    conn = connect_db(db_path)
    try:
        conn.execute(
            """
            INSERT INTO schedule_jobs (
                job_id, batch_id, fingerprint_sha256, payload_json, execution_options_json,
                payload_sha256, schedule_mode, scheduled_at_utc, status, lease_until_utc,
                created_at_utc, updated_at_utc
            ) VALUES ('job_crash', 'B1', '3333', '{}', '{}', 'pppp', 'ig_native', ?, 'RUNNING', ?, ?, ?)
            """,
            (expired_lease, expired_lease, expired_lease, expired_lease),
        )
        conn.commit()
    finally:
        conn.close()

    assert recycle_crashed_ig_native_jobs(db_path, now=now) == 1


def test_launchd_install_worker_only_and_cli_tui(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    agents_dir = tmp_path / "LaunchAgents"
    logs_dir = tmp_path / "logs"
    worker_plist = build_worker_plist(project_root=tmp_path, log_dir=logs_dir)
    assert worker_plist["Label"] == WORKER_LABEL
    assert worker_plist["StartInterval"] == WORKER_INTERVAL_SECONDS

    installed = install_launchd_plists(
        launch_agents_dir=agents_dir,
        project_root=tmp_path,
        log_dir=logs_dir,
    )
    assert len(installed) == 1
    assert installed[0].name == f"{WORKER_LABEL}.plist"
    parsed = plistlib.loads(installed[0].read_bytes())
    assert parsed["Label"] == WORKER_LABEL

    # CLI launchd install
    rc = cli_main(
        [
            "launchd",
            "install",
            "--launch-agents-dir",
            str(agents_dir),
            "--project-root",
            str(tmp_path),
            "--log-dir",
            str(logs_dir),
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert len(out["installed"]) == 1

    # CLI tui lazy import
    fake_tui_mod = types.ModuleType("darui.tui.app")
    called = {"ok": False}

    def _fake_run_tui() -> None:
        called["ok"] = True

    no_settings = str(tmp_path / "no_settings.yaml")
    fake_tui_mod.run_tui = _fake_run_tui  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "darui.tui.app", fake_tui_mod)
    assert cli_main(["tui", "--settings", no_settings]) == 0
    assert called["ok"] is True

    monkeypatch.setitem(sys.modules, "darui.tui.app", None)  # type: ignore[arg-type]
    assert cli_main(["tui", "--settings", no_settings]) == 1
    capsys.readouterr()
