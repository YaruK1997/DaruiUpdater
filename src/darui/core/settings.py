"""Strict Pydantic v2 loader for ``config/settings.yaml`` and ``TempMediaStorage`` factory."""

from __future__ import annotations

from pathlib import Path
from typing import Literal

import httpx
import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from darui.core.guards import validate_cdp_endpoint
from darui.core.schemas import DaruiError
from darui.storage.temp_storage import (
    DEFAULT_PRESIGN_TTL_SECONDS,
    MAX_PRESIGN_TTL_SECONDS,
    LocalMockStorage,
    S3CompatibleStorage,
    TempMediaStorage,
    _extract_url_host,
)

DEFAULT_SETTINGS_PATH = Path("config/settings.yaml")

StorageBackend = Literal["local_mock", "r2", "s3"]


class PathsSettings(BaseModel):
    """Filesystem paths configuration."""

    model_config = ConfigDict(extra="forbid", strict=True)

    inbox_dir: str = "media_inbox"
    runtime_dir: str = ".runtime"
    calendar_path: str = "config/events_calendar.yaml"
    known_handles_path: str = "config/known_handles.local.yaml"
    selectors_path: str = "config/ig_selectors.yaml"
    templates_dir: str = "templates"


class SearchSettings(BaseModel):
    """Search provider configuration (safe defaults: L2 Business Discovery off)."""

    model_config = ConfigDict(extra="forbid", strict=True)

    enable_business_discovery: bool = False
    external_timeout_ms: int = Field(default=5000, ge=100, le=60_000)
    cache_ttl_seconds: int = Field(default=900, ge=0, le=86_400)
    l1_min_score: float = Field(default=0.70, ge=0.0, le=1.0)


class CdpSettings(BaseModel):
    """Local Chrome DevTools Protocol settings."""

    model_config = ConfigDict(extra="forbid", strict=True)

    endpoint: str = "http://127.0.0.1:9222"
    search_timeout_ms: int = Field(default=5000, ge=100, le=60_000)

    @field_validator("endpoint")
    @classmethod
    def _check_cdp_endpoint(cls, value: str) -> str:
        return validate_cdp_endpoint(value)


class StorageSettings(BaseModel):
    """Non-secret R2/S3-compatible storage settings.

    Credentials MUST NOT be placed in ``settings.yaml``; ``extra="forbid"``
    rejects unknown keys such as ``access_key_id`` or ``secret_access_key``.
    Pass credentials via ``DARUI_S3_ACCESS_KEY_ID`` and
    ``DARUI_S3_SECRET_ACCESS_KEY`` environment variables.
    """

    model_config = ConfigDict(extra="forbid", strict=True)

    endpoint_url: str | None = None
    bucket: str | None = None
    region: str = "auto"
    public_base_url: str | None = None
    presign_ttl_seconds: int = Field(
        default=DEFAULT_PRESIGN_TTL_SECONDS,
        ge=1,
        le=MAX_PRESIGN_TTL_SECONDS,
    )

    @field_validator("endpoint_url")
    @classmethod
    def _check_endpoint_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        _extract_url_host(value, field="storage.endpoint_url")
        return value.strip().rstrip("/")

    @field_validator("public_base_url")
    @classmethod
    def _check_public_base_url(cls, value: str | None) -> str | None:
        if value is None:
            return None
        _extract_url_host(value, field="storage.public_base_url")
        return value.strip().rstrip("/")

    @field_validator("bucket")
    @classmethod
    def _check_bucket(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        if not cleaned or "/" in cleaned or ".." in cleaned or any(ch.isspace() for ch in cleaned):
            raise DaruiError(
                code="STORAGE_CONFIG_ERROR",
                field="storage.bucket",
                message=f"storage.bucket 格式無效：{value!r}",
            )
        return cleaned

    @field_validator("region")
    @classmethod
    def _check_region(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise DaruiError(
                code="STORAGE_CONFIG_ERROR",
                field="storage.region",
                message="storage.region 不可為空",
            )
        return cleaned


class ExecutionSettings(BaseModel):
    """Execution routing and token lifecycle defaults (safe by default)."""

    model_config = ConfigDict(extra="forbid", strict=True)

    storage_backend: StorageBackend = "local_mock"
    allow_cdp_fallback: bool = False
    token_expiring_warn_days: int = Field(default=14, ge=1, le=60)
    token_refresh_threshold_days: int = Field(default=30, ge=1, le=60)


class DaruiSettings(BaseModel):
    """Top-level DaruiUpdater configuration schema."""

    model_config = ConfigDict(extra="forbid", strict=True)

    paths: PathsSettings = Field(default_factory=PathsSettings)
    search: SearchSettings = Field(default_factory=SearchSettings)
    cdp: CdpSettings = Field(default_factory=CdpSettings)
    storage: StorageSettings = Field(default_factory=StorageSettings)
    execution: ExecutionSettings = Field(default_factory=ExecutionSettings)


def load_settings(path: Path | str = DEFAULT_SETTINGS_PATH) -> DaruiSettings:
    """Load and strictly validate ``config/settings.yaml``; fall back to defaults if absent."""
    target = Path(path)
    if not target.exists():
        return DaruiSettings()
    if not target.is_file():
        raise DaruiError(
            code="SETTINGS_INVALID",
            field="settings_path",
            message=f"設定檔路徑並非一般檔案：{target}",
        )
    try:
        raw_text = target.read_text(encoding="utf-8")
    except OSError as exc:
        raise DaruiError(
            code="SETTINGS_INVALID",
            field="settings_path",
            message=f"無法讀取設定檔：{target} ({exc})",
        ) from exc

    if not raw_text.strip():
        return DaruiSettings()

    try:
        data = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        raise DaruiError(
            code="SETTINGS_INVALID",
            field="settings_path",
            message=f"設定檔 YAML 解析失敗：{exc}",
        ) from exc

    if data is None:
        return DaruiSettings()
    if not isinstance(data, dict):
        raise DaruiError(
            code="SETTINGS_INVALID",
            field="settings_path",
            message="設定檔根節點必須為 YAML mapping",
        )

    try:
        return DaruiSettings.model_validate(data)
    except DaruiError:
        raise
    except ValidationError as exc:
        # Preserve specific domain DaruiError codes (e.g. INVALID_CDP_ENDPOINT) if raised inside validators.
        for err in exc.errors():
            ctx_err = err.get("ctx", {}).get("error")
            if isinstance(ctx_err, DaruiError):
                raise ctx_err from exc
        raise DaruiError(
            code="SETTINGS_INVALID",
            field="settings",
            message=f"設定檔驗證失敗：{exc}",
        ) from exc


def build_temp_storage(
    settings: DaruiSettings,
    *,
    runtime_root: Path | None = None,
    access_key_id: str | None = None,
    secret_access_key: str | None = None,
    transport: httpx.AsyncBaseTransport | None = None,
) -> TempMediaStorage:
    """Instantiate the configured ``TempMediaStorage`` backend from ``DaruiSettings``."""
    backend = settings.execution.storage_backend
    if backend == "local_mock":
        resolved_runtime = runtime_root if runtime_root is not None else Path(settings.paths.runtime_dir)
        return LocalMockStorage(runtime_root=resolved_runtime)

    endpoint_url = settings.storage.endpoint_url
    bucket = settings.storage.bucket
    if not endpoint_url:
        raise DaruiError(
            code="STORAGE_CONFIG_ERROR",
            field="storage.endpoint_url",
            message=f"storage_backend={backend!r} 必須設定 storage.endpoint_url",
        )
    if not bucket:
        raise DaruiError(
            code="STORAGE_CONFIG_ERROR",
            field="storage.bucket",
            message=f"storage_backend={backend!r} 必須設定 storage.bucket",
        )

    return S3CompatibleStorage(
        endpoint_url=endpoint_url,
        bucket=bucket,
        region=settings.storage.region,
        public_base_url=settings.storage.public_base_url,
        presign_ttl_seconds=settings.storage.presign_ttl_seconds,
        access_key_id=access_key_id,
        secret_access_key=secret_access_key,
        transport=transport,
    )
