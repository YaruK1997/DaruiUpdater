"""SQLite scheduling state machine, atomic job claiming, and retry worker (FR-07, FR-08, EC-43/44/47/48)."""

from __future__ import annotations

import datetime as dt
import json
import logging
import sqlite3
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from darui.core.schemas import DaruiError, ExecutionOptions, PostPayload
from darui.core.templates import DEFAULT_TEMPLATES_DIR, render_caption
from darui.execution.cdp_adapter import InstagramCdpAdapter
from darui.execution.ig_graph_client import IgGraphClient
from darui.execution.router import (
    DEFAULT_MAX_RETRIES,
    DEFAULT_RUNTIME_ROOT,
    LEASE_DURATION_SECONDS,
    RETRY_BACKOFF_SECONDS,
    PublishResult,
    StageResult,
    _ensure_utc,
    _update_job_status,
    _validate_ig_native_window,
    compute_staggered_schedule,
    execute_job,
)
from darui.storage.approvals import (
    TOKEN_TTL_SECONDS,
    compute_payload_sha256,
    issue_approval_token_in_tx,
)
from darui.storage.db import DEFAULT_DB_PATH, connect_db, format_utc, parse_utc, transaction
from darui.storage.temp_storage import TempMediaStorage

logger = logging.getLogger(__name__)

ErrorCategory = Literal["auth_pause", "media_missing", "retryable", "non_retryable"]

AUTH_PAUSE_ERROR_CODES: frozenset[str] = frozenset(
    {"PAUSED_AUTH_REQUIRED", "AUTH_REQUIRED", "HTTP_401", "META_190"}
)
RETRYABLE_ERROR_CODES: frozenset[str] = frozenset(
    {
        "GRAPH_API_UNAVAILABLE",
        "TEMP_STORAGE_UPLOAD_FAILED",
        "HTTP_429",
        "HTTP_500",
        "HTTP_502",
        "HTTP_503",
        "HTTP_504",
        "TIMEOUT",
        "NETWORK_TIMEOUT",
        "CONNECTION_ERROR",
    }
)
CANCELLABLE_STATUSES: frozenset[str] = frozenset({"PENDING_APPROVAL", "SCHEDULED"})
RETRYABLE_JOB_STATUSES: frozenset[str] = frozenset(
    {"FAILED", "FAILED_MEDIA_MISSING", "PAUSED_AUTH_REQUIRED", "CANCELLED"}
)

_LOCKED_MAX_ATTEMPTS = 5
_LOCKED_RETRY_BASE_SEC = 0.05

JobExecutor = Callable[["ClaimedJob"], Awaitable[PublishResult]]


@dataclass(frozen=True)
class ClaimedJob:
    """Snapshot of a job atomically claimed by ``worker run-due`` (FR-08)."""

    job_id: str
    batch_id: str
    fingerprint_sha256: str
    payload_json: str
    execution_options_json: str
    schedule_mode: str
    scheduled_at_utc: str
    retry_count: int
    max_retries: int
    lease_until_utc: str
    was_reclaimed: bool


@dataclass(frozen=True)
class WorkerRunReport:
    """Summary returned by ``run_due_jobs()``."""

    recycled_ig_native: int
    claimed_count: int
    results: list[PublishResult]
    exit_code: int


def classify_error_retryability(error_code: str | None) -> ErrorCategory:
    """Classify an error code per FR-08 retryability table."""
    code = (error_code or "").strip().upper()
    if code == "FAILED_MEDIA_MISSING":
        return "media_missing"
    if code in AUTH_PAUSE_ERROR_CODES:
        return "auth_pause"
    if code in RETRYABLE_ERROR_CODES:
        return "retryable"
    return "non_retryable"


def compute_worker_exit_code(results: Sequence[PublishResult]) -> int:
    """Compute CLI exit code with priority ``2 > 1 > 0`` (FR-08, EC-43)."""
    has_failure = False
    for result in results:
        if result.status == "PAUSED_AUTH_REQUIRED":
            return 2
        if result.status in ("FAILED", "FAILED_MEDIA_MISSING"):
            has_failure = True
    return 1 if has_failure else 0


def _is_busy_error(exc: sqlite3.OperationalError) -> bool:
    msg = str(exc).lower()
    return "locked" in msg or "busy" in msg


def _recycle_ig_native_in_tx(
    conn: sqlite3.Connection,
    *,
    now_utc_str: str,
) -> int:
    cursor = conn.execute(
        """
        UPDATE schedule_jobs
        SET status = 'FAILED',
            last_error_code = 'IG_NATIVE_CRASH_TIMEOUT',
            last_error_message = COALESCE(
                last_error_message,
                'ig_native 任務租約逾時，已回收標記為 FAILED'
            ),
            lease_until_utc = NULL,
            updated_at_utc = ?
        WHERE schedule_mode = 'ig_native'
          AND status = 'RUNNING'
          AND lease_until_utc IS NOT NULL
          AND lease_until_utc < ?
        """,
        (now_utc_str, now_utc_str),
    )
    return int(cursor.rowcount)


def recycle_crashed_ig_native_jobs(
    db_path: Path | str = DEFAULT_DB_PATH,
    *,
    now: dt.datetime | None = None,
) -> int:
    """Mark crashed ``ig_native`` RUNNING jobs with expired leases as ``FAILED`` (FR-08)."""
    now_utc_str = format_utc(_ensure_utc(now))
    for attempt in range(_LOCKED_MAX_ATTEMPTS):
        conn = connect_db(db_path)
        try:
            with transaction(conn, immediate=True):
                return _recycle_ig_native_in_tx(conn, now_utc_str=now_utc_str)
        except sqlite3.OperationalError as exc:
            if _is_busy_error(exc) and attempt < _LOCKED_MAX_ATTEMPTS - 1:
                time.sleep(_LOCKED_RETRY_BASE_SEC * (attempt + 1))
                continue
            raise
        finally:
            conn.close()
    return 0  # pragma: no cover


def claim_due_jobs(
    db_path: Path | str = DEFAULT_DB_PATH,
    *,
    limit: int = 50,
    lease_seconds: int = LEASE_DURATION_SECONDS,
    now: dt.datetime | None = None,
) -> tuple[list[ClaimedJob], int]:
    """Atomically recycle crashed ``ig_native`` jobs and claim due ``local_queue`` jobs (FR-08, EC-48)."""
    if limit <= 0:
        return ([], recycle_crashed_ig_native_jobs(db_path, now=now))
    if lease_seconds <= 0:
        raise ValueError(f"lease_seconds must be positive, got {lease_seconds!r}.")

    now_utc = _ensure_utc(now)
    now_utc_str = format_utc(now_utc)
    lease_until_str = format_utc(now_utc + dt.timedelta(seconds=lease_seconds))

    for attempt in range(_LOCKED_MAX_ATTEMPTS):
        conn = connect_db(db_path)
        try:
            with transaction(conn, immediate=True):
                recycled = _recycle_ig_native_in_tx(conn, now_utc_str=now_utc_str)
                rows = conn.execute(
                    """
                    SELECT job_id, batch_id, fingerprint_sha256, payload_json,
                           execution_options_json, schedule_mode, scheduled_at_utc,
                           status, retry_count, max_retries
                    FROM schedule_jobs
                    WHERE schedule_mode = 'local_queue'
                      AND (
                          (status = 'SCHEDULED' AND scheduled_at_utc <= ?)
                          OR (
                              status = 'RUNNING'
                              AND lease_until_utc IS NOT NULL
                              AND lease_until_utc < ?
                          )
                      )
                    ORDER BY scheduled_at_utc ASC, created_at_utc ASC, job_id ASC
                    LIMIT ?
                    """,
                    (now_utc_str, now_utc_str, limit),
                ).fetchall()

                claimed: list[ClaimedJob] = []
                for row in rows:
                    job_id = str(row["job_id"])
                    cursor = conn.execute(
                        """
                        UPDATE schedule_jobs
                        SET status = 'RUNNING',
                            lease_until_utc = ?,
                            updated_at_utc = ?
                        WHERE job_id = ?
                          AND schedule_mode = 'local_queue'
                          AND (
                              (status = 'SCHEDULED' AND scheduled_at_utc <= ?)
                              OR (
                                  status = 'RUNNING'
                                  AND lease_until_utc IS NOT NULL
                                  AND lease_until_utc < ?
                              )
                          )
                        """,
                        (lease_until_str, now_utc_str, job_id, now_utc_str, now_utc_str),
                    )
                    if cursor.rowcount == 1:
                        claimed.append(
                            ClaimedJob(
                                job_id=job_id,
                                batch_id=str(row["batch_id"]),
                                fingerprint_sha256=str(row["fingerprint_sha256"]),
                                payload_json=str(row["payload_json"]),
                                execution_options_json=str(row["execution_options_json"]),
                                schedule_mode=str(row["schedule_mode"]),
                                scheduled_at_utc=str(row["scheduled_at_utc"]),
                                retry_count=int(row["retry_count"]),
                                max_retries=int(row["max_retries"]),
                                lease_until_utc=lease_until_str,
                                was_reclaimed=(str(row["status"]) == "RUNNING"),
                            )
                        )
                return (claimed, recycled)
        except sqlite3.OperationalError as exc:
            if _is_busy_error(exc) and attempt < _LOCKED_MAX_ATTEMPTS - 1:
                time.sleep(_LOCKED_RETRY_BASE_SEC * (attempt + 1))
                continue
            raise
        finally:
            conn.close()
    return ([], 0)  # pragma: no cover


def _find_missing_media(payload_json: str) -> str | None:
    try:
        data = json.loads(payload_json)
    except ValueError:
        return None
    raw_paths = data.get("media_paths") if isinstance(data, dict) else None
    if not isinstance(raw_paths, list):
        return None
    for raw_path in raw_paths:
        if not isinstance(raw_path, str) or not Path(raw_path).is_file():
            return str(raw_path)
    return None


def _apply_job_failure(
    *,
    db_path: Path | str,
    job: ClaimedJob,
    error_code: str,
    error_message: str,
    now_utc: dt.datetime,
) -> PublishResult:
    now_utc_str = format_utc(now_utc)
    category = classify_error_retryability(error_code)

    if category == "media_missing":
        _update_job_status(
            db_path,
            job_id=job.job_id,
            status="FAILED_MEDIA_MISSING",
            now_utc_str=now_utc_str,
            error_code="FAILED_MEDIA_MISSING",
            error_message=error_message,
            lease_until_utc=None,
        )
        return PublishResult(
            job_id=job.job_id,
            status="FAILED_MEDIA_MISSING",
            track_used=None,
            ig_media_id=None,
            ig_permalink=None,
            error_code="FAILED_MEDIA_MISSING",
            error_message=error_message,
        )

    if category == "auth_pause":
        _update_job_status(
            db_path,
            job_id=job.job_id,
            status="PAUSED_AUTH_REQUIRED",
            now_utc_str=now_utc_str,
            error_code=error_code,
            error_message=error_message,
            lease_until_utc=None,
        )
        return PublishResult(
            job_id=job.job_id,
            status="PAUSED_AUTH_REQUIRED",
            track_used=None,
            ig_media_id=None,
            ig_permalink=None,
            error_code=error_code,
            error_message=error_message,
        )

    if category == "retryable" and job.schedule_mode == "local_queue" and job.retry_count < job.max_retries:
        backoff = RETRY_BACKOFF_SECONDS[min(job.retry_count, len(RETRY_BACKOFF_SECONDS) - 1)]
        next_at = format_utc(now_utc + dt.timedelta(seconds=backoff))
        _update_job_status(
            db_path,
            job_id=job.job_id,
            status="SCHEDULED",
            now_utc_str=now_utc_str,
            error_code=error_code,
            error_message=error_message,
            lease_until_utc=None,
            scheduled_at_utc=next_at,
            retry_count=job.retry_count + 1,
        )
        return PublishResult(
            job_id=job.job_id,
            status="SCHEDULED",
            track_used=None,
            ig_media_id=None,
            ig_permalink=None,
            error_code=error_code,
            error_message=error_message,
        )

    _update_job_status(
        db_path,
        job_id=job.job_id,
        status="FAILED",
        now_utc_str=now_utc_str,
        error_code=error_code,
        error_message=error_message,
        lease_until_utc=None,
    )
    return PublishResult(
        job_id=job.job_id,
        status="FAILED",
        track_used=None,
        ig_media_id=None,
        ig_permalink=None,
        error_code=error_code,
        error_message=error_message,
    )


async def run_due_jobs(
    *,
    db_path: Path | str = DEFAULT_DB_PATH,
    storage: TempMediaStorage | None = None,
    graph_client: IgGraphClient | None = None,
    cdp_adapter: InstagramCdpAdapter | None = None,
    allow_cdp_fallback: bool = False,
    runtime_root: Path = DEFAULT_RUNTIME_ROOT,
    inbox_root: Path | None = None,
    templates_dir: Path | str = DEFAULT_TEMPLATES_DIR,
    executor: JobExecutor | None = None,
    limit: int = 50,
    lease_seconds: int = LEASE_DURATION_SECONDS,
    now: dt.datetime | None = None,
) -> WorkerRunReport:
    """Claim and execute all due ``local_queue`` jobs (FR-08, AC-31, AC-33, EC-43, EC-47, EC-48)."""
    now_utc = _ensure_utc(now)
    claimed_jobs, recycled = claim_due_jobs(
        db_path,
        limit=limit,
        lease_seconds=lease_seconds,
        now=now_utc,
    )

    results: list[PublishResult] = []
    for job in claimed_jobs:
        missing_path = _find_missing_media(job.payload_json)
        if missing_path is not None:
            results.append(
                _apply_job_failure(
                    db_path=db_path,
                    job=job,
                    error_code="FAILED_MEDIA_MISSING",
                    error_message=f"缺少原始媒體檔案：{missing_path}",
                    now_utc=now_utc,
                )
            )
            continue

        try:
            if executor is not None:
                res = await executor(job)
            else:
                res = await execute_job(
                    job.job_id,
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
        except DaruiError as exc:
            logger.warning("Job %s raised DaruiError(%s): %s", job.job_id, exc.code, exc.message)
            res = _apply_job_failure(
                db_path=db_path,
                job=job,
                error_code=exc.code,
                error_message=exc.message,
                now_utc=now_utc,
            )
        except (TimeoutError, OSError) as exc:
            logger.warning("Job %s failed with transient error: %s", job.job_id, exc)
            res = _apply_job_failure(
                db_path=db_path,
                job=job,
                error_code="NETWORK_TIMEOUT",
                error_message=str(exc),
                now_utc=now_utc,
            )
        except Exception as exc:
            logger.exception("Job %s failed with unexpected error", job.job_id)
            res = _apply_job_failure(
                db_path=db_path,
                job=job,
                error_code="WORKER_EXECUTION_ERROR",
                error_message=str(exc),
                now_utc=now_utc,
            )
        results.append(res)

    return WorkerRunReport(
        recycled_ig_native=recycled,
        claimed_count=len(claimed_jobs),
        results=results,
        exit_code=compute_worker_exit_code(results),
    )


def cancel_job(
    job_id: str,
    *,
    db_path: Path | str = DEFAULT_DB_PATH,
    now: dt.datetime | None = None,
) -> str:
    """Cancel a ``PENDING_APPROVAL`` or ``SCHEDULED`` job (FR-08)."""
    now_utc_str = format_utc(_ensure_utc(now))
    conn = connect_db(db_path)
    try:
        with transaction(conn, immediate=True):
            row = conn.execute(
                "SELECT status FROM schedule_jobs WHERE job_id = ?",
                (job_id,),
            ).fetchone()
            if row is None:
                raise DaruiError(
                    code="JOB_NOT_FOUND",
                    field="job_id",
                    message=f"找不到排程任務：{job_id}",
                )
            current_status = str(row["status"])
            if current_status == "SCHEDULED_ON_IG":
                raise DaruiError(
                    code="JOB_CANCEL_ON_IG_REQUIRED",
                    field="status",
                    message="SCHEDULED_ON_IG 任務須至 Instagram 官方介面取消",
                )
            if current_status not in CANCELLABLE_STATUSES:
                raise DaruiError(
                    code="INVALID_STATE_TRANSITION",
                    field="status",
                    message=f"無法取消狀態為 {current_status} 的任務",
                )
            conn.execute(
                """
                UPDATE schedule_jobs
                SET status = 'CANCELLED',
                    lease_until_utc = NULL,
                    updated_at_utc = ?
                WHERE job_id = ?
                  AND status IN ('PENDING_APPROVAL', 'SCHEDULED')
                """,
                (now_utc_str, job_id),
            )
            return "CANCELLED"
    finally:
        conn.close()


def retry_job(
    job_id: str,
    *,
    db_path: Path | str = DEFAULT_DB_PATH,
    scheduled_at: str | dt.datetime | None = None,
    ttl_seconds: int = TOKEN_TTL_SECONDS,
    templates_dir: Path | str | None = None,
    now: dt.datetime | None = None,
) -> StageResult:
    """Reset a terminal/paused/cancelled job to ``PENDING_APPROVAL`` with a fresh token (FR-08)."""
    now_utc = _ensure_utc(now)
    now_utc_str = format_utc(now_utc)

    conn = connect_db(db_path)
    try:
        with transaction(conn, immediate=True):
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

            current_status = str(row["status"])
            if current_status not in RETRYABLE_JOB_STATUSES:
                raise DaruiError(
                    code="INVALID_STATE_TRANSITION",
                    field="status",
                    message=f"無法從狀態 {current_status} 人工重試任務",
                )

            payload = PostPayload.model_validate(json.loads(str(row["payload_json"])))
            options = ExecutionOptions.model_validate(
                json.loads(str(row["execution_options_json"]))
            )
            schedule_mode = str(row["schedule_mode"])
            new_scheduled_at_utc = str(row["scheduled_at_utc"])
            payload_updated = False

            if schedule_mode == "ig_native":
                if scheduled_at is None:
                    raise DaruiError(
                        code="SCHEDULE_TIME_REQUIRED",
                        field="schedule_at",
                        message="ig_native 任務人工重試必須重新指定符合 +20m ~ +75d 之 schedule_at",
                    )
                target_dt = (
                    _ensure_utc(scheduled_at)
                    if isinstance(scheduled_at, dt.datetime)
                    else parse_utc(scheduled_at)
                )
                _validate_ig_native_window(target_dt, now_utc)
                new_scheduled_at_utc = format_utc(target_dt)
                payload = payload.model_copy(update={"schedule_at": new_scheduled_at_utc})
                payload_updated = True
            else:
                if scheduled_at is not None:
                    target_dt = (
                        _ensure_utc(scheduled_at)
                        if isinstance(scheduled_at, dt.datetime)
                        else parse_utc(scheduled_at)
                    )
                    new_scheduled_at_utc = format_utc(target_dt)
                    payload = payload.model_copy(update={"schedule_at": new_scheduled_at_utc})
                    payload_updated = True
                elif new_scheduled_at_utc < now_utc_str:
                    new_scheduled_at_utc = now_utc_str
                    payload = payload.model_copy(update={"schedule_at": now_utc_str})
                    payload_updated = True

            if payload_updated:
                new_payload_json = json.dumps(
                    payload.model_dump(mode="json"),
                    ensure_ascii=False,
                    sort_keys=True,
                )
                new_payload_sha256 = compute_payload_sha256(payload, options)
            else:
                new_payload_json = str(row["payload_json"])
                new_payload_sha256 = str(row["payload_sha256"])

            conn.execute(
                """
                UPDATE schedule_jobs
                SET status = 'PENDING_APPROVAL',
                    payload_json = ?,
                    payload_sha256 = ?,
                    scheduled_at_utc = ?,
                    lease_until_utc = NULL,
                    retry_count = 0,
                    last_error_code = NULL,
                    last_error_message = NULL,
                    updated_at_utc = ?
                WHERE job_id = ?
                """,
                (
                    new_payload_json,
                    new_payload_sha256,
                    new_scheduled_at_utc,
                    now_utc_str,
                    job_id,
                ),
            )
            issued = issue_approval_token_in_tx(
                conn,
                job_id=job_id,
                payload_sha256=new_payload_sha256,
                ttl_seconds=ttl_seconds,
                now=now_utc,
            )
    finally:
        conn.close()

    preview_caption = ""
    if templates_dir is not None:
        preview_caption = render_caption(
            payload.template_id,
            payload,
            templates_dir=templates_dir,
        ).text

    return StageResult(
        job_id=job_id,
        confirm_token=issued.confirm_token,
        payload_sha256=new_payload_sha256,
        expires_at_utc=issued.expires_at_utc,
        preview_caption=preview_caption,
    )


__all__ = [
    "AUTH_PAUSE_ERROR_CODES",
    "CANCELLABLE_STATUSES",
    "ClaimedJob",
    "DEFAULT_MAX_RETRIES",
    "ErrorCategory",
    "JobExecutor",
    "LEASE_DURATION_SECONDS",
    "RETRYABLE_ERROR_CODES",
    "RETRYABLE_JOB_STATUSES",
    "RETRY_BACKOFF_SECONDS",
    "WorkerRunReport",
    "cancel_job",
    "claim_due_jobs",
    "classify_error_retryability",
    "compute_staggered_schedule",
    "compute_worker_exit_code",
    "recycle_crashed_ig_native_jobs",
    "retry_job",
    "run_due_jobs",
]
