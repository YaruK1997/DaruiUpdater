"""Unit tests for event calendar cross-checker and post verifier (FR-04, AC-14..16, EC-16..21)."""

from __future__ import annotations

import asyncio
import errno
import time
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from darui.core.exif_reader import ExifSummary
from darui.core.schemas import DaruiValidationError, ExecutionOptions, PostPayload
from darui.core.templates import RenderedCaption
from darui.core.verifier import (
    DEFAULT_CALENDAR_PATH,
    EventCalendar,
    EventEntry,
    load_events_calendar,
    verify_post,
    verify_post_async,
)


def _payload(**overrides: Any) -> PostPayload:
    base: dict[str, Any] = {
        "template_id": "ig_cosplay_event_v1",
        "coser_handle": "demo_coser",
        "collaborator": None,
        "year": 2026,
        "month_abbr": "Dec.",
        "day": 12,
        "event_code": "CWT74",
        "day_num": 1,
        "media_paths": [Path("batch/01.jpg"), Path("batch/02.jpg"), Path("batch/03.jpg")],
        "extra_hashtags": [],
        "mentions": [],
    }
    base.update(overrides)
    return PostPayload.model_validate(base)


def _caption(hashtags: list[str] | None = None, text: str = "sample caption") -> RenderedCaption:
    tags = ["#cosplay", "#cwt74"] if hashtags is None else hashtags
    return RenderedCaption(
        text=text,
        char_count=len(text),
        normalized_hashtags=tags,
        mentions=[],
        mention_segments=[("text", text)],
    )


def _exif(per_file_dates: dict[str, date | None]) -> ExifSummary:
    valid = [d for d in per_file_dates.values() if d is not None]
    return ExifSummary(
        shot_date=min(valid) if valid else None,
        shot_date_min=min(valid) if valid else None,
        shot_date_max=max(valid) if valid else None,
        per_file_dates=per_file_dates,
        orientations={"portrait"} if per_file_dates else set(),
    )


def _write_calendar(tmp_path: Path, content: str, name: str = "events_calendar.yaml") -> Path:
    path = tmp_path / name
    path.write_text(content, encoding="utf-8")
    return path


_BASE_CALENDAR_YAML = """
exif_max_day_diff: 1
events:
  CWT74:
    aliases: ["cwt74", "cwt_74"]
    days:
      1: "2026-12-12"
      2: "2026-12-13"
  FF47:
    aliases: ["ff47"]
    days:
      1: "2026-08-21"
"""


# ---------------------------------------------------------------------------
# AC-14: Normal verification passing with ±1 day EXIF and non-event hashtags
# ---------------------------------------------------------------------------


def test_ac14_valid_event_exif_and_non_conflicting_hashtags(tmp_path: Path) -> None:
    """AC-14: Matching date, EXIF within ±1 day, #cwt74 and #EVA01/#A2 pass cleanly."""
    cal_path = _write_calendar(tmp_path, _BASE_CALENDAR_YAML)
    payload = _payload()
    caption = _caption(["#cosplay", "#cwt74", "#EVA01", "#A2"])
    exif = _exif(
        {
            "01.jpg": date(2026, 12, 12),
            "02.jpg": date(2026, 12, 13),
            "03.jpg": date(2026, 12, 12),
        }
    )

    report = verify_post(payload, caption, exif, calendar_path=cal_path)

    assert report.passed is True
    assert report.blocking_errors == []
    assert report.warnings == []
    assert report.checks == []


def test_ac14_accepts_own_alias_hashtag_and_real_repo_calendar() -> None:
    """AC-14: Event's own registered alias hashtag (#cwt_74) satisfies requirement."""
    calendar = load_events_calendar(DEFAULT_CALENDAR_PATH)
    assert calendar.exif_max_day_diff == 1
    assert calendar.find_event("CWT74") is not None
    assert calendar.find_event("cwt_74") is not None
    assert calendar.find_event("   ") is None

    payload = _payload(event_code="CWT74", day_num=2, day=13)
    caption = _caption(["#cosplay", "#CWT_74", "#EVA01"])
    exif = _exif({"01.jpg": date(2026, 12, 13)})

    report = verify_post(payload, caption, exif, calendar=calendar)

    assert report.passed is True
    assert report.blocking_errors == []
    assert report.warnings == []


def test_ac14_missing_exif_date_emits_warning_without_blocking() -> None:
    """FR-04: Missing EXIF DateTimeOriginal emits EXIF_DATE_MISSING warning and passes."""
    calendar = load_events_calendar(DEFAULT_CALENDAR_PATH)
    payload = _payload()
    caption = _caption(["#cosplay", "#cwt74"])
    exif = _exif({"01.jpg": date(2026, 12, 12), "02.png": None, "03.webp": None})

    report = verify_post(payload, caption, exif, calendar=calendar)

    assert report.passed is True
    assert report.blocking_errors == []
    assert [w.code for w in report.warnings] == ["EXIF_DATE_MISSING", "EXIF_DATE_MISSING"]
    assert all(w.severity == "warning" for w in report.warnings)


# ---------------------------------------------------------------------------
# AC-15: Date mismatch, undefined day_num, conflicting & missing event hashtag
# ---------------------------------------------------------------------------


def test_ac15_event_date_mismatch_blocks(tmp_path: Path) -> None:
    """AC-15: Wrong date for CWT74 Day1 returns EVENT_DATE_MISMATCH blocking error."""
    cal_path = _write_calendar(tmp_path, _BASE_CALENDAR_YAML)
    payload = _payload(event_code="CWT74", day_num=1, day=14)
    caption = _caption(["#cosplay", "#cwt74"])
    exif = _exif({"01.jpg": date(2026, 12, 14)})

    report = verify_post(payload, caption, exif, calendar_path=cal_path)

    assert report.passed is False
    assert [e.code for e in report.blocking_errors] == ["EVENT_DATE_MISMATCH"]
    assert report.blocking_errors[0].field == "date"


def test_ac15_undefined_day_num_blocks_with_event_date_mismatch(tmp_path: Path) -> None:
    """FR-04: Existing event with undefined day_num returns EVENT_DATE_MISMATCH."""
    cal_path = _write_calendar(tmp_path, _BASE_CALENDAR_YAML)
    payload = _payload(event_code="CWT74", day_num=3, day=14)
    caption = _caption(["#cosplay", "#cwt74"])
    exif = _exif({"01.jpg": date(2026, 12, 14)})

    report = verify_post(payload, caption, exif, calendar_path=cal_path)

    assert report.passed is False
    assert [e.code for e in report.blocking_errors] == ["EVENT_DATE_MISMATCH"]
    assert report.blocking_errors[0].field == "day_num"


def test_ac15_conflicting_other_event_hashtag_blocks(tmp_path: Path) -> None:
    """AC-15: Hashtag matching another registered event (#ff47) blocks."""
    cal_path = _write_calendar(tmp_path, _BASE_CALENDAR_YAML)
    payload = _payload(event_code="CWT74", day_num=1, day=12)
    caption = _caption(["#cosplay", "#cwt74", "#ff47", "#FF47"])
    exif = _exif({"01.jpg": date(2026, 12, 12)})

    report = verify_post(payload, caption, exif, calendar_path=cal_path)

    assert report.passed is False
    assert [e.code for e in report.blocking_errors] == ["CONFLICTING_EVENT_HASHTAG"]
    assert "FF47" in report.blocking_errors[0].message


def test_ac15_conflicting_other_event_alias_blocks(tmp_path: Path) -> None:
    """FR-04: Other event's registered alias also triggers CONFLICTING_EVENT_HASHTAG."""
    cal_path = _write_calendar(
        tmp_path,
        """
events:
  CWT74:
    aliases: ["cwt_74"]
    days:
      1: "2026-12-12"
  FF47:
    aliases: ["fancyfrontier47"]
    days:
      1: "2026-08-21"
""",
    )
    payload = _payload(event_code="CWT74", day_num=1, day=12)
    caption = _caption(["#cosplay", "#cwt74", "#fancyfrontier47"])
    exif = _exif({"01.jpg": date(2026, 12, 12)})

    report = verify_post(payload, caption, exif, calendar_path=cal_path)

    assert report.passed is False
    assert [e.code for e in report.blocking_errors] == ["CONFLICTING_EVENT_HASHTAG"]


def test_ac15_missing_event_hashtag_blocks(tmp_path: Path) -> None:
    """AC-15: Missing #cwt74 (and no own alias) returns MISSING_EVENT_HASHTAG."""
    cal_path = _write_calendar(tmp_path, _BASE_CALENDAR_YAML)
    payload = _payload(event_code="CWT74", day_num=1, day=12)
    caption = _caption(["#cosplay", "#EVA01"])
    exif = _exif({"01.jpg": date(2026, 12, 12)})

    report = verify_post(payload, caption, exif, calendar_path=cal_path)

    assert report.passed is False
    assert [e.code for e in report.blocking_errors] == ["MISSING_EVENT_HASHTAG"]


# ---------------------------------------------------------------------------
# AC-16 & EC-17: EXIF day diff exceeded with/without override reason
# ---------------------------------------------------------------------------


def test_ac16_ec17_exif_date_diff_exceeded_blocks_without_override(tmp_path: Path) -> None:
    """AC-16 / EC-17: Photo date 2 days off without exif_override_reason blocks."""
    cal_path = _write_calendar(tmp_path, _BASE_CALENDAR_YAML)
    payload = _payload(event_code="CWT74", day_num=1, day=12)
    caption = _caption(["#cosplay", "#cwt74"])
    exif = _exif({"01.jpg": date(2026, 12, 10), "02.jpg": date(2026, 12, 12)})

    report = verify_post(
        payload,
        caption,
        exif,
        options=ExecutionOptions(exif_override_reason=None),
        calendar_path=cal_path,
    )

    assert report.passed is False
    assert [e.code for e in report.blocking_errors] == ["EXIF_DATE_DIFF_EXCEEDED"]
    assert report.blocking_errors[0].field == "01.jpg"


@pytest.mark.parametrize(
    ("event_code", "day_num", "month_abbr", "day", "expected_date", "tag"),
    [
        ("CWT75", 1, "Feb.", 13, date(2027, 2, 13), "#cwt75"),
        ("FF48", 1, "Feb.", 19, date(2027, 2, 19), "#ff48"),
        ("CWTK52", 2, "Feb.", 21, date(2027, 2, 21), "#cwtk52"),
        ("CWTT37", 1, "Apr.", 10, date(2027, 4, 10), "#cwtt37"),
        ("PF46", 2, "May", 16, date(2027, 5, 16), "#pf46"),
        ("CWT76", 1, "Aug.", 14, date(2027, 8, 14), "#cwt76"),
    ],
)
def test_v062_2027_taiwan_events_calendar(
    event_code: str,
    day_num: int,
    month_abbr: str,
    day: int,
    expected_date: date,
    tag: str,
) -> None:
    """v0.6.2: Verify real 2027 Taiwan events exist in config/events_calendar.yaml."""
    cal_path = Path(__file__).resolve().parents[2] / "config" / "events_calendar.yaml"
    payload = _payload(
        year=2027,
        month_abbr=month_abbr,
        day=day,
        event_code=event_code,
        day_num=day_num,
    )
    caption = _caption(["#cosplay", tag])
    exif = _exif({"01.jpg": expected_date})
    report = verify_post(payload, caption, exif, calendar_path=cal_path)
    assert report.passed is True, f"{event_code} failed: {report.blocking_errors}"


def test_ac16_ec17_exif_date_diff_exceeded_downgrades_with_override(tmp_path: Path) -> None:
    """AC-16 / EC-17: Non-empty exif_override_reason downgrades error to warning."""
    cal_path = _write_calendar(tmp_path, _BASE_CALENDAR_YAML)
    payload = _payload(event_code="CWT74", day_num=1, day=12)
    caption = _caption(["#cosplay", "#cwt74"])
    exif = _exif({"01.jpg": date(2026, 12, 10)})

    report = verify_post(
        payload,
        caption,
        exif,
        options=ExecutionOptions(exif_override_reason="Camera clock wrong by 2 days"),
        calendar_path=cal_path,
    )

    assert report.passed is True
    assert report.blocking_errors == []
    assert [w.code for w in report.warnings] == ["EXIF_DATE_DIFF_EXCEEDED"]
    assert "Camera clock wrong by 2 days" in report.warnings[0].message


def test_ac16_ec17_respects_custom_exif_max_day_diff(tmp_path: Path) -> None:
    """EC-17: Top-level exif_max_day_diff in calendar overrides default ±1 day."""
    cal_path = _write_calendar(
        tmp_path,
        """
exif_max_day_diff: 3
events:
  CWT74:
    aliases: ["cwt74"]
    days:
      1: "2026-12-12"
""",
    )
    payload = _payload(event_code="CWT74", day_num=1, day=12)
    caption = _caption(["#cosplay", "#cwt74"])
    exif = _exif({"01.jpg": date(2026, 12, 9)})

    report = verify_post(payload, caption, exif, calendar_path=cal_path)

    assert report.passed is True
    assert report.blocking_errors == []


def test_ac16_ec17_default_exif_max_day_diff_when_omitted(tmp_path: Path) -> None:
    """EC-17: Calendar without exif_max_day_diff defaults to ±1 day."""
    cal_path = _write_calendar(
        tmp_path,
        """
events:
  CWT74:
    days:
      1: "2026-12-12"
""",
    )
    calendar = load_events_calendar(cal_path)
    assert calendar.exif_max_day_diff == 1


# ---------------------------------------------------------------------------
# EC-16: Unknown event code emits EVENT_NOT_IN_CALENDAR warning
# ---------------------------------------------------------------------------


def test_ec16_unknown_event_warns_without_blocking(tmp_path: Path) -> None:
    """EC-16: Event absent from calendar returns EVENT_NOT_IN_CALENDAR warning and passes."""
    cal_path = _write_calendar(tmp_path, _BASE_CALENDAR_YAML)
    payload = _payload(event_code="NEWCON99", day_num=1, day=12)
    caption = _caption(["#cosplay", "#newcon99"])
    exif = _exif({"01.jpg": date(2026, 12, 12)})

    report = verify_post(payload, caption, exif, calendar_path=cal_path)

    assert report.passed is True
    assert report.blocking_errors == []
    assert [w.code for w in report.warnings] == ["EVENT_NOT_IN_CALENDAR"]


# ---------------------------------------------------------------------------
# EC-18: Invalid calendar format errors
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "bad_yaml",
    [
        ":::invalid: [yaml",
        "- not-a-mapping",
        "exif_max_day_diff: true\nevents: {}\n",
        "exif_max_day_diff: -1\nevents: {}\n",
        "events: []\n",
        "events:\n  '':\n    days: {}\n",
        "events:\n  CWT74: not-a-dict\n",
        "events:\n  CWT74:\n    aliases: 'cwt74'\n    days: {}\n",
        "events:\n  CWT74:\n    aliases: ['']\n    days: {}\n",
        "events:\n  CWT74:\n    days: []\n",
        "events:\n  CWT74:\n    days:\n      true: '2026-12-12'\n",
        "events:\n  CWT74:\n    days:\n      0: '2026-12-12'\n",
        "events:\n  CWT74:\n    days:\n      day1: '2026-12-12'\n",
        "events:\n  CWT74:\n    days:\n      1: '2026-12-12'\n      '1': '2026-12-13'\n",
        "events:\n  CWT74:\n    days:\n      1: '2026/12/12'\n",
        "events:\n  CWT74:\n    days:\n      1: '2026-02-30'\n",
        "events:\n  CWT74:\n    days:\n      1: 2026-12-12T10:00:00\n",
        "events:\n  CWT74:\n    days:\n      1: 20261212\n",
    ],
)
def test_ec18_invalid_calendar_format(tmp_path: Path, bad_yaml: str) -> None:
    """EC-18: Corrupt or malformed calendar YAML yields INVALID_CALENDAR_FORMAT."""
    cal_path = _write_calendar(tmp_path, bad_yaml)

    with pytest.raises(DaruiValidationError) as exc_info:
        load_events_calendar(cal_path)
    assert exc_info.value.code == "INVALID_CALENDAR_FORMAT"

    report = verify_post(_payload(), _caption(), _exif({}), calendar_path=cal_path)
    assert report.passed is False
    assert [e.code for e in report.blocking_errors] == ["INVALID_CALENDAR_FORMAT"]


def test_ec18_unquoted_yaml_date_and_string_day_key_accepted(tmp_path: Path) -> None:
    """EC-18: PyYAML unquoted ISO date and digit-string day key are valid."""
    cal_path = _write_calendar(
        tmp_path,
        """
events:
  CWT74:
    days:
      "1": 2026-12-12
""",
    )
    calendar = load_events_calendar(cal_path)
    assert calendar.events["CWT74"].days[1] == date(2026, 12, 12)


def test_ec18_invalid_utf8_and_generic_os_error(tmp_path: Path) -> None:
    """EC-18: Invalid UTF-8 bytes and non-permission OSError yield INVALID_CALENDAR_FORMAT."""
    bad_bytes = tmp_path / "bad_utf8.yaml"
    bad_bytes.write_bytes(b"\xff\xfe\x00\x01")
    with pytest.raises(DaruiValidationError) as exc_info:
        load_events_calendar(bad_bytes)
    assert exc_info.value.code == "INVALID_CALENDAR_FORMAT"

    with patch.object(Path, "read_text", side_effect=OSError(errno.EIO, "io error")):
        with pytest.raises(DaruiValidationError) as io_exc:
            load_events_calendar(bad_bytes)
    assert io_exc.value.code == "INVALID_CALENDAR_FORMAT"


# ---------------------------------------------------------------------------
# EC-20 & EC-21: Missing calendar file and permission denied
# ---------------------------------------------------------------------------


def test_ec20_calendar_file_missing(tmp_path: Path) -> None:
    """EC-20: Missing calendar file reports CALENDAR_FILE_MISSING."""
    missing = tmp_path / "does_not_exist.yaml"

    with pytest.raises(DaruiValidationError) as exc_info:
        load_events_calendar(missing)
    assert exc_info.value.code == "CALENDAR_FILE_MISSING"

    report = verify_post(_payload(), _caption(), _exif({}), calendar_path=missing)
    assert report.passed is False
    assert [e.code for e in report.blocking_errors] == ["CALENDAR_FILE_MISSING"]


async def test_ec20_verify_post_async_calendar_file_missing(tmp_path: Path) -> None:
    """EC-20: Async verifier reports CALENDAR_FILE_MISSING when calendar is absent."""
    missing = tmp_path / "missing.yaml"
    report = await verify_post_async(_payload(), _caption(), _exif({}), calendar_path=missing)
    assert report.passed is False
    assert [e.code for e in report.blocking_errors] == ["CALENDAR_FILE_MISSING"]


def test_ec21_calendar_permission_denied(tmp_path: Path) -> None:
    """EC-21: Unreadable calendar file reports CALENDAR_PERMISSION_DENIED."""
    cal_path = _write_calendar(tmp_path, _BASE_CALENDAR_YAML)

    with patch.object(Path, "read_text", side_effect=PermissionError("denied")):
        with pytest.raises(DaruiValidationError) as exc_info:
            load_events_calendar(cal_path)
    assert exc_info.value.code == "CALENDAR_PERMISSION_DENIED"

    with patch.object(Path, "read_text", side_effect=OSError(errno.EACCES, "denied")):
        report = verify_post(_payload(), _caption(), _exif({}), calendar_path=cal_path)
    assert report.passed is False
    assert [e.code for e in report.blocking_errors] == ["CALENDAR_PERMISSION_DENIED"]


# ---------------------------------------------------------------------------
# EC-19 & FR-04: Injectable handle_verifier (sync & async, timeout, retry)
# ---------------------------------------------------------------------------


def test_ec19_handle_verifier_sync_exists_and_dedup() -> None:
    """FR-04: Sync handle_verifier checks deduplicated handles and passes when all exist."""
    calendar = EventCalendar(
        events={"CWT74": EventEntry("CWT74", ("cwt74",), {1: date(2026, 12, 12)})}
    )
    payload = _payload(
        coser_handle="demo_coser",
        collaborator="collab_user",
        photo_tag_handles=["demo_coser", "tag_user"],
        mentions=["DEMO_COSER", "mention_user"],
    )
    seen: list[str] = []

    def verifier(handle: str) -> Any:
        seen.append(handle)
        return "exists"

    report = verify_post(
        payload,
        _caption(["#cosplay", "#cwt74"]),
        _exif({"01.jpg": date(2026, 12, 12)}),
        calendar=calendar,
        handle_verifier=verifier,
    )

    assert report.passed is True
    assert report.blocking_errors == []
    assert report.warnings == []
    assert seen == ["demo_coser", "collab_user", "tag_user", "mention_user"]


def test_ec19_handle_verifier_sync_not_found_blocks_without_retry() -> None:
    """FR-04: not_found immediately emits HANDLE_NOT_FOUND without retrying."""
    calendar = EventCalendar(
        events={"CWT74": EventEntry("CWT74", ("cwt74",), {1: date(2026, 12, 12)})}
    )
    calls: list[str] = []

    def verifier(handle: str) -> Any:
        calls.append(handle)
        return "not_found"

    report = verify_post(
        _payload(coser_handle="ghost_coser"),
        _caption(["#cosplay", "#cwt74"]),
        _exif({"01.jpg": date(2026, 12, 12)}),
        calendar=calendar,
        handle_verifier=verifier,
        handle_retry_delay_sec=0.0,
    )

    assert report.passed is False
    assert calls == ["ghost_coser"]
    assert [e.code for e in report.blocking_errors] == ["HANDLE_NOT_FOUND"]
    assert report.blocking_errors[0].field == "coser_handle"


def test_ec19_handle_verifier_sync_retries_once_then_warns() -> None:
    """EC-19: Error/timeout retries once after delay, then degrades to handle_verify_skipped."""
    calendar = EventCalendar(
        events={"CWT74": EventEntry("CWT74", ("cwt74",), {1: date(2026, 12, 12)})}
    )
    calls: list[str] = []

    def slow_verifier(handle: str) -> Any:
        calls.append(handle)
        time.sleep(0.2)
        return "exists"

    report = verify_post(
        _payload(),
        _caption(["#cosplay", "#cwt74"]),
        _exif({"01.jpg": date(2026, 12, 12)}),
        calendar=calendar,
        handle_verifier=slow_verifier,
        handle_timeout_sec=0.05,
        handle_retry_delay_sec=0.01,
        handle_max_retries=1,
    )

    assert report.passed is True
    assert report.blocking_errors == []
    assert len(calls) == 2
    assert [w.code for w in report.warnings] == ["handle_verify_skipped"]


def test_ec19_handle_verifier_sync_error_then_recovers_and_unexpected_status() -> None:
    """EC-19: Transient error recovers on retry; unexpected status degrades after retry."""
    calendar = EventCalendar(
        events={"CWT74": EventEntry("CWT74", ("cwt74",), {1: date(2026, 12, 12)})}
    )
    outcomes = iter(["error", "exists"])

    report_ok = verify_post(
        _payload(),
        _caption(["#cosplay", "#cwt74"]),
        _exif({"01.jpg": date(2026, 12, 12)}),
        calendar=calendar,
        handle_verifier=lambda _h: next(outcomes),  # type: ignore[arg-type]
        handle_retry_delay_sec=0.0,
    )
    assert report_ok.passed is True
    assert report_ok.warnings == []

    report_skip = verify_post(
        _payload(),
        _caption(["#cosplay", "#cwt74"]),
        _exif({"01.jpg": date(2026, 12, 12)}),
        calendar=calendar,
        handle_verifier=lambda _h: "weird",  # type: ignore[arg-type,return-value]
        handle_retry_delay_sec=0.0,
    )
    assert report_skip.passed is True
    assert [w.code for w in report_skip.warnings] == ["handle_verify_skipped"]

    report_err = verify_post(
        _payload(),
        _caption(["#cosplay", "#cwt74"]),
        _exif({"01.jpg": date(2026, 12, 12)}),
        calendar=calendar,
        handle_verifier=lambda _h: "error",
        handle_retry_delay_sec=0.0,
    )
    assert report_err.passed is True
    assert [w.code for w in report_err.warnings] == ["handle_verify_skipped"]


async def test_ec19_handle_verifier_async_timeout_retry_and_not_found() -> None:
    """EC-19: Async verifier supports async/sync callables, timeout, retry, and not_found."""
    calendar = EventCalendar(
        events={"CWT74": EventEntry("CWT74", ("cwt74",), {1: date(2026, 12, 12)})}
    )
    calls: list[str] = []

    async def timeout_verifier(handle: str) -> Any:
        calls.append(handle)
        await asyncio.sleep(0.2)
        return "exists"

    report_timeout = await verify_post_async(
        _payload(),
        _caption(["#cosplay", "#cwt74"]),
        _exif({"01.jpg": date(2026, 12, 12)}),
        calendar=calendar,
        handle_verifier=timeout_verifier,
        handle_timeout_sec=0.03,
        handle_retry_delay_sec=0.01,
    )
    assert report_timeout.passed is True
    assert len(calls) == 2
    assert [w.code for w in report_timeout.warnings] == ["handle_verify_skipped"]

    report_nf = await verify_post_async(
        _payload(mentions=["missing_friend"]),
        _caption(["#cosplay", "#cwt74"]),
        _exif({"01.jpg": date(2026, 12, 12)}),
        calendar=calendar,
        handle_verifier=lambda h: "not_found" if h == "missing_friend" else "exists",
        handle_retry_delay_sec=0.0,
    )
    assert report_nf.passed is False
    assert [e.code for e in report_nf.blocking_errors] == ["HANDLE_NOT_FOUND"]
    assert report_nf.blocking_errors[0].field == "handle:missing_friend"


async def test_ec19_handle_verifier_async_error_status_and_unexpected() -> None:
    """EC-19: Async verifier retries on error/unexpected status and emits warning."""
    calendar = EventCalendar(
        events={"CWT74": EventEntry("CWT74", ("cwt74",), {1: date(2026, 12, 12)})}
    )
    attempts = 0

    async def flaky_verifier(_handle: str) -> Any:
        nonlocal attempts
        attempts += 1
        return "error" if attempts == 1 else "exists"

    ok_report = await verify_post_async(
        _payload(),
        _caption(["#cosplay", "#cwt74"]),
        _exif({"01.jpg": date(2026, 12, 12)}),
        calendar=calendar,
        handle_verifier=flaky_verifier,
        handle_retry_delay_sec=0.0,
    )
    assert ok_report.passed is True
    assert ok_report.warnings == []
    assert attempts == 2

    async def bad_status(_handle: str) -> Any:
        return "unknown"

    skip_report = await verify_post_async(
        _payload(),
        _caption(["#cosplay", "#cwt74"]),
        _exif({"01.jpg": date(2026, 12, 12)}),
        calendar=calendar,
        handle_verifier=bad_status,
        handle_retry_delay_sec=0.0,
    )
    assert skip_report.passed is True
    assert [w.code for w in skip_report.warnings] == ["handle_verify_skipped"]


async def test_ec19_handle_verifier_async_propagates_cancelled_error() -> None:
    """EC-19: Async verifier never swallows asyncio.CancelledError."""
    calendar = EventCalendar(
        events={"CWT74": EventEntry("CWT74", ("cwt74",), {1: date(2026, 12, 12)})}
    )

    async def cancel_verifier(_handle: str) -> Any:
        raise asyncio.CancelledError()

    with pytest.raises(asyncio.CancelledError):
        await verify_post_async(
            _payload(),
            _caption(["#cosplay", "#cwt74"]),
            _exif({"01.jpg": date(2026, 12, 12)}),
            calendar=calendar,
            handle_verifier=cancel_verifier,
        )
