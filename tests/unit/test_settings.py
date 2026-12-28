"""Unit tests for strict ``config/settings.yaml`` loader and ``build_temp_storage`` factory."""

from __future__ import annotations

from pathlib import Path

import httpx
import pytest

from darui.core.schemas import DaruiError
from darui.core.settings import DaruiSettings, build_temp_storage, load_settings
from darui.storage.temp_storage import (
    ENV_S3_ACCESS_KEY_ID,
    ENV_S3_SECRET_ACCESS_KEY,
    LocalMockStorage,
    S3CompatibleStorage,
)


def test_load_settings_missing_and_empty_fall_back_to_safe_defaults(tmp_path: Path) -> None:
    """Missing or empty YAML falls back to safe defaults (local_mock, no fallback, no L2)."""
    missing = load_settings(tmp_path / "does_not_exist.yaml")
    assert missing == DaruiSettings()
    assert missing.execution.storage_backend == "local_mock"
    assert missing.execution.allow_cdp_fallback is False
    assert missing.search.enable_business_discovery is False

    empty_file = tmp_path / "empty.yaml"
    empty_file.write_text("   \n# comment only\n", encoding="utf-8")
    assert load_settings(empty_file) == DaruiSettings()


def test_load_settings_valid_r2_yaml(tmp_path: Path) -> None:
    """Valid R2 YAML loads strictly into DaruiSettings."""
    cfg_file = tmp_path / "settings.yaml"
    cfg_file.write_text(
        """
paths:
  inbox_dir: "custom_inbox"
  runtime_dir: ".custom_runtime"
search:
  enable_business_discovery: false
  external_timeout_ms: 4000
  cache_ttl_seconds: 600
  l1_min_score: 0.75
cdp:
  endpoint: "http://localhost:9222"
  search_timeout_ms: 3000
storage:
  endpoint_url: "https://acct123.r2.cloudflarestorage.com/"
  bucket: "darui-prod-temp"
  region: "auto"
  public_base_url: "https://media.example.com/"
  presign_ttl_seconds: 900
execution:
  storage_backend: "r2"
  allow_cdp_fallback: false
  token_expiring_warn_days: 14
  token_refresh_threshold_days: 30
""".lstrip(),
        encoding="utf-8",
    )
    settings = load_settings(cfg_file)
    assert settings.paths.inbox_dir == "custom_inbox"
    assert settings.cdp.endpoint == "http://localhost:9222"
    assert settings.storage.endpoint_url == "https://acct123.r2.cloudflarestorage.com"
    assert settings.storage.public_base_url == "https://media.example.com"
    assert settings.execution.storage_backend == "r2"


def test_load_settings_forbids_unknown_and_secret_fields(tmp_path: Path) -> None:
    """extra='forbid' blocks unknown keys and plaintext credentials in YAML."""
    bad_unknown = tmp_path / "unknown.yaml"
    bad_unknown.write_text("unexpected_section: {}\n", encoding="utf-8")
    with pytest.raises(DaruiError) as exc_unknown:
        load_settings(bad_unknown)
    assert exc_unknown.value.code == "SETTINGS_INVALID"

    bad_secret = tmp_path / "secret.yaml"
    bad_secret.write_text(
        """
storage:
  endpoint_url: "https://acct123.r2.cloudflarestorage.com"
  bucket: "darui-temp"
  access_key_id: "PLAINTEXT_FORBIDDEN"
""".lstrip(),
        encoding="utf-8",
    )
    with pytest.raises(DaruiError) as exc_secret:
        load_settings(bad_secret)
    assert exc_secret.value.code == "SETTINGS_INVALID"


def test_load_settings_strict_types_and_invalid_cdp_endpoint(tmp_path: Path) -> None:
    """strict=True rejects coerced types and invalid cdp.endpoint preserves INVALID_CDP_ENDPOINT."""
    bad_type = tmp_path / "bad_type.yaml"
    bad_type.write_text(
        "search:\n  enable_business_discovery: 'false'\n",
        encoding="utf-8",
    )
    with pytest.raises(DaruiError) as exc_type:
        load_settings(bad_type)
    assert exc_type.value.code == "SETTINGS_INVALID"

    bad_cdp = tmp_path / "bad_cdp.yaml"
    bad_cdp.write_text(
        "cdp:\n  endpoint: 'http://192.168.1.99:9222'\n",
        encoding="utf-8",
    )
    with pytest.raises(DaruiError) as exc_cdp:
        load_settings(bad_cdp)
    assert exc_cdp.value.code == "INVALID_CDP_ENDPOINT"


def test_build_temp_storage_factory_switching(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """build_temp_storage switches cleanly between local_mock, r2, and s3."""
    mock_storage = build_temp_storage(DaruiSettings(), runtime_root=tmp_path / ".rt")
    assert isinstance(mock_storage, LocalMockStorage)
    assert mock_storage.storage_root == tmp_path / ".rt" / "mock_storage"

    # Missing endpoint/bucket rejected.
    r2_missing = DaruiSettings(execution={"storage_backend": "r2"})  # type: ignore[arg-type]
    with pytest.raises(DaruiError) as exc_missing:
        build_temp_storage(r2_missing)
    assert exc_missing.value.code == "STORAGE_CONFIG_ERROR"

    monkeypatch.setenv(ENV_S3_ACCESS_KEY_ID, "R2TESTACCESSKEY01")
    monkeypatch.setenv(ENV_S3_SECRET_ACCESS_KEY, "r2-secret-" + "a" * 16)

    for backend, endpoint in (
        ("r2", "https://acct.r2.cloudflarestorage.com"),
        ("s3", "https://s3.ap-northeast-1.amazonaws.com"),
    ):
        cfg = DaruiSettings.model_validate(
            {
                "storage": {
                    "endpoint_url": endpoint,
                    "bucket": "darui-prod",
                    "region": "auto" if backend == "r2" else "ap-northeast-1",
                },
                "execution": {"storage_backend": backend},
            }
        )
        storage = build_temp_storage(
            cfg,
            transport=httpx.MockTransport(lambda req: httpx.Response(200)),
        )
        assert isinstance(storage, S3CompatibleStorage)
        assert storage.backend == "s3_compatible"
