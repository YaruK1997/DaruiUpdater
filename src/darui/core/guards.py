"""Security guardrails for external URLs, media files, CDP jitter, and log redaction (FR-09)."""

from __future__ import annotations

import asyncio
import logging
import random
import re
from collections.abc import Iterable, Sequence
from pathlib import Path
from urllib.parse import urlparse

from darui.core.schemas import ALLOWED_MEDIA_EXTENSIONS, DaruiError

DEFAULT_ALLOWED_DOMAINS: frozenset[str] = frozenset(
    {
        "graph.instagram.com",
        "graph.facebook.com",
        "www.instagram.com",
        "i.instagram.com",
        "api.bgm.tv",
        "zh.wikipedia.org",
        "zh.moegirl.org.cn",
    }
)
DRY_RUN_MOCK_DOMAIN = "mock.local.invalid"

# Local Chrome DevTools Protocol endpoints are intentionally excluded from DomainGuard
# and validated separately via ``validate_cdp_endpoint``.
ALLOWED_CDP_ENDPOINTS: frozenset[str] = frozenset(
    {
        "http://127.0.0.1:9222",
        "http://localhost:9222",
    }
)

MAX_URL_LENGTH = 2048
MAX_MEDIA_BYTES = 104_857_600  # 100 MB
MAX_CAROUSEL_ITEMS = 20

_BEARER_PATTERN = re.compile(
    r"(?i)(authorization\s*[:=]\s*bearer\s+)([^\s\"',;&)]+)"
)
_QUERY_TOKEN_PATTERN = re.compile(r"(?i)(access_token=)([^&\s\"',;)\]]+)")
_SIGV4_CREDENTIAL_HEADER_PATTERN = re.compile(
    r"(?i)(AWS4-HMAC-SHA256\s+Credential=)([^/\s,\"';)]+)"
)
_SIGV4_SIGNATURE_HEADER_PATTERN = re.compile(
    r"(?i)(SignedHeaders=[^,\n\"']+,\s*Signature=)([0-9a-fA-F]+)"
)
_AMZ_QUERY_CREDENTIAL_PATTERN = re.compile(
    r"(?i)(X-Amz-Credential=)([^&\s\"',;)\]]+)"
)
_AMZ_QUERY_SIGNATURE_PATTERN = re.compile(
    r"(?i)(X-Amz-Signature=)([^&\s\"',;)\]]+)"
)


def validate_cdp_endpoint(endpoint: str) -> str:
    """Validate a local Chrome DevTools endpoint (excluded from external ``DomainGuard``)."""
    if not isinstance(endpoint, str) or not endpoint.strip():
        raise DaruiError(
            code="INVALID_CDP_ENDPOINT",
            field="cdp.endpoint",
            message="CDP endpoint 不可為空",
        )
    normalized = endpoint.strip().rstrip("/")
    if normalized not in ALLOWED_CDP_ENDPOINTS:
        raise DaruiError(
            code="INVALID_CDP_ENDPOINT",
            field="cdp.endpoint",
            message=f"不允許的 CDP endpoint：{normalized!r}",
            expected_format="http://127.0.0.1:9222 | http://localhost:9222",
        )
    return normalized


class DomainGuard:
    """Enforces an exact HTTPS domain allowlist for external HTTP requests (FR-09, AC-35).

    Local Chrome DevTools connections (``http://127.0.0.1:9222`` and
    ``http://localhost:9222``) are handled by ``validate_cdp_endpoint`` rather
    than this guard.
    """

    def __init__(self, allowed_domains: Iterable[str] | None = None) -> None:
        source = DEFAULT_ALLOWED_DOMAINS if allowed_domains is None else allowed_domains
        self._allowed: frozenset[str] = frozenset(
            d.lower().strip() for d in source if d.strip()
        )

    def check(self, url: str, *, dry_run: bool = False) -> str:
        """Validate ``url`` against HTTPS-only, no-credential, exact-domain rules."""
        if not isinstance(url, str) or not url.strip():
            raise DaruiError(
                code="INVALID_URL",
                field="url",
                message="URL 不可為空",
            )
        cleaned = url.strip()
        if len(cleaned) > MAX_URL_LENGTH:
            raise DaruiError(
                code="URL_TOO_LONG",
                field="url",
                message=f"URL 長度 {len(cleaned)} 超過上限 {MAX_URL_LENGTH}",
                expected_format=f"<= {MAX_URL_LENGTH} chars",
            )
        parsed = urlparse(cleaned)
        scheme = parsed.scheme.lower()
        if not scheme:
            raise DaruiError(
                code="INVALID_URL",
                field="url",
                message=f"URL 缺少 scheme：{cleaned!r}",
            )
        if parsed.username is not None or parsed.password is not None:
            raise DaruiError(
                code="URL_CREDENTIAL_FORBIDDEN",
                field="url",
                message="URL 禁止內嵌帳密憑證",
            )
        if scheme != "https":
            raise DaruiError(
                code="INSECURE_SCHEME_FORBIDDEN",
                field="url",
                message=f"僅允許 https://，禁止 {scheme!r}",
                expected_format="https://...",
            )
        host = (parsed.hostname or "").lower()
        if not host:
            raise DaruiError(
                code="INVALID_URL",
                field="url",
                message="URL 缺少合法 hostname",
            )
        allowed = (
            self._allowed | {DRY_RUN_MOCK_DOMAIN} if dry_run else self._allowed
        )
        if host not in allowed:
            raise DaruiError(
                code="DOMAIN_NOT_ALLOWED",
                field="url",
                message=f"網域 {host!r} 不在白名單內",
            )
        return parsed.geturl()


class MediaGuard:
    """Validates static media files confined inside ``media_inbox/`` (FR-09, AC-24)."""

    def __init__(
        self,
        inbox_dir: Path,
        *,
        allowed_extensions: Iterable[str] | None = None,
        max_bytes: int = MAX_MEDIA_BYTES,
        max_carousel_items: int = MAX_CAROUSEL_ITEMS,
    ) -> None:
        self._inbox_dir = Path(inbox_dir)
        exts = ALLOWED_MEDIA_EXTENSIONS if allowed_extensions is None else allowed_extensions
        self._exts: frozenset[str] = frozenset(e.lower() for e in exts)
        self._max_bytes = max_bytes
        self._max_carousel_items = max_carousel_items

    @property
    def inbox_dir(self) -> Path:
        return self._inbox_dir.resolve()

    def validate_file(self, path: str | Path) -> Path:
        """Validate a single media file path without mutating the source file."""
        if isinstance(path, str) and not path.strip():
            raise DaruiError(
                code="INVALID_MEDIA_PATH",
                field="media_paths",
                message="媒體路徑不可為空",
            )
        raw_path = Path(path)
        if ".." in raw_path.parts:
            raise DaruiError(
                code="MEDIA_PATH_ESCAPE",
                field="media_paths",
                message=f"媒體路徑禁止包含 '..'：{path!r}",
            )
        inbox_root = self._inbox_dir.resolve()
        candidate = raw_path if raw_path.is_absolute() else (inbox_root / raw_path)
        resolved = candidate.resolve()

        try:
            resolved.relative_to(inbox_root)
        except ValueError as exc:
            raise DaruiError(
                code="MEDIA_PATH_ESCAPE",
                field="media_paths",
                message=f"媒體路徑超出允許的 media_inbox 目錄：{resolved}",
            ) from exc

        if not resolved.exists() or not resolved.is_file():
            raise DaruiError(
                code="FAILED_MEDIA_MISSING",
                field="media_paths",
                message=f"找不到媒體檔案：{resolved}",
            )

        suffix = resolved.suffix.lower()
        if suffix not in self._exts:
            raise DaruiError(
                code="UNSUPPORTED_MEDIA_FORMAT",
                field="media_paths",
                message=f"不支援的媒體格式 {suffix!r}，僅允許 {sorted(self._exts)}",
            )

        try:
            size = resolved.stat().st_size
        except PermissionError as exc:
            raise DaruiError(
                code="MEDIA_PERMISSION_DENIED",
                field="media_paths",
                message=f"無權限讀取媒體檔案：{resolved}",
            ) from exc

        if size == 0:
            raise DaruiError(
                code="INVALID_IMAGE_FILE",
                field="media_paths",
                message=f"媒體檔案為空：{resolved.name}",
            )
        if size > self._max_bytes:
            raise DaruiError(
                code="MEDIA_FILE_TOO_LARGE",
                field="media_paths",
                message=(
                    f"媒體檔案 {resolved.name} ({size} bytes) 超過上限 "
                    f"({self._max_bytes} bytes)"
                ),
            )
        return resolved

    def validate_files(self, paths: Sequence[str | Path]) -> list[Path]:
        """Validate a carousel list of media paths (1..20 static images)."""
        if not paths:
            raise DaruiError(
                code="EMPTY_MEDIA_LIST",
                field="media_paths",
                message="至少需要 1 個媒體檔案",
            )
        if len(paths) > self._max_carousel_items:
            raise DaruiError(
                code="EXCEEDS_CAROUSEL_LIMIT",
                field="media_paths",
                message=f"媒體檔案數量 ({len(paths)}) 超過上限 ({self._max_carousel_items})",
            )
        return [self.validate_file(path) for path in paths]


async def human_jitter(min_sec: float = 0.6, max_sec: float = 1.5) -> None:
    """Sleep for a small random interval between Chrome CDP ``:9222`` UI actions."""
    upper = max(min_sec, max_sec)
    await asyncio.sleep(random.uniform(min_sec, upper))


def redact_secrets(text: str) -> str:
    """Redact Bearer tokens, ``access_token=`` query params, and AWS SigV4 credentials/signatures."""
    redacted = _BEARER_PATTERN.sub(r"\1[REDACTED]", text)
    redacted = _QUERY_TOKEN_PATTERN.sub(r"\1[REDACTED]", redacted)
    redacted = _SIGV4_CREDENTIAL_HEADER_PATTERN.sub(r"\1[REDACTED]", redacted)
    redacted = _SIGV4_SIGNATURE_HEADER_PATTERN.sub(r"\1[REDACTED]", redacted)
    redacted = _AMZ_QUERY_CREDENTIAL_PATTERN.sub(r"\1[REDACTED]", redacted)
    return _AMZ_QUERY_SIGNATURE_PATTERN.sub(r"\1[REDACTED]", redacted)


class SecretRedactionFilter(logging.Filter):
    """Logging filter that strips Bearer tokens and ``access_token=`` values (FR-09)."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            formatted = record.getMessage()
        except (TypeError, ValueError):
            formatted = str(record.msg)
        redacted = redact_secrets(formatted)
        if redacted != formatted or record.args:
            record.msg = redacted
            record.args = ()
        return True
