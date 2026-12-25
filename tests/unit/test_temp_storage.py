"""Unit tests for TempMediaStorage Protocol and LocalMockStorage (FR-06, AC-23, EC-32)."""

from __future__ import annotations

import asyncio
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from darui.core.schemas import DaruiError
from darui.storage.temp_storage import (
    LocalMockStorage,
    StorageHealth,
    TempMediaStorage,
    TempUploadResult,
    build_object_key,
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
