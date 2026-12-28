"""Unit tests for DomainGuard, MediaGuard, human_jitter, and SecretRedactionFilter (FR-09, AC-35, EC-50..52)."""

from __future__ import annotations

import logging
from pathlib import Path
from unittest.mock import AsyncMock, patch

import pytest

from darui.core.guards import (
    DEFAULT_ALLOWED_DOMAINS,
    MAX_MEDIA_BYTES,
    MAX_URL_LENGTH,
    DomainGuard,
    MediaGuard,
    SecretRedactionFilter,
    human_jitter,
    redact_secrets,
    validate_cdp_endpoint,
)
from darui.core.schemas import DaruiError


@pytest.mark.parametrize(
    "domain",
    sorted(DEFAULT_ALLOWED_DOMAINS),
)
def test_domain_guard_allows_exact_https_whitelist(domain: str) -> None:
    """FR-09: Exact HTTPS allowlisted domains pass DomainGuard."""
    guard = DomainGuard()
    url = f"https://{domain}/path?ok=1"
    assert guard.check(url) == url


def test_domain_guard_mock_domain_only_in_dry_run() -> None:
    """FR-09: mock.local.invalid is allowed only when dry_run=True."""
    guard = DomainGuard()
    mock_url = "https://mock.local.invalid/job1/00_abc.jpg"
    with pytest.raises(DaruiError) as exc_info:
        guard.check(mock_url, dry_run=False)
    assert exc_info.value.code == "DOMAIN_NOT_ALLOWED"
    assert guard.check(mock_url, dry_run=True) == mock_url


def test_domain_guard_rejects_subdomain_spoofing() -> None:
    """FR-09: Exact domain matching rejects wildcard subdomains."""
    guard = DomainGuard()
    with pytest.raises(DaruiError) as exc_info:
        guard.check("https://evil.graph.instagram.com/me")
    assert exc_info.value.code == "DOMAIN_NOT_ALLOWED"


def test_ac35_ec52_domain_guard_rejects_credentials_http_and_evil_domain() -> None:
    """AC-35 / EC-52: Reject embedded credentials, http:// scheme, and non-allowlisted domain."""
    guard = DomainGuard()

    with pytest.raises(DaruiError) as exc_cred:
        guard.check("https://user:pass@graph.instagram.com/me")
    assert exc_cred.value.code == "URL_CREDENTIAL_FORBIDDEN"

    with pytest.raises(DaruiError) as exc_scheme:
        guard.check("http://graph.instagram.com/me")
    assert exc_scheme.value.code == "INSECURE_SCHEME_FORBIDDEN"

    with pytest.raises(DaruiError) as exc_domain:
        guard.check("https://evil.example.com/api")
    assert exc_domain.value.code == "DOMAIN_NOT_ALLOWED"


@pytest.mark.parametrize("bad_url", ["", "   ", "not-a-url", "https:///no-host"])
def test_ec50_domain_guard_rejects_empty_or_malformed_url(bad_url: str) -> None:
    """EC-50: Empty or malformed URLs raise INVALID_URL."""
    guard = DomainGuard()
    with pytest.raises(DaruiError) as exc_info:
        guard.check(bad_url)
    assert exc_info.value.code == "INVALID_URL"


def test_ec51_domain_guard_rejects_url_over_2048_chars() -> None:
    """EC-51: URL exceeding 2048 chars raises URL_TOO_LONG."""
    guard = DomainGuard()
    long_url = "https://graph.instagram.com/" + ("a" * MAX_URL_LENGTH)
    with pytest.raises(DaruiError) as exc_info:
        guard.check(long_url)
    assert exc_info.value.code == "URL_TOO_LONG"


def test_validate_cdp_endpoint_handles_localhost_separately() -> None:
    """FR-09: Local CDP 127.0.0.1:9222 / localhost:9222 bypasses DomainGuard via dedicated check."""
    assert validate_cdp_endpoint("http://127.0.0.1:9222") == "http://127.0.0.1:9222"
    assert validate_cdp_endpoint("http://localhost:9222/") == "http://localhost:9222"

    with pytest.raises(DaruiError) as exc_empty:
        validate_cdp_endpoint("")
    assert exc_empty.value.code == "INVALID_CDP_ENDPOINT"

    with pytest.raises(DaruiError) as exc_bad:
        validate_cdp_endpoint("http://192.168.1.5:9222")
    assert exc_bad.value.code == "INVALID_CDP_ENDPOINT"


def test_media_guard_valid_and_rejection_cases(tmp_path: Path) -> None:
    """FR-09 / AC-24: MediaGuard enforces inbox confinement, symlinks, suffixes, and <=100 MB."""
    inbox = tmp_path / "media_inbox"
    batch = inbox / "batch_a"
    batch.mkdir(parents=True)
    img = batch / "01.jpg"
    img.write_bytes(b"fake-jpeg-bytes")

    outside = tmp_path / "outside.jpg"
    outside.write_bytes(b"outside")
    escape_link = batch / "escape.jpg"
    escape_link.symlink_to(outside)

    video = batch / "clip.mp4"
    video.write_bytes(b"video-bytes")

    empty_img = batch / "empty.png"
    empty_img.write_bytes(b"")

    guard = MediaGuard(inbox)
    assert guard.inbox_dir == inbox.resolve()
    assert guard.validate_files(["batch_a/01.jpg"]) == [img.resolve()]

    # Empty path string
    with pytest.raises(DaruiError) as exc_blank:
        guard.validate_file("   ")
    assert exc_blank.value.code == "INVALID_MEDIA_PATH"

    # Dot-dot traversal
    with pytest.raises(DaruiError) as exc_dotdot:
        guard.validate_file("../outside.jpg")
    assert exc_dotdot.value.code == "MEDIA_PATH_ESCAPE"

    # Outside absolute path
    with pytest.raises(DaruiError) as exc_abs:
        guard.validate_file(outside)
    assert exc_abs.value.code == "MEDIA_PATH_ESCAPE"

    # Escaping symlink
    with pytest.raises(DaruiError) as exc_sym:
        guard.validate_file(escape_link)
    assert exc_sym.value.code == "MEDIA_PATH_ESCAPE"

    # Missing file
    with pytest.raises(DaruiError) as exc_miss:
        guard.validate_file("batch_a/missing.jpg")
    assert exc_miss.value.code == "FAILED_MEDIA_MISSING"

    # Unsupported extension
    with pytest.raises(DaruiError) as exc_ext:
        guard.validate_file(video)
    assert exc_ext.value.code == "UNSUPPORTED_MEDIA_FORMAT"

    # Empty file
    with pytest.raises(DaruiError) as exc_empty:
        guard.validate_file(empty_img)
    assert exc_empty.value.code == "INVALID_IMAGE_FILE"

    # Oversized file (> max_bytes) using custom low threshold to avoid creating 100 MB on disk
    small_guard = MediaGuard(inbox, max_bytes=4)
    with pytest.raises(DaruiError) as exc_size:
        small_guard.validate_file(img)
    assert exc_size.value.code == "MEDIA_FILE_TOO_LARGE"
    assert MAX_MEDIA_BYTES == 104_857_600

    # Carousel count limits
    with pytest.raises(DaruiError) as exc_none:
        guard.validate_files([])
    assert exc_none.value.code == "EMPTY_MEDIA_LIST"

    with pytest.raises(DaruiError) as exc_many:
        guard.validate_files(["batch_a/01.jpg"] * 21)
    assert exc_many.value.code == "EXCEEDS_CAROUSEL_LIMIT"


@pytest.mark.asyncio
async def test_human_jitter_sleeps_within_bounds() -> None:
    """FR-09: human_jitter sleeps between min_sec and max_sec."""
    with patch("darui.core.guards.asyncio.sleep", new_callable=AsyncMock) as mock_sleep:
        await human_jitter(0.6, 1.5)
        mock_sleep.assert_awaited_once()
        delay = mock_sleep.await_args.args[0]
        assert 0.6 <= delay <= 1.5


def test_secret_redaction_filter_masks_bearer_and_query_tokens() -> None:
    """FR-09: SecretRedactionFilter masks Authorization Bearer and access_token= query params."""
    raw = (
        "Header Authorization: Bearer IGQVJ_SECRET_TOKEN_123 "
        "URL https://graph.instagram.com/refresh_access_token?"
        "grant_type=ig_refresh_token&access_token=QUERY_SECRET_456&debug=1"
    )
    redacted = redact_secrets(raw)
    assert "IGQVJ_SECRET_TOKEN_123" not in redacted
    assert "QUERY_SECRET_456" not in redacted
    assert "Bearer [REDACTED]" in redacted
    assert "access_token=[REDACTED]" in redacted
    assert "debug=1" in redacted

    filt = SecretRedactionFilter()
    record = logging.LogRecord(
        name="darui.test",
        level=logging.INFO,
        pathname=__file__,
        lineno=1,
        msg="Call %s with %s",
        args=("https://graph.instagram.com/x?access_token=TOK_ARGS_789", "Authorization: Bearer TOK_ARG_ABC"),
        exc_info=None,
    )
    assert filt.filter(record) is True
    assert "TOK_ARGS_789" not in record.getMessage()
    assert "TOK_ARG_ABC" not in record.getMessage()
    assert record.args == ()


def test_redact_secrets_masks_sigv4_headers_and_presigned_query() -> None:
    """v0.5.0: redact_secrets masks AWS SigV4 Authorization header and presigned query params."""
    fake_cred = "R2TESTACCESSKEY01"
    fake_sig = "deadbeef" * 8
    raw = (
        f"Authorization: AWS4-HMAC-SHA256 Credential={fake_cred}/20261228/auto/s3/aws4_request, "
        f"SignedHeaders=host;x-amz-date, Signature={fake_sig} "
        f"URL https://acct.r2.cloudflarestorage.com/bucket/job/00.jpg"
        f"?X-Amz-Algorithm=AWS4-HMAC-SHA256&X-Amz-Credential={fake_cred}%2F20261228"
        f"&X-Amz-Signature={fake_sig}"
    )
    redacted = redact_secrets(raw)
    assert fake_cred not in redacted
    assert fake_sig not in redacted
    assert "Credential=[REDACTED]" in redacted
    assert "Signature=[REDACTED]" in redacted
    assert "X-Amz-Credential=[REDACTED]" in redacted
    assert "X-Amz-Signature=[REDACTED]" in redacted
