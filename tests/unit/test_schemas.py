"""Unit tests for strict Pydantic v2 schemas and error envelopes (FR-02, AC-06..10, AC-39, EC-07..10)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from darui.core.schemas import (
    BATCH_META_ALLOWED_KEYS,
    BatchMeta,
    DaruiError,
    DaruiValidationError,
    ExecutionOptions,
    PostPayload,
    UserTag,
    ValidationErrorDetail,
    ValidationErrorEnvelope,
    build_error_envelope,
    normalize_tui_handle,
    validate_execution_options,
    validate_handle,
    validate_post_payload,
    validate_template_id_exists,
)


def _valid_payload_dict(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "coser_handle": "demo_coser",
        "year": 2026,
        "month_abbr": "Dec.",
        "day": 12,
        "event_code": "CWT74",
        "day_num": 1,
        "media_paths": ["batch/01.jpg", "batch/02.jpg", "batch/03.jpg"],
        "extra_hashtags": ["#角色名"],
    }
    base.update(overrides)
    return base


def test_ac06_valid_post_payload_defaults_and_normalization() -> None:
    """AC-06: Valid PostPayload applies defaults and the 5 allowed normalizations."""
    payload = validate_post_payload(
        _valid_payload_dict(
            work_name="  葬送的芙莉蓮  ",
            character_name="  芙莉蓮 ",
            extra_hashtags=["cosplay", "#角色名"],
        )
    )
    assert payload.collaborator == "yaru_tsukumo"
    assert payload.photo_tag_scope == "first"
    assert payload.schedule_mode == "local_queue"
    assert payload.media_paths == [
        Path("batch/01.jpg"),
        Path("batch/02.jpg"),
        Path("batch/03.jpg"),
    ]
    assert payload.work_name == "葬送的芙莉蓮"
    assert payload.character_name == "芙莉蓮"
    assert payload.extra_hashtags == ["#cosplay", "#角色名"]
    assert payload.template_id == "ig_cosplay_event_v1"

    # Empty collaborator normalizes to None (whitelist #4)
    no_collab = PostPayload.model_validate(_valid_payload_dict(collaborator=""))
    assert no_collab.collaborator is None

    # Past schedule_at is allowed on model deserialization (FR-02 dynamic window rule)
    past = PostPayload.model_validate(
        _valid_payload_dict(schedule_at="2020-01-01T00:00:00Z")
    )
    assert past.schedule_at == "2020-01-01T00:00:00Z"


def test_ac06_batch_meta_16_keys_and_photo_tag_handle_normalization() -> None:
    """AC-06: BatchMeta enforces exact 16 keys and normalizes photo_tag_handle."""
    assert len(BATCH_META_ALLOWED_KEYS) == 16

    meta_single = BatchMeta.model_validate(
        {
            "coser_handle": "demo_coser",
            "collaborator": "",
            "photo_tag_handle": "tag_user",
            "extra_hashtags": ["tag1"],
            "schedule_interval_hours": 12,
        }
    )
    converted = meta_single.to_payload_fields()
    assert converted["photo_tag_handles"] == ["tag_user"]
    assert "photo_tag_handle" not in converted
    assert converted["collaborator"] is None
    assert converted["extra_hashtags"] == ["#tag1"]

    meta_none = BatchMeta.model_validate({"photo_tag_handle": None})
    assert meta_none.to_payload_fields()["photo_tag_handles"] == []

    meta_list = BatchMeta.model_validate({"photo_tag_handle": ["u1", "u2"]})
    assert meta_list.to_payload_fields()["photo_tag_handles"] == ["u1", "u2"]

    with pytest.raises(DaruiValidationError) as exc_info:
        BatchMeta.model_validate({"unknown_key": 1})
    assert exc_info.value.code == "UNKNOWN_META_KEY"
    assert exc_info.value.field == "unknown_key"

    with pytest.raises(DaruiValidationError) as exc_type:
        BatchMeta.model_validate({"photo_tag_handle": 123})
    assert exc_type.value.code == "INVALID_TYPE"


@pytest.mark.parametrize("bad_year", [True, False, "2026", 2026.0])
def test_ac07_reject_bool_and_non_int_year(bad_year: Any) -> None:
    """AC-07: Bool or string masquerading as int raises INVALID_TYPE on year."""
    with pytest.raises(DaruiValidationError) as exc_info:
        PostPayload(**_valid_payload_dict(year=bad_year))
    err = exc_info.value
    assert err.envelope.status == "validation_error"
    assert err.envelope.errors[0].field == "year"
    assert err.envelope.errors[0].code == "INVALID_TYPE"
    parsed = json.loads(err.to_json())
    assert parsed["status"] == "validation_error"
    assert parsed["errors"][0]["field"] == "year"


@pytest.mark.parametrize("bad_handle", ["@demo_coser", "demo..coser", "demo.", "has space", "a" * 31])
def test_ac08_reject_invalid_handle_in_yaml_and_api(bad_handle: str) -> None:
    """AC-08: Reject '@' in YAML/API handle as well as '..' and trailing '.'."""
    with pytest.raises(DaruiValidationError) as exc_info:
        PostPayload.model_validate(_valid_payload_dict(coser_handle=bad_handle))
    assert exc_info.value.field == "coser_handle"
    assert exc_info.value.code == "INVALID_FORMAT"


def test_ac09_normalize_tui_handle() -> None:
    """AC-09: TUI handle normalizer strips at most one leading '@'."""
    assert normalize_tui_handle("@demo_coser") == "demo_coser"
    assert normalize_tui_handle(raw_handle="@demo_coser") == "demo_coser"
    assert normalize_tui_handle(coser_handle="demo_coser") == "demo_coser"
    assert normalize_tui_handle(raw_handle="@demo_coser", coser_handle="demo_coser") == "demo_coser"

    with pytest.raises(DaruiValidationError) as exc_double:
        normalize_tui_handle("@@demo_coser")
    assert exc_double.value.code == "INVALID_FORMAT"


def test_ac10_reject_invalid_calendar_date() -> None:
    """AC-10: Reject non-existent calendar dates such as Feb 30 2026."""
    with pytest.raises(DaruiValidationError) as exc_info:
        PostPayload.model_validate(
            _valid_payload_dict(year=2026, month_abbr="Feb.", day=30)
        )
    assert exc_info.value.field == "day"
    assert exc_info.value.code == "INVALID_CALENDAR_DATE"

    # Leap day 2024 is valid; 2026 is not
    leap = PostPayload.model_validate(
        _valid_payload_dict(year=2024, month_abbr="Feb.", day=29)
    )
    assert leap.day == 29


def test_ac39_normalize_tui_handle_conflict() -> None:
    """AC-39: Conflicting raw_handle and coser_handle raise CONFLICTING_HANDLE_INPUT."""
    with pytest.raises(DaruiValidationError) as exc_info:
        normalize_tui_handle(raw_handle="@b", coser_handle="a")
    assert exc_info.value.field == "coser_handle"
    assert exc_info.value.code == "CONFLICTING_HANDLE_INPUT"

    with pytest.raises(DaruiValidationError) as exc_none:
        normalize_tui_handle()
    assert exc_none.value.code == "FIELD_REQUIRED"

    with pytest.raises(DaruiValidationError) as exc_type:
        normalize_tui_handle(123)  # type: ignore[arg-type]
    assert exc_type.value.code == "INVALID_TYPE"

    with pytest.raises(DaruiValidationError) as exc_conflict_type:
        normalize_tui_handle(raw_handle="@a", coser_handle=123)  # type: ignore[arg-type]
    assert exc_conflict_type.value.code == "INVALID_TYPE"


def test_ec07_required_fields_none_empty_or_whitespace() -> None:
    """EC-07: Required fields missing, None, empty, or whitespace raise FIELD_REQUIRED."""
    missing = _valid_payload_dict()
    del missing["event_code"]
    with pytest.raises(DaruiValidationError) as exc_missing:
        PostPayload.model_validate(missing)
    assert exc_missing.value.code == "FIELD_REQUIRED"
    assert exc_missing.value.field == "event_code"

    for field, val in [
        ("coser_handle", None),
        ("coser_handle", "   "),
        ("year", None),
        ("month_abbr", None),
        ("month_abbr", "   "),
        ("event_code", None),
        ("event_code", ""),
        ("template_id", None),
        ("template_id", "  "),
        ("media_paths", None),
    ]:
        with pytest.raises(DaruiValidationError) as exc_info:
            PostPayload.model_validate(_valid_payload_dict(**{field: val}))
        assert exc_info.value.code == "FIELD_REQUIRED", f"expected FIELD_REQUIRED for {field}={val!r}"

    with pytest.raises(DaruiValidationError) as exc_empty_path:
        PostPayload.model_validate(_valid_payload_dict(media_paths=["   "]))
    assert exc_empty_path.value.code == "FIELD_REQUIRED"


def test_ec08_out_of_range_values_and_lengths() -> None:
    """EC-08: Out-of-range strings, numbers, lists, and coordinates raise OUT_OF_RANGE."""
    with pytest.raises(DaruiValidationError) as exc_work:
        PostPayload.model_validate(_valid_payload_dict(work_name="x" * 121))
    assert exc_work.value.field == "work_name"
    assert exc_work.value.code == "OUT_OF_RANGE"

    with pytest.raises(DaruiValidationError) as exc_year:
        PostPayload.model_validate(_valid_payload_dict(year=2101))
    assert exc_year.value.field == "year"
    assert exc_year.value.code == "OUT_OF_RANGE"

    with pytest.raises(DaruiValidationError) as exc_media_empty:
        PostPayload.model_validate(_valid_payload_dict(media_paths=[]))
    assert exc_media_empty.value.code == "OUT_OF_RANGE"

    with pytest.raises(DaruiValidationError) as exc_media_many:
        PostPayload.model_validate(
            _valid_payload_dict(media_paths=[f"img_{i}.jpg" for i in range(21)])
        )
    assert exc_media_many.value.code == "OUT_OF_RANGE"

    with pytest.raises(DaruiValidationError) as exc_mentions:
        PostPayload.model_validate(
            _valid_payload_dict(mentions=[f"user_{i}" for i in range(21)])
        )
    assert exc_mentions.value.code == "MENTION_LIMIT_EXCEEDED"

    with pytest.raises(DaruiValidationError) as exc_interval:
        PostPayload.model_validate(
            _valid_payload_dict(schedule_start="2026-12-26T12:00:00Z", schedule_interval_hours=0.0)
        )
    assert exc_interval.value.code == "OUT_OF_RANGE"

    with pytest.raises(DaruiValidationError) as exc_inf:
        PostPayload.model_validate(
            _valid_payload_dict(
                schedule_start="2026-12-26T12:00:00Z",
                schedule_interval_hours=float("inf"),
            )
        )
    assert exc_inf.value.code == "OUT_OF_RANGE"

    with pytest.raises(DaruiValidationError) as exc_coord_nan:
        UserTag(username="demo", x=float("nan"), y=0.5)
    assert exc_coord_nan.value.code == "OUT_OF_RANGE"

    with pytest.raises(DaruiValidationError) as exc_coord_range:
        UserTag(username="demo", x=1.5, y=0.5)
    assert exc_coord_range.value.code == "OUT_OF_RANGE"


def test_ec09_invalid_formats_unknown_fields_and_cross_field_conflicts() -> None:
    """EC-09: Unknown keys, braces in names, bad formats, and schedule conflicts fail fast."""
    # Unknown field
    with pytest.raises(DaruiValidationError) as exc_extra:
        PostPayload.model_validate(_valid_payload_dict(unexpected="nope"))
    assert exc_extra.value.code == "UNKNOWN_META_KEY"

    # Braces in work_name / character_name
    for key, val in [("work_name", "a{b}"), ("character_name", "x}")]:
        with pytest.raises(DaruiValidationError) as exc_brace:
            PostPayload.model_validate(_valid_payload_dict(**{key: val}))
        assert exc_brace.value.code == "INVALID_TEMPLATE_CHAR"

    # Schedule conflicts
    with pytest.raises(DaruiValidationError) as exc_conflict:
        PostPayload.model_validate(
            _valid_payload_dict(
                schedule_at="2026-12-26T12:00:00Z",
                schedule_start="2026-12-27T12:00:00Z",
                schedule_interval_hours=24.0,
            )
        )
    assert exc_conflict.value.field == "schedule_at"
    assert exc_conflict.value.code == "CONFLICTING_SCHEDULE_FIELDS"

    # Incomplete schedule pair
    for kwargs in [
        {"schedule_start": "2026-12-27T12:00:00Z"},
        {"schedule_interval_hours": 24.0},
    ]:
        with pytest.raises(DaruiValidationError) as exc_pair:
            PostPayload.model_validate(_valid_payload_dict(**kwargs))
        assert exc_pair.value.field == "schedule_interval_hours"
        assert exc_pair.value.code == "INCOMPLETE_SCHEDULE_PAIR"

    # Invalid schedule datetime formats
    for bad_dt in ["   ", "2026-12-26", "2026-99-99T00:00:00Z"]:
        with pytest.raises(DaruiValidationError) as exc_dt:
            PostPayload.model_validate(_valid_payload_dict(schedule_at=bad_dt))
        assert exc_dt.value.code == "INVALID_FORMAT"

    # Bool as float in schedule_interval_hours and UserTag
    with pytest.raises(DaruiValidationError) as exc_bool_flt:
        PostPayload.model_validate(_valid_payload_dict(schedule_interval_hours=True))
    assert exc_bool_flt.value.code == "INVALID_TYPE"

    with pytest.raises(DaruiValidationError) as exc_bool_coord:
        UserTag(username="demo", x=True, y=0.5)
    assert exc_bool_coord.value.code == "INVALID_TYPE"

    # Invalid hashtag formats / types
    for bad_tags in ["not-a-list", [123], ["   "], ["##double"]]:
        with pytest.raises(DaruiValidationError):
            PostPayload.model_validate(_valid_payload_dict(extra_hashtags=bad_tags))

    # Invalid month_abbr, event_code, type checks
    with pytest.raises(DaruiValidationError) as exc_month:
        PostPayload.model_validate(_valid_payload_dict(month_abbr="Dec"))
    assert exc_month.value.code == "INVALID_FORMAT"

    with pytest.raises(DaruiValidationError) as exc_ev:
        PostPayload.model_validate(_valid_payload_dict(event_code="INVALID_EVENT"))
    assert exc_ev.value.code == "INVALID_FORMAT"

    for field, bad_val in [
        ("template_id", 123),
        ("coser_handle", 123),
        ("month_abbr", 12),
        ("event_code", 74),
        ("work_name", 123),
        ("photo_tag_handles", "single"),
        ("mentions", "single"),
        ("media_paths", "batch/01.jpg"),
        ("media_paths", [123]),
        ("schedule_at", 123),
    ]:
        with pytest.raises(DaruiValidationError) as exc_type:
            PostPayload.model_validate(_valid_payload_dict(**{field: bad_val}))
        assert exc_type.value.code == "INVALID_TYPE", f"expected INVALID_TYPE for {field}={bad_val!r}"

    # ExecutionOptions strictness
    opts = validate_execution_options({"dry_run": True, "execution_mode": "headless_browser"})
    assert opts.dry_run is True
    assert opts.force_redraft is False
    with pytest.raises(DaruiValidationError) as exc_opts:
        ExecutionOptions.model_validate({"force_redraft": "yes"})
    assert exc_opts.value.code == "INVALID_TYPE"


def test_ec10_template_not_found(tmp_path: Path) -> None:
    """EC-10: Missing or escaping template_id raises TEMPLATE_NOT_FOUND."""
    tpl_dir = tmp_path / "templates"
    tpl_dir.mkdir()
    tpl_file = tpl_dir / "ig_cosplay_event_v1.yaml"
    tpl_file.write_text("template_id: ig_cosplay_event_v1\n", encoding="utf-8")

    # Existing template succeeds
    assert validate_template_id_exists("ig_cosplay_event_v1", tpl_dir) == tpl_file.resolve()
    payload = validate_post_payload(_valid_payload_dict(), templates_dir=tpl_dir)
    assert payload.template_id == "ig_cosplay_event_v1"

    # Missing template fails
    with pytest.raises(DaruiValidationError) as exc_missing:
        validate_post_payload(_valid_payload_dict(template_id="missing_tpl"), templates_dir=tpl_dir)
    assert exc_missing.value.field == "template_id"
    assert exc_missing.value.code == "TEMPLATE_NOT_FOUND"

    # Traversal template_id fails
    with pytest.raises(DaruiValidationError) as exc_trav:
        validate_template_id_exists("../secret", tpl_dir)
    assert exc_trav.value.code == "TEMPLATE_NOT_FOUND"


def test_error_envelope_and_darui_error_serialization() -> None:
    """Error envelope helpers produce valid §4.3 JSON payloads."""
    env = build_error_envelope(
        [ValidationErrorDetail(field="coser_handle", code="INVALID_FORMAT", message="bad")]
    )
    assert env.to_dict()["status"] == "validation_error"
    assert json.loads(env.to_json())["errors"][0]["code"] == "INVALID_FORMAT"

    err = DaruiError(code="DOMAIN_NOT_ALLOWED", message="blocked", field="url")
    assert json.loads(err.to_json())["errors"][0]["code"] == "DOMAIN_NOT_ALLOWED"

    verr = DaruiValidationError(ValidationErrorEnvelope(errors=[]))
    assert verr.code == "VALIDATION_ERROR"
    assert validate_handle("valid_user.1", field="coser_handle") == "valid_user.1"
