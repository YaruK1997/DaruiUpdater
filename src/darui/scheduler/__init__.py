"""Scheduler service, macOS launchd plist generation, and job lifecycle helpers (FR-08)."""

from darui.scheduler.launchd import (
    TOKEN_REFRESH_INTERVAL_SECONDS,
    TOKEN_REFRESH_LABEL,
    WORKER_INTERVAL_SECONDS,
    WORKER_LABEL,
    build_token_refresh_plist,
    build_worker_plist,
    install_launchd_plists,
    render_plist_xml,
)
from darui.scheduler.service import (
    LEASE_DURATION_SECONDS,
    RETRY_BACKOFF_SECONDS,
    ClaimedJob,
    WorkerRunReport,
    cancel_job,
    claim_due_jobs,
    classify_error_retryability,
    compute_staggered_schedule,
    compute_worker_exit_code,
    recycle_crashed_ig_native_jobs,
    retry_job,
    run_due_jobs,
)

__all__ = [
    "ClaimedJob",
    "LEASE_DURATION_SECONDS",
    "RETRY_BACKOFF_SECONDS",
    "TOKEN_REFRESH_INTERVAL_SECONDS",
    "TOKEN_REFRESH_LABEL",
    "WORKER_INTERVAL_SECONDS",
    "WORKER_LABEL",
    "WorkerRunReport",
    "build_token_refresh_plist",
    "build_worker_plist",
    "cancel_job",
    "claim_due_jobs",
    "classify_error_retryability",
    "compute_staggered_schedule",
    "compute_worker_exit_code",
    "install_launchd_plists",
    "recycle_crashed_ig_native_jobs",
    "render_plist_xml",
    "retry_job",
    "run_due_jobs",
]
