"""Two-phase human approval and headless browser execution router (FR-07, FR-08, §4.7)."""

from __future__ import annotations

import datetime as dt
import json
import logging
import math
import secrets
import shutil
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from darui.core.guards import redact_secrets
from darui.core.media_prep import prepare_media
from darui.core.schemas import DaruiError, ExecutionOptions, PostPayload
from darui.core.templates import DEFAULT_TEMPLATES_DIR, render_caption
from darui.execution.browser_adapter import BrowserPublishResult, InstagramBrowserAdapter
from darui.storage.approvals import (
    TOKEN_TTL_SECONDS,
    compute_payload_sha256,
    consume_approval_token_in_tx,
    issue_approval_token_in_tx,
)
from darui.storage.db import DEFAULT_DB_PATH, connect_db, format_utc, init_db, parse_utc, transaction
from darui.storage.history import has_published, record_publish

logger = logging.getLogger(__name__)

PublishStatus = Literal[
    "SCHEDULED",
    "SCHEDULED_ON_IG",
    "DRY_RUN_DONE",
    "PUBLISHED",
    "FAILED",
    "FAILED_MEDIA_MISSING",
    "PAUSED_AUTH_REQUIRED",
]

DEFAULT_RUNTIME_ROOT = Path(".runtime")
DEFAULT_MAX_RETRIES = 3
LEASE_DURATION_SECONDS = 600
RETRY_BACKOFF_SECONDS: tuple[int, ...] = (300, 900, 1800)

IG_NATIVE_MIN_DELTA = dt.timedelta(minutes=20)
IG_NATIVE_MAX_DELTA = dt.timedelta(days=75)

NON_RETRYABLE_BROWSER_CODES: frozenset[str] = frozenset(
    {
        "PAUSED_AUTH_REQUIRED",
        "BROWSER_SELECTOR_NOT_FOUND",
        "IG_NATIVE_UNAVAILABLE",
        "VALIDATION_ERROR",
        "FAILED_MEDIA_MISSING",
    }
)


@dataclass(frozen=True)
class StageResult:
    """Output returned by ``stage_job()`` (§4.7)."""

    job_id: str
    confirm_token: str
    payload_sha256: str
    expires_at_utc: str
    preview_caption: str


@dataclass(frozen=True)
class PublishResult:
    """Output returned by ``confirm_job()`` and ``execute_job()`` (§4.7)."""

    job_id: str
    status: PublishStatus
    track_used: str | None
    ig_media_id: str | None
    ig_permalink: str | None
    error_code: str | None = None
    error_message: str | None = None


def _ensure_utc(now: dt.datetime | None = None) -> dt.datetime:
    if now is None:
        return dt.datetime.now(dt.timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=dt.timezone.utc)
    return now.astimezone(dt.timezone.utc)


def _validate_ig_native_window(target: dt.datetime, now_utc: dt.datetime) -> None:
    min_dt = now_utc + IG_NATIVE_MIN_DELTA
    max_dt = now_utc + IG_NATIVE_MAX_DELTA
    if target < min_dt or target > max_dt:
        raise DaruiError(
            code="IG_NATIVE_SCHEDULE_OUT_OF_RANGE",
            field="schedule_at",
            message=(
                f"ig_native 排程時間 {format_utc(target)} 超出允許範圍 "
                f"[{format_utc(min_dt)}, {format_utc(max_dt)}]（+20 分鐘 ~ +75 天）"
            ),
        )


def compute_staggered_schedule(
    batches: Sequence[str],
    start_at: str | dt.datetime,
    interval_hours: float,
    *,
    schedule_mode: Literal["local_queue", "ig_native"] = "local_queue",
    now: dt.datetime | None = None,
) -> dict[str, str]:
    """Assign staggered UTC ``schedule_at`` timestamps ascending by ``batch_id`` (FR-07)."""
    if (
        isinstance(interval_hours, bool)
        or not isinstance(interval_hours, (int, float))
        or not math.isfinite(float(interval_hours))
        or float(interval_hours) <= 0
    ):
        raise DaruiError(
            code="INVALID_INTERVAL",
            field="schedule_interval_hours",
            message=f"interval_hours 必須為有限正數，目前為 {interval_hours!r}",
        )
    start_dt = _ensure_utc(start_at) if isinstance(start_at, dt.datetime) else parse_utc(start_at)
    now_utc = _ensure_utc(now)
    sorted_ids = sorted(batches)
    assignments: dict[str, str] = {}
    for idx, bid in enumerate(sorted_ids):
        target = start_dt + dt.timedelta(hours=idx * float(interval_hours))
        if schedule_mode == "ig_native":
            _validate_ig_native_window(target, now_utc)
        assignments[bid] = format_utc(target)
    return assignments


def _normalize_and_validate_matrix(
    payload: PostPayload,
    options: ExecutionOptions,
    *,
    now_utc: dt.datetime,
) -> tuple[ExecutionOptions, str]:
    """Validate ``schedule_mode × execution_mode`` matrix and dynamic time windows."""
    if payload.schedule_start is not None or payload.schedule_interval_hours is not None:
        raise DaruiError(
            code="UNEXPANDED_SCHEDULE_RANGE",
            field="schedule_start",
            message="單一 PostPayload 進入 stage_job 前必須已展開為具體 schedule_at",
        )

    schedule_mode = payload.schedule_mode
    exec_mode = options.execution_mode

    if schedule_mode == "ig_native":
        if exec_mode == "headless_browser":
            options = options.model_copy(update={"execution_mode": "ig_native"})
            exec_mode = "ig_native"
        if exec_mode != "ig_native":
            raise DaruiError(
                code="INCOMPATIBLE_EXECUTION_MODE",
                field="execution_mode",
                message=f"schedule_mode='ig_native' 不相容於 execution_mode={exec_mode!r}",
            )
        if payload.schedule_at is None:
            raise DaruiError(
                code="SCHEDULE_TIME_REQUIRED",
                field="schedule_at",
                message="schedule_mode='ig_native' 必須指定 schedule_at",
            )
        sched_dt = parse_utc(payload.schedule_at)
        _validate_ig_native_window(sched_dt, now_utc)
        return (options, format_utc(sched_dt))

    # local_queue
    if exec_mode == "ig_native":
        raise DaruiError(
            code="INCOMPATIBLE_EXECUTION_MODE",
            field="execution_mode",
            message="schedule_mode='local_queue' 不相容於 execution_mode='ig_native'",
        )
    if payload.schedule_at is not None:
        sched_dt = parse_utc(payload.schedule_at)
        if sched_dt <= now_utc:
            raise DaruiError(
                code="SCHEDULE_TIME_IN_PAST",
                field="schedule_at",
                message=f"schedule_at ({format_utc(sched_dt)}) 必須晚於目前時間 ({format_utc(now_utc)})",
            )
        return (options, format_utc(sched_dt))
    return (options, format_utc(now_utc))


def _derive_batch_id(payload: PostPayload, batch_id: str | None) -> str:
    if batch_id:
        return batch_id
    if payload.media_paths:
        parent_name = Path(payload.media_paths[0]).parent.name
        if parent_name:
            return parent_name
    return f"{payload.event_code}_{payload.coser_handle}"


def _merged_browser_photo_tags(payload: PostPayload) -> list[str]:
    tags: list[str] = []
    seen: set[str] = set()
    for explicit in payload.user_tags:
        key = explicit.username.lower()
        if key not in seen:
            seen.add(key)
            tags.append(explicit.username)
    for handle in payload.photo_tag_handles:
        key = handle.lower()
        if key not in seen:
            seen.add(key)
            tags.append(handle)
    return tags


def _check_source_media_exists(media_paths: Sequence[Path]) -> list[Path]:
    missing: list[Path] = []
    for path in media_paths:
        p = Path(path)
        if not p.exists() or not p.is_file():
            missing.append(p)
    return missing


def _cleanup_prepared_dir(runtime_root: Path, job_id: str) -> None:
    prepared_dir = Path(runtime_root) / "prepared" / job_id
    shutil.rmtree(prepared_dir, ignore_errors=True)


def _update_job_status(
    db_path: Path | str,
    *,
    job_id: str,
    status: str,
    now_utc_str: str,
    track_used: str | None = None,
    ig_media_id: str | None = None,
    ig_permalink: str | None = None,
    error_code: str | None = None,
    error_message: str | None = None,
    lease_until_utc: str | None = None,
    scheduled_at_utc: str | None = None,
    retry_count: int | None = None,
) -> None:
    safe_err = redact_secrets(error_message) if error_message is not None else None
    sets = [
        "status = ?",
        "lease_until_utc = ?",
        "updated_at_utc = ?",
        "last_error_code = ?",
        "last_error_message = ?",
    ]
    params: list[Any] = [status, lease_until_utc, now_utc_str, error_code, safe_err]
    if track_used is not None:
        sets.append("track_used = ?")
        params.append(track_used)
    if ig_media_id is not None:
        sets.append("ig_media_id = ?")
        params.append(ig_media_id)
    if ig_permalink is not None:
        sets.append("ig_permalink = ?")
        params.append(ig_permalink)
    if scheduled_at_utc is not None:
        sets.append("scheduled_at_utc = ?")
        params.append(scheduled_at_utc)
    if retry_count is not None:
        sets.append("retry_count = ?")
        params.append(int(retry_count))
    params.append(job_id)

    conn = connect_db(db_path)
    try:
        with transaction(conn, immediate=True):
            conn.execute(
                f"UPDATE schedule_jobs SET {', '.join(sets)} WHERE job_id = ?",
                tuple(params),
            )
    finally:
        conn.close()


def _load_job_row(db_path: Path | str, job_id: str) -> sqlite3.Row:
    conn = connect_db(db_path)
    try:
        row = conn.execute(
            "SELECT * FROM schedule_jobs WHERE job_id = ?",
            (job_id,),
        ).fetchone()
        if row is None:
            raise DaruiError(
                code="JOB_NOT_FOUND",
                field="job_id",
                message=f"找不到任務：{job_id}",
            )
        return row
    finally:
        conn.close()


def stage_job(
    payload: PostPayload,
    options: ExecutionOptions,
    *,
    db_path: Path | str = DEFAULT_DB_PATH,
    fingerprint_sha256: str,
    templates_dir: Path | str = DEFAULT_TEMPLATES_DIR,
    batch_id: str | None = None,
    ttl_seconds: int = TOKEN_TTL_SECONDS,
    max_retries: int = DEFAULT_MAX_RETRIES,
    now: dt.datetime | None = None,
) -> StageResult:
    """Create a ``PENDING_APPROVAL`` job and issue a one-time ``confirm_token`` (FR-07)."""
    if not isinstance(fingerprint_sha256, str) or not fingerprint_sha256.strip():
        raise DaruiError(
            code="INVALID_FINGERPRINT",
            field="fingerprint_sha256",
            message="fingerprint_sha256 不可為空",
        )
    now_utc = _ensure_utc(now)
    now_utc_str = format_utc(now_utc)
    normalized_opts, scheduled_at_utc = _normalize_and_validate_matrix(
        payload,
        options,
        now_utc=now_utc,
    )

    if not Path(db_path).exists():
        init_db(db_path)

    already_posted = has_published(db_path, fingerprint_sha256)
    if already_posted and not normalized_opts.force_redraft:
        raise DaruiError(
            code="DUPLICATE_FINGERPRINT",
            field="fingerprint_sha256",
            message="此批次已完成發布；若需重發請勾選強制重發 (force_redraft=True)",
        )

    preview_caption = render_caption(
        payload.template_id,
        payload,
        templates_dir=templates_dir,
    ).text

    resolved_batch_id = _derive_batch_id(payload, batch_id)
    job_id = f"job_{secrets.token_hex(8)}"
    payload_json = json.dumps(
        payload.model_dump(mode="json"),
        ensure_ascii=False,
        sort_keys=True,
    )
    options_json = json.dumps(
        normalized_opts.model_dump(mode="json"),
        ensure_ascii=False,
        sort_keys=True,
    )
    payload_sha256 = compute_payload_sha256(payload, normalized_opts)

    conn = connect_db(db_path)
    try:
        with transaction(conn, immediate=True):
            conn.execute(
                """
                INSERT INTO schedule_jobs (
                    job_id, batch_id, fingerprint_sha256, payload_json,
                    execution_options_json, payload_sha256, schedule_mode,
                    scheduled_at_utc, status, lease_until_utc, track_used,
                    ig_media_id, ig_permalink, retry_count, max_retries,
                    last_error_code, last_error_message, created_at_utc, updated_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'PENDING_APPROVAL', NULL, NULL, NULL, NULL, 0, ?, NULL, NULL, ?, ?)
                """,
                (
                    job_id,
                    resolved_batch_id,
                    fingerprint_sha256.strip(),
                    payload_json,
                    options_json,
                    payload_sha256,
                    payload.schedule_mode,
                    scheduled_at_utc,
                    int(max_retries),
                    now_utc_str,
                    now_utc_str,
                ),
            )
            issued = issue_approval_token_in_tx(
                conn,
                job_id=job_id,
                payload_sha256=payload_sha256,
                ttl_seconds=ttl_seconds,
                now=now_utc,
            )
    finally:
        conn.close()

    return StageResult(
        job_id=job_id,
        confirm_token=issued.confirm_token,
        payload_sha256=payload_sha256,
        expires_at_utc=issued.expires_at_utc,
        preview_caption=preview_caption,
    )


def _record_success(
    *,
    db_path: Path | str,
    job_id: str,
    batch_id: str,
    fingerprint_sha256: str,
    payload: PostPayload,
    status: Literal["PUBLISHED", "SCHEDULED_ON_IG"],
    track_used: str,
    ig_media_id: str | None,
    ig_permalink: str | None,
    now_utc: dt.datetime,
) -> PublishResult:
    now_utc_str = format_utc(now_utc)
    _update_job_status(
        db_path,
        job_id=job_id,
        status=status,
        now_utc_str=now_utc_str,
        track_used=track_used,
        ig_media_id=ig_media_id,
        ig_permalink=ig_permalink,
        error_code=None,
        error_message=None,
        lease_until_utc=None,
    )
    record_publish(
        db_path,
        fingerprint_sha256=fingerprint_sha256,
        job_id=job_id,
        batch_id=batch_id,
        coser_handle=payload.coser_handle,
        event_code=payload.event_code,
        ig_media_id=ig_media_id,
        ig_permalink=ig_permalink,
        published_at=now_utc,
    )
    return PublishResult(
        job_id=job_id,
        status=status,
        track_used=track_used,
        ig_media_id=ig_media_id,
        ig_permalink=ig_permalink,
    )


def _handle_browser_result(
    *,
    browser_res: BrowserPublishResult,
    db_path: Path | str,
    job_id: str,
    batch_id: str,
    fingerprint_sha256: str,
    payload: PostPayload,
    schedule_mode: str,
    retry_count: int,
    max_retries: int,
    now_utc: dt.datetime,
) -> PublishResult:
    now_utc_str = format_utc(now_utc)
    if browser_res.status in ("PUBLISHED", "SCHEDULED_ON_IG"):
        return _record_success(
            db_path=db_path,
            job_id=job_id,
            batch_id=batch_id,
            fingerprint_sha256=fingerprint_sha256,
            payload=payload,
            status=browser_res.status,
            track_used=browser_res.track_used,
            ig_media_id=browser_res.ig_media_id,
            ig_permalink=browser_res.ig_permalink,
            now_utc=now_utc,
        )
    if browser_res.status == "PAUSED_AUTH_REQUIRED":
        _update_job_status(
            db_path,
            job_id=job_id,
            status="PAUSED_AUTH_REQUIRED",
            now_utc_str=now_utc_str,
            track_used=browser_res.track_used,
            error_code=browser_res.error_code or "PAUSED_AUTH_REQUIRED",
            error_message=browser_res.error_message,
            lease_until_utc=None,
        )
        return PublishResult(
            job_id=job_id,
            status="PAUSED_AUTH_REQUIRED",
            track_used=browser_res.track_used,
            ig_media_id=None,
            ig_permalink=None,
            error_code=browser_res.error_code or "PAUSED_AUTH_REQUIRED",
            error_message=browser_res.error_message,
        )

    err_code = browser_res.error_code or "BROWSER_PUBLISH_FAILED"
    if (
        err_code not in NON_RETRYABLE_BROWSER_CODES
        and schedule_mode == "local_queue"
        and retry_count < max_retries
    ):
        backoff = RETRY_BACKOFF_SECONDS[min(retry_count, len(RETRY_BACKOFF_SECONDS) - 1)]
        next_at = format_utc(now_utc + dt.timedelta(seconds=backoff))
        _update_job_status(
            db_path,
            job_id=job_id,
            status="SCHEDULED",
            now_utc_str=now_utc_str,
            track_used=browser_res.track_used,
            error_code=err_code,
            error_message=browser_res.error_message,
            lease_until_utc=None,
            scheduled_at_utc=next_at,
            retry_count=retry_count + 1,
        )
        return PublishResult(
            job_id=job_id,
            status="SCHEDULED",
            track_used=browser_res.track_used,
            ig_media_id=None,
            ig_permalink=None,
            error_code=err_code,
            error_message=browser_res.error_message,
        )

    _update_job_status(
        db_path,
        job_id=job_id,
        status="FAILED",
        now_utc_str=now_utc_str,
        track_used=browser_res.track_used,
        error_code=err_code,
        error_message=browser_res.error_message,
        lease_until_utc=None,
    )
    return PublishResult(
        job_id=job_id,
        status="FAILED",
        track_used=browser_res.track_used,
        ig_media_id=None,
        ig_permalink=None,
        error_code=err_code,
        error_message=browser_res.error_message,
    )


async def confirm_job(
    job_id: str,
    confirm_token: str,
    *,
    db_path: Path | str = DEFAULT_DB_PATH,
    browser_adapter: InstagramBrowserAdapter | None = None,
    runtime_root: Path = DEFAULT_RUNTIME_ROOT,
    inbox_root: Path | None = None,
    templates_dir: Path | str = DEFAULT_TEMPLATES_DIR,
    now: dt.datetime | None = None,
) -> PublishResult:
    """Atomically consume a one-time approval token and dispatch the job."""
    now_utc = _ensure_utc(now)
    now_utc_str = format_utc(now_utc)
    lease_until_str = format_utc(now_utc + dt.timedelta(seconds=LEASE_DURATION_SECONDS))

    conn = connect_db(db_path)
    try:
        with transaction(conn, immediate=True):
            job_row = conn.execute(
                "SELECT * FROM schedule_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if job_row is None:
                raise DaruiError(
                    code="JOB_NOT_FOUND",
                    field="job_id",
                    message=f"找不到任務：{job_id}",
                )
            if str(job_row["status"]) != "PENDING_APPROVAL":
                raise DaruiError(
                    code="INVALID_JOB_STATUS",
                    field="status",
                    message=f"任務狀態為 {job_row['status']}，不可核可（需為 PENDING_APPROVAL）",
                )

            payload = PostPayload.model_validate(json.loads(str(job_row["payload_json"])))
            options = ExecutionOptions.model_validate(
                json.loads(str(job_row["execution_options_json"]))
            )
            current_sha = compute_payload_sha256(payload, options)
            if current_sha != str(job_row["payload_sha256"]):
                raise DaruiError(
                    code="PAYLOAD_TAMPERED",
                    field="payload_sha256",
                    message="任務內容雜湊與 stage 時不一致，已拒絕核可",
                )

            consume_approval_token_in_tx(
                conn,
                job_id=job_id,
                confirm_token=confirm_token,
                now=now_utc,
            )

            schedule_mode = str(job_row["schedule_mode"])
            if options.dry_run:
                next_status = "RUNNING"
                next_lease: str | None = lease_until_str
            elif schedule_mode == "ig_native":
                next_status = "RUNNING"
                next_lease = lease_until_str
            else:
                next_status = "SCHEDULED"
                next_lease = None

            conn.execute(
                """
                UPDATE schedule_jobs
                SET status = ?, lease_until_utc = ?, updated_at_utc = ?
                WHERE job_id = ?
                """,
                (next_status, next_lease, now_utc_str, job_id),
            )
    finally:
        conn.close()

    if options.dry_run:
        missing = _check_source_media_exists(payload.media_paths)
        if missing:
            msg = f"缺少原始媒體檔案：{missing[0]}"
            _update_job_status(
                db_path,
                job_id=job_id,
                status="FAILED_MEDIA_MISSING",
                now_utc_str=now_utc_str,
                error_code="FAILED_MEDIA_MISSING",
                error_message=msg,
                lease_until_utc=None,
            )
            return PublishResult(
                job_id=job_id,
                status="FAILED_MEDIA_MISSING",
                track_used="dry_run",
                ig_media_id=None,
                ig_permalink=None,
                error_code="FAILED_MEDIA_MISSING",
                error_message=msg,
            )
        try:
            prepare_media(
                payload.media_paths,
                job_id,
                aspect_ratio=payload.aspect_ratio,
                runtime_root=runtime_root,
                inbox_root=inbox_root,
            )
        finally:
            _cleanup_prepared_dir(runtime_root, job_id)

        _update_job_status(
            db_path,
            job_id=job_id,
            status="DRY_RUN_DONE",
            now_utc_str=now_utc_str,
            track_used="dry_run",
            error_code=None,
            error_message=None,
            lease_until_utc=None,
        )
        return PublishResult(
            job_id=job_id,
            status="DRY_RUN_DONE",
            track_used="dry_run",
            ig_media_id=None,
            ig_permalink=None,
        )

    if schedule_mode == "ig_native":
        return await execute_job(
            job_id,
            db_path=db_path,
            browser_adapter=browser_adapter,
            runtime_root=runtime_root,
            inbox_root=inbox_root,
            templates_dir=templates_dir,
            now=now_utc,
        )

    return PublishResult(
        job_id=job_id,
        status="SCHEDULED",
        track_used=None,
        ig_media_id=None,
        ig_permalink=None,
    )


async def execute_job(
    job_id: str,
    *,
    db_path: Path | str = DEFAULT_DB_PATH,
    browser_adapter: InstagramBrowserAdapter | None = None,
    runtime_root: Path = DEFAULT_RUNTIME_ROOT,
    inbox_root: Path | None = None,
    templates_dir: Path | str = DEFAULT_TEMPLATES_DIR,
    now: dt.datetime | None = None,
) -> PublishResult:
    """Execute a confirmed job via Playwright headless browser (``headless_browser`` or ``ig_native``)."""
    now_utc = _ensure_utc(now)
    now_utc_str = format_utc(now_utc)
    job_row = _load_job_row(db_path, job_id)

    payload = PostPayload.model_validate(json.loads(str(job_row["payload_json"])))
    options = ExecutionOptions.model_validate(json.loads(str(job_row["execution_options_json"])))
    batch_id = str(job_row["batch_id"])
    fingerprint_sha256 = str(job_row["fingerprint_sha256"])
    schedule_mode = str(job_row["schedule_mode"])
    retry_count = int(job_row["retry_count"])
    max_retries = int(job_row["max_retries"])

    missing_files = _check_source_media_exists(payload.media_paths)
    if missing_files:
        msg = f"缺少原始媒體檔案：{missing_files[0]}"
        _update_job_status(
            db_path,
            job_id=job_id,
            status="FAILED_MEDIA_MISSING",
            now_utc_str=now_utc_str,
            error_code="FAILED_MEDIA_MISSING",
            error_message=msg,
            lease_until_utc=None,
        )
        return PublishResult(
            job_id=job_id,
            status="FAILED_MEDIA_MISSING",
            track_used=None,
            ig_media_id=None,
            ig_permalink=None,
            error_code="FAILED_MEDIA_MISSING",
            error_message=msg,
        )

    adapter = (
        browser_adapter
        if browser_adapter is not None
        else InstagramBrowserAdapter(runtime_dir=runtime_root)
    )
    caption = render_caption(
        payload.template_id,
        payload,
        templates_dir=templates_dir,
    ).text
    photo_tags = _merged_browser_photo_tags(payload)

    try:
        prepared = prepare_media(
            payload.media_paths,
            job_id,
            aspect_ratio=payload.aspect_ratio,
            runtime_root=runtime_root,
            inbox_root=inbox_root,
        )
        prepared_paths = [item.prepared_path for item in prepared.items]
        if options.execution_mode == "ig_native":
            sched_dt = parse_utc(str(job_row["scheduled_at_utc"]))
            browser_res = await adapter.schedule_native_post(
                media_paths=prepared_paths,
                caption=caption,
                schedule_at=sched_dt,
                mention_mode=payload.mention_mode,
                collaborator=payload.collaborator,
                photo_tags=photo_tags,
            )
        else:
            browser_res = await adapter.publish_post(
                media_paths=prepared_paths,
                caption=caption,
                mention_mode=payload.mention_mode,
                collaborator=payload.collaborator,
                photo_tags=photo_tags,
            )
    except DaruiError as exc:
        return _handle_browser_result(
            browser_res=BrowserPublishResult(
                status="FAILED",
                track_used=options.execution_mode,
                error_code=exc.code,
                error_message=exc.message,
            ),
            db_path=db_path,
            job_id=job_id,
            batch_id=batch_id,
            fingerprint_sha256=fingerprint_sha256,
            payload=payload,
            schedule_mode=schedule_mode,
            retry_count=retry_count,
            max_retries=max_retries,
            now_utc=now_utc,
        )
    except Exception as exc:
        safe_msg = redact_secrets(f"無頭瀏覽器執行失敗：{exc}")
        return _handle_browser_result(
            browser_res=BrowserPublishResult(
                status="FAILED",
                track_used=options.execution_mode,
                error_code="BROWSER_EXECUTION_ERROR",
                error_message=safe_msg,
            ),
            db_path=db_path,
            job_id=job_id,
            batch_id=batch_id,
            fingerprint_sha256=fingerprint_sha256,
            payload=payload,
            schedule_mode=schedule_mode,
            retry_count=retry_count,
            max_retries=max_retries,
            now_utc=now_utc,
        )
    finally:
        _cleanup_prepared_dir(runtime_root, job_id)

    return _handle_browser_result(
        browser_res=browser_res,
        db_path=db_path,
        job_id=job_id,
        batch_id=batch_id,
        fingerprint_sha256=fingerprint_sha256,
        payload=payload,
        schedule_mode=schedule_mode,
        retry_count=retry_count,
        max_retries=max_retries,
        now_utc=now_utc,
    )
