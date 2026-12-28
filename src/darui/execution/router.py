"""Two-phase human approval and Hybrid Execution Router (FR-07, FR-08, §4.7, EC-37..39, EC-42)."""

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
from darui.execution.cdp_adapter import CdpPublishResult, InstagramCdpAdapter
from darui.execution.ig_graph_client import IgGraphClient, merge_user_tags
from darui.storage.approvals import (
    TOKEN_TTL_SECONDS,
    compute_payload_sha256,
    consume_approval_token_in_tx,
    issue_approval_token_in_tx,
)
from darui.storage.db import DEFAULT_DB_PATH, connect_db, format_utc, init_db, parse_utc, transaction
from darui.storage.history import has_published, record_publish
from darui.storage.temp_storage import (
    LocalMockStorage,
    TempMediaStorage,
    TempUploadResult,
    build_object_key,
    upload_with_retry,
)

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

FALLBACK_ELIGIBLE_ERROR_CODES: frozenset[str] = frozenset(
    {"GRAPH_API_UNAVAILABLE", "TEMP_STORAGE_UPLOAD_FAILED"}
)
NO_FALLBACK_ERROR_CODES: frozenset[str] = frozenset(
    {"PAUSED_AUTH_REQUIRED", "MOCK_STORAGE_NOT_PUBLISHABLE", "VALIDATION_ERROR"}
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
    allow_cdp_fallback: bool,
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
        if exec_mode == "official_api":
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
    if exec_mode == "cdp_fallback" and not allow_cdp_fallback:
        raise DaruiError(
            code="CDP_FALLBACK_DISABLED",
            field="execution_mode",
            message="未啟用 settings.execution.allow_cdp_fallback，禁止直接選擇 cdp_fallback",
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


def _insert_staging_log(
    db_path: Path | str,
    *,
    job_id: str,
    upload: TempUploadResult,
    uploaded_at_utc: str,
) -> int:
    conn = connect_db(db_path)
    try:
        with transaction(conn, immediate=True):
            cursor = conn.execute(
                """
                INSERT INTO media_staging_log (
                    job_id, storage_backend, object_key, public_url, uploaded_at_utc,
                    deleted_at_utc, cleanup_error
                ) VALUES (?, ?, ?, ?, ?, NULL, NULL)
                """,
                (
                    job_id,
                    upload.storage_backend,
                    upload.object_key,
                    upload.public_url,
                    uploaded_at_utc,
                ),
            )
            return int(cursor.lastrowid or 0)
    finally:
        conn.close()


def _mark_staging_deleted(
    db_path: Path | str,
    *,
    log_id: int,
    deleted_at_utc: str | None = None,
    cleanup_error: str | None = None,
) -> None:
    conn = connect_db(db_path)
    try:
        with transaction(conn, immediate=True):
            conn.execute(
                """
                UPDATE media_staging_log
                SET deleted_at_utc = ?, cleanup_error = ?
                WHERE id = ?
                """,
                (deleted_at_utc, cleanup_error, log_id),
            )
    finally:
        conn.close()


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
    conn = connect_db(db_path)
    try:
        with transaction(conn, immediate=True):
            conn.execute(
                """
                UPDATE schedule_jobs
                SET status = ?,
                    updated_at_utc = ?,
                    lease_until_utc = ?,
                    track_used = CASE WHEN ? THEN ? ELSE track_used END,
                    ig_media_id = CASE WHEN ? THEN ? ELSE ig_media_id END,
                    ig_permalink = CASE WHEN ? THEN ? ELSE ig_permalink END,
                    last_error_code = CASE WHEN ? THEN ? ELSE last_error_code END,
                    last_error_message = CASE WHEN ? THEN ? ELSE last_error_message END,
                    scheduled_at_utc = CASE WHEN ? THEN ? ELSE scheduled_at_utc END,
                    retry_count = CASE WHEN ? THEN ? ELSE retry_count END
                WHERE job_id = ?
                """,
                (
                    status,
                    now_utc_str,
                    lease_until_utc,
                    track_used is not None,
                    track_used,
                    ig_media_id is not None,
                    ig_media_id,
                    ig_permalink is not None,
                    ig_permalink,
                    error_code is not None,
                    error_code,
                    error_message is not None,
                    error_message,
                    scheduled_at_utc is not None,
                    scheduled_at_utc,
                    retry_count is not None,
                    retry_count,
                    job_id,
                ),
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
                message=f"找不到排程任務：{job_id}",
            )
        return row
    finally:
        conn.close()


def _cleanup_prepared_dir(runtime_root: Path, job_id: str) -> None:
    prepared_dir = Path(runtime_root) / "prepared" / job_id
    shutil.rmtree(prepared_dir, ignore_errors=True)


async def _cleanup_staged_uploads(
    storage: TempMediaStorage,
    db_path: Path | str,
    staged_entries: Sequence[tuple[TempUploadResult, int]],
    *,
    now: dt.datetime | None = None,
) -> None:
    for upload, log_id in staged_entries:
        try:
            await storage.delete(upload.object_key)
        except Exception as exc:
            safe_err = redact_secrets(str(exc))
            logger.warning("Cleanup delete failed for %s: %s", upload.object_key, safe_err)
            _mark_staging_deleted(
                db_path,
                log_id=log_id,
                deleted_at_utc=None,
                cleanup_error=safe_err,
            )
        else:
            _mark_staging_deleted(
                db_path,
                log_id=log_id,
                deleted_at_utc=format_utc(now),
                cleanup_error=None,
            )


def _derive_batch_id(payload: PostPayload, batch_id: str | None) -> str:
    if batch_id:
        return batch_id
    if payload.media_paths:
        parent_name = Path(payload.media_paths[0]).parent.name
        if parent_name:
            return parent_name
    return f"{payload.event_code}_{payload.coser_handle}"


def stage_job(
    payload: PostPayload,
    options: ExecutionOptions,
    *,
    db_path: Path | str = DEFAULT_DB_PATH,
    fingerprint_sha256: str,
    allow_cdp_fallback: bool = False,
    templates_dir: Path | str = DEFAULT_TEMPLATES_DIR,
    batch_id: str | None = None,
    ttl_seconds: int = TOKEN_TTL_SECONDS,
    now: dt.datetime | None = None,
) -> StageResult:
    """Create a ``PENDING_APPROVAL`` job and single-use CSPRNG approval token (FR-07 #1)."""
    now_utc = _ensure_utc(now)
    init_db(db_path, now=now_utc)

    if has_published(db_path, fingerprint_sha256) and not options.force_redraft:
        raise DaruiError(
            code="ALREADY_POSTED",
            field="fingerprint_sha256",
            message="此批次媒體指紋已發布過；如需重發請設定 force_redraft=True",
        )

    normalized_options, scheduled_at_utc = _normalize_and_validate_matrix(
        payload,
        options,
        allow_cdp_fallback=allow_cdp_fallback,
        now_utc=now_utc,
    )

    # Validate merged user_tags upfront (EC-37, EC-38).
    merge_user_tags(
        user_tags=payload.user_tags,
        photo_tag_handles=payload.photo_tag_handles,
        scope=payload.photo_tag_scope,
        photo_count=len(payload.media_paths),
    )

    preview_caption = render_caption(
        payload.template_id,
        payload,
        templates_dir=templates_dir,
    ).text

    payload_sha256 = compute_payload_sha256(payload, normalized_options)
    job_id = f"job_{secrets.token_hex(8)}"
    resolved_batch_id = _derive_batch_id(payload, batch_id)
    now_utc_str = format_utc(now_utc)
    payload_json = json.dumps(payload.model_dump(mode="json"), ensure_ascii=False, sort_keys=True)
    options_json = json.dumps(
        normalized_options.model_dump(mode="json"), ensure_ascii=False, sort_keys=True
    )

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
                    fingerprint_sha256,
                    payload_json,
                    options_json,
                    payload_sha256,
                    payload.schedule_mode,
                    scheduled_at_utc,
                    DEFAULT_MAX_RETRIES,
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


def _validate_dry_run_requests(
    payload: PostPayload,
    public_urls: Sequence[str],
    caption: str,
) -> list[dict[str, Any]]:
    """Assemble and validate Graph API request bodies without making external calls."""
    per_photo_tags = merge_user_tags(
        user_tags=payload.user_tags,
        photo_tag_handles=payload.photo_tag_handles,
        scope=payload.photo_tag_scope,
        photo_count=len(public_urls),
    )
    if len(public_urls) == 1:
        body: dict[str, Any] = {"image_url": public_urls[0], "caption": caption}
        if payload.collaborator:
            body["collaborators"] = [payload.collaborator]
        if per_photo_tags[0]:
            body["user_tags"] = per_photo_tags[0]
        return [body]

    bodies: list[dict[str, Any]] = []
    for url, tags in zip(public_urls, per_photo_tags, strict=True):
        child: dict[str, Any] = {"image_url": url, "is_carousel_item": True}
        if tags:
            child["user_tags"] = tags
        bodies.append(child)
    parent: dict[str, Any] = {
        "media_type": "CAROUSEL",
        "children": [f"<dry_run_child_{i}>" for i in range(len(public_urls))],
        "caption": caption,
    }
    if payload.collaborator:
        parent["collaborators"] = [payload.collaborator]
    bodies.append(parent)
    return bodies


def _check_source_media_exists(media_paths: Sequence[Path]) -> list[Path]:
    missing = [p for p in media_paths if not Path(p).is_file()]
    return missing


def _merged_cdp_photo_tags(payload: PostPayload) -> list[str]:
    per_photo = merge_user_tags(
        user_tags=payload.user_tags,
        photo_tag_handles=payload.photo_tag_handles,
        scope=payload.photo_tag_scope,
        photo_count=len(payload.media_paths),
    )
    return [tag["username"] for tag in per_photo[0]]


async def _run_dry_run(
    *,
    job_id: str,
    payload: PostPayload,
    db_path: Path | str,
    storage: TempMediaStorage,
    runtime_root: Path,
    inbox_root: Path | None,
    templates_dir: Path | str,
    now_utc: dt.datetime,
) -> PublishResult:
    staged_entries: list[tuple[TempUploadResult, int]] = []
    try:
        prepared = prepare_media(
            payload.media_paths,
            job_id,
            aspect_ratio=payload.aspect_ratio,
            runtime_root=runtime_root,
            inbox_root=inbox_root,
        )
        caption = render_caption(
            payload.template_id,
            payload,
            templates_dir=templates_dir,
        ).text
        public_urls: list[str] = []
        for idx, item in enumerate(prepared.items):
            object_key = build_object_key(job_id, idx, item.sha256)
            upload = await upload_with_retry(storage, item.prepared_path, object_key)
            log_id = _insert_staging_log(
                db_path,
                job_id=job_id,
                upload=upload,
                uploaded_at_utc=format_utc(now_utc),
            )
            staged_entries.append((upload, log_id))
            public_urls.append(upload.public_url)
        _validate_dry_run_requests(payload, public_urls, caption)
    except Exception as exc:
        err_code = exc.code if isinstance(exc, DaruiError) else "DRY_RUN_FAILED"
        _update_job_status(
            db_path,
            job_id=job_id,
            status="FAILED",
            now_utc_str=format_utc(now_utc),
            track_used="dry_run",
            lease_until_utc=None,
            error_code=err_code,
            error_message=redact_secrets(str(exc)),
        )
        raise
    finally:
        await _cleanup_staged_uploads(storage, db_path, staged_entries, now=now_utc)
        _cleanup_prepared_dir(runtime_root, job_id)

    _update_job_status(
        db_path,
        job_id=job_id,
        status="DRY_RUN_DONE",
        now_utc_str=format_utc(now_utc),
        track_used="dry_run",
        lease_until_utc=None,
    )
    return PublishResult(
        job_id=job_id,
        status="DRY_RUN_DONE",
        track_used="dry_run",
        ig_media_id=None,
        ig_permalink=None,
    )


async def confirm_job(
    job_id: str,
    confirm_token: str | None,
    *,
    db_path: Path | str = DEFAULT_DB_PATH,
    storage: TempMediaStorage | None = None,
    graph_client: IgGraphClient | None = None,
    cdp_adapter: InstagramCdpAdapter | None = None,
    allow_cdp_fallback: bool = False,
    runtime_root: Path = DEFAULT_RUNTIME_ROOT,
    inbox_root: Path | None = None,
    templates_dir: Path | str = DEFAULT_TEMPLATES_DIR,
    now: dt.datetime | None = None,
) -> PublishResult:
    """Atomically consume ``confirm_token`` and dispatch job per execution matrix (FR-07 #2)."""
    now_utc = _ensure_utc(now)
    now_utc_str = format_utc(now_utc)

    conn = connect_db(db_path)
    try:
        with transaction(conn, immediate=True):
            consume_approval_token_in_tx(
                conn,
                job_id=job_id,
                confirm_token=confirm_token,
                now=now_utc,
            )
            job_row = conn.execute(
                "SELECT * FROM schedule_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            payload = PostPayload.model_validate(json.loads(str(job_row["payload_json"])))
            options = ExecutionOptions.model_validate(
                json.loads(str(job_row["execution_options_json"]))
            )
            if options.dry_run:
                conn.execute(
                    """
                    UPDATE schedule_jobs
                    SET status = 'RUNNING', updated_at_utc = ?
                    WHERE job_id = ?
                    """,
                    (now_utc_str, job_id),
                )
                branch = "dry_run"
            elif payload.schedule_mode == "ig_native":
                lease_until = format_utc(now_utc + dt.timedelta(seconds=LEASE_DURATION_SECONDS))
                conn.execute(
                    """
                    UPDATE schedule_jobs
                    SET status = 'RUNNING', lease_until_utc = ?, updated_at_utc = ?
                    WHERE job_id = ?
                    """,
                    (lease_until, now_utc_str, job_id),
                )
                branch = "ig_native"
            else:
                conn.execute(
                    """
                    UPDATE schedule_jobs
                    SET status = 'SCHEDULED', updated_at_utc = ?
                    WHERE job_id = ?
                    """,
                    (now_utc_str, job_id),
                )
                branch = "local_queue"
    finally:
        conn.close()

    if branch == "local_queue":
        return PublishResult(
            job_id=job_id,
            status="SCHEDULED",
            track_used=None,
            ig_media_id=None,
            ig_permalink=None,
        )

    if branch == "dry_run":
        active_storage = storage if storage is not None else LocalMockStorage(runtime_root)
        return await _run_dry_run(
            job_id=job_id,
            payload=payload,
            db_path=db_path,
            storage=active_storage,
            runtime_root=runtime_root,
            inbox_root=inbox_root,
            templates_dir=templates_dir,
            now_utc=now_utc,
        )

    return await execute_job(
        job_id,
        db_path=db_path,
        storage=storage,
        graph_client=graph_client,
        cdp_adapter=cdp_adapter,
        allow_cdp_fallback=allow_cdp_fallback,
        runtime_root=runtime_root,
        inbox_root=inbox_root,
        templates_dir=templates_dir,
        now=now_utc,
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


def _handle_cdp_result(
    *,
    cdp_res: CdpPublishResult,
    db_path: Path | str,
    job_id: str,
    batch_id: str,
    fingerprint_sha256: str,
    payload: PostPayload,
    now_utc: dt.datetime,
) -> PublishResult:
    now_utc_str = format_utc(now_utc)
    if cdp_res.status in ("PUBLISHED", "SCHEDULED_ON_IG"):
        return _record_success(
            db_path=db_path,
            job_id=job_id,
            batch_id=batch_id,
            fingerprint_sha256=fingerprint_sha256,
            payload=payload,
            status=cdp_res.status,
            track_used=cdp_res.track_used,
            ig_media_id=cdp_res.ig_media_id,
            ig_permalink=cdp_res.ig_permalink,
            now_utc=now_utc,
        )
    if cdp_res.status == "PAUSED_AUTH_REQUIRED":
        _update_job_status(
            db_path,
            job_id=job_id,
            status="PAUSED_AUTH_REQUIRED",
            now_utc_str=now_utc_str,
            track_used=cdp_res.track_used,
            error_code=cdp_res.error_code or "PAUSED_AUTH_REQUIRED",
            error_message=cdp_res.error_message,
            lease_until_utc=None,
        )
        return PublishResult(
            job_id=job_id,
            status="PAUSED_AUTH_REQUIRED",
            track_used=cdp_res.track_used,
            ig_media_id=None,
            ig_permalink=None,
            error_code=cdp_res.error_code or "PAUSED_AUTH_REQUIRED",
            error_message=cdp_res.error_message,
        )
    _update_job_status(
        db_path,
        job_id=job_id,
        status="FAILED",
        now_utc_str=now_utc_str,
        track_used=cdp_res.track_used,
        error_code=cdp_res.error_code or "CDP_PUBLISH_FAILED",
        error_message=cdp_res.error_message,
        lease_until_utc=None,
    )
    return PublishResult(
        job_id=job_id,
        status="FAILED",
        track_used=cdp_res.track_used,
        ig_media_id=None,
        ig_permalink=None,
        error_code=cdp_res.error_code or "CDP_PUBLISH_FAILED",
        error_message=cdp_res.error_message,
    )


def _handle_official_error(
    *,
    exc: DaruiError,
    db_path: Path | str,
    job_id: str,
    schedule_mode: str,
    retry_count: int,
    max_retries: int,
    now_utc: dt.datetime,
) -> PublishResult:
    now_utc_str = format_utc(now_utc)
    if exc.code == "PAUSED_AUTH_REQUIRED":
        _update_job_status(
            db_path,
            job_id=job_id,
            status="PAUSED_AUTH_REQUIRED",
            now_utc_str=now_utc_str,
            track_used="official_api",
            error_code=exc.code,
            error_message=exc.message,
            lease_until_utc=None,
        )
        return PublishResult(
            job_id=job_id,
            status="PAUSED_AUTH_REQUIRED",
            track_used="official_api",
            ig_media_id=None,
            ig_permalink=None,
            error_code=exc.code,
            error_message=exc.message,
        )
    if (
        exc.code in FALLBACK_ELIGIBLE_ERROR_CODES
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
            track_used="official_api",
            error_code=exc.code,
            error_message=exc.message,
            lease_until_utc=None,
            scheduled_at_utc=next_at,
            retry_count=retry_count + 1,
        )
        return PublishResult(
            job_id=job_id,
            status="SCHEDULED",
            track_used="official_api",
            ig_media_id=None,
            ig_permalink=None,
            error_code=exc.code,
            error_message=exc.message,
        )
    _update_job_status(
        db_path,
        job_id=job_id,
        status="FAILED",
        now_utc_str=now_utc_str,
        track_used="official_api",
        error_code=exc.code,
        error_message=exc.message,
        lease_until_utc=None,
    )
    return PublishResult(
        job_id=job_id,
        status="FAILED",
        track_used="official_api",
        ig_media_id=None,
        ig_permalink=None,
        error_code=exc.code,
        error_message=exc.message,
    )


async def execute_job(
    job_id: str,
    *,
    db_path: Path | str = DEFAULT_DB_PATH,
    storage: TempMediaStorage | None = None,
    graph_client: IgGraphClient | None = None,
    cdp_adapter: InstagramCdpAdapter | None = None,
    allow_cdp_fallback: bool = False,
    runtime_root: Path = DEFAULT_RUNTIME_ROOT,
    inbox_root: Path | None = None,
    templates_dir: Path | str = DEFAULT_TEMPLATES_DIR,
    now: dt.datetime | None = None,
) -> PublishResult:
    """Execute a confirmed job across official Graph API, CDP fallback, or ``ig_native``."""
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

    caption = render_caption(
        payload.template_id,
        payload,
        templates_dir=templates_dir,
    ).text
    photo_tags = _merged_cdp_photo_tags(payload)

    if options.execution_mode == "ig_native":
        if cdp_adapter is None:
            raise DaruiError(
                code="CDP_ADAPTER_REQUIRED",
                field="cdp_adapter",
                message="執行 ig_native 排程需要提供 InstagramCdpAdapter",
            )
        sched_dt = parse_utc(str(job_row["scheduled_at_utc"]))
        cdp_res = await cdp_adapter.schedule_native_post(
            media_paths=payload.media_paths,
            caption=caption,
            schedule_at=sched_dt,
            mention_mode=payload.mention_mode,
            collaborator=payload.collaborator,
            photo_tags=photo_tags,
        )
        return _handle_cdp_result(
            cdp_res=cdp_res,
            db_path=db_path,
            job_id=job_id,
            batch_id=batch_id,
            fingerprint_sha256=fingerprint_sha256,
            payload=payload,
            now_utc=now_utc,
        )

    if options.execution_mode == "cdp_fallback":
        if not allow_cdp_fallback:
            raise DaruiError(
                code="CDP_FALLBACK_DISABLED",
                field="execution_mode",
                message="未啟用 settings.execution.allow_cdp_fallback，禁止執行 cdp_fallback",
            )
        if cdp_adapter is None:
            raise DaruiError(
                code="CDP_ADAPTER_REQUIRED",
                field="cdp_adapter",
                message="執行 cdp_fallback 需要提供 InstagramCdpAdapter",
            )
        cdp_res = await cdp_adapter.publish_post(
            media_paths=payload.media_paths,
            caption=caption,
            mention_mode=payload.mention_mode,
            collaborator=payload.collaborator,
            photo_tags=photo_tags,
        )
        return _handle_cdp_result(
            cdp_res=cdp_res,
            db_path=db_path,
            job_id=job_id,
            batch_id=batch_id,
            fingerprint_sha256=fingerprint_sha256,
            payload=payload,
            now_utc=now_utc,
        )

    # official_api track: strictly block LocalMockStorage (or non-publishable storage) on non-dry-run (AC-28, EC-38).
    active_storage = storage if storage is not None else LocalMockStorage(runtime_root)
    is_mock = isinstance(active_storage, LocalMockStorage)
    if not is_mock:
        health = await active_storage.health_check()
        is_mock = not health.publishable
    if is_mock and not options.dry_run:
        msg = "LocalMockStorage 僅供 dry_run 使用，禁止用於正式發布（亦不得降級至 CDP）"
        _update_job_status(
            db_path,
            job_id=job_id,
            status="FAILED",
            now_utc_str=now_utc_str,
            track_used="official_api",
            error_code="MOCK_STORAGE_NOT_PUBLISHABLE",
            error_message=msg,
            lease_until_utc=None,
        )
        raise DaruiError(
            code="MOCK_STORAGE_NOT_PUBLISHABLE",
            field="storage_backend",
            message=msg,
        )

    if graph_client is None:
        raise DaruiError(
            code="GRAPH_CLIENT_REQUIRED",
            field="graph_client",
            message="執行 official_api 發布需要提供 IgGraphClient",
        )

    staged_entries: list[tuple[TempUploadResult, int]] = []
    try:
        prepared = prepare_media(
            payload.media_paths,
            job_id,
            aspect_ratio=payload.aspect_ratio,
            runtime_root=runtime_root,
            inbox_root=inbox_root,
        )
        public_urls: list[str] = []
        for idx, item in enumerate(prepared.items):
            object_key = build_object_key(job_id, idx, item.sha256)
            try:
                upload = await upload_with_retry(active_storage, item.prepared_path, object_key)
            except DaruiError:
                raise
            except Exception as exc:
                raise DaruiError(
                    code="TEMP_STORAGE_UPLOAD_FAILED",
                    field="storage_backend",
                    message=f"暫存媒體上傳失敗：{exc}",
                ) from exc
            log_id = _insert_staging_log(
                db_path,
                job_id=job_id,
                upload=upload,
                uploaded_at_utc=format_utc(now_utc),
            )
            staged_entries.append((upload, log_id))
            public_urls.append(upload.public_url)

        api_res = await graph_client.publish(
            public_urls,
            caption,
            collaborator=payload.collaborator,
            user_tags=payload.user_tags,
            photo_tag_handles=payload.photo_tag_handles,
            photo_tag_scope=payload.photo_tag_scope,
        )
    except DaruiError as exc:
        if (
            exc.code in FALLBACK_ELIGIBLE_ERROR_CODES
            and exc.code not in NO_FALLBACK_ERROR_CODES
            and allow_cdp_fallback
            and cdp_adapter is not None
        ):
            logger.warning(
                "Official track failed with %s; immediately falling back to CDP for %s",
                exc.code,
                job_id,
            )
            cdp_res = await cdp_adapter.publish_post(
                media_paths=payload.media_paths,
                caption=caption,
                mention_mode=payload.mention_mode,
                collaborator=payload.collaborator,
                photo_tags=photo_tags,
            )
            return _handle_cdp_result(
                cdp_res=cdp_res,
                db_path=db_path,
                job_id=job_id,
                batch_id=batch_id,
                fingerprint_sha256=fingerprint_sha256,
                payload=payload,
                now_utc=now_utc,
            )
        return _handle_official_error(
            exc=exc,
            db_path=db_path,
            job_id=job_id,
            schedule_mode=schedule_mode,
            retry_count=retry_count,
            max_retries=max_retries,
            now_utc=now_utc,
        )
    finally:
        await _cleanup_staged_uploads(active_storage, db_path, staged_entries, now=now_utc)
        _cleanup_prepared_dir(runtime_root, job_id)

    return _record_success(
        db_path=db_path,
        job_id=job_id,
        batch_id=batch_id,
        fingerprint_sha256=fingerprint_sha256,
        payload=payload,
        status="PUBLISHED",
        track_used="official_api",
        ig_media_id=api_res.media_id,
        ig_permalink=api_res.permalink,
        now_utc=now_utc,
    )
