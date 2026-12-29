"""Integration tests for Playwright headless browser end-to-end flow (v0.6.0)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from PIL import Image

from darui.cli import main as cli_main
from darui.core.schemas import ExecutionOptions, PostPayload
from darui.execution.browser_adapter import (
    BrowserLoginResult,
    BrowserPublishResult,
    BrowserSessionHealth,
)
from darui.execution.router import confirm_job, execute_job, stage_job
from darui.storage.db import connect_db, init_db

REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATES_DIR = REPO_ROOT / "templates"


def _make_jpegs(tmp_path: Path, count: int = 1, batch_name: str = "CWT74_HEADLESS") -> list[Path]:
    folder = tmp_path / "media_inbox" / batch_name
    folder.mkdir(parents=True, exist_ok=True)
    out: list[Path] = []
    for idx in range(count):
        p = folder / f"img_{idx:02d}.jpg"
        Image.new("RGB", (64, 80), color=(40 + idx * 30, 130, 210)).save(p, format="JPEG")
        out.append(p)
    return out


class _StubBrowserAdapter:
    def __init__(self, result: BrowserPublishResult | None = None) -> None:
        self._result = result or BrowserPublishResult(
            status="PUBLISHED",
            track_used="headless_browser",
            ig_media_id="HB_001",
            ig_permalink="https://www.instagram.com/p/HB_001/",
        )
        self.calls: list[dict[str, Any]] = []

    async def publish_post(self, **kwargs: Any) -> BrowserPublishResult:
        self.calls.append(kwargs)
        return self._result

    async def schedule_native_post(self, **kwargs: Any) -> BrowserPublishResult:
        self.calls.append(kwargs)
        return BrowserPublishResult(
            status="SCHEDULED_ON_IG",
            track_used="ig_native",
        )

    async def interactive_login(self, *, timeout_seconds: int = 300) -> BrowserLoginResult:
        return BrowserLoginResult(ok=True, profile_dir=Path(".runtime/browser_profile"), message="ok")

    async def check_session_health(self, *, probe_live: bool = False) -> BrowserSessionHealth:
        return BrowserSessionHealth(
            ok=True,
            profile_exists=True,
            logged_in=True if probe_live else None,
            profile_dir=Path(".runtime/browser_profile"),
            detail="ok",
        )


@pytest.mark.asyncio
async def test_headless_stage_confirm_execute_and_cleanup(tmp_path: Path) -> None:
    runtime = tmp_path / ".runtime"
    db_path = runtime / "darui.db"
    init_db(db_path)
    media = _make_jpegs(tmp_path, count=2)
    stub = _StubBrowserAdapter()

    payload = PostPayload(
        coser_handle="alice_cos",
        year=2026,
        month_abbr="Dec.",
        day=12,
        event_code="CWT74",
        day_num=1,
        media_paths=media,
        collaborator="collab_cos",
        photo_tag_handles=["tag_friend"],
    )
    staged = stage_job(
        payload,
        ExecutionOptions(dry_run=False),
        db_path=db_path,
        fingerprint_sha256="a" * 64,
        templates_dir=TEMPLATES_DIR,
        batch_id="CWT74_HEADLESS",
    )
    confirmed = await confirm_job(
        staged.job_id,
        staged.confirm_token,
        db_path=db_path,
        browser_adapter=stub,  # type: ignore[arg-type]
        runtime_root=runtime,
        inbox_root=tmp_path / "media_inbox",
        templates_dir=TEMPLATES_DIR,
    )
    assert confirmed.status == "SCHEDULED"

    pub = await execute_job(
        staged.job_id,
        db_path=db_path,
        browser_adapter=stub,  # type: ignore[arg-type]
        runtime_root=runtime,
        inbox_root=tmp_path / "media_inbox",
        templates_dir=TEMPLATES_DIR,
    )
    assert pub.status == "PUBLISHED"
    assert pub.track_used == "headless_browser"
    assert pub.ig_media_id == "HB_001"
    assert len(stub.calls) == 1
    assert len(stub.calls[0]["media_paths"]) == 2
    assert stub.calls[0]["collaborator"] == "collab_cos"
    assert stub.calls[0]["photo_tags"] == ["tag_friend"]
    # prepared dir must be cleaned in finally
    assert not (runtime / "prepared" / staged.job_id).exists()

    conn = connect_db(db_path)
    try:
        hist = conn.execute("SELECT ig_media_id, ig_permalink FROM publish_history").fetchall()
        assert len(hist) == 1
        assert hist[0]["ig_media_id"] == "HB_001"
    finally:
        conn.close()


def test_cli_browser_status_and_login(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    profile_dir = tmp_path / "profile"
    no_settings = str(tmp_path / "no_settings.yaml")
    rc_missing = cli_main(["browser", "status", "--settings", no_settings, "--profile-dir", str(profile_dir)])
    out_missing = json.loads(capsys.readouterr().out)
    assert rc_missing == 2
    assert out_missing["ok"] is False
    assert out_missing["profile_exists"] is False

    monkeypatch.setattr("darui.cli._build_browser_adapter", lambda *args, **kwargs: _StubBrowserAdapter())
    rc_login = cli_main(["browser", "login", "--settings", no_settings, "--profile-dir", str(profile_dir)])
    out_login = json.loads(capsys.readouterr().out)
    assert rc_login == 0
    assert out_login["status"] == "ok"

    rc_ok = cli_main(["browser", "status", "--settings", no_settings, "--profile-dir", str(profile_dir), "--live"])
    out_ok = json.loads(capsys.readouterr().out)
    assert rc_ok == 0
    assert out_ok["ok"] is True
    assert out_ok["logged_in"] is True
