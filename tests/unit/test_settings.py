"""Unit tests for strict ``config/settings.yaml`` loader (headless browser mode)."""

from __future__ import annotations

from pathlib import Path

import pytest

from darui.core.schemas import DaruiError
from darui.core.settings import DaruiSettings, load_settings


def test_load_settings_missing_and_empty_fall_back_to_defaults(tmp_path: Path) -> None:
    missing = load_settings(tmp_path / "does_not_exist.yaml")
    assert missing == DaruiSettings()
    assert missing.browser.headless is True
    assert missing.browser.profile_dir == ".runtime/browser_profile"
    assert missing.execution.max_retries == 3

    empty_file = tmp_path / "empty.yaml"
    empty_file.write_text("   \n# comment only\n", encoding="utf-8")
    assert load_settings(empty_file) == DaruiSettings()


def test_load_settings_valid_headless_yaml(tmp_path: Path) -> None:
    cfg_file = tmp_path / "settings.yaml"
    cfg_file.write_text(
        """
paths:
  inbox_dir: "custom_inbox"
  runtime_dir: ".custom_runtime"
search:
  external_timeout_ms: 4000
  cache_ttl_seconds: 600
  l1_min_score: 0.75
browser:
  headless: true
  profile_dir: ".custom_runtime/browser_profile"
  action_timeout_ms: 20000
  search_timeout_ms: 6000
  timezone: "Asia/Taipei"
  viewport_width: 1440
  viewport_height: 900
execution:
  max_retries: 5
""".lstrip(),
        encoding="utf-8",
    )
    settings = load_settings(cfg_file)
    assert settings.paths.inbox_dir == "custom_inbox"
    assert settings.browser.headless is True
    assert settings.browser.action_timeout_ms == 20_000
    assert settings.browser.viewport_width == 1440
    assert settings.execution.max_retries == 5


def test_load_settings_forbids_legacy_storage_and_unknown_fields(tmp_path: Path) -> None:
    legacy_storage = tmp_path / "legacy.yaml"
    legacy_storage.write_text(
        "storage:\n  endpoint_url: 'https://acct.r2.cloudflarestorage.com'\n",
        encoding="utf-8",
    )
    with pytest.raises(DaruiError) as exc_legacy:
        load_settings(legacy_storage)
    assert exc_legacy.value.code == "SETTINGS_INVALID"

    bad_profile = tmp_path / "bad_profile.yaml"
    bad_profile.write_text(
        "browser:\n  profile_dir: '../escape'\n",
        encoding="utf-8",
    )
    with pytest.raises(DaruiError) as exc_prof:
        load_settings(bad_profile)
    assert exc_prof.value.code == "SETTINGS_INVALID"

    bad_type = tmp_path / "bad_type.yaml"
    bad_type.write_text("browser:\n  headless: 'true'\n", encoding="utf-8")
    with pytest.raises(DaruiError) as exc_type:
        load_settings(bad_type)
    assert exc_type.value.code == "SETTINGS_INVALID"
