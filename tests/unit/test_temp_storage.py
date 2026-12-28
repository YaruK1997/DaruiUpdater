"""Unit tests for TempMediaStorage Protocol and LocalMockStorage (FR-06, AC-23, EC-32)."""

from __future__ import annotations

import asyncio
import datetime as dt
from pathlib import Path
from unittest.mock import AsyncMock, patch
from urllib.parse import parse_qs, urlparse

import httpx
import pytest

from darui.core.schemas import DaruiError
from darui.storage.db import connect_db, format_utc, init_db
from darui.storage.temp_storage import (
    ENV_S3_ACCESS_KEY_ID,
    ENV_S3_SECRET_ACCESS_KEY,
    LocalMockStorage,
    S3CompatibleStorage,
    StorageHealth,
    TempMediaStorage,
    TempUploadResult,
    build_object_key,
    cleanup_orphan_staging_objects,
    upload_with_retry,
)


def test_protocol_conformance_and_object_key_builder(tmp_path: Path) -> None:
    """FR-06 / §4.4: LocalMockStorage satisfies TempMediaStorage and formats object keys."""
    storage = LocalMockStorage(runtime_root=tmp_path / ".runtime")
    assert isinstance(storage, TempMediaStorage)
    assert storage.storage_root == tmp_path / ".runtime" / "mock_storage"

    key = build_object_key("job_01", 3, "ABCDEF1234567890")
    assert key == "job_01/03_abcdef123456.jpg"

    with pytest.raises(DaruiError) as exc_job:
        build_object_key("../evil", 0, "abcdef123456")
    assert exc_job.value.code == "INVALID_JOB_ID"

    with pytest.raises(DaruiError) as exc_idx:
        build_object_key("job_01", -1, "abcdef123456")
    assert exc_idx.value.code == "INVALID_OBJECT_KEY"

    with pytest.raises(DaruiError) as exc_sha:
        build_object_key("job_01", 0, "not-hex!!")
    assert exc_sha.value.code == "INVALID_OBJECT_KEY"


@pytest.mark.asyncio
async def test_ac23_upload_three_and_delete_in_finally_on_success_and_error(
    tmp_path: Path,
) -> None:
    """AC-23: Upload 3 mock objects, verify mock URLs/status, delete all 3 in finally."""
    runtime = tmp_path / ".runtime"
    storage = LocalMockStorage(runtime_root=runtime)

    sources = []
    keys = []
    for idx in range(3):
        src = tmp_path / f"img_{idx}.jpg"
        src.write_bytes(f"jpeg-bytes-{idx}".encode())
        sources.append(src)
        keys.append(build_object_key("job_ac23", idx, f"{idx:012x}"))

    for raise_mid_flow in (False, True):
        uploaded_keys: list[str] = []
        try:
            for src, key in zip(sources, keys, strict=True):
                result = await storage.upload(src, key)
                assert result == TempUploadResult(
                    object_key=key,
                    public_url=f"https://mock.local.invalid/{key}",
                    storage_backend="local_mock",
                    cleanup_status="pending",
                )
                assert (storage.storage_root / key).read_bytes() == src.read_bytes()
                uploaded_keys.append(key)
            if raise_mid_flow:
                raise RuntimeError("simulated graph api failure")
        except RuntimeError:
            assert raise_mid_flow is True
        finally:
            for key in uploaded_keys:
                await storage.delete(key)

        job_dir = storage.storage_root / "job_ac23"
        remaining = list(job_dir.rglob("*")) if job_dir.exists() else []
        assert remaining == []

    # Idempotent delete when file is already removed.
    await storage.delete(keys[0])


@pytest.mark.asyncio
async def test_health_check_never_publishable(tmp_path: Path) -> None:
    """FR-06 / §4.7: LocalMockStorage health_check reports ok=True, publishable=False."""
    storage = LocalMockStorage(runtime_root=tmp_path / ".runtime")
    health = await storage.health_check()
    assert health == StorageHealth(
        backend="local_mock",
        ok=True,
        publishable=False,
        detail="local_mock storage ready (dry_run only)",
    )

    with patch("darui.storage.temp_storage.Path.mkdir", side_effect=OSError("disk full")):
        bad_health = await storage.health_check()
    assert bad_health.ok is False
    assert bad_health.publishable is False


@pytest.mark.asyncio
async def test_ec32_upload_with_retry_timeout_backoff_and_cleanup(tmp_path: Path) -> None:
    """EC-32: Upload timeout retries 2x (backoff 2s/4s), deletes in cleanup, raises TEMP_UPLOAD_TIMEOUT."""
    local_file = tmp_path / "img.jpg"
    local_file.write_bytes(b"data")
    key = "job_ec32/00_abcdef123456.jpg"

    class HangingStorage:
        def __init__(self, fail_attempts: int) -> None:
            self.attempts = 0
            self.fail_attempts = fail_attempts
            self.deleted: list[str] = []

        async def upload(self, local_path: Path, object_key: str) -> TempUploadResult:
            self.attempts += 1
            if self.attempts <= self.fail_attempts:
                await asyncio.sleep(5.0)
            return TempUploadResult(
                object_key=object_key,
                public_url=f"https://mock.local.invalid/{object_key}",
                storage_backend="hanging_mock",
                cleanup_status="pending",
            )

        async def delete(self, object_key: str) -> None:
            self.deleted.append(object_key)

        async def health_check(self) -> StorageHealth:
            return StorageHealth("hanging_mock", True, False, "ok")

    recorded_sleeps: list[float] = []
    real_sleep = asyncio.sleep

    async def fast_sleep(delay: float) -> None:
        if delay in (2.0, 4.0):
            recorded_sleeps.append(delay)
            return
        await real_sleep(delay)

    # All 3 attempts time out -> backoff (2.0, 4.0), cleanup delete called, error raised.
    hanging = HangingStorage(fail_attempts=3)
    with patch("darui.storage.temp_storage.asyncio.sleep", side_effect=fast_sleep):
        with pytest.raises(DaruiError) as exc_info:
            await upload_with_retry(hanging, local_file, key, timeout_sec=0.02)
    assert exc_info.value.code == "TEMP_UPLOAD_TIMEOUT"
    assert hanging.attempts == 3
    assert recorded_sleeps == [2.0, 4.0]
    assert hanging.deleted == [key]

    # Transient timeout on attempt 1 succeeds on attempt 2 without delete.
    flaky = HangingStorage(fail_attempts=1)
    recorded_sleeps.clear()
    with patch("darui.storage.temp_storage.asyncio.sleep", side_effect=fast_sleep):
        ok_res = await upload_with_retry(flaky, local_file, key, timeout_sec=0.02)
    assert ok_res.object_key == key
    assert flaky.attempts == 2
    assert recorded_sleeps == [2.0]
    assert flaky.deleted == []

    # CancelledError propagates immediately without retry.
    cancelling = HangingStorage(fail_attempts=0)
    with patch.object(cancelling, "upload", new=AsyncMock(side_effect=asyncio.CancelledError())):
        with pytest.raises(asyncio.CancelledError):
            await upload_with_retry(cancelling, local_file, key, timeout_sec=0.02)
    assert cancelling.deleted == []


@pytest.mark.asyncio
async def test_upload_and_delete_error_guards(tmp_path: Path) -> None:
    """EC-35 / FR-06: Reject invalid/escaping object keys, missing files, and permission errors."""
    storage = LocalMockStorage(runtime_root=tmp_path / ".runtime")
    src = tmp_path / "ok.jpg"
    src.write_bytes(b"ok")

    for bad_key in ("", "   ", "/abs/path.jpg", "a\\b.jpg"):
        with pytest.raises(DaruiError) as exc_bad:
            await storage.upload(src, bad_key)
        assert exc_bad.value.code == "INVALID_OBJECT_KEY"

    with pytest.raises(DaruiError) as exc_esc:
        await storage.upload(src, "../escape.jpg")
    assert exc_esc.value.code == "MEDIA_PATH_ESCAPE"

    with pytest.raises(DaruiError) as exc_miss:
        await storage.upload(tmp_path / "missing.jpg", "job_1/00_abcdef123456.jpg")
    assert exc_miss.value.code == "FAILED_MEDIA_MISSING"

    with patch("darui.storage.temp_storage.os.replace", side_effect=PermissionError("no")):
        with pytest.raises(DaruiError) as exc_perm_up:
            await storage.upload(src, "job_1/00_abcdef123456.jpg")
    assert exc_perm_up.value.code == "MEDIA_PERMISSION_DENIED"

    with patch("darui.storage.temp_storage.Path.unlink", side_effect=PermissionError("no")):
        with pytest.raises(DaruiError) as exc_perm_del:
            await storage.delete("job_1/00_abcdef123456.jpg")
    assert exc_perm_del.value.code == "MEDIA_PERMISSION_DENIED"


def _make_fake_s3_creds() -> tuple[str, str]:
    return ("R2TESTACCESSKEY01", "r2-secret-" + "xyz" * 8)


@pytest.mark.asyncio
async def test_s3_compatible_storage_sigv4_upload_delete_and_health(tmp_path: Path) -> None:
    """v0.5.0: S3CompatibleStorage supports SigV4 PUT, DELETE (204/404), HEAD health_check."""
    key_id, secret_val = _make_fake_s3_creds()
    calls: list[tuple[str, str, dict[str, str], bytes]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(
            (
                request.method,
                str(request.url),
                dict(request.headers),
                request.content,
            )
        )
        if request.method == "HEAD":
            return httpx.Response(200)
        if request.method == "PUT":
            return httpx.Response(200)
        if request.method == "DELETE":
            # First DELETE returns 204, second returns 404 (idempotent).
            del_count = sum(1 for c in calls if c[0] == "DELETE")
            return httpx.Response(204 if del_count == 1 else 404)
        return httpx.Response(405)

    storage = S3CompatibleStorage(
        endpoint_url="https://acct123.r2.cloudflarestorage.com",
        bucket="darui-temp",
        region="auto",
        public_base_url="https://cdn.example.com",
        access_key_id=key_id,
        secret_access_key=secret_val,
        transport=httpx.MockTransport(handler),
    )
    assert isinstance(storage, TempMediaStorage)
    assert key_id not in repr(storage)
    assert secret_val not in repr(storage)

    health = await storage.health_check()
    assert health.backend == "s3_compatible"
    assert health.ok is True
    assert health.publishable is True
    assert "darui-temp" in health.detail

    img = tmp_path / "photo.jpg"
    img.write_bytes(b"\xff\xd8\xff\xe0jpeg-content")
    object_key = build_object_key("job_r2_1", 0, "abcdef123456")

    res = await storage.upload(img, object_key)
    assert res == TempUploadResult(
        object_key=object_key,
        public_url=f"https://cdn.example.com/{object_key}",
        storage_backend="s3_compatible",
        cleanup_status="pending",
    )

    put_method, put_url, put_headers, put_body = calls[1]
    assert put_method == "PUT"
    assert put_url == f"https://acct123.r2.cloudflarestorage.com/darui-temp/{object_key}"
    assert put_headers["content-type"] == "image/jpeg"
    assert put_headers["authorization"].startswith("AWS4-HMAC-SHA256 Credential=")
    assert "/auto/s3/aws4_request" in put_headers["authorization"]
    assert put_body == img.read_bytes()

    # Delete succeeds on both 204 and 404 (idempotent).
    await storage.delete(object_key)
    await storage.delete(object_key)
    assert calls[2][0] == "DELETE"
    assert calls[3][0] == "DELETE"


@pytest.mark.asyncio
async def test_s3_compatible_storage_presigned_url_and_env_injection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """v0.5.0: Without public_base_url, upload returns a short-lived SigV4 presigned GET URL."""
    key_id, secret_val = _make_fake_s3_creds()
    monkeypatch.setenv(ENV_S3_ACCESS_KEY_ID, key_id)
    monkeypatch.setenv(ENV_S3_SECRET_ACCESS_KEY, secret_val)

    storage = S3CompatibleStorage(
        endpoint_url="https://s3.ap-northeast-1.amazonaws.com",
        bucket="darui-bucket",
        region="ap-northeast-1",
        presign_ttl_seconds=600,
        transport=httpx.MockTransport(lambda req: httpx.Response(200)),
    )
    img = tmp_path / "p.jpg"
    img.write_bytes(b"img-bytes")
    object_key = build_object_key("job_s3", 1, "112233445566")

    res = await storage.upload(img, object_key)
    parsed = urlparse(res.public_url)
    qs = parse_qs(parsed.query)
    assert parsed.scheme == "https"
    assert parsed.netloc == "s3.ap-northeast-1.amazonaws.com"
    assert parsed.path == f"/darui-bucket/{object_key}"
    assert qs["X-Amz-Algorithm"] == ["AWS4-HMAC-SHA256"]
    assert qs["X-Amz-Expires"] == ["600"]
    assert qs["X-Amz-SignedHeaders"] == ["host"]
    assert len(qs["X-Amz-Signature"][0]) == 64


@pytest.mark.asyncio
async def test_s3_compatible_storage_validation_and_secret_redaction(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """v0.5.0: Reject insecure/credential URLs, missing env creds, and redact secrets in errors."""
    monkeypatch.delenv(ENV_S3_ACCESS_KEY_ID, raising=False)
    monkeypatch.delenv(ENV_S3_SECRET_ACCESS_KEY, raising=False)

    with pytest.raises(DaruiError) as exc_scheme:
        S3CompatibleStorage(
            endpoint_url="http://acct.r2.cloudflarestorage.com",
            bucket="b",
            access_key_id="k",
            secret_access_key="s",
        )
    assert exc_scheme.value.code == "INSECURE_SCHEME_FORBIDDEN"

    with pytest.raises(DaruiError) as exc_cred_url:
        S3CompatibleStorage(
            endpoint_url="https://user:pw@acct.r2.cloudflarestorage.com",
            bucket="b",
            access_key_id="k",
            secret_access_key="s",
        )
    assert exc_cred_url.value.code == "URL_CREDENTIAL_FORBIDDEN"

    with pytest.raises(DaruiError) as exc_missing_env:
        S3CompatibleStorage(
            endpoint_url="https://acct.r2.cloudflarestorage.com",
            bucket="b",
        )
    assert exc_missing_env.value.code == "STORAGE_CONFIG_ERROR"

    key_id, secret_val = _make_fake_s3_creds()

    def echo_error_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            403,
            text=f"AccessDenied for {key_id} secret={secret_val}",
        )

    storage = S3CompatibleStorage(
        endpoint_url="https://acct.r2.cloudflarestorage.com",
        bucket="darui-temp",
        access_key_id=key_id,
        secret_access_key=secret_val,
        transport=httpx.MockTransport(echo_error_handler),
    )

    health = await storage.health_check()
    assert health.ok is False
    assert health.publishable is False
    assert key_id not in health.detail
    assert secret_val not in health.detail

    img = tmp_path / "x.jpg"
    img.write_bytes(b"data")
    with pytest.raises(DaruiError) as exc_up:
        await storage.upload(img, "job_1/00_abcdef123456.jpg")
    assert exc_up.value.code == "TEMP_STORAGE_UPLOAD_FAILED"
    assert key_id not in exc_up.value.message
    assert secret_val not in exc_up.value.message

    with pytest.raises(DaruiError) as exc_del:
        await storage.delete("job_1/00_abcdef123456.jpg")
    assert exc_del.value.code == "TEMP_STORAGE_DELETE_FAILED"
    assert key_id not in exc_del.value.message
    assert secret_val not in exc_del.value.message


@pytest.mark.asyncio
async def test_cleanup_orphan_staging_objects(tmp_path: Path) -> None:
    """v0.5.0: cleanup_orphan_staging_objects removes old NULL rows and records failures."""
    db_path = tmp_path / "darui.db"
    init_db(db_path)

    now = dt.datetime(2026, 12, 28, 12, 0, 0, tzinfo=dt.timezone.utc)
    old_ts = format_utc(now - dt.timedelta(minutes=45))
    fresh_ts = format_utc(now - dt.timedelta(minutes=5))

    conn = connect_db(db_path)
    try:
        conn.execute(
            """
            INSERT INTO schedule_jobs (
                job_id, batch_id, fingerprint_sha256, payload_json, execution_options_json,
                payload_sha256, schedule_mode, scheduled_at_utc, status,
                created_at_utc, updated_at_utc
            ) VALUES (?, ?, ?, '{}', '{}', ?, 'local_queue', ?, 'FAILED', ?, ?)
            """,
            ("job_orph", "B1", "f" * 64, "p" * 64, old_ts, old_ts, old_ts),
        )
        conn.execute(
            """
            INSERT INTO media_staging_log (
                job_id, storage_backend, object_key, public_url, uploaded_at_utc,
                deleted_at_utc, cleanup_error
            ) VALUES
                ('job_orph', 's3_compatible', 'job_orph/00_aaaaaaaaaaaa.jpg', 'https://cdn.example.com/0', ?, NULL, 'prev err'),
                ('job_orph', 's3_compatible', 'job_orph/01_bbbbbbbbbbbb.jpg', 'https://cdn.example.com/1', ?, NULL, NULL),
                ('job_orph', 's3_compatible', 'job_orph/02_cccccccccccc.jpg', 'https://cdn.example.com/2', ?, NULL, NULL)
            """,
            (old_ts, old_ts, fresh_ts),
        )
        conn.commit()
    finally:
        conn.close()

    deleted_keys: list[str] = []

    class PartialDeleteStorage:
        async def upload(self, local_path: Path, object_key: str) -> TempUploadResult:
            raise NotImplementedError

        async def delete(self, object_key: str) -> None:
            if "bbbbbbbbbbbb" in object_key:
                raise RuntimeError("boom Authorization: Bearer SECRET_DEL_999")
            deleted_keys.append(object_key)

        async def health_check(self) -> StorageHealth:
            return StorageHealth("s3_compatible", True, True, "ok")

    summary = await cleanup_orphan_staging_objects(
        db_path,
        PartialDeleteStorage(),
        older_than_minutes=30,
        now=now,
    )
    assert summary.scanned == 2
    assert summary.deleted == 1
    assert summary.failed == 1
    assert deleted_keys == ["job_orph/00_aaaaaaaaaaaa.jpg"]
    assert "SECRET_DEL_999" not in summary.errors[0]["error"]

    conn = connect_db(db_path)
    try:
        rows = conn.execute(
            "SELECT object_key, deleted_at_utc, cleanup_error FROM media_staging_log ORDER BY id"
        ).fetchall()
        assert rows[0]["deleted_at_utc"] == format_utc(now)
        assert rows[0]["cleanup_error"] is None
        assert rows[1]["deleted_at_utc"] is None
        assert "SECRET_DEL_999" not in str(rows[1]["cleanup_error"])
        assert rows[2]["deleted_at_utc"] is None
    finally:
        conn.close()
