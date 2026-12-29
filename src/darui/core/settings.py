"""Strict Pydantic v2 loader for ``config/settings.yaml`` (headless browser mode)."""

from __future__ import annotations

from pathlib import Path

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator

from darui.core.schemas import DaruiError

DEFAULT_SETTINGS_PATH = Path("config/settings.yaml")
DEFAULT_BROWSER_PROFILE_DIR = ".runtime/browser_profile"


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
    """Search provider configuration."""

    model_config = ConfigDict(extra="forbid", strict=True)

    external_timeout_ms: int = Field(default=5000, ge=100, le=60_000)
    cache_ttl_seconds: int = Field(default=900, ge=0, le=86_400)
    l1_min_score: float = Field(default=0.70, ge=0.0, le=1.0)


class BrowserSettings(BaseModel):
    """Playwright persistent headless browser configuration."""

    model_config = ConfigDict(extra="forbid", strict=True)

    headless: bool = True
    profile_dir: str = DEFAULT_BROWSER_PROFILE_DIR
    action_timeout_ms: int = Field(default=15_000, ge=1000, le=120_000)
    search_timeout_ms: int = Field(default=5000, ge=1000, le=60_000)
    timezone: str = "Asia/Taipei"
    viewport_width: int = Field(default=1280, ge=800, le=3840)
    viewport_height: int = Field(default=900, ge=600, le=2160)

    @field_validator("profile_dir")
    @classmethod
    def _check_profile_dir(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned or ".." in Path(cleaned).parts:
            raise DaruiError(
                code="SETTINGS_INVALID",
                field="browser.profile_dir",
                message=f"browser.profile_dir 不可為空或包含 '..'：{value!r}",
            )
        return cleaned

    @field_validator("timezone")
    @classmethod
    def _check_timezone(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise DaruiError(
                code="SETTINGS_INVALID",
                field="browser.timezone",
                message="browser.timezone 不可為空",
            )
        return cleaned


class ExecutionSettings(BaseModel):
    """Execution retry defaults."""

    model_config = ConfigDict(extra="forbid", strict=True)

    max_retries: int = Field(default=3, ge=0, le=10)


class DaruiSettings(BaseModel):
    """Top-level DaruiUpdater configuration schema."""

    model_config = ConfigDict(extra="forbid", strict=True)

    paths: PathsSettings = Field(default_factory=PathsSettings)
    search: SearchSettings = Field(default_factory=SearchSettings)
    browser: BrowserSettings = Field(default_factory=BrowserSettings)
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
        for err in exc.errors():
            ctx_err = err.get("ctx", {}).get("error")
            if isinstance(ctx_err, DaruiError):
                raise ctx_err from exc
        raise DaruiError(
            code="SETTINGS_INVALID",
            field="settings",
            message=f"設定檔驗證失敗：{exc}",
        ) from exc
