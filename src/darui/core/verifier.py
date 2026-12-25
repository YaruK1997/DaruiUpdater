"""Event calendar cross-checker and pre-stage post verifier (FR-04, §4.6, §4.7, EC-16..EC-21)."""

from __future__ import annotations

import asyncio
import errno
import inspect
import re
import time
from collections.abc import Awaitable, Callable
from concurrent.futures import ThreadPoolExecutor, TimeoutError as FutureTimeoutError
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any, Literal

import yaml

from darui.core.exif_reader import ExifSummary
from darui.core.schemas import (
    MONTH_ABBR_TO_NUM,
    DaruiValidationError,
    ExecutionOptions,
    PostPayload,
    build_single_error_envelope,
)
from darui.core.templates import RenderedCaption

DEFAULT_CALENDAR_PATH = Path(__file__).resolve().parents[3] / "config" / "events_calendar.yaml"

DEFAULT_EXIF_MAX_DAY_DIFF = 1
DEFAULT_HANDLE_TIMEOUT_SEC = 5.0
DEFAULT_HANDLE_RETRY_DELAY_SEC = 1.0
DEFAULT_HANDLE_MAX_RETRIES = 1

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_DIGITS_RE = re.compile(r"^\d+$")
_VALID_HANDLE_STATUSES = frozenset({"exists", "not_found", "error"})

HandleVerifyStatus = Literal["exists", "not_found", "error"]
SyncHandleVerifier = Callable[[str], HandleVerifyStatus]
HandleVerifier = Callable[[str], HandleVerifyStatus | Awaitable[HandleVerifyStatus]]


@dataclass(frozen=True, slots=True)
class VerificationIssue:
    """Single verification error or warning entry (§4.7)."""

    code: str
    field: str | None
    message: str
    severity: Literal["error", "warning"]


VerificationCheck = VerificationIssue


@dataclass(frozen=True, slots=True)
class VerificationReport:
    """Structured pre-stage verification report (§4.7)."""

    passed: bool
    checks: list[VerificationCheck]
    blocking_errors: list[VerificationIssue]
    warnings: list[VerificationIssue]


@dataclass(frozen=True, slots=True)
class EventEntry:
    """Single event entry loaded from ``config/events_calendar.yaml`` (§4.6)."""

    code: str
    aliases: tuple[str, ...]
    days: dict[int, date]

    @property
    def identifiers(self) -> frozenset[str]:
        """Return casefolded event code and all registered aliases."""
        return frozenset({self.code.casefold(), *(a.casefold() for a in self.aliases)})


@dataclass(frozen=True, slots=True)
class EventCalendar:
    """Validated event calendar configuration (§4.6)."""

    events: dict[str, EventEntry]
    exif_max_day_diff: int = DEFAULT_EXIF_MAX_DAY_DIFF

    def find_event(self, event_code: str) -> EventEntry | None:
        """Look up an event by code or alias (case-insensitive)."""
        needle = event_code.strip().casefold()
        if not needle:
            return None
        for entry in self.events.values():
            if needle in entry.identifiers:
                return entry
        return None


def _raise_calendar_error(code: str, field: str | None, message: str) -> None:
    raise DaruiValidationError(
        build_single_error_envelope(
            code=code,
            field=field,
            message=message,
        )
    )


def _parse_calendar_date(raw: Any, *, field: str) -> date:
    if isinstance(raw, datetime):
        _raise_calendar_error(
            "INVALID_CALENDAR_FORMAT",
            field,
            f"日曆日期 {raw!r} 須為 YYYY-MM-DD 格式，不可包含時間",
        )
    if isinstance(raw, date):
        return raw
    if isinstance(raw, str):
        cleaned = raw.strip()
        if not _ISO_DATE_RE.match(cleaned):
            _raise_calendar_error(
                "INVALID_CALENDAR_FORMAT",
                field,
                f"日曆日期格式錯誤：{raw!r}（預期 YYYY-MM-DD）",
            )
        try:
            return date.fromisoformat(cleaned)
        except ValueError as exc:
            _raise_calendar_error(
                "INVALID_CALENDAR_FORMAT",
                field,
                f"無效的日曆日期：{raw!r} ({exc})",
            )
    _raise_calendar_error(
        "INVALID_CALENDAR_FORMAT",
        field,
        f"日曆日期型別無效：{type(raw).__name__}",
    )
    raise AssertionError("unreachable")  # pragma: no cover


def _parse_day_num(raw_key: Any, *, field: str) -> int:
    if isinstance(raw_key, bool):
        _raise_calendar_error(
            "INVALID_CALENDAR_FORMAT",
            field,
            f"日曆天數鍵不可為布林值：{raw_key!r}",
        )
    if isinstance(raw_key, int):
        day_num = raw_key
    elif isinstance(raw_key, str) and _DIGITS_RE.match(raw_key.strip()):
        day_num = int(raw_key.strip())
    else:
        _raise_calendar_error(
            "INVALID_CALENDAR_FORMAT",
            field,
            f"日曆天數鍵須為正整數：{raw_key!r}",
        )
    if day_num < 1:
        _raise_calendar_error(
            "INVALID_CALENDAR_FORMAT",
            field,
            f"日曆天數鍵須 >= 1，收到 {day_num}",
        )
    return day_num


def _parse_event_entry(raw_code: Any, raw_entry: Any) -> EventEntry:
    if not isinstance(raw_code, str) or not raw_code.strip():
        _raise_calendar_error(
            "INVALID_CALENDAR_FORMAT",
            "events",
            f"場次代碼須為非空字串：{raw_code!r}",
        )
    code = raw_code.strip()
    if not isinstance(raw_entry, dict):
        _raise_calendar_error(
            "INVALID_CALENDAR_FORMAT",
            f"events.{code}",
            f"場次 {code!r} 設定須為 YAML mapping",
        )

    raw_aliases = raw_entry.get("aliases")
    if raw_aliases is None:
        aliases: tuple[str, ...] = ()
    elif isinstance(raw_aliases, list):
        parsed_aliases: list[str] = []
        for idx, item in enumerate(raw_aliases):
            if not isinstance(item, str) or not item.strip().lstrip("#"):
                _raise_calendar_error(
                    "INVALID_CALENDAR_FORMAT",
                    f"events.{code}.aliases.{idx}",
                    f"場次 {code!r} 別名須為非空字串：{item!r}",
                )
            parsed_aliases.append(item.strip().lstrip("#").casefold())
        aliases = tuple(parsed_aliases)
    else:
        _raise_calendar_error(
            "INVALID_CALENDAR_FORMAT",
            f"events.{code}.aliases",
            f"場次 {code!r} aliases 須為字串陣列",
        )

    raw_days = raw_entry.get("days")
    if not isinstance(raw_days, dict):
        _raise_calendar_error(
            "INVALID_CALENDAR_FORMAT",
            f"events.{code}.days",
            f"場次 {code!r} 缺少有效的 days mapping",
        )

    days: dict[int, date] = {}
    for raw_key, raw_date in raw_days.items():
        day_num = _parse_day_num(raw_key, field=f"events.{code}.days.{raw_key}")
        if day_num in days:
            _raise_calendar_error(
                "INVALID_CALENDAR_FORMAT",
                f"events.{code}.days.{day_num}",
                f"場次 {code!r} 重複定義 Day {day_num}",
            )
        days[day_num] = _parse_calendar_date(
            raw_date,
            field=f"events.{code}.days.{day_num}",
        )

    return EventEntry(code=code, aliases=aliases, days=days)


def load_events_calendar(path: Path | str = DEFAULT_CALENDAR_PATH) -> EventCalendar:
    """Load and validate ``events_calendar.yaml`` (EC-18, EC-20, EC-21)."""
    cal_path = Path(path).expanduser()
    try:
        raw_text = cal_path.read_text(encoding="utf-8")
    except PermissionError as exc:
        _raise_calendar_error(
            "CALENDAR_PERMISSION_DENIED",
            "calendar_path",
            f"場次日曆檔無讀取權限：{cal_path} ({exc})",
        )
    except (FileNotFoundError, IsADirectoryError):
        _raise_calendar_error(
            "CALENDAR_FILE_MISSING",
            "calendar_path",
            f"找不到場次日曆檔：{cal_path}",
        )
    except OSError as exc:
        if exc.errno in (errno.EACCES, errno.EPERM):
            _raise_calendar_error(
                "CALENDAR_PERMISSION_DENIED",
                "calendar_path",
                f"場次日曆檔無讀取權限：{cal_path} ({exc})",
            )
        _raise_calendar_error(
            "INVALID_CALENDAR_FORMAT",
            "calendar_path",
            f"無法讀取場次日曆檔：{cal_path} ({exc})",
        )
    except UnicodeDecodeError as exc:
        _raise_calendar_error(
            "INVALID_CALENDAR_FORMAT",
            "calendar_path",
            f"場次日曆檔編碼無效：{cal_path} ({exc})",
        )

    try:
        data = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        _raise_calendar_error(
            "INVALID_CALENDAR_FORMAT",
            "calendar_path",
            f"場次日曆 YAML 解析失敗 ({cal_path}): {exc}",
        )

    if not isinstance(data, dict):
        _raise_calendar_error(
            "INVALID_CALENDAR_FORMAT",
            "calendar_path",
            f"場次日曆根節點須為 YAML mapping，收到 {type(data).__name__}",
        )

    if "exif_max_day_diff" in data:
        raw_diff = data["exif_max_day_diff"]
        if isinstance(raw_diff, bool) or not isinstance(raw_diff, int) or raw_diff < 0:
            _raise_calendar_error(
                "INVALID_CALENDAR_FORMAT",
                "exif_max_day_diff",
                f"exif_max_day_diff 須為非負整數，收到 {raw_diff!r}",
            )
        exif_max_day_diff = raw_diff
    else:
        exif_max_day_diff = DEFAULT_EXIF_MAX_DAY_DIFF

    raw_events = data.get("events")
    if not isinstance(raw_events, dict):
        _raise_calendar_error(
            "INVALID_CALENDAR_FORMAT",
            "events",
            "場次日曆須包含 'events' mapping",
        )

    events: dict[str, EventEntry] = {}
    for raw_code, raw_entry in raw_events.items():
        entry = _parse_event_entry(raw_code, raw_entry)
        events[entry.code] = entry

    return EventCalendar(events=events, exif_max_day_diff=exif_max_day_diff)


def _payload_date(payload: PostPayload) -> date:
    return date(payload.year, MONTH_ABBR_TO_NUM[payload.month_abbr], payload.day)


def _collect_handles_to_verify(payload: PostPayload) -> list[str]:
    candidates: list[str] = [payload.coser_handle]
    if payload.collaborator:
        candidates.append(payload.collaborator)
    candidates.extend(payload.photo_tag_handles)
    candidates.extend(payload.mentions)

    deduped: list[str] = []
    seen: set[str] = set()
    for raw in candidates:
        clean = raw.strip().lstrip("@").strip()
        if not clean:
            continue
        key = clean.casefold()
        if key not in seen:
            seen.add(key)
            deduped.append(clean)
    return deduped


def verify_calendar_and_hashtags(
    payload: PostPayload,
    caption: RenderedCaption,
    calendar: EventCalendar,
) -> list[VerificationIssue]:
    """Cross-check event code/day/date and event hashtags against ``calendar`` (FR-04)."""
    issues: list[VerificationIssue] = []
    target_date = _payload_date(payload)
    code_clean = payload.event_code.strip()
    matched_entry = calendar.find_event(code_clean)

    if matched_entry is None:
        issues.append(
            VerificationIssue(
                code="EVENT_NOT_IN_CALENDAR",
                field="event_code",
                message=(
                    f"場次代碼 {code_clean!r} 未登錄於 events_calendar.yaml，請人工確認場次日期"
                ),
                severity="warning",
            )
        )
    else:
        expected_date = matched_entry.days.get(payload.day_num)
        if expected_date is None:
            issues.append(
                VerificationIssue(
                    code="EVENT_DATE_MISMATCH",
                    field="day_num",
                    message=(
                        f"場次 {matched_entry.code} 未於日曆定義 Day{payload.day_num}"
                    ),
                    severity="error",
                )
            )
        elif expected_date != target_date:
            issues.append(
                VerificationIssue(
                    code="EVENT_DATE_MISMATCH",
                    field="date",
                    message=(
                        f"場次日期不符：{matched_entry.code} Day{payload.day_num} "
                        f"應為 {expected_date.isoformat()}，實際輸入 {target_date.isoformat()}"
                    ),
                    severity="error",
                )
            )

    own_identifiers: set[str] = {code_clean.casefold()}
    if matched_entry is not None:
        own_identifiers.update(matched_entry.identifiers)

    normalized_tags = caption.normalized_hashtags
    bare_tags = [tag.strip().lstrip("#").casefold() for tag in normalized_tags]

    if not any(bare in own_identifiers for bare in bare_tags):
        expected_tag = f"#{code_clean.lower()}"
        issues.append(
            VerificationIssue(
                code="MISSING_EVENT_HASHTAG",
                field="hashtags",
                message=f"文案 Hashtag 缺少場次標籤 {expected_tag}",
                severity="error",
            )
        )

    other_event_index: dict[str, str] = {}
    for entry in calendar.events.values():
        if matched_entry is not None and entry.code == matched_entry.code:
            continue
        for ident in entry.identifiers:
            if ident not in own_identifiers:
                other_event_index[ident] = entry.code

    seen_conflicts: set[str] = set()
    for tag, bare in zip(normalized_tags, bare_tags, strict=True):
        conflict_code = other_event_index.get(bare)
        if conflict_code is not None and bare not in seen_conflicts:
            seen_conflicts.add(bare)
            issues.append(
                VerificationIssue(
                    code="CONFLICTING_EVENT_HASHTAG",
                    field="hashtags",
                    message=(
                        f"Hashtag {tag!r} 與已登錄之其他場次 {conflict_code} 衝突"
                    ),
                    severity="error",
                )
            )

    return issues


def verify_exif_dates(
    payload: PostPayload,
    exif_summary: ExifSummary,
    *,
    options: ExecutionOptions | None = None,
    max_day_diff: int = DEFAULT_EXIF_MAX_DAY_DIFF,
) -> list[VerificationIssue]:
    """Compare non-None per-file EXIF capture dates against the payload date (FR-04, EC-17)."""
    issues: list[VerificationIssue] = []
    target_date = _payload_date(payload)
    override_reason = (
        options.exif_override_reason.strip()
        if options is not None and options.exif_override_reason
        else ""
    )

    for filename, photo_date in exif_summary.per_file_dates.items():
        if photo_date is None:
            issues.append(
                VerificationIssue(
                    code="EXIF_DATE_MISSING",
                    field=filename,
                    message=f"圖片 {filename} 缺少 EXIF DateTimeOriginal，已略過日期差核對",
                    severity="warning",
                )
            )
            continue

        day_diff = abs((photo_date - target_date).days)
        if day_diff > max_day_diff:
            if override_reason:
                issues.append(
                    VerificationIssue(
                        code="EXIF_DATE_DIFF_EXCEEDED",
                        field=filename,
                        message=(
                            f"圖片 {filename} EXIF 拍攝日 {photo_date.isoformat()} 與場次日 "
                            f"{target_date.isoformat()} 相差 {day_diff} 天（上限 {max_day_diff} 天），"
                            f"已依覆寫理由降級為警告：{override_reason}"
                        ),
                        severity="warning",
                    )
                )
            else:
                issues.append(
                    VerificationIssue(
                        code="EXIF_DATE_DIFF_EXCEEDED",
                        field=filename,
                        message=(
                            f"圖片 {filename} EXIF 拍攝日 {photo_date.isoformat()} 與場次日 "
                            f"{target_date.isoformat()} 相差 {day_diff} 天（上限 {max_day_diff} 天）"
                        ),
                        severity="error",
                    )
                )

    return issues


def _call_with_timeout_sync(
    verifier: SyncHandleVerifier,
    handle: str,
    timeout_sec: float,
) -> HandleVerifyStatus:
    executor = ThreadPoolExecutor(max_workers=1)
    future = executor.submit(verifier, handle)
    try:
        return future.result(timeout=timeout_sec)
    except FutureTimeoutError as exc:
        future.cancel()
        raise TimeoutError(
            f"Handle verification timed out after {timeout_sec}s for @{handle}"
        ) from exc
    finally:
        executor.shutdown(wait=False, cancel_futures=True)


def _handle_issue_for_not_found(handle: str, coser_handle: str) -> VerificationIssue:
    field = "coser_handle" if handle.casefold() == coser_handle.casefold() else f"handle:{handle}"
    return VerificationIssue(
        code="HANDLE_NOT_FOUND",
        field=field,
        message=f"找不到 Instagram 帳號 @{handle}",
        severity="error",
    )


def _handle_issue_for_skipped(handle: str, detail: str) -> VerificationIssue:
    return VerificationIssue(
        code="handle_verify_skipped",
        field=f"handle:{handle}",
        message=f"帳號 @{handle} 線上驗證失敗，已降級略過：{detail}",
        severity="warning",
    )


def verify_handles_sync(
    payload: PostPayload,
    handle_verifier: SyncHandleVerifier,
    *,
    timeout_sec: float = DEFAULT_HANDLE_TIMEOUT_SEC,
    retry_delay_sec: float = DEFAULT_HANDLE_RETRY_DELAY_SEC,
    max_retries: int = DEFAULT_HANDLE_MAX_RETRIES,
) -> list[VerificationIssue]:
    """Verify payload IG handles synchronously with timeout and retry (FR-04, EC-19)."""
    issues: list[VerificationIssue] = []
    for handle in _collect_handles_to_verify(payload):
        last_detail = "unknown error"
        for attempt in range(max_retries + 1):
            try:
                status = _call_with_timeout_sync(handle_verifier, handle, timeout_sec)
            except Exception as exc:
                last_detail = f"{type(exc).__name__}: {exc}"
            else:
                if status == "exists":
                    break
                if status == "not_found":
                    issues.append(_handle_issue_for_not_found(handle, payload.coser_handle))
                    break
                if status in _VALID_HANDLE_STATUSES:
                    last_detail = f"verifier returned {status!r}"
                else:
                    last_detail = f"unexpected verifier status {status!r}"

            if attempt < max_retries:
                if retry_delay_sec > 0:
                    time.sleep(retry_delay_sec)
            else:
                issues.append(_handle_issue_for_skipped(handle, last_detail))
    return issues


async def _invoke_verifier_async(
    verifier: HandleVerifier,
    handle: str,
) -> HandleVerifyStatus:
    result = verifier(handle)
    if inspect.isawaitable(result):
        return await result
    return result


async def verify_handles_async(
    payload: PostPayload,
    handle_verifier: HandleVerifier,
    *,
    timeout_sec: float = DEFAULT_HANDLE_TIMEOUT_SEC,
    retry_delay_sec: float = DEFAULT_HANDLE_RETRY_DELAY_SEC,
    max_retries: int = DEFAULT_HANDLE_MAX_RETRIES,
) -> list[VerificationIssue]:
    """Verify payload IG handles asynchronously with timeout and retry (FR-04, EC-19)."""
    issues: list[VerificationIssue] = []
    for handle in _collect_handles_to_verify(payload):
        last_detail = "unknown error"
        for attempt in range(max_retries + 1):
            try:
                status = await asyncio.wait_for(
                    _invoke_verifier_async(handle_verifier, handle),
                    timeout=timeout_sec,
                )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                last_detail = f"{type(exc).__name__}: {exc}"
            else:
                if status == "exists":
                    break
                if status == "not_found":
                    issues.append(_handle_issue_for_not_found(handle, payload.coser_handle))
                    break
                if status in _VALID_HANDLE_STATUSES:
                    last_detail = f"verifier returned {status!r}"
                else:
                    last_detail = f"unexpected verifier status {status!r}"

            if attempt < max_retries:
                if retry_delay_sec > 0:
                    await asyncio.sleep(retry_delay_sec)
            else:
                issues.append(_handle_issue_for_skipped(handle, last_detail))
    return issues


def _build_report(issues: list[VerificationIssue]) -> VerificationReport:
    blocking_errors = [item for item in issues if item.severity == "error"]
    warnings = [item for item in issues if item.severity == "warning"]
    return VerificationReport(
        passed=not blocking_errors,
        checks=list(issues),
        blocking_errors=blocking_errors,
        warnings=warnings,
    )


def _calendar_error_to_report(exc: DaruiValidationError) -> VerificationReport:
    issues = [
        VerificationIssue(
            code=err.code,
            field=err.field,
            message=err.message,
            severity="error",
        )
        for err in exc.envelope.errors
    ]
    return _build_report(issues)


def verify_post(
    payload: PostPayload,
    caption: RenderedCaption,
    exif_summary: ExifSummary,
    *,
    options: ExecutionOptions | None = None,
    calendar_path: Path | str = DEFAULT_CALENDAR_PATH,
    calendar: EventCalendar | None = None,
    handle_verifier: SyncHandleVerifier | None = None,
    handle_timeout_sec: float = DEFAULT_HANDLE_TIMEOUT_SEC,
    handle_retry_delay_sec: float = DEFAULT_HANDLE_RETRY_DELAY_SEC,
    handle_max_retries: int = DEFAULT_HANDLE_MAX_RETRIES,
) -> VerificationReport:
    """Run calendar, hashtag, EXIF date, and optional handle verification (FR-04)."""
    if calendar is None:
        try:
            loaded_calendar = load_events_calendar(calendar_path)
        except DaruiValidationError as exc:
            return _calendar_error_to_report(exc)
    else:
        loaded_calendar = calendar

    issues: list[VerificationIssue] = []
    issues.extend(verify_calendar_and_hashtags(payload, caption, loaded_calendar))
    issues.extend(
        verify_exif_dates(
            payload,
            exif_summary,
            options=options,
            max_day_diff=loaded_calendar.exif_max_day_diff,
        )
    )
    if handle_verifier is not None:
        issues.extend(
            verify_handles_sync(
                payload,
                handle_verifier,
                timeout_sec=handle_timeout_sec,
                retry_delay_sec=handle_retry_delay_sec,
                max_retries=handle_max_retries,
            )
        )
    return _build_report(issues)


async def verify_post_async(
    payload: PostPayload,
    caption: RenderedCaption,
    exif_summary: ExifSummary,
    *,
    options: ExecutionOptions | None = None,
    calendar_path: Path | str = DEFAULT_CALENDAR_PATH,
    calendar: EventCalendar | None = None,
    handle_verifier: HandleVerifier | None = None,
    handle_timeout_sec: float = DEFAULT_HANDLE_TIMEOUT_SEC,
    handle_retry_delay_sec: float = DEFAULT_HANDLE_RETRY_DELAY_SEC,
    handle_max_retries: int = DEFAULT_HANDLE_MAX_RETRIES,
) -> VerificationReport:
    """Async variant of ``verify_post`` supporting sync or async ``handle_verifier`` (FR-04)."""
    if calendar is None:
        try:
            loaded_calendar = load_events_calendar(calendar_path)
        except DaruiValidationError as exc:
            return _calendar_error_to_report(exc)
    else:
        loaded_calendar = calendar

    issues: list[VerificationIssue] = []
    issues.extend(verify_calendar_and_hashtags(payload, caption, loaded_calendar))
    issues.extend(
        verify_exif_dates(
            payload,
            exif_summary,
            options=options,
            max_day_diff=loaded_calendar.exif_max_day_diff,
        )
    )
    if handle_verifier is not None:
        issues.extend(
            await verify_handles_async(
                payload,
                handle_verifier,
                timeout_sec=handle_timeout_sec,
                retry_delay_sec=handle_retry_delay_sec,
                max_retries=handle_max_retries,
            )
        )
    return _build_report(issues)
