"""Temporary media storage Protocol and ``LocalMockStorage`` (FR-06, §4.4, §4.7)."""

from __future__ import annotations

import asyncio
import logging
import os
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal, Protocol, runtime_checkable

from darui.core.guards import DRY_RUN_MOCK_DOMAIN
from darui.core.schemas import DaruiError

CleanupStatus = Literal["pending", "deleted", "failed"]

DEFAULT_UPLOAD_TIMEOUT_SEC = 15.0
DEFAULT_UPLOAD_RETRY_DELAYS: tuple[float, ...] = (2.0, 4.0)
_JOB_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")
_HEX_PATTERN = re.compile(r"^[0-9a-f]{12}$")
_LOGGER = logging.getLogger(__name__)


@dataclass(frozen=True)
class TempUploadResult:
    """Result returned by ``TempMediaStorage.upload()`` (§4.7)."""

    object_key: str
    public_url: str
    storage_backend: str
    cleanup_status: CleanupStatus


@dataclass(frozen=True)
class StorageHealth:
    """Health and publishability status of a ``TempMediaStorage`` backend (§4.7)."""

    backend: str
    ok: bool
    publishable: bool
    detail: str


@runtime_checkable
class TempMediaStorage(Protocol):
    """Protocol abstracting temporary public media hosting for Graph API (§4.4)."""

    async def upload(self, local_path: Path, object_key: str) -> TempUploadResult: ...
    async def delete(self, object_key: str) -> None: ...
    async def health_check(self) -> StorageHealth: ...


def build_object_key(job_id: str, index: int, sha256_hex: str) -> str:
    """Format canonical object key ``<job_id>/<index:02d>_<sha256[:12]>.jpg`` (FR-06)."""
    if (
        not isinstance(job_id, str)
        or not job_id.strip()
        or ".." in job_id
        or not _JOB_ID_PATTERN.match(job_id)
    ):
        raise DaruiError(
            code="INVALID_JOB_ID",
            field="job_id",
            message=f"job_id 格式無效：{job_id!r}",
        )
    if index < 0:
        raise DaruiError(
            code="INVALID_OBJECT_KEY",
            field="index",
            message=f"index 必須 >= 0，目前為 {index}",
        )
    short_hash = sha256_hex[:12].lower() if isinstance(sha256_hex, str) else ""
    if not _HEX_PATTERN.match(short_hash):
        raise DaruiError(
            code="INVALID_OBJECT_KEY",
            field="sha256",
            message="sha256 必須至少含 12 位十六進位字元",
        )
    return f"{job_id}/{index:02d}_{short_hash}.jpg"


class LocalMockStorage:
    """Local filesystem mock storage under ``<runtime_root>/mock_storage/`` (dry-run only)."""

    backend: str = "local_mock"

    def __init__(self, runtime_root: Path = Path(".runtime")) -> None:
        self._runtime_root = Path(runtime_root)
        self._storage_root = self._runtime_root / "mock_storage"

    @property
    def storage_root(self) -> Path:
        return self._storage_root

    def _resolve_object_path(self, object_key: str) -> Path:
        if (
            not isinstance(object_key, str)
            or not object_key.strip()
            or "\\" in object_key
            or object_key.startswith("/")
        ):
            raise DaruiError(
                code="INVALID_OBJECT_KEY",
                field="object_key",
                message=f"object_key 格式無效：{object_key!r}",
            )
        posix = PurePosixPath(object_key)
        if posix.is_absolute() or ".." in posix.parts or not posix.parts:
            raise DaruiError(
                code="MEDIA_PATH_ESCAPE",
                field="object_key",
                message=f"object_key 禁止包含 '..' 或絕對路徑：{object_key!r}",
            )
        root = self._storage_root.resolve()
        candidate = (root / Path(*posix.parts)).resolve()
        try:
            candidate.relative_to(root)
        except ValueError as exc:
            raise DaruiError(
                code="MEDIA_PATH_ESCAPE",
                field="object_key",
                message=f"object_key 超出暫存根目錄：{object_key!r}",
            ) from exc
        return candidate

    async def upload(self, local_path: Path, object_key: str) -> TempUploadResult:
        """Write ``local_path`` into ``.runtime/mock_storage/<object_key>``."""
        target = self._resolve_object_path(object_key)
        source = Path(local_path)
        if not source.exists() or not source.is_file():
            raise DaruiError(
                code="FAILED_MEDIA_MISSING",
                field="local_path",
                message=f"找不到欲上傳的暫存檔案：{source}",
            )
        try:
            data = source.read_bytes()
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp_path = target.parent / f".tmp_{os.getpid()}_{target.name}"
            tmp_path.write_bytes(data)
            os.replace(tmp_path, target)
        except PermissionError as exc:
            raise DaruiError(
                code="MEDIA_PERMISSION_DENIED",
                field="object_key",
                message=f"無權限讀寫暫存媒體檔案：{target}",
            ) from exc
        return TempUploadResult(
            object_key=object_key,
            public_url=f"https://{DRY_RUN_MOCK_DOMAIN}/{object_key}",
            storage_backend=self.backend,
            cleanup_status="pending",
        )

    async def delete(self, object_key: str) -> None:
        """Remove ``.runtime/mock_storage/<object_key>`` idempotently."""
        target = self._resolve_object_path(object_key)
        try:
            target.unlink(missing_ok=True)
        except PermissionError as exc:
            raise DaruiError(
                code="MEDIA_PERMISSION_DENIED",
                field="object_key",
                message=f"無權限刪除暫存媒體檔案：{target}",
            ) from exc
        root = self._storage_root.resolve()
        parent = target.parent
        if parent != root and parent.exists():
            try:
                parent.rmdir()
            except OSError:
                pass

    async def health_check(self) -> StorageHealth:
        """Verify mock storage root is usable; always reports ``publishable=False``."""
        try:
            self._storage_root.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            return StorageHealth(
                backend=self.backend,
                ok=False,
                publishable=False,
                detail=f"mock_storage unavailable: {exc}",
            )
        return StorageHealth(
            backend=self.backend,
            ok=True,
            publishable=False,
            detail="local_mock storage ready (dry_run only)",
        )


async def upload_with_retry(
    storage: TempMediaStorage,
    local_path: Path,
    object_key: str,
    *,
    timeout_sec: float = DEFAULT_UPLOAD_TIMEOUT_SEC,
    retry_delays: Sequence[float] = DEFAULT_UPLOAD_RETRY_DELAYS,
) -> TempUploadResult:
    """Upload with timeout retry (default 15s, backoff 2s/4s) and cleanup on failure (EC-32)."""
    delays = tuple(retry_delays)
    last_exc: TimeoutError | None = None
    for attempt in range(len(delays) + 1):
        try:
            return await asyncio.wait_for(
                storage.upload(local_path, object_key),
                timeout=timeout_sec,
            )
        except asyncio.CancelledError:
            raise
        except TimeoutError as exc:
            last_exc = exc
            if attempt < len(delays):
                await asyncio.sleep(delays[attempt])
    try:
        await storage.delete(object_key)
    except Exception as cleanup_exc:
        _LOGGER.warning("Temp media cleanup failed for %s: %s", object_key, cleanup_exc)
    raise DaruiError(
        code="TEMP_UPLOAD_TIMEOUT",
        field="object_key",
        message=f"暫存上傳逾時（已重試 {len(delays)} 次）：{object_key}",
    ) from last_exc
