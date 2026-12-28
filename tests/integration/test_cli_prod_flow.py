"""Integration tests for v0.5.0 production flows: auth init, orphan cleanup, S3 + Graph API v22.0."""

from __future__ import annotations

import datetime as dt
import io
import json
import stat
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from darui.cli import main as cli_main
from darui.core.schemas import ExecutionOptions, PostPayload, UserTag
from darui.execution.ig_graph_client import IgGraphClient
from darui.execution.router import confirm_job, execute_job, stage_job
from darui.storage.db import connect_db, format_utc, init_db
from darui.storage.temp_storage import (
    ENV_S3_ACCESS_KEY_ID,
    ENV_S3_SECRET_ACCESS_KEY,
    S3CompatibleStorage,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATES_DIR = REPO_ROOT / "templates"


def _make_jpegs(tmp_path: Path, count: int, batch_name: str = "CWT74_PROD") -> list[Path]:
    folder = tmp_path / "media_inbox" / batch_name
    folder.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for idx in range(count):
        p = folder / f"img_{idx:02d}.jpg"
        Image.new("RGB", (64, 80), color=(40 * idx + 20, 120, 200)).save(p, format="JPEG")
        paths.append(p)
    return paths


def _fake_r2_storage(
    store: dict[str, bytes],
    deleted_keys: list[str],
    *,
    fail_delete_for: str | None = None,
) -> S3CompatibleStorage:
    def s3_handler(request: httpx.Request) -> httpx.Response:
        if request.method == "HEAD":
            return httpx.Response(200)
        key = request.url.path.removeprefix("/darui-temp/")
        if request.method == "PUT":
            store[key] = request.content
            return httpx.Response(200)
        if request.method == "DELETE":
            if fail_delete_for and fail_delete_for in key:
                return httpx.Response(500, text="temporary s3 error")
            store.pop(key, None)
            deleted_keys.append(key)
            return httpx.Response(204)
        return httpx.Response(405)

    return S3CompatibleStorage(
        endpoint_url="https://acct123.r2.cloudflarestorage.com",
        bucket="darui-temp",
        region="auto",
        public_base_url="https://cdn.example.com",
        access_key_id="R2TESTACCESSKEY01",
        secret_access_key="r2-secret-" + "z" * 16,
        transport=httpx.MockTransport(s3_handler),
    )


def _fake_graph_client(
    graph_calls: list[dict[str, Any]],
    *,
    fail_publish: bool = False,
) -> IgGraphClient:
    seq = {"container": 0}

    def graph_handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        graph_calls.append({"method": request.method, "path": path, "body": body})

        if request.method == "POST" and path.endswith("/media"):
            seq["container"] += 1
            return httpx.Response(200, json={"id": f"c_{seq['container']}"})
        if request.method == "GET" and path.startswith("/v22.0/c_"):
            return httpx.Response(200, json={"status_code": "FINISHED", "status": "ok"})
        if request.method == "POST" and path.endswith("/media_publish"):
            if fail_publish:
                return httpx.Response(
                    500,
                    json={"error": {"code": 2, "message": "temporary publish error"}},
                )
            return httpx.Response(200, json={"id": "ig_media_999"})
        if request.method == "GET" and path.endswith("/ig_media_999"):
            return httpx.Response(
                200,
                json={
                    "id": "ig_media_999",
                    "permalink": "https://www.instagram.com/p/DARUI999/",
                },
            )
        return httpx.Response(404)

    return IgGraphClient(
        access_token="ig-tok-" + "m" * 24,
        ig_user_id="178414000000",
        poll_interval_sec=0.0,
        retry_delays=(),
        transport=httpx.MockTransport(graph_handler),
    )


def test_cli_auth_init_token_stdin_0600_no_leak_and_verify(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """v0.5.0: darui auth init writes 0o600 token atomically with zero plaintext leaks."""
    token_path = tmp_path / ".runtime" / "ig_api_token.json"
    fake_tok = "IGQVJ_TEST_" + "9" * 20
    monkeypatch.setattr("sys.stdin", io.StringIO(fake_tok + "\n"))

    async def fake_verify(token: str) -> dict[str, str | None]:
        assert token == fake_tok
        return {"id": "178414000000", "username": "darui_official"}

    monkeypatch.setattr("darui.cli.verify_token", fake_verify)

    rc = cli_main(
        [
            "auth",
            "init",
            "--ig-user-id",
            "178414000000",
            "--token-stdin",
            "--expires-in-days",
            "60",
            "--verify",
            "--token-path",
            str(token_path),
        ]
    )
    captured = capsys.readouterr()
    assert rc == 0
    assert fake_tok not in captured.out
    assert fake_tok not in captured.err

    payload = json.loads(captured.out)
    assert payload["status"] == "ok"
    assert payload["verified"] is True
    assert payload["verified_username"] == "darui_official"
    assert payload["has_business_discovery"] is False

    assert token_path.exists()
    mode = stat.S_IMODE(token_path.stat().st_mode)
    assert mode == 0o600
    saved = json.loads(token_path.read_text(encoding="utf-8"))
    assert saved["access_token"] == fake_tok
    assert saved["ig_user_id"] == "178414000000"


def test_cli_auth_init_verify_failure_exit_2_and_redacted(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """v0.5.0: --verify auth failure exits 2, does not write token, and scrubs plaintext."""
    from darui.core.schemas import DaruiError

    token_path = tmp_path / ".runtime" / "ig_api_token.json"
    fake_tok = "IGQVJ_BAD_" + "7" * 20
    monkeypatch.setattr("sys.stdin", io.StringIO(fake_tok))

    async def fail_verify(token: str) -> dict[str, str | None]:
        raise DaruiError(
            code="PAUSED_AUTH_REQUIRED",
            field="access_token",
            message=f"Invalid token {token}",
        )

    monkeypatch.setattr("darui.cli.verify_token", fail_verify)

    rc = cli_main(
        [
            "auth",
            "init",
            "--ig-user-id",
            "178414000000",
            "--token-stdin",
            "--verify",
            "--token-path",
            str(token_path),
        ]
    )
    captured = capsys.readouterr()
    assert rc == 2
    assert fake_tok not in captured.out
    assert fake_tok not in captured.err
    assert not token_path.exists()


@pytest.mark.asyncio
async def test_s3_and_graph_v22_single_and_carousel_publish_and_cleanup(tmp_path: Path) -> None:
    """v0.5.0: Full stage->confirm->execute closure for single & carousel (collab + user_tags)."""
    runtime = tmp_path / ".runtime"
    db_path = runtime / "darui.db"
    init_db(db_path)

    for idx, img_count in enumerate((1, 2)):
        media = _make_jpegs(tmp_path, img_count, batch_name=f"CWT74_B{idx}")
        store: dict[str, bytes] = {}
        deleted_keys: list[str] = []
        graph_calls: list[dict[str, Any]] = []
        storage = _fake_r2_storage(store, deleted_keys)
        graph_client = _fake_graph_client(graph_calls)

        payload = PostPayload(
            coser_handle="alice_cos",
            year=2026,
            month_abbr="Dec.",
            day=12,
            event_code="CWT74",
            day_num=1,
            media_paths=media,
            collaborator="collab_cos" if img_count == 2 else None,
            user_tags=[UserTag(username="alice_cos", x=0.4, y=0.6)],
        )
        staged = stage_job(
            payload,
            ExecutionOptions(dry_run=False),
            db_path=db_path,
            fingerprint_sha256=f"{idx + 1}" * 64,
            templates_dir=TEMPLATES_DIR,
            batch_id=f"CWT74_B{idx}",
        )
        confirmed = await confirm_job(
            staged.job_id,
            staged.confirm_token,
            db_path=db_path,
            storage=storage,
            graph_client=graph_client,
            runtime_root=runtime,
            inbox_root=tmp_path / "media_inbox",
            templates_dir=TEMPLATES_DIR,
        )
        assert confirmed.status == "SCHEDULED"

        pub = await execute_job(
            staged.job_id,
            db_path=db_path,
            storage=storage,
            graph_client=graph_client,
            runtime_root=runtime,
            inbox_root=tmp_path / "media_inbox",
            templates_dir=TEMPLATES_DIR,
        )
        assert pub.status == "PUBLISHED"
        assert pub.track_used == "official_api"
        assert pub.ig_media_id == "ig_media_999"
        assert pub.ig_permalink == "https://www.instagram.com/p/DARUI999/"

        # Verify Graph API payload carried collaborator and user_tags.
        create_calls = [c for c in graph_calls if c["method"] == "POST" and c["path"].endswith("/media")]
        if img_count == 2:
            assert len(create_calls) == 3  # 2 children + 1 parent
            assert create_calls[0]["body"]["user_tags"] == [{"username": "alice_cos", "x": 0.4, "y": 0.6}]
            assert create_calls[2]["body"]["media_type"] == "CAROUSEL"
            assert create_calls[2]["body"]["collaborators"] == ["collab_cos"]
        else:
            assert len(create_calls) == 1
            assert create_calls[0]["body"]["user_tags"] == [{"username": "alice_cos", "x": 0.4, "y": 0.6}]

        # Verify finally deleted all remote objects and cleared prepared dir.
        assert len(deleted_keys) == img_count
        assert store == {}
        assert not (runtime / "prepared" / staged.job_id).exists()

    conn = connect_db(db_path)
    try:
        hist_rows = conn.execute("SELECT ig_media_id, ig_permalink FROM publish_history").fetchall()
        assert len(hist_rows) == 2
        for h in hist_rows:
            assert h["ig_media_id"] == "ig_media_999"
            assert h["ig_permalink"] == "https://www.instagram.com/p/DARUI999/"
        uncleaned = conn.execute(
            "SELECT COUNT(*) AS cnt FROM media_staging_log WHERE deleted_at_utc IS NULL"
        ).fetchone()
        assert int(uncleaned["cnt"]) == 0
    finally:
        conn.close()


@pytest.mark.asyncio
async def test_failed_publish_triggers_cleanup_and_cli_orphan_recovery(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """v0.5.0: Failed cleanup leaves orphan row that ``darui storage cleanup-orphans`` recovers."""
    import asyncio

    runtime = tmp_path / ".runtime"
    db_path = runtime / "darui.db"
    init_db(db_path)

    media = _make_jpegs(tmp_path, 1, batch_name="CWT74_FAIL")
    store: dict[str, bytes] = {}
    deleted_keys: list[str] = []
    failing_delete_storage = _fake_r2_storage(store, deleted_keys, fail_delete_for="00_")
    graph_client = _fake_graph_client([], fail_publish=True)

    payload = PostPayload(
        coser_handle="bob_cos",
        year=2026,
        month_abbr="Dec.",
        day=12,
        event_code="CWT74",
        day_num=1,
        media_paths=media,
    )
    staged = stage_job(
        payload,
        ExecutionOptions(dry_run=False),
        db_path=db_path,
        fingerprint_sha256="c" * 64,
        templates_dir=TEMPLATES_DIR,
        batch_id="CWT74_FAIL",
    )
    await confirm_job(
        staged.job_id,
        staged.confirm_token,
        db_path=db_path,
        storage=failing_delete_storage,
        graph_client=graph_client,
        runtime_root=runtime,
        inbox_root=tmp_path / "media_inbox",
        templates_dir=TEMPLATES_DIR,
    )
    await execute_job(
        staged.job_id,
        db_path=db_path,
        storage=failing_delete_storage,
        graph_client=graph_client,
        runtime_root=runtime,
        inbox_root=tmp_path / "media_inbox",
        templates_dir=TEMPLATES_DIR,
    )
    assert not (runtime / "prepared" / staged.job_id).exists()

    # Backdate the orphan log row so it exceeds 30 minutes.
    old_ts = format_utc(dt.datetime.now(dt.timezone.utc) - dt.timedelta(minutes=60))
    conn = connect_db(db_path)
    try:
        row = conn.execute(
            "SELECT id, deleted_at_utc, cleanup_error FROM media_staging_log WHERE job_id = ?",
            (staged.job_id,),
        ).fetchone()
        assert row is not None
        assert row["deleted_at_utc"] is None
        assert row["cleanup_error"] is not None
        conn.execute("UPDATE media_staging_log SET uploaded_at_utc = ? WHERE id = ?", (old_ts, row["id"]))
        conn.commit()
    finally:
        conn.close()

    # Run CLI cleanup-orphans in a worker thread (since pytest-asyncio owns the current loop).
    cfg_file = tmp_path / "settings.yaml"
    cfg_file.write_text(
        """
paths:
  runtime_dir: "{rt}"
storage:
  endpoint_url: "https://acct123.r2.cloudflarestorage.com"
  bucket: "darui-temp"
  region: "auto"
execution:
  storage_backend: "r2"
""".format(rt=str(runtime)).lstrip(),
        encoding="utf-8",
    )
    monkeypatch.setenv(ENV_S3_ACCESS_KEY_ID, "R2TESTACCESSKEY01")
    monkeypatch.setenv(ENV_S3_SECRET_ACCESS_KEY, "r2-secret-" + "z" * 16)

    orig_build = __import__("darui.cli", fromlist=["build_temp_storage"]).build_temp_storage
    recovered_storage = _fake_r2_storage(store, deleted_keys, fail_delete_for=None)
    monkeypatch.setattr("darui.cli.build_temp_storage", lambda settings, **kwargs: recovered_storage)
    assert callable(orig_build)

    rc = await asyncio.to_thread(
        cli_main,
        [
            "storage",
            "cleanup-orphans",
            "--settings",
            str(cfg_file),
            "--db-path",
            str(db_path),
            "--older-than-minutes",
            "30",
        ],
    )
    captured = capsys.readouterr()
    assert rc == 0
    summary = json.loads(captured.out)
    assert summary["scanned"] == 1
    assert summary["deleted"] == 1
    assert summary["failed"] == 0
    assert store == {}
