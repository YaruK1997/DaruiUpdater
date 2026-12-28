"""Temporary media storage Protocol, ``LocalMockStorage``, ``S3CompatibleStorage``, and orphan cleanup (FR-06, §4.4, §4.7)."""

from __future__ import annotations

import asyncio
import datetime as dt
import hashlib
import hmac
import logging
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Literal, Protocol, runtime_checkable
from urllib.parse import quote, urlencode, urlparse

import httpx

from darui.core.guards import (
    DRY_RUN_MOCK_DOMAIN,
    DomainGuard,
    SecretRedactionFilter,
    redact_secrets,
)
from darui.core.schemas import DaruiError
from darui.storage.db import connect_db, format_utc, transaction

CleanupStatus = Literal["pending", "deleted", "failed"]

DEFAULT_UPLOAD_TIMEOUT_SEC = 15.0
DEFAULT_UPLOAD_RETRY_DELAYS: tuple[float, ...] = (2.0, 4.0)
DEFAULT_PRESIGN_TTL_SECONDS = 900
MAX_PRESIGN_TTL_SECONDS = 604_800  # 7 days (SigV4 maximum)
DEFAULT_ORPHAN_OLDER_THAN_MINUTES = 30
ENV_S3_ACCESS_KEY_ID = "DARUI_S3_ACCESS_KEY_ID"
ENV_S3_SECRET_ACCESS_KEY = "DARUI_S3_SECRET_ACCESS_KEY"
_SIGV4_ALGORITHM = "AWS4-HMAC-SHA256"
_SIGV4_SERVICE = "s3"
_EMPTY_PAYLOAD_SHA256 = hashlib.sha256(b"").hexdigest()
_JOB_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")
_HEX_PATTERN = re.compile(r"^[0-9a-f]{12}$")
_LOGGER = logging.getLogger(__name__)
if not any(isinstance(f, SecretRedactionFilter) for f in _LOGGER.filters):
    _LOGGER.addFilter(SecretRedactionFilter())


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


def _validate_object_key(object_key: str) -> PurePosixPath:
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
    return posix


def _encode_s3_path(path: str) -> str:
    return "/".join(quote(seg, safe="-_.~") for seg in path.split("/"))


def _host_header_for_url(url: str) -> str:
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    port = parsed.port
    if port is not None and not (
        (parsed.scheme.lower() == "https" and port == 443)
        or (parsed.scheme.lower() == "http" and port == 80)
    ):
        return f"{host}:{port}"
    return host


def _hmac_sha256(key: bytes, msg: str) -> bytes:
    return hmac.new(key, msg.encode("utf-8"), hashlib.sha256).digest()


def _sigv4_signing_key(
    secret_key: str,
    date_stamp: str,
    region: str,
    service: str = _SIGV4_SERVICE,
) -> bytes:
    k_date = _hmac_sha256(("AWS4" + secret_key).encode("utf-8"), date_stamp)
    k_region = _hmac_sha256(k_date, region)
    k_service = _hmac_sha256(k_region, service)
    return _hmac_sha256(k_service, "aws4_request")


def _canonical_query_string(params: Mapping[str, str]) -> str:
    encoded = [
        (quote(str(k), safe="-_.~"), quote(str(v), safe="-_.~"))
        for k, v in params.items()
    ]
    encoded.sort()
    return "&".join(f"{k}={v}" for k, v in encoded)


def _now_utc(now: dt.datetime | None = None) -> dt.datetime:
    if now is None:
        return dt.datetime.now(dt.timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=dt.timezone.utc)
    return now.astimezone(dt.timezone.utc)


def _extract_url_host(url: str, *, field: str) -> str:
    if not isinstance(url, str) or not url.strip():
        raise DaruiError(
            code="STORAGE_CONFIG_ERROR",
            field=field,
            message=f"{field} 不可為空",
        )
    parsed = urlparse(url.strip())
    if parsed.scheme.lower() != "https":
        raise DaruiError(
            code="INSECURE_SCHEME_FORBIDDEN",
            field=field,
            message=f"{field} 僅允許 https://，禁止 {parsed.scheme!r}",
            expected_format="https://...",
        )
    if parsed.username is not None or parsed.password is not None:
        raise DaruiError(
            code="URL_CREDENTIAL_FORBIDDEN",
            field=field,
            message=f"{field} 禁止內嵌帳密憑證",
        )
    host = (parsed.hostname or "").lower()
    if not host:
        raise DaruiError(
            code="INVALID_URL",
            field=field,
            message=f"{field} 缺少合法 hostname",
        )
    return host


class S3CompatibleStorage:
    """Cloudflare R2 / S3-compatible ``TempMediaStorage`` using ``httpx`` + pure-Python AWS SigV4."""

    backend: str = "s3_compatible"

    def __init__(
        self,
        *,
        endpoint_url: str,
        bucket: str,
        region: str = "auto",
        public_base_url: str | None = None,
        presign_ttl_seconds: int = DEFAULT_PRESIGN_TTL_SECONDS,
        access_key_id: str | None = None,
        secret_access_key: str | None = None,
        timeout_sec: float = DEFAULT_UPLOAD_TIMEOUT_SEC,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        endpoint_host = _extract_url_host(endpoint_url, field="storage.endpoint_url")
        cleaned_endpoint = endpoint_url.strip().rstrip("/")
        allowed_domains: set[str] = {endpoint_host}

        cleaned_public_base: str | None = None
        if public_base_url is not None and public_base_url.strip():
            public_host = _extract_url_host(public_base_url, field="storage.public_base_url")
            allowed_domains.add(public_host)
            cleaned_public_base = public_base_url.strip().rstrip("/")

        self._domain_guard = DomainGuard(allowed_domains=allowed_domains)
        self._endpoint_url = self._domain_guard.check(cleaned_endpoint)
        if cleaned_public_base is not None:
            self._public_base_url: str | None = self._domain_guard.check(cleaned_public_base)
        else:
            self._public_base_url = None

        if (
            not isinstance(bucket, str)
            or not bucket.strip()
            or "/" in bucket
            or ".." in bucket
            or any(ch.isspace() for ch in bucket.strip())
        ):
            raise DaruiError(
                code="STORAGE_CONFIG_ERROR",
                field="storage.bucket",
                message=f"storage.bucket 格式無效：{bucket!r}",
            )
        self._bucket = bucket.strip()

        if not isinstance(region, str) or not region.strip():
            raise DaruiError(
                code="STORAGE_CONFIG_ERROR",
                field="storage.region",
                message="storage.region 不可為空",
            )
        self._region = region.strip()

        if (
            isinstance(presign_ttl_seconds, bool)
            or not isinstance(presign_ttl_seconds, int)
            or presign_ttl_seconds < 1
            or presign_ttl_seconds > MAX_PRESIGN_TTL_SECONDS
        ):
            raise DaruiError(
                code="STORAGE_CONFIG_ERROR",
                field="storage.presign_ttl_seconds",
                message=(
                    f"presign_ttl_seconds 必須介於 1..{MAX_PRESIGN_TTL_SECONDS}，"
                    f"目前為 {presign_ttl_seconds!r}"
                ),
            )
        self._presign_ttl_seconds = presign_ttl_seconds

        resolved_key_id = (
            access_key_id if access_key_id is not None else os.environ.get(ENV_S3_ACCESS_KEY_ID)
        )
        resolved_secret = (
            secret_access_key
            if secret_access_key is not None
            else os.environ.get(ENV_S3_SECRET_ACCESS_KEY)
        )
        if not isinstance(resolved_key_id, str) or not resolved_key_id.strip():
            raise DaruiError(
                code="STORAGE_CONFIG_ERROR",
                field=ENV_S3_ACCESS_KEY_ID,
                message=f"缺少環境變數 {ENV_S3_ACCESS_KEY_ID}（禁止於 settings.yaml 明文填寫）",
            )
        if not isinstance(resolved_secret, str) or not resolved_secret.strip():
            raise DaruiError(
                code="STORAGE_CONFIG_ERROR",
                field=ENV_S3_SECRET_ACCESS_KEY,
                message=f"缺少環境變數 {ENV_S3_SECRET_ACCESS_KEY}（禁止於 settings.yaml 明文填寫）",
            )
        self._access_key_id = resolved_key_id.strip()
        self._secret_access_key = resolved_secret.strip()
        self._timeout_sec = float(timeout_sec)
        self._transport = transport

    def __repr__(self) -> str:
        return (
            f"S3CompatibleStorage(endpoint_url={self._endpoint_url!r}, "
            f"bucket={self._bucket!r}, region={self._region!r}, "
            f"public_base_url={self._public_base_url!r}, "
            f"access_key_id='[REDACTED]', secret_access_key='[REDACTED]')"
        )

    def _sanitize(self, text: str) -> str:
        safe = redact_secrets(text)
        for secret in (self._access_key_id, self._secret_access_key):
            safe = safe.replace(secret, "[REDACTED]")
            encoded = quote(secret, safe="")
            if encoded and encoded != secret:
                safe = safe.replace(encoded, "[REDACTED]")
        return safe

    def _bucket_url(self) -> str:
        return f"{self._endpoint_url}/{quote(self._bucket, safe='-_.~')}"

    def _object_url(self, object_key: str) -> str:
        posix = _validate_object_key(object_key)
        encoded_key = _encode_s3_path(posix.as_posix())
        return f"{self._bucket_url()}/{encoded_key}"

    def _public_url(self, object_key: str, *, now: dt.datetime | None = None) -> str:
        posix = _validate_object_key(object_key)
        encoded_key = _encode_s3_path(posix.as_posix())
        if self._public_base_url is not None:
            return self._domain_guard.check(f"{self._public_base_url}/{encoded_key}")
        return self.generate_presigned_get_url(object_key, now=now)

    def _sign_headers(
        self,
        method: Literal["PUT", "DELETE", "HEAD"],
        url: str,
        *,
        payload: bytes = b"",
        content_type: str | None = None,
        now: dt.datetime | None = None,
    ) -> dict[str, str]:
        validated_url = self._domain_guard.check(url)
        parsed = urlparse(validated_url)
        now_utc = _now_utc(now)
        amz_date = now_utc.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now_utc.strftime("%Y%m%d")
        payload_hash = (
            hashlib.sha256(payload).hexdigest() if payload else _EMPTY_PAYLOAD_SHA256
        )
        host = _host_header_for_url(validated_url)

        sign_map: dict[str, str] = {
            "host": host,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
        }
        headers: dict[str, str] = {
            "Host": host,
            "x-amz-content-sha256": payload_hash,
            "x-amz-date": amz_date,
        }
        if content_type is not None:
            sign_map["content-type"] = content_type
            headers["Content-Type"] = content_type

        sorted_keys = sorted(sign_map.keys())
        canonical_headers = "".join(f"{k}:{sign_map[k]}\n" for k in sorted_keys)
        signed_headers = ";".join(sorted_keys)
        canonical_uri = parsed.path or "/"
        canonical_request = "\n".join(
            [
                method,
                canonical_uri,
                "",
                canonical_headers,
                signed_headers,
                payload_hash,
            ]
        )
        credential_scope = f"{date_stamp}/{self._region}/{_SIGV4_SERVICE}/aws4_request"
        string_to_sign = "\n".join(
            [
                _SIGV4_ALGORITHM,
                amz_date,
                credential_scope,
                hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
            ]
        )
        signing_key = _sigv4_signing_key(self._secret_access_key, date_stamp, self._region)
        signature = hmac.new(
            signing_key, string_to_sign.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        headers["Authorization"] = (
            f"{_SIGV4_ALGORITHM} "
            f"Credential={self._access_key_id}/{credential_scope}, "
            f"SignedHeaders={signed_headers}, "
            f"Signature={signature}"
        )
        return headers

    def generate_presigned_get_url(
        self,
        object_key: str,
        *,
        expires_seconds: int | None = None,
        now: dt.datetime | None = None,
    ) -> str:
        """Generate a short-lived SigV4 presigned GET URL for ``object_key``."""
        ttl = self._presign_ttl_seconds if expires_seconds is None else expires_seconds
        if isinstance(ttl, bool) or not isinstance(ttl, int) or ttl < 1 or ttl > MAX_PRESIGN_TTL_SECONDS:
            raise DaruiError(
                code="STORAGE_CONFIG_ERROR",
                field="storage.presign_ttl_seconds",
                message=f"presign TTL 必須介於 1..{MAX_PRESIGN_TTL_SECONDS}",
            )
        url = self._domain_guard.check(self._object_url(object_key))
        parsed = urlparse(url)
        now_utc = _now_utc(now)
        amz_date = now_utc.strftime("%Y%m%dT%H%M%SZ")
        date_stamp = now_utc.strftime("%Y%m%d")
        credential_scope = f"{date_stamp}/{self._region}/{_SIGV4_SERVICE}/aws4_request"
        query_params = {
            "X-Amz-Algorithm": _SIGV4_ALGORITHM,
            "X-Amz-Credential": f"{self._access_key_id}/{credential_scope}",
            "X-Amz-Date": amz_date,
            "X-Amz-Expires": str(ttl),
            "X-Amz-SignedHeaders": "host",
        }
        canonical_query = _canonical_query_string(query_params)
        host = _host_header_for_url(url)
        canonical_request = "\n".join(
            [
                "GET",
                parsed.path or "/",
                canonical_query,
                f"host:{host}\n",
                "host",
                "UNSIGNED-PAYLOAD",
            ]
        )
        string_to_sign = "\n".join(
            [
                _SIGV4_ALGORITHM,
                amz_date,
                credential_scope,
                hashlib.sha256(canonical_request.encode("utf-8")).hexdigest(),
            ]
        )
        signing_key = _sigv4_signing_key(self._secret_access_key, date_stamp, self._region)
        signature = hmac.new(
            signing_key, string_to_sign.encode("utf-8"), hashlib.sha256
        ).hexdigest()
        final_query = f"{canonical_query}&X-Amz-Signature={signature}"
        return f"{url}?{final_query}"

    async def upload(self, local_path: Path, object_key: str) -> TempUploadResult:
        """Upload ``local_path`` as ``image/jpeg`` using AWS SigV4 ``PUT``."""
        url = self._domain_guard.check(self._object_url(object_key))
        source = Path(local_path)
        if not source.exists() or not source.is_file():
            raise DaruiError(
                code="FAILED_MEDIA_MISSING",
                field="local_path",
                message=f"找不到欲上傳的暫存檔案：{source}",
            )
        try:
            data = source.read_bytes()
        except PermissionError as exc:
            raise DaruiError(
                code="MEDIA_PERMISSION_DENIED",
                field="local_path",
                message=f"無權限讀取暫存媒體檔案：{source}",
            ) from exc

        headers = self._sign_headers("PUT", url, payload=data, content_type="image/jpeg")
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout_sec,
                follow_redirects=False,
                transport=self._transport,
            ) as client:
                response = await client.put(url, content=data, headers=headers)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            safe = self._sanitize(f"暫存媒體上傳連線失敗：{exc}")
            raise DaruiError(
                code="TEMP_STORAGE_UPLOAD_FAILED",
                field="storage_backend",
                message=safe,
            ) from exc

        if response.status_code not in (200, 201, 204):
            detail = self._sanitize((response.text or "")[:200])
            raise DaruiError(
                code="TEMP_STORAGE_UPLOAD_FAILED",
                field="storage_backend",
                message=f"暫存媒體上傳被拒絕（HTTP {response.status_code}）：{detail}",
            )

        return TempUploadResult(
            object_key=object_key,
            public_url=self._public_url(object_key),
            storage_backend=self.backend,
            cleanup_status="pending",
        )

    async def delete(self, object_key: str) -> None:
        """Delete ``object_key`` idempotently via AWS SigV4 ``DELETE`` (200/204/404 = success)."""
        url = self._domain_guard.check(self._object_url(object_key))
        headers = self._sign_headers("DELETE", url)
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout_sec,
                follow_redirects=False,
                transport=self._transport,
            ) as client:
                response = await client.delete(url, headers=headers)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            safe = self._sanitize(f"暫存媒體刪除連線失敗：{exc}")
            raise DaruiError(
                code="TEMP_STORAGE_DELETE_FAILED",
                field="storage_backend",
                message=safe,
            ) from exc

        if response.status_code not in (200, 204, 404):
            detail = self._sanitize((response.text or "")[:200])
            raise DaruiError(
                code="TEMP_STORAGE_DELETE_FAILED",
                field="storage_backend",
                message=f"暫存媒體刪除失敗（HTTP {response.status_code}）：{detail}",
            )

    async def health_check(self) -> StorageHealth:
        """Probe bucket connectivity and permissions with read-only SigV4 ``HEAD``."""
        url = self._domain_guard.check(self._bucket_url())
        headers = self._sign_headers("HEAD", url)
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout_sec,
                follow_redirects=False,
                transport=self._transport,
            ) as client:
                response = await client.head(url, headers=headers)
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            safe = self._sanitize(f"s3_compatible 連線探測失敗：{exc}")
            return StorageHealth(
                backend=self.backend,
                ok=False,
                publishable=False,
                detail=safe,
            )

        if response.status_code in (200, 204):
            return StorageHealth(
                backend=self.backend,
                ok=True,
                publishable=True,
                detail=f"s3_compatible ready (bucket={self._bucket}, region={self._region})",
            )

        detail = self._sanitize(f"HEAD bucket 失敗（HTTP {response.status_code}）")
        return StorageHealth(
            backend=self.backend,
            ok=False,
            publishable=False,
            detail=detail,
        )


@dataclass(frozen=True)
class OrphanCleanupSummary:
    """Summary returned by ``cleanup_orphan_staging_objects()``."""

    scanned: int
    deleted: int
    failed: int
    errors: list[dict[str, str]]


async def cleanup_orphan_staging_objects(
    db_path: Path | str,
    storage: TempMediaStorage,
    *,
    older_than_minutes: int = DEFAULT_ORPHAN_OLDER_THAN_MINUTES,
    now: dt.datetime | None = None,
) -> OrphanCleanupSummary:
    """Delete un-cleaned ``media_staging_log`` objects older than ``older_than_minutes``."""
    if isinstance(older_than_minutes, bool) or older_than_minutes < 0:
        raise DaruiError(
            code="INVALID_FORMAT",
            field="older_than_minutes",
            message=f"older_than_minutes 必須 >= 0，目前為 {older_than_minutes!r}",
        )
    now_utc = _now_utc(now)
    cutoff_utc = format_utc(now_utc - dt.timedelta(minutes=older_than_minutes))
    now_utc_str = format_utc(now_utc)

    conn = connect_db(db_path)
    try:
        rows = conn.execute(
            """
            SELECT id, job_id, object_key
            FROM media_staging_log
            WHERE deleted_at_utc IS NULL
              AND uploaded_at_utc <= ?
            ORDER BY uploaded_at_utc ASC, id ASC
            """,
            (cutoff_utc,),
        ).fetchall()
    finally:
        conn.close()

    deleted = 0
    failed = 0
    errors: list[dict[str, str]] = []

    for row in rows:
        log_id = int(row["id"])
        job_id = str(row["job_id"])
        object_key = str(row["object_key"])
        try:
            await storage.delete(object_key)
        except Exception as exc:
            safe_err = redact_secrets(str(exc))
            _LOGGER.warning("Orphan cleanup failed for %s: %s", object_key, safe_err)
            conn = connect_db(db_path)
            try:
                with transaction(conn, immediate=True):
                    conn.execute(
                        """
                        UPDATE media_staging_log
                        SET cleanup_error = ?
                        WHERE id = ?
                        """,
                        (safe_err, log_id),
                    )
            finally:
                conn.close()
            failed += 1
            errors.append(
                {
                    "job_id": job_id,
                    "object_key": object_key,
                    "error": safe_err,
                }
            )
        else:
            conn = connect_db(db_path)
            try:
                with transaction(conn, immediate=True):
                    conn.execute(
                        """
                        UPDATE media_staging_log
                        SET deleted_at_utc = ?, cleanup_error = NULL
                        WHERE id = ?
                        """,
                        (now_utc_str, log_id),
                    )
            finally:
                conn.close()
            deleted += 1

    return OrphanCleanupSummary(
        scanned=len(rows),
        deleted=deleted,
        failed=failed,
        errors=errors,
    )
