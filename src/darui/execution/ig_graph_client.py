"""Official Instagram Graph API v22.0 client and token lifecycle manager (FR-07, FR-09, §4.6)."""

from __future__ import annotations

import asyncio
import datetime as dt
import fcntl
import json
import logging
import math
import os
import stat
import tempfile
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote

import httpx

from darui.core.guards import (
    DomainGuard,
    MAX_CAROUSEL_ITEMS,
    SecretRedactionFilter,
    redact_secrets,
)
from darui.core.schemas import DaruiError, UserTag, validate_handle

logger = logging.getLogger(__name__)


def _install_redaction_filter(target_logger: logging.Logger) -> None:
    if not any(isinstance(f, SecretRedactionFilter) for f in target_logger.filters):
        target_logger.addFilter(SecretRedactionFilter())


# Prevent httpx/httpcore INFO/DEBUG logs from leaking access_token= query params (FR-09, AC-34).
_install_redaction_filter(logger)
_install_redaction_filter(logging.getLogger("httpx"))
_install_redaction_filter(logging.getLogger("httpcore"))

IG_GRAPH_BASE_URL = "https://graph.instagram.com/v22.0"
FB_GRAPH_BASE_URL = "https://graph.facebook.com/v22.0"
IG_REFRESH_TOKEN_URL = "https://graph.instagram.com/refresh_access_token"

DEFAULT_TOKEN_PATH = Path(".runtime/ig_api_token.json")
TOKEN_FILE_MODE = 0o600
UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

MAX_USER_TAGS_PER_PHOTO = 20
DEFAULT_REQUEST_TIMEOUT_SEC = 15.0
DEFAULT_API_RETRY_DELAYS: tuple[float, ...] = (2.0, 4.0)
DEFAULT_REFRESH_RETRY_DELAYS: tuple[float, ...] = (5.0, 15.0)
DEFAULT_POLL_INTERVAL_SEC = 3.0
DEFAULT_POLL_MAX_ATTEMPTS = 20
DEFAULT_EXPIRING_WARN_DAYS = 14
DEFAULT_REFRESH_THRESHOLD_DAYS = 30

RETRYABLE_STATUS_CODES: frozenset[int] = frozenset({429, 500, 502, 503, 504})
REDIRECT_STATUS_CODES: frozenset[int] = frozenset({301, 302, 303, 307, 308})
META_AUTH_ERROR_CODE = 190


def _now_utc(now: dt.datetime | None = None) -> dt.datetime:
    if now is None:
        return dt.datetime.now(dt.timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=dt.timezone.utc)
    return now.astimezone(dt.timezone.utc)


def _parse_utc_iso(value: str, *, field: str = "expires_at_utc") -> dt.datetime:
    if not isinstance(value, str) or not value.strip():
        raise DaruiError(
            code="TOKEN_INVALID",
            field=field,
            message=f"{field} 不可為空",
        )
    raw = value.strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(raw)
    except ValueError as exc:
        raise DaruiError(
            code="TOKEN_INVALID",
            field=field,
            message=f"{field} 不是合法的 ISO-8601 時間",
        ) from exc
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _sanitize_secret(text: str, *secrets: str | None) -> str:
    sanitized = redact_secrets(text)
    for secret in secrets:
        if not secret:
            continue
        sanitized = sanitized.replace(secret, "[REDACTED]")
        encoded = quote(secret, safe="")
        if encoded and encoded != secret:
            sanitized = sanitized.replace(encoded, "[REDACTED]")
    return sanitized


def _extract_meta_error(response: httpx.Response) -> tuple[int | None, str]:
    try:
        data = response.json()
    except (ValueError, TypeError):
        return None, (response.text or "")[:200]
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            raw_code = err.get("code")
            code = raw_code if isinstance(raw_code, int) and not isinstance(raw_code, bool) else None
            msg = str(err.get("message") or "")
            return code, msg
    return None, (response.text or "")[:200]


@dataclass(frozen=True)
class TokenRecord:
    """Instagram Graph API token file schema (§4.6)."""

    access_token: str
    ig_user_id: str
    expires_at_utc: str
    fb_graph_token: str | None = None
    fb_ig_user_id: str | None = None

    def __repr__(self) -> str:
        fb_state = "[REDACTED]" if self.fb_graph_token else None
        return (
            f"TokenRecord(access_token='[REDACTED]', ig_user_id={self.ig_user_id!r}, "
            f"expires_at_utc={self.expires_at_utc!r}, fb_graph_token={fb_state!r}, "
            f"fb_ig_user_id={self.fb_ig_user_id!r})"
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "access_token": self.access_token,
            "ig_user_id": self.ig_user_id,
            "expires_at_utc": self.expires_at_utc,
            "fb_graph_token": self.fb_graph_token,
            "fb_ig_user_id": self.fb_ig_user_id,
        }

    def expires_datetime(self) -> dt.datetime:
        return _parse_utc_iso(self.expires_at_utc)

    def days_remaining(self, now: dt.datetime | None = None) -> float:
        delta = self.expires_datetime() - _now_utc(now)
        return delta.total_seconds() / 86400.0

    def is_expiring_soon(
        self,
        warn_days: int = DEFAULT_EXPIRING_WARN_DAYS,
        now: dt.datetime | None = None,
    ) -> bool:
        return self.days_remaining(now) <= float(warn_days)

    @property
    def has_business_discovery(self) -> bool:
        return bool(self.fb_graph_token and self.fb_ig_user_id)


@dataclass(frozen=True)
class TokenStatus:
    """Health check summary for ``.runtime/ig_api_token.json`` (FR-09, EC-53, EC-55)."""

    ok: bool
    code: str | None
    message: str
    days_remaining: float | None = None
    expiring_soon: bool = False
    has_business_discovery: bool = False


@dataclass(frozen=True)
class GraphPublishResult:
    """Result returned by official Instagram Graph API publish operations."""

    media_id: str
    permalink: str | None
    creation_id: str
    child_creation_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class BusinessDiscoveryProfile:
    """Minimal profile returned by optional L2 ``business_discovery`` lookup."""

    username: str
    name: str | None = None
    followers_count: int | None = None


def _normalize_explicit_tag(item: UserTag | Mapping[str, Any], index: int) -> dict[str, Any]:
    if isinstance(item, UserTag):
        return {"username": item.username, "x": float(item.x), "y": float(item.y)}
    if not isinstance(item, Mapping):
        raise DaruiError(
            code="INVALID_FORMAT",
            field=f"user_tags.{index}",
            message="user_tags 項目必須為 UserTag 或 dict",
        )
    username = validate_handle(item.get("username"), field=f"user_tags.{index}.username")
    raw_x = item.get("x")
    raw_y = item.get("y")
    for coord_name, raw_val in (("x", raw_x), ("y", raw_y)):
        if isinstance(raw_val, bool) or not isinstance(raw_val, (int, float)):
            raise DaruiError(
                code="INVALID_TAG_COORD",
                field=f"user_tags.{index}.{coord_name}",
                message=f"標籤座標 {coord_name} 必須為 0.0..1.0 之數值",
            )
        num = float(raw_val)
        if not math.isfinite(num) or num < 0.0 or num > 1.0:
            raise DaruiError(
                code="INVALID_TAG_COORD",
                field=f"user_tags.{index}.{coord_name}",
                message=f"標籤座標 {coord_name}={raw_val!r} 超出範圍 [0.0, 1.0]",
            )
    return {"username": username, "x": float(raw_x), "y": float(raw_y)}


def merge_user_tags(
    user_tags: Sequence[UserTag | Mapping[str, Any]] | None = None,
    photo_tag_handles: Sequence[str] | None = None,
    scope: Literal["first", "all"] = "first",
    *,
    photo_count: int = 1,
) -> list[list[dict[str, Any]]]:
    """Merge explicit ``user_tags`` and ``photo_tag_handles`` per photo (FR-07 #3, EC-37, EC-38).

    Preserves explicit ``user_tags`` coordinates first, appends unseen
    ``photo_tag_handles`` (case-insensitive dedup) with default ``x=0.5, y=0.5``,
    enforces ``<= 20`` tags per photo, and applies the merged list to either the
    first photo (``scope="first"``) or all photos (``scope="all"``).
    """
    if scope not in ("first", "all"):
        raise DaruiError(
            code="INVALID_FORMAT",
            field="photo_tag_scope",
            message=f"不支援的 photo_tag_scope：{scope!r}",
            expected_format="first | all",
        )
    if photo_count < 1:
        raise DaruiError(
            code="EMPTY_MEDIA_LIST",
            field="image_urls",
            message="至少需要 1 張圖片以套用標籤",
        )

    merged: list[dict[str, Any]] = []
    seen: set[str] = set()

    for idx, tag_item in enumerate(user_tags or ()):
        normalized = _normalize_explicit_tag(tag_item, idx)
        key = normalized["username"].lower()
        if key not in seen:
            seen.add(key)
            merged.append(normalized)

    for idx, raw_handle in enumerate(photo_tag_handles or ()):
        handle = validate_handle(raw_handle, field=f"photo_tag_handles.{idx}")
        key = handle.lower()
        if key not in seen:
            seen.add(key)
            merged.append({"username": handle, "x": 0.5, "y": 0.5})

    if len(merged) > MAX_USER_TAGS_PER_PHOTO:
        raise DaruiError(
            code="USER_TAG_LIMIT_EXCEEDED",
            field="user_tags",
            message=f"單張照片標籤數量 {len(merged)} 超過上限 {MAX_USER_TAGS_PER_PHOTO}",
        )

    if scope == "first":
        return [[dict(tag) for tag in merged]] + [[] for _ in range(photo_count - 1)]
    return [[dict(tag) for tag in merged] for _ in range(photo_count)]


def ensure_token_file_permissions(token_path: Path) -> None:
    """Tighten token file permissions to ``0o600`` (EC-55)."""
    try:
        current_mode = stat.S_IMODE(token_path.stat().st_mode)
    except OSError as exc:
        raise DaruiError(
            code="TOKEN_PERMISSION_ERROR",
            field="token_path",
            message=f"無法讀取 Token 檔案權限：{token_path}",
        ) from exc

    if current_mode != TOKEN_FILE_MODE:
        try:
            os.chmod(token_path, TOKEN_FILE_MODE)
        except OSError as exc:
            raise DaruiError(
                code="TOKEN_PERMISSION_ERROR",
                field="token_path",
                message=f"無法收緊 Token 檔案權限至 0o600：{token_path}",
            ) from exc


def load_token(token_path: Path = DEFAULT_TOKEN_PATH) -> TokenRecord:
    """Load and validate ``.runtime/ig_api_token.json`` while enforcing ``0o600`` (EC-53, EC-55)."""
    path = Path(token_path)
    if not path.exists():
        raise DaruiError(
            code="TOKEN_MISSING",
            field="token_path",
            message=f"找不到 Token 檔案：{path}",
        )
    if not path.is_file():
        raise DaruiError(
            code="TOKEN_INVALID",
            field="token_path",
            message=f"Token 路徑並非一般檔案：{path}",
        )

    ensure_token_file_permissions(path)

    try:
        raw_text = path.read_text(encoding="utf-8")
    except PermissionError as exc:
        raise DaruiError(
            code="TOKEN_PERMISSION_ERROR",
            field="token_path",
            message=f"無權限讀取 Token 檔案：{path}",
        ) from exc

    if not raw_text.strip():
        raise DaruiError(
            code="TOKEN_INVALID",
            field="token_path",
            message="Token 檔案為空",
        )

    try:
        data = json.loads(raw_text)
    except ValueError as exc:
        raise DaruiError(
            code="TOKEN_INVALID",
            field="token_path",
            message="Token 檔案 JSON 格式無效",
        ) from exc

    if not isinstance(data, dict):
        raise DaruiError(
            code="TOKEN_INVALID",
            field="token_path",
            message="Token 檔案根節點必須為 JSON object",
        )

    access_token = data.get("access_token")
    ig_user_id = data.get("ig_user_id")
    expires_at_utc = data.get("expires_at_utc")
    fb_graph_token = data.get("fb_graph_token")
    fb_ig_user_id = data.get("fb_ig_user_id")

    if not isinstance(access_token, str) or not access_token.strip():
        raise DaruiError(
            code="TOKEN_INVALID",
            field="access_token",
            message="Token 檔案缺少有效的 access_token",
        )
    if not isinstance(ig_user_id, str) or not ig_user_id.strip():
        raise DaruiError(
            code="TOKEN_INVALID",
            field="ig_user_id",
            message="Token 檔案缺少有效的 ig_user_id",
        )
    _parse_utc_iso(str(expires_at_utc) if expires_at_utc is not None else "")

    if fb_graph_token is not None and not isinstance(fb_graph_token, str):
        raise DaruiError(
            code="TOKEN_INVALID",
            field="fb_graph_token",
            message="fb_graph_token 必須為字串或 null",
        )
    if fb_ig_user_id is not None and not isinstance(fb_ig_user_id, str):
        raise DaruiError(
            code="TOKEN_INVALID",
            field="fb_ig_user_id",
            message="fb_ig_user_id 必須為字串或 null",
        )

    return TokenRecord(
        access_token=access_token.strip(),
        ig_user_id=ig_user_id.strip(),
        expires_at_utc=str(expires_at_utc).strip(),
        fb_graph_token=fb_graph_token.strip() if fb_graph_token and fb_graph_token.strip() else None,
        fb_ig_user_id=fb_ig_user_id.strip() if fb_ig_user_id and fb_ig_user_id.strip() else None,
    )


def save_token_atomic(record: TokenRecord, token_path: Path = DEFAULT_TOKEN_PATH) -> None:
    """Atomically write ``TokenRecord`` with ``flock`` + ``tempfile`` + ``os.replace`` at ``0o600`` (EC-54)."""
    path = Path(token_path)
    parent = path.parent
    try:
        parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise DaruiError(
            code="TOKEN_PERMISSION_ERROR",
            field="token_path",
            message=f"無法建立 Token 目錄：{parent}",
        ) from exc

    lock_path = parent / f".{path.name}.lock"
    payload_text = json.dumps(record.to_dict(), ensure_ascii=False, indent=2) + "\n"

    lock_fd: int | None = None
    tmp_path: Path | None = None
    try:
        lock_fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, TOKEN_FILE_MODE)
        fcntl.flock(lock_fd, fcntl.LOCK_EX)
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=parent,
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            os.chmod(tmp_path, TOKEN_FILE_MODE)
            tmp_file.write(payload_text)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, path)
        tmp_path = None
        os.chmod(path, TOKEN_FILE_MODE)
    except OSError as exc:
        raise DaruiError(
            code="TOKEN_PERMISSION_ERROR",
            field="token_path",
            message=f"無法原子寫入 Token 檔案：{path}",
        ) from exc
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                logger.warning("清理暫存 Token 檔案失敗：%s", tmp_path)
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)


def check_token_health(
    token_path: Path = DEFAULT_TOKEN_PATH,
    *,
    warn_days: int = DEFAULT_EXPIRING_WARN_DAYS,
    now: dt.datetime | None = None,
) -> TokenStatus:
    """Inspect token file existence, permissions, expiry, and L2 availability (FR-09)."""
    try:
        record = load_token(token_path)
    except DaruiError as exc:
        return TokenStatus(
            ok=False,
            code=exc.code,
            message=redact_secrets(exc.message),
        )

    days_left = record.days_remaining(now)
    if days_left <= 0:
        return TokenStatus(
            ok=False,
            code="TOKEN_EXPIRING_SOON",
            message=f"Token 已過期（剩餘 {days_left:.1f} 天）",
            days_remaining=days_left,
            expiring_soon=True,
            has_business_discovery=record.has_business_discovery,
        )
    if days_left <= float(warn_days):
        return TokenStatus(
            ok=True,
            code="TOKEN_EXPIRING_SOON",
            message=f"Token 將於 {days_left:.1f} 天內到期",
            days_remaining=days_left,
            expiring_soon=True,
            has_business_discovery=record.has_business_discovery,
        )
    return TokenStatus(
        ok=True,
        code=None,
        message="Token 狀態正常",
        days_remaining=days_left,
        expiring_soon=False,
        has_business_discovery=record.has_business_discovery,
    )


async def refresh_token(
    token_path: Path = DEFAULT_TOKEN_PATH,
    *,
    force: bool = False,
    threshold_days: int = DEFAULT_REFRESH_THRESHOLD_DAYS,
    refresh_url: str = IG_REFRESH_TOKEN_URL,
    timeout_sec: float = DEFAULT_REQUEST_TIMEOUT_SEC,
    retry_delays: Sequence[float] = DEFAULT_REFRESH_RETRY_DELAYS,
    domain_guard: DomainGuard | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
    now: dt.datetime | None = None,
) -> TokenRecord:
    """Refresh long-lived Instagram access token via Meta spec endpoint (FR-09, AC-34, EC-46)."""
    record = load_token(token_path)
    current_now = _now_utc(now)
    days_left = record.days_remaining(current_now)
    if not force and days_left > float(threshold_days):
        logger.info(
            "略過 Token 續期（剩餘 %.1f 天 > 門檻 %d 天）",
            days_left,
            threshold_days,
        )
        return record

    guard = domain_guard or DomainGuard()
    validated_url = guard.check(refresh_url, dry_run=False)
    delays = tuple(retry_delays)
    max_attempts = len(delays) + 1
    params = {
        "grant_type": "ig_refresh_token",
        "access_token": record.access_token,
    }

    last_error = "Token 續期失敗"
    async with httpx.AsyncClient(
        timeout=timeout_sec,
        follow_redirects=False,
        transport=transport,
    ) as client:
        for attempt in range(max_attempts):
            try:
                response = await client.get(validated_url, params=params)
            except (httpx.TimeoutException, httpx.TransportError) as exc:
                last_error = _sanitize_secret(
                    f"Token 續期網路錯誤：{exc}",
                    record.access_token,
                )
                logger.warning(
                    "Token 續期第 %d/%d 次嘗試失敗：%s",
                    attempt + 1,
                    max_attempts,
                    last_error,
                )
                if attempt < len(delays):
                    await asyncio.sleep(delays[attempt])
                    continue
                raise DaruiError(
                    code="GRAPH_API_UNAVAILABLE",
                    field="token_refresh",
                    message=last_error,
                ) from exc

            if response.status_code in REDIRECT_STATUS_CODES:
                location = response.headers.get("location", "")
                if location:
                    guard.check(location, dry_run=False)
                raise DaruiError(
                    code="GRAPH_API_UNAVAILABLE",
                    field="token_refresh",
                    message=_sanitize_secret(
                        f"Token 續期收到非預期重導向 HTTP {response.status_code}",
                        record.access_token,
                    ),
                )

            meta_code, meta_msg = _extract_meta_error(response)
            safe_meta_msg = _sanitize_secret(meta_msg, record.access_token)

            if response.status_code == 401 or meta_code == META_AUTH_ERROR_CODE:
                msg = f"Token 授權失效（HTTP {response.status_code}, code={meta_code}）：{safe_meta_msg}"
                logger.error("%s", msg)
                raise DaruiError(
                    code="PAUSED_AUTH_REQUIRED",
                    field="access_token",
                    message=msg,
                )

            if response.status_code in RETRYABLE_STATUS_CODES:
                last_error = (
                    f"Token 續期服務暫時不可用（HTTP {response.status_code}）：{safe_meta_msg}"
                )
                logger.warning(
                    "Token 續期第 %d/%d 次嘗試失敗：%s",
                    attempt + 1,
                    max_attempts,
                    last_error,
                )
                if attempt < len(delays):
                    await asyncio.sleep(delays[attempt])
                    continue
                raise DaruiError(
                    code="GRAPH_API_UNAVAILABLE",
                    field="token_refresh",
                    message=last_error,
                )

            if response.status_code >= 400:
                msg = f"Token 續期被拒絕（HTTP {response.status_code}）：{safe_meta_msg}"
                logger.error("%s", msg)
                raise DaruiError(
                    code="GRAPH_API_ERROR",
                    field="token_refresh",
                    message=msg,
                )

            try:
                data = response.json()
            except ValueError as exc:
                raise DaruiError(
                    code="GRAPH_API_UNAVAILABLE",
                    field="token_refresh",
                    message="Token 續期回應並非有效 JSON",
                ) from exc

            new_token = data.get("access_token") if isinstance(data, dict) else None
            expires_in = data.get("expires_in") if isinstance(data, dict) else None
            if not isinstance(new_token, str) or not new_token.strip():
                raise DaruiError(
                    code="TOKEN_INVALID",
                    field="access_token",
                    message="Token 續期回應缺少 access_token",
                )
            if (
                isinstance(expires_in, bool)
                or not isinstance(expires_in, (int, float))
                or not math.isfinite(float(expires_in))
                or float(expires_in) <= 0
            ):
                raise DaruiError(
                    code="TOKEN_INVALID",
                    field="expires_in",
                    message="Token 續期回應缺少合法的 expires_in",
                )

            new_expires = (current_now + dt.timedelta(seconds=float(expires_in))).strftime(
                UTC_FORMAT
            )
            updated = TokenRecord(
                access_token=new_token.strip(),
                ig_user_id=record.ig_user_id,
                expires_at_utc=new_expires,
                fb_graph_token=record.fb_graph_token,
                fb_ig_user_id=record.fb_ig_user_id,
            )
            save_token_atomic(updated, token_path)
            logger.info("Instagram Token 續期完成，新到期時間：%s", new_expires)
            return updated

    raise DaruiError(
        code="GRAPH_API_UNAVAILABLE",
        field="token_refresh",
        message=last_error,
    )


async def verify_token(
    access_token: str,
    *,
    base_url: str = IG_GRAPH_BASE_URL,
    timeout_sec: float = DEFAULT_REQUEST_TIMEOUT_SEC,
    domain_guard: DomainGuard | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> dict[str, str | None]:
    """Verify an Instagram access token via ``GET /me?fields=id,username`` without exposing it."""
    if not isinstance(access_token, str) or not access_token.strip():
        raise DaruiError(
            code="TOKEN_INVALID",
            field="access_token",
            message="access_token 不可為空",
        )
    token = access_token.strip()
    guard = domain_guard or DomainGuard()
    url = guard.check(f"{base_url.rstrip('/')}/me", dry_run=False)
    headers = {"Authorization": f"Bearer {token}"}

    async with httpx.AsyncClient(
        timeout=timeout_sec,
        follow_redirects=False,
        transport=transport,
    ) as client:
        try:
            response = await client.get(
                url,
                headers=headers,
                params={"fields": "id,username"},
            )
        except (httpx.TimeoutException, httpx.TransportError) as exc:
            safe = _sanitize_secret(f"Token 驗證網路錯誤：{exc}", token)
            raise DaruiError(
                code="GRAPH_API_UNAVAILABLE",
                field="access_token",
                message=safe,
            ) from exc

    if response.status_code in REDIRECT_STATUS_CODES:
        location = response.headers.get("location", "")
        if location:
            guard.check(location, dry_run=False)
        raise DaruiError(
            code="GRAPH_API_UNAVAILABLE",
            field="access_token",
            message=f"Token 驗證收到非預期重導向 HTTP {response.status_code}",
        )

    meta_code, meta_msg = _extract_meta_error(response)
    safe_meta_msg = _sanitize_secret(meta_msg, token)

    if response.status_code == 401 or meta_code == META_AUTH_ERROR_CODE:
        raise DaruiError(
            code="PAUSED_AUTH_REQUIRED",
            field="access_token",
            message=f"Token 驗證失敗（HTTP {response.status_code}, code={meta_code}）：{safe_meta_msg}",
        )
    if response.status_code >= 400:
        raise DaruiError(
            code="GRAPH_API_ERROR",
            field="access_token",
            message=f"Token 驗證被拒絕（HTTP {response.status_code}）：{safe_meta_msg}",
        )

    try:
        data = response.json()
    except ValueError as exc:
        raise DaruiError(
            code="GRAPH_API_UNAVAILABLE",
            field="access_token",
            message="Token 驗證回應並非有效 JSON",
        ) from exc

    if not isinstance(data, dict) or not data.get("id"):
        raise DaruiError(
            code="GRAPH_API_UNAVAILABLE",
            field="access_token",
            message="Token 驗證回應缺少帳戶 id",
        )
    username = data.get("username")
    return {
        "id": str(data["id"]),
        "username": str(username) if isinstance(username, str) and username.strip() else None,
    }


class IgGraphClient:
    """Async official Instagram Graph API v22.0 client (FR-07 #4, AC-26, EC-39, EC-42)."""

    def __init__(
        self,
        access_token: str,
        ig_user_id: str,
        *,
        base_url: str = IG_GRAPH_BASE_URL,
        fb_base_url: str = FB_GRAPH_BASE_URL,
        fb_graph_token: str | None = None,
        fb_ig_user_id: str | None = None,
        enable_business_discovery: bool = False,
        timeout_sec: float = DEFAULT_REQUEST_TIMEOUT_SEC,
        retry_delays: Sequence[float] = DEFAULT_API_RETRY_DELAYS,
        poll_interval_sec: float = DEFAULT_POLL_INTERVAL_SEC,
        poll_max_attempts: int = DEFAULT_POLL_MAX_ATTEMPTS,
        domain_guard: DomainGuard | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        if not isinstance(access_token, str) or not access_token.strip():
            raise DaruiError(
                code="TOKEN_INVALID",
                field="access_token",
                message="access_token 不可為空",
            )
        if not isinstance(ig_user_id, str) or not ig_user_id.strip():
            raise DaruiError(
                code="TOKEN_INVALID",
                field="ig_user_id",
                message="ig_user_id 不可為空",
            )
        self._access_token = access_token.strip()
        self._ig_user_id = ig_user_id.strip()
        self._base_url = base_url.rstrip("/")
        self._fb_base_url = fb_base_url.rstrip("/")
        self._fb_graph_token = fb_graph_token.strip() if fb_graph_token else None
        self._fb_ig_user_id = fb_ig_user_id.strip() if fb_ig_user_id else None
        self._enable_business_discovery = enable_business_discovery
        self._timeout_sec = timeout_sec
        self._retry_delays = tuple(retry_delays)
        self._poll_interval_sec = poll_interval_sec
        self._poll_max_attempts = poll_max_attempts
        self._domain_guard = domain_guard or DomainGuard()
        self._transport = transport

    @classmethod
    def from_token_file(
        cls,
        token_path: Path = DEFAULT_TOKEN_PATH,
        **kwargs: Any,
    ) -> IgGraphClient:
        """Instantiate ``IgGraphClient`` from ``.runtime/ig_api_token.json``."""
        record = load_token(token_path)
        return cls(
            access_token=record.access_token,
            ig_user_id=record.ig_user_id,
            fb_graph_token=record.fb_graph_token,
            fb_ig_user_id=record.fb_ig_user_id,
            **kwargs,
        )

    def _sanitize(self, text: str) -> str:
        return _sanitize_secret(text, self._access_token, self._fb_graph_token)

    async def _request_json(
        self,
        method: Literal["GET", "POST"],
        url: str,
        *,
        bearer_token: str | None = None,
        params: Mapping[str, str] | None = None,
        json_body: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        validated_url = self._domain_guard.check(url, dry_run=False)
        token = self._access_token if bearer_token is None else bearer_token
        headers: dict[str, str] = {"Authorization": f"Bearer {token}"}
        if method == "POST":
            headers["Content-Type"] = "application/json"

        max_attempts = len(self._retry_delays) + 1
        last_error = "Graph API 請求失敗"

        async with httpx.AsyncClient(
            timeout=self._timeout_sec,
            follow_redirects=False,
            transport=self._transport,
        ) as client:
            for attempt in range(max_attempts):
                try:
                    response = await client.request(
                        method,
                        validated_url,
                        headers=headers,
                        params=params,
                        json=json_body if method == "POST" else None,
                    )
                except (httpx.TimeoutException, httpx.TransportError) as exc:
                    last_error = self._sanitize(f"Graph API 連線錯誤：{exc}")
                    logger.warning(
                        "Graph API %s 第 %d/%d 次嘗試逾時/失敗：%s",
                        method,
                        attempt + 1,
                        max_attempts,
                        last_error,
                    )
                    if attempt < len(self._retry_delays):
                        await asyncio.sleep(self._retry_delays[attempt])
                        continue
                    raise DaruiError(
                        code="GRAPH_API_UNAVAILABLE",
                        field="graph_api",
                        message=last_error,
                    ) from exc

                if response.status_code in REDIRECT_STATUS_CODES:
                    location = response.headers.get("location", "")
                    if location:
                        self._domain_guard.check(location, dry_run=False)
                    raise DaruiError(
                        code="GRAPH_API_UNAVAILABLE",
                        field="graph_api",
                        message=f"Graph API 收到非預期重導向 HTTP {response.status_code}",
                    )

                meta_code, meta_msg = _extract_meta_error(response)
                safe_meta_msg = self._sanitize(meta_msg)

                if response.status_code == 401 or meta_code == META_AUTH_ERROR_CODE:
                    msg = f"Graph API 授權失效（HTTP {response.status_code}, code={meta_code}）：{safe_meta_msg}"
                    logger.error("%s", msg)
                    raise DaruiError(
                        code="PAUSED_AUTH_REQUIRED",
                        field="access_token",
                        message=msg,
                    )

                if response.status_code in RETRYABLE_STATUS_CODES:
                    last_error = (
                        f"Graph API 暫時不可用（HTTP {response.status_code}）：{safe_meta_msg}"
                    )
                    logger.warning(
                        "Graph API %s 第 %d/%d 次嘗試失敗：%s",
                        method,
                        attempt + 1,
                        max_attempts,
                        last_error,
                    )
                    if attempt < len(self._retry_delays):
                        await asyncio.sleep(self._retry_delays[attempt])
                        continue
                    raise DaruiError(
                        code="GRAPH_API_UNAVAILABLE",
                        field="graph_api",
                        message=last_error,
                    )

                if response.status_code >= 400:
                    msg = f"Graph API 請求被拒絕（HTTP {response.status_code}）：{safe_meta_msg}"
                    logger.error("%s", msg)
                    raise DaruiError(
                        code="GRAPH_API_ERROR",
                        field="graph_api",
                        message=msg,
                    )

                try:
                    data = response.json()
                except ValueError as exc:
                    raise DaruiError(
                        code="GRAPH_API_UNAVAILABLE",
                        field="graph_api",
                        message="Graph API 回應並非有效 JSON",
                    ) from exc

                if not isinstance(data, dict):
                    raise DaruiError(
                        code="GRAPH_API_UNAVAILABLE",
                        field="graph_api",
                        message="Graph API 回應必須為 JSON object",
                    )
                return data

        raise DaruiError(
            code="GRAPH_API_UNAVAILABLE",
            field="graph_api",
            message=last_error,
        )

    async def create_media_container(self, payload: Mapping[str, Any]) -> str:
        """Create a single, carousel child, or carousel parent container."""
        url = f"{self._base_url}/{self._ig_user_id}/media"
        data = await self._request_json("POST", url, json_body=payload)
        creation_id = data.get("id")
        if not creation_id or not isinstance(creation_id, str):
            raise DaruiError(
                code="GRAPH_API_UNAVAILABLE",
                field="creation_id",
                message="建立媒體容器回應缺少 id",
            )
        return creation_id

    async def poll_container_status(self, creation_id: str) -> str:
        """Poll ``GET /{creation_id}?fields=status_code,status`` until ``FINISHED`` (FR-07 #4, EC-39)."""
        url = f"{self._base_url}/{creation_id}"
        for attempt in range(self._poll_max_attempts):
            data = await self._request_json(
                "GET",
                url,
                params={"fields": "status_code,status"},
            )
            status_code = str(data.get("status_code") or "").upper()
            if status_code == "FINISHED":
                return status_code
            if status_code in ("ERROR", "EXPIRED"):
                detail = self._sanitize(str(data.get("status") or ""))
                raise DaruiError(
                    code="CONTAINER_FAILED",
                    field="status_code",
                    message=f"媒體容器 {creation_id} 狀態為 {status_code}：{detail}",
                )
            if attempt + 1 < self._poll_max_attempts:
                await asyncio.sleep(self._poll_interval_sec)

        raise DaruiError(
            code="GRAPH_API_UNAVAILABLE",
            field="status_code",
            message=(
                f"媒體容器 {creation_id} 輪詢逾時（已達 {self._poll_max_attempts} 次上限）"
            ),
        )

    async def publish_media_container(self, creation_id: str) -> str:
        """Publish a finished container via ``POST /{ig_user_id}/media_publish``."""
        url = f"{self._base_url}/{self._ig_user_id}/media_publish"
        data = await self._request_json(
            "POST",
            url,
            json_body={"creation_id": creation_id},
        )
        media_id = data.get("id")
        if not media_id or not isinstance(media_id, str):
            raise DaruiError(
                code="GRAPH_API_UNAVAILABLE",
                field="media_id",
                message="media_publish 回應缺少 id",
            )
        return media_id

    async def get_media_permalink(self, media_id: str) -> dict[str, Any]:
        """Fetch ``id`` and ``permalink`` for a published media object."""
        url = f"{self._base_url}/{media_id}"
        data = await self._request_json("GET", url, params={"fields": "id,permalink"})
        resolved_id = str(data.get("id") or media_id)
        permalink = data.get("permalink")
        return {
            "id": resolved_id,
            "permalink": str(permalink) if isinstance(permalink, str) else None,
        }

    async def publish_single(
        self,
        image_url: str,
        caption: str,
        *,
        collaborator: str | None = None,
        user_tags: Sequence[UserTag | Mapping[str, Any]] | None = None,
        photo_tag_handles: Sequence[str] | None = None,
        photo_tag_scope: Literal["first", "all"] = "first",
    ) -> GraphPublishResult:
        """Publish a single photo via the 2-phase Graph API flow."""
        if not isinstance(image_url, str) or not image_url.strip():
            raise DaruiError(
                code="INVALID_URL",
                field="image_url",
                message="image_url 不可為空",
            )
        per_photo_tags = merge_user_tags(
            user_tags=user_tags,
            photo_tag_handles=photo_tag_handles,
            scope=photo_tag_scope,
            photo_count=1,
        )
        body: dict[str, Any] = {
            "image_url": image_url.strip(),
            "caption": caption,
        }
        if collaborator:
            handle = validate_handle(collaborator, field="collaborator")
            body["collaborators"] = [handle]
        if per_photo_tags[0]:
            body["user_tags"] = per_photo_tags[0]

        creation_id = await self.create_media_container(body)
        await self.poll_container_status(creation_id)
        media_id = await self.publish_media_container(creation_id)
        info = await self.get_media_permalink(media_id)
        return GraphPublishResult(
            media_id=info["id"],
            permalink=info["permalink"],
            creation_id=creation_id,
        )

    async def publish_carousel(
        self,
        image_urls: Sequence[str],
        caption: str,
        *,
        collaborator: str | None = None,
        user_tags: Sequence[UserTag | Mapping[str, Any]] | None = None,
        photo_tag_handles: Sequence[str] | None = None,
        photo_tag_scope: Literal["first", "all"] = "first",
    ) -> GraphPublishResult:
        """Publish a 2..20 item carousel via the 2-phase Graph API flow (FR-07 #4, AC-26)."""
        count = len(image_urls)
        if count < 2 or count > MAX_CAROUSEL_ITEMS:
            raise DaruiError(
                code="INVALID_CAROUSEL_COUNT",
                field="image_urls",
                message=f"輪播圖片數量必須介於 2..{MAX_CAROUSEL_ITEMS}，目前為 {count}",
            )
        per_photo_tags = merge_user_tags(
            user_tags=user_tags,
            photo_tag_handles=photo_tag_handles,
            scope=photo_tag_scope,
            photo_count=count,
        )

        child_ids: list[str] = []
        for idx, (raw_url, tags) in enumerate(zip(image_urls, per_photo_tags, strict=True)):
            if not isinstance(raw_url, str) or not raw_url.strip():
                raise DaruiError(
                    code="INVALID_URL",
                    field=f"image_urls.{idx}",
                    message="image_url 不可為空",
                )
            child_body: dict[str, Any] = {
                "image_url": raw_url.strip(),
                "is_carousel_item": True,
            }
            if tags:
                child_body["user_tags"] = tags
            child_id = await self.create_media_container(child_body)
            await self.poll_container_status(child_id)
            child_ids.append(child_id)

        parent_body: dict[str, Any] = {
            "media_type": "CAROUSEL",
            "children": child_ids,
            "caption": caption,
        }
        if collaborator:
            handle = validate_handle(collaborator, field="collaborator")
            parent_body["collaborators"] = [handle]

        parent_id = await self.create_media_container(parent_body)
        await self.poll_container_status(parent_id)
        media_id = await self.publish_media_container(parent_id)
        info = await self.get_media_permalink(media_id)
        return GraphPublishResult(
            media_id=info["id"],
            permalink=info["permalink"],
            creation_id=parent_id,
            child_creation_ids=tuple(child_ids),
        )

    async def publish(
        self,
        image_urls: Sequence[str],
        caption: str,
        *,
        collaborator: str | None = None,
        user_tags: Sequence[UserTag | Mapping[str, Any]] | None = None,
        photo_tag_handles: Sequence[str] | None = None,
        photo_tag_scope: Literal["first", "all"] = "first",
    ) -> GraphPublishResult:
        """Dispatch single-photo or carousel publish based on ``len(image_urls)``."""
        count = len(image_urls)
        if count == 0:
            raise DaruiError(
                code="EMPTY_MEDIA_LIST",
                field="image_urls",
                message="至少需要 1 張圖片",
            )
        if count > MAX_CAROUSEL_ITEMS:
            raise DaruiError(
                code="EXCEEDS_CAROUSEL_LIMIT",
                field="image_urls",
                message=f"圖片數量 {count} 超過上限 {MAX_CAROUSEL_ITEMS}",
            )
        if count == 1:
            return await self.publish_single(
                image_urls[0],
                caption,
                collaborator=collaborator,
                user_tags=user_tags,
                photo_tag_handles=photo_tag_handles,
                photo_tag_scope=photo_tag_scope,
            )
        return await self.publish_carousel(
            image_urls,
            caption,
            collaborator=collaborator,
            user_tags=user_tags,
            photo_tag_handles=photo_tag_handles,
            photo_tag_scope=photo_tag_scope,
        )

    async def business_discovery(self, username: str) -> BusinessDiscoveryProfile | None:
        """Optional L2 lookup via ``graph.facebook.com/v22.0`` when configured and enabled."""
        if (
            not self._enable_business_discovery
            or not self._fb_graph_token
            or not self._fb_ig_user_id
        ):
            return None

        clean_username = validate_handle(username, field="username")
        url = f"{self._fb_base_url}/{self._fb_ig_user_id}"
        fields = f"business_discovery.username({clean_username}){{username,name,followers_count}}"
        data = await self._request_json(
            "GET",
            url,
            bearer_token=self._fb_graph_token,
            params={"fields": fields},
        )
        bd = data.get("business_discovery")
        if not isinstance(bd, dict):
            return None
        found_username = bd.get("username")
        if not isinstance(found_username, str) or not found_username:
            return None
        raw_followers = bd.get("followers_count")
        followers = (
            raw_followers
            if isinstance(raw_followers, int) and not isinstance(raw_followers, bool)
            else None
        )
        name = bd.get("name") if isinstance(bd.get("name"), str) else None
        return BusinessDiscoveryProfile(
            username=found_username,
            name=name,
            followers_count=followers,
        )
