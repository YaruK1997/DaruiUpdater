"""Integration tests for ``darui confirm <job_id> <confirm_token>`` CLI (FR-07/08)."""

from __future__ import annotations

import datetime as dt
import json
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from darui.cli import main as cli_main
from darui.core.schemas import DaruiError, ExecutionOptions, PostPayload
from darui.execution.router import PublishResult, stage_job
from darui.storage.db import connect_db, init_db

REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATES_DIR = REPO_ROOT / "templates"


def _make_jpeg(tmp_path: Path, batch_name: str = "CWT74_CLI") -> list[Path]:
    folder = tmp_path / "media_inbox" / batch_name
    folder.mkdir(parents=True, exist_ok=True)
    img_path = folder / "img_01.jpg"
    Image.new("RGB", (64, 80), color=(100, 150, 200)).save(img_path, format="JPEG")
    return [img_path]


def _stage_sample(
    tmp_path: Path,
    *,
    dry_run: bool = False,
    ttl_seconds: int = 900,
    now: dt.datetime | None = None,
    schedule_at: str | None = None,
    fingerprint: str = "a" * 64,
) -> tuple[Path, Path, str, str]:
    runtime = tmp_path / ".runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    db_path = runtime / "darui.db"
    init_db(db_path)
    media = _make_jpeg(tmp_path)
    future_at = schedule_at or (
        (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=2)).strftime("%Y-%m-%dT%H:%M:%SZ")
    )
    payload = PostPayload(
        coser_handle="alice_cos",
        year=2026,
        month_abbr="Dec.",
        day=12,
        event_code="CWT74",
        day_num=1,
        media_paths=media,
        schedule_at=future_at,
    )
    staged = stage_job(
        payload,
        ExecutionOptions(dry_run=dry_run),
        db_path=db_path,
        fingerprint_sha256=fingerprint,
        templates_dir=TEMPLATES_DIR,
        batch_id="CWT74_CLI",
        ttl_seconds=ttl_seconds,
        now=now,
    )
    return (runtime, db_path, staged.job_id, staged.confirm_token)


def test_cli_confirm_local_queue_success(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    runtime, db_path, job_id, token = _stage_sample(tmp_path, dry_run=False)
    rc = cli_main(
        [
            "confirm",
            job_id,
            token,
            "--db-path",
            str(db_path),
            "--runtime-dir",
            str(runtime),
            "--templates-dir",
            str(TEMPLATES_DIR),
            "--token-path",
            str(runtime / "missing_token.json"),
        ]
    )
    captured = capsys.readouterr()
    assert rc == 0
    assert token not in captured.out
    assert token not in captured.err
    data = json.loads(captured.out)
    assert set(data.keys()) == {
        "job_id",
        "status",
        "track_used",
        "ig_media_id",
        "ig_permalink",
        "error_code",
    }
    assert data["job_id"] == job_id
    assert data["status"] == "SCHEDULED"

    conn = connect_db(db_path)
    try:
        row = conn.execute("SELECT status FROM schedule_jobs WHERE job_id = ?", (job_id,)).fetchone()
        assert row is not None
        assert row["status"] == "SCHEDULED"
        tok_row = conn.execute("SELECT used_at_utc FROM approval_tokens LIMIT 1").fetchone()
        assert tok_row is not None
        assert tok_row["used_at_utc"] is not None
    finally:
        conn.close()


def test_cli_confirm_dry_run_success(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    runtime, db_path, job_id, token = _stage_sample(tmp_path, dry_run=True, fingerprint="b" * 64)
    rc = cli_main(
        [
            "confirm",
            job_id,
            token,
            "--db-path",
            str(db_path),
            "--runtime-dir",
            str(runtime),
            "--inbox-dir",
            str(tmp_path / "media_inbox"),
            "--templates-dir",
            str(TEMPLATES_DIR),
            "--token-path",
            str(runtime / "missing_token.json"),
        ]
    )
    captured = capsys.readouterr()
    assert rc == 0
    data = json.loads(captured.out)
    assert data["job_id"] == job_id
    assert data["status"] == "DRY_RUN_DONE"
    assert data["track_used"] == "dry_run"

    conn = connect_db(db_path)
    try:
        hist = conn.execute("SELECT COUNT(*) AS c FROM publish_history").fetchone()
        assert int(hist["c"]) == 0
    finally:
        conn.close()


def test_cli_confirm_wrong_token_redacts_secret(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    runtime, db_path, job_id, _real_token = _stage_sample(tmp_path, fingerprint="c" * 64)
    wrong_token = "WRONG_CLI_CONFIRM_TOKEN_987654"
    rc = cli_main(
        [
            "confirm",
            job_id,
            wrong_token,
            "--db-path",
            str(db_path),
            "--runtime-dir",
            str(runtime),
            "--templates-dir",
            str(TEMPLATES_DIR),
            "--token-path",
            str(runtime / "missing_token.json"),
        ]
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert "TOKEN_NOT_FOUND" in captured.err
    assert wrong_token not in captured.err
    assert wrong_token not in captured.out


def test_cli_confirm_expired_token_returns_1_and_redacts(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    old_now = dt.datetime.now(dt.timezone.utc) - dt.timedelta(hours=2)
    future_at = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(hours=2)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    runtime, db_path, job_id, expired_token = _stage_sample(
        tmp_path,
        ttl_seconds=60,
        now=old_now,
        schedule_at=future_at,
        fingerprint="d" * 64,
    )
    rc = cli_main(
        [
            "confirm",
            job_id,
            expired_token,
            "--db-path",
            str(db_path),
            "--runtime-dir",
            str(runtime),
            "--templates-dir",
            str(TEMPLATES_DIR),
            "--token-path",
            str(runtime / "missing_token.json"),
        ]
    )
    captured = capsys.readouterr()
    assert rc == 1
    assert "TOKEN_EXPIRED" in captured.err
    assert expired_token not in captured.err
    assert expired_token not in captured.out


def test_cli_confirm_paused_auth_required_exit_2_and_redacts_all_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    runtime = tmp_path / ".runtime"
    runtime.mkdir(parents=True, exist_ok=True)
    db_path = runtime / "darui.db"
    token_file = runtime / "ig_api_token.json"
    ig_secret = "IGQVJ_SUPER_SECRET_ACCESS_TOKEN_111"
    confirm_secret = "CONFIRM_SECRET_TOKEN_222"
    expires = (dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=30)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    token_file.write_text(
        json.dumps(
            {
                "access_token": ig_secret,
                "ig_user_id": "12345",
                "expires_at_utc": expires,
            }
        ),
        encoding="utf-8",
    )

    async def _raise_auth(*_args: Any, **_kwargs: Any) -> PublishResult:
        raise DaruiError(
            code="PAUSED_AUTH_REQUIRED",
            field="access_token",
            message=f"token failed: {ig_secret} and {confirm_secret}",
        )

    monkeypatch.setattr("darui.cli.confirm_job", _raise_auth)
    rc = cli_main(
        [
            "confirm",
            "job_auth_1",
            confirm_secret,
            "--db-path",
            str(db_path),
            "--runtime-dir",
            str(runtime),
            "--token-path",
            str(token_file),
        ]
    )
    captured = capsys.readouterr()
    assert rc == 2
    assert "PAUSED_AUTH_REQUIRED" in captured.err
    assert ig_secret not in captured.err
    assert confirm_secret not in captured.err
    assert "[REDACTED]" in captured.err

    # Also cover PublishResult(status="PAUSED_AUTH_REQUIRED") returning exit code 2
    async def _return_paused(*_args: Any, **_kwargs: Any) -> PublishResult:
        return PublishResult(
            job_id="job_auth_2",
            status="PAUSED_AUTH_REQUIRED",
            track_used="official_api",
            ig_media_id=None,
            ig_permalink=None,
            error_code="PAUSED_AUTH_REQUIRED",
        )

    monkeypatch.setattr("darui.cli.confirm_job", _return_paused)
    rc2 = cli_main(
        [
            "confirm",
            "job_auth_2",
            confirm_secret,
            "--db-path",
            str(db_path),
            "--runtime-dir",
            str(runtime),
            "--token-path",
            str(token_file),
        ]
    )
    captured2 = capsys.readouterr()
    assert rc2 == 2
    out2 = json.loads(captured2.out)
    assert out2["status"] == "PAUSED_AUTH_REQUIRED"
    assert out2["error_code"] == "PAUSED_AUTH_REQUIRED"
