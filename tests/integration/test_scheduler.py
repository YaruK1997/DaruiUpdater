"""Integration tests for scheduler service, launchd plists, and CLI (AC-31..33, EC-43..48, NFR-08)."""

from __future__ import annotations

import datetime as dt
import json
import math
import multiprocessing
import plistlib
import stat
import sys
import types
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from darui.cli import main as cli_main
from darui.core.schemas import DaruiError, ExecutionOptions, PostPayload
from darui.execution.ig_graph_client import IgGraphClient, TokenRecord, load_token, save_token_atomic
from darui.execution.router import PublishResult, confirm_job, stage_job
from darui.scheduler.launchd import (
    TOKEN_REFRESH_INTERVAL_SECONDS,
    TOKEN_REFRESH_LABEL,
    TOKEN_REFRESH_PLIST_FILENAME,
    WORKER_INTERVAL_SECONDS,
    WORKER_LABEL,
    WORKER_PLIST_FILENAME,
    build_token_refresh_plist,
    build_worker_plist,
    install_launchd_plists,
    render_plist_xml,
)
from darui.scheduler.service import (
    RETRY_BACKOFF_SECONDS,
    ClaimedJob,
    cancel_job,
    claim_due_jobs,
    classify_error_retryability,
    compute_staggered_schedule,
    compute_worker_exit_code,
    recycle_crashed_ig_native_jobs,
    retry_job,
    run_due_jobs,
)
from darui.storage.db import connect_db, format_utc, init_db, transaction
from darui.storage.history import list_publish_history
from darui.storage.temp_storage import StorageHealth, TempUploadResult

REPO_ROOT = Path(__file__).resolve().parents[2]
TEMPLATES_DIR = REPO_ROOT / "templates"
CALENDAR_PATH = REPO_ROOT / "config" / "events_calendar.yaml"
BASE_NOW = dt.datetime(2026, 12, 25, 10, 0, 0, tzinfo=dt.timezone.utc)
FAKE_TOKEN = "IGQVJ_SCHEDULER_TEST_SECRET_TOKEN"
IG_USER_ID = "17841400000000099"


def _make_images(folder: Path, count: int = 1) -> list[Path]:
    folder.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for idx in range(count):
        path = folder / f"img_{idx:02d}.jpg"
        Image.new("RGB", (200, 250), (30 + idx * 40, 90, 150)).save(path, format="JPEG", quality=85)
        paths.append(path)
    return paths


def _make_payload(
    media_paths: Sequence[Path],
    *,
    schedule_mode: str = "local_queue",
    schedule_at: str | None = None,
    event_code: str = "FF44",
    day_num: int = 1,
    year: int = 2026,
    month_abbr: str = "Dec.",
    day: int = 25,
) -> PostPayload:
    return PostPayload(
        template_id="ig_cosplay_event_v1",
        coser_handle="demo_coser",
        collaborator="yaru_tsukumo",
        photo_tag_handles=[],
        photo_tag_scope="first",
        year=year,
        month_abbr=month_abbr,  # type: ignore[arg-type]
        day=day,
        event_code=event_code,
        day_num=day_num,
        work_name="TestWork",
        character_name="TestChar",
        extra_hashtags=[f"#{event_code}"],
        mentions=[],
        mention_mode="typeahead",
        media_paths=list(media_paths),
        aspect_ratio="4:5",
        user_tags=[],
        schedule_mode=schedule_mode,  # type: ignore[arg-type]
        schedule_at=schedule_at,
    )


def _fetch_job_row(db_path: Path, job_id: str) -> dict[str, Any]:
    conn = connect_db(db_path)
    try:
        row = conn.execute("SELECT * FROM schedule_jobs WHERE job_id = ?", (job_id,)).fetchone()
        assert row is not None
        return dict(row)
    finally:
        conn.close()


def _set_job_fields(db_path: Path, job_id: str, **fields: Any) -> None:
    cols = ", ".join(f"{k} = ?" for k in fields)
    vals = [*fields.values(), job_id]
    conn = connect_db(db_path)
    try:
        with transaction(conn, immediate=True):
            conn.execute(f"UPDATE schedule_jobs SET {cols} WHERE job_id = ?", vals)
    finally:
        conn.close()


class _FakePublishableStorage:
    backend = "fake_r2"

    def __init__(self) -> None:
        self.upload_calls: list[str] = []
        self.delete_calls: list[str] = []

    async def upload(self, local_path: Path, object_key: str) -> TempUploadResult:
        self.upload_calls.append(object_key)
        return TempUploadResult(
            object_key=object_key,
            public_url=f"https://www.instagram.com/mock-cdn/{object_key}",
            storage_backend=self.backend,
            cleanup_status="pending",
        )

    async def delete(self, object_key: str) -> None:
        self.delete_calls.append(object_key)

    async def health_check(self) -> StorageHealth:
        return StorageHealth(backend=self.backend, ok=True, publishable=True, detail="ok")


def _make_success_graph_client(media_id: str = "17900000000001") -> IgGraphClient:
    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "POST" and path.endswith("/media"):
            return httpx.Response(200, json={"id": "creation_1"})
        if request.method == "GET" and path.endswith("/creation_1"):
            return httpx.Response(200, json={"status_code": "FINISHED", "status": "ok"})
        if request.method == "POST" and path.endswith("/media_publish"):
            return httpx.Response(200, json={"id": media_id})
        if request.method == "GET" and path.endswith(f"/{media_id}"):
            return httpx.Response(
                200,
                json={"id": media_id, "permalink": f"https://www.instagram.com/p/{media_id}/"},
            )
        return httpx.Response(404, json={"error": {"message": f"unexpected {request.url}"}})

    return IgGraphClient(
        access_token=FAKE_TOKEN,
        ig_user_id=IG_USER_ID,
        poll_interval_sec=0.0,
        retry_delays=(0.0, 0.0),
        transport=httpx.MockTransport(handler),
    )


async def _stage_and_schedule(
    tmp_path: Path,
    db_path: Path,
    *,
    fp_char: str = "a",
    schedule_at: str | None = None,
    now: dt.datetime = BASE_NOW,
) -> tuple[str, list[Path]]:
    images = _make_images(tmp_path / f"batch_{fp_char}")
    payload = _make_payload(images, schedule_at=schedule_at)
    opts = ExecutionOptions(execution_mode="official_api", dry_run=False, force_redraft=True)
    staged = stage_job(
        payload,
        opts,
        db_path=db_path,
        fingerprint_sha256=fp_char * 64,
        templates_dir=TEMPLATES_DIR,
        now=now,
    )
    res = await confirm_job(
        staged.job_id,
        staged.confirm_token,
        db_path=db_path,
        templates_dir=TEMPLATES_DIR,
        now=now,
    )
    assert res.status == "SCHEDULED"
    return staged.job_id, images


# Top-level worker for multiprocessing test (must be picklable under spawn).
def _mp_worker_run_due(
    db_path_str: str,
    now_iso: str,
    barrier: Any,
    result_queue: Any,
) -> None:
    import asyncio

    now_dt = dt.datetime.fromisoformat(now_iso)
    barrier.wait()

    async def _exec(job: ClaimedJob) -> PublishResult:
        await asyncio.sleep(0.05)
        return PublishResult(
            job_id=job.job_id,
            status="PUBLISHED",
            track_used="official_api",
            ig_media_id="mp_media_1",
            ig_permalink="https://www.instagram.com/p/mp_media_1/",
        )

    report = asyncio.run(run_due_jobs(db_path=Path(db_path_str), executor=_exec, now=now_dt))
    result_queue.put((report.claimed_count, [r.job_id for r in report.results], report.exit_code))


@pytest.mark.asyncio
async def test_ac31_claims_scheduled_and_expired_running_jobs(tmp_path: Path) -> None:
    """AC-31: worker claims both due SCHEDULED and lease-expired RUNNING jobs."""
    db_path = tmp_path / "darui.db"
    init_db(db_path)

    due_id, _ = await _stage_and_schedule(tmp_path, db_path, fp_char="1")
    expired_id, _ = await _stage_and_schedule(tmp_path, db_path, fp_char="2")
    future_id, _ = await _stage_and_schedule(
        tmp_path,
        db_path,
        fp_char="3",
        schedule_at=format_utc(BASE_NOW + dt.timedelta(hours=2)),
    )
    active_id, _ = await _stage_and_schedule(tmp_path, db_path, fp_char="4")

    _set_job_fields(
        db_path,
        expired_id,
        status="RUNNING",
        lease_until_utc=format_utc(BASE_NOW - dt.timedelta(seconds=5)),
    )
    _set_job_fields(
        db_path,
        active_id,
        status="RUNNING",
        lease_until_utc=format_utc(BASE_NOW + dt.timedelta(seconds=300)),
    )

    storage = _FakePublishableStorage()
    graph = _make_success_graph_client("17911111111111")
    report = await run_due_jobs(
        db_path=db_path,
        storage=storage,
        graph_client=graph,
        runtime_root=tmp_path / "runtime",
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )

    assert report.exit_code == 0
    assert report.claimed_count == 2
    assert {r.job_id for r in report.results} == {due_id, expired_id}
    assert all(r.status == "PUBLISHED" for r in report.results)
    assert _fetch_job_row(db_path, due_id)["status"] == "PUBLISHED"
    assert _fetch_job_row(db_path, expired_id)["status"] == "PUBLISHED"
    assert _fetch_job_row(db_path, future_id)["status"] == "SCHEDULED"
    assert _fetch_job_row(db_path, active_id)["status"] == "RUNNING"
    assert len(list_publish_history(db_path)) == 2


def test_ec48_multiprocessing_two_workers_execute_job_only_once(tmp_path: Path) -> None:
    """EC-48: two separate OS processes calling run_due_jobs claim a single job only once."""
    import asyncio

    db_path = tmp_path / "darui.db"
    init_db(db_path)

    job_id, _ = asyncio.run(_stage_and_schedule(tmp_path, db_path, fp_char="e"))

    ctx = multiprocessing.get_context("spawn")
    barrier = ctx.Barrier(2)
    queue = ctx.Queue()
    p1 = ctx.Process(target=_mp_worker_run_due, args=(str(db_path), BASE_NOW.isoformat(), barrier, queue))
    p2 = ctx.Process(target=_mp_worker_run_due, args=(str(db_path), BASE_NOW.isoformat(), barrier, queue))
    p1.start()
    p2.start()
    p1.join(timeout=15)
    p2.join(timeout=15)

    assert p1.exitcode == 0
    assert p2.exitcode == 0
    outcomes = [queue.get(timeout=5), queue.get(timeout=5)]
    counts = sorted(item[0] for item in outcomes)
    assert counts == [0, 1]
    executed_ids = [jid for _, ids, _ in outcomes for jid in ids]
    assert executed_ids == [job_id]


def test_ac32_ec44_ig_native_window_and_stagger_validation(tmp_path: Path) -> None:
    """AC-32 / EC-44: ig_native range [+20m, +75d] and finite positive interval_hours."""
    db_path = tmp_path / "darui.db"
    init_db(db_path)
    images = _make_images(tmp_path / "batch_native")
    opts = ExecutionOptions(execution_mode="ig_native", dry_run=False)

    for delta in (dt.timedelta(minutes=10), dt.timedelta(days=76)):
        bad_payload = _make_payload(
            images,
            schedule_mode="ig_native",
            schedule_at=format_utc(BASE_NOW + delta),
        )
        with pytest.raises(DaruiError) as exc_info:
            stage_job(
                bad_payload,
                opts,
                db_path=db_path,
                fingerprint_sha256="b" * 64,
                templates_dir=TEMPLATES_DIR,
                now=BASE_NOW,
            )
        assert exc_info.value.code == "IG_NATIVE_SCHEDULE_OUT_OF_RANGE"

    conn = connect_db(db_path)
    try:
        assert conn.execute("SELECT COUNT(*) FROM schedule_jobs").fetchone()[0] == 0
    finally:
        conn.close()

    # compute_staggered_schedule invalid intervals
    for bad_interval in (0, -2, math.nan, math.inf, True):
        with pytest.raises(DaruiError) as exc_info:
            compute_staggered_schedule(["b1"], BASE_NOW + dt.timedelta(hours=1), bad_interval)  # type: ignore[arg-type]
        assert exc_info.value.code == "INVALID_INTERVAL"

    # compute_staggered_schedule sorts ascending by batch_id
    assigned = compute_staggered_schedule(
        ["z_batch", "a_batch", "m_batch"],
        BASE_NOW + dt.timedelta(hours=1),
        2.0,
        schedule_mode="ig_native",
        now=BASE_NOW,
    )
    assert list(assigned.keys()) == ["a_batch", "m_batch", "z_batch"]
    assert assigned["a_batch"] == format_utc(BASE_NOW + dt.timedelta(hours=1))
    assert assigned["m_batch"] == format_utc(BASE_NOW + dt.timedelta(hours=3))
    assert assigned["z_batch"] == format_utc(BASE_NOW + dt.timedelta(hours=5))

    # ig_native stagger overflowing +75d rejects entire batch
    with pytest.raises(DaruiError) as exc_info:
        compute_staggered_schedule(
            ["b1", "b2"],
            BASE_NOW + dt.timedelta(days=74, hours=23),
            2.0,
            schedule_mode="ig_native",
            now=BASE_NOW,
        )
    assert exc_info.value.code == "IG_NATIVE_SCHEDULE_OUT_OF_RANGE"


@pytest.mark.asyncio
async def test_ac33_ec47_missing_source_media_no_retry_no_upload(tmp_path: Path) -> None:
    """AC-33 / EC-47: missing source media transitions to FAILED_MEDIA_MISSING without upload/API."""
    db_path = tmp_path / "darui.db"
    init_db(db_path)
    job_id, images = await _stage_and_schedule(tmp_path, db_path, fp_char="m")
    images[0].unlink()

    storage = _FakePublishableStorage()
    called = False

    async def _should_not_run(_job: ClaimedJob) -> PublishResult:
        nonlocal called
        called = True
        raise AssertionError("executor must not run when media is missing")

    report = await run_due_jobs(
        db_path=db_path,
        storage=storage,
        executor=_should_not_run,
        now=BASE_NOW,
    )
    assert not called
    assert storage.upload_calls == []
    assert report.exit_code == 1
    assert report.results[0].status == "FAILED_MEDIA_MISSING"
    row = _fetch_job_row(db_path, job_id)
    assert row["status"] == "FAILED_MEDIA_MISSING"
    assert row["retry_count"] == 0


@pytest.mark.asyncio
async def test_ec43_no_due_jobs_returns_exit_code_zero(tmp_path: Path) -> None:
    """EC-43: empty queue or no due jobs returns exit code 0."""
    db_path = tmp_path / "darui.db"
    init_db(db_path)
    report = await run_due_jobs(db_path=db_path, now=BASE_NOW)
    assert report.claimed_count == 0
    assert report.recycled_ig_native == 0
    assert report.exit_code == 0


@pytest.mark.asyncio
async def test_recycle_crashed_ig_native_jobs_never_reclaimed(tmp_path: Path) -> None:
    """Crashed ig_native RUNNING job with expired lease becomes FAILED(IG_NATIVE_CRASH_TIMEOUT)."""
    db_path = tmp_path / "darui.db"
    init_db(db_path)
    images = _make_images(tmp_path / "ig_crash")
    payload = _make_payload(
        images,
        schedule_mode="ig_native",
        schedule_at=format_utc(BASE_NOW + dt.timedelta(hours=2)),
    )
    staged = stage_job(
        payload,
        ExecutionOptions(execution_mode="ig_native", dry_run=False),
        db_path=db_path,
        fingerprint_sha256="c" * 64,
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )
    _set_job_fields(
        db_path,
        staged.job_id,
        status="RUNNING",
        lease_until_utc=format_utc(BASE_NOW - dt.timedelta(seconds=10)),
    )

    claimed, recycled = claim_due_jobs(db_path, now=BASE_NOW)
    assert claimed == []
    assert recycled == 1
    row = _fetch_job_row(db_path, staged.job_id)
    assert row["status"] == "FAILED"
    assert row["last_error_code"] == "IG_NATIVE_CRASH_TIMEOUT"
    assert row["lease_until_utc"] is None
    assert recycle_crashed_ig_native_jobs(db_path, now=BASE_NOW) == 0


@pytest.mark.asyncio
async def test_retry_backoff_exhaustion_non_retryable_and_auth_pause(tmp_path: Path) -> None:
    """Retry backoff is 300s/900s/1800s then FAILED; non-retryable -> FAILED; auth -> PAUSED_AUTH_REQUIRED."""
    db_path = tmp_path / "darui.db"
    init_db(db_path)

    retry_id, _ = await _stage_and_schedule(tmp_path, db_path, fp_char="r")
    cur_now = BASE_NOW
    for idx, expected_backoff in enumerate(RETRY_BACKOFF_SECONDS):
        async def _fail_retryable(_job: ClaimedJob) -> PublishResult:
            raise DaruiError(code="GRAPH_API_UNAVAILABLE", message="503 unavailable")

        rep = await run_due_jobs(db_path=db_path, executor=_fail_retryable, now=cur_now)
        assert rep.exit_code == 0
        assert rep.results[0].status == "SCHEDULED"
        row = _fetch_job_row(db_path, retry_id)
        assert row["retry_count"] == idx + 1
        assert row["scheduled_at_utc"] == format_utc(cur_now + dt.timedelta(seconds=expected_backoff))
        cur_now = cur_now + dt.timedelta(seconds=expected_backoff)

    # 4th failure after max_retries=3 -> FAILED
    async def _fail_exhausted(_job: ClaimedJob) -> PublishResult:
        raise DaruiError(code="TEMP_STORAGE_UPLOAD_FAILED", message="upload failed")

    rep_final = await run_due_jobs(db_path=db_path, executor=_fail_exhausted, now=cur_now)
    assert rep_final.exit_code == 1
    assert _fetch_job_row(db_path, retry_id)["status"] == "FAILED"

    # Non-retryable error -> immediate FAILED
    nr_id, _ = await _stage_and_schedule(tmp_path, db_path, fp_char="n")

    async def _fail_nr(_job: ClaimedJob) -> PublishResult:
        raise DaruiError(code="MOCK_STORAGE_NOT_PUBLISHABLE", message="mock")

    rep_nr = await run_due_jobs(db_path=db_path, executor=_fail_nr, now=BASE_NOW)
    assert rep_nr.exit_code == 1
    assert _fetch_job_row(db_path, nr_id)["status"] == "FAILED"
    assert _fetch_job_row(db_path, nr_id)["retry_count"] == 0

    # Auth pause error -> PAUSED_AUTH_REQUIRED with exit code 2
    auth_id, _ = await _stage_and_schedule(tmp_path, db_path, fp_char="u")

    async def _fail_auth(_job: ClaimedJob) -> PublishResult:
        raise DaruiError(code="PAUSED_AUTH_REQUIRED", message="401 invalid token")

    rep_auth = await run_due_jobs(db_path=db_path, executor=_fail_auth, now=BASE_NOW)
    assert rep_auth.exit_code == 2
    assert _fetch_job_row(db_path, auth_id)["status"] == "PAUSED_AUTH_REQUIRED"

    # TimeoutError -> retryable
    to_id, _ = await _stage_and_schedule(tmp_path, db_path, fp_char="t")

    async def _fail_timeout(_job: ClaimedJob) -> PublishResult:
        raise TimeoutError("socket timed out")

    rep_to = await run_due_jobs(db_path=db_path, executor=_fail_timeout, now=BASE_NOW)
    assert rep_to.exit_code == 0
    assert _fetch_job_row(db_path, to_id)["status"] == "SCHEDULED"

    # Error classification helper & exit code priority 2 > 1 > 0
    assert classify_error_retryability("HTTP_429") == "retryable"
    assert classify_error_retryability("HTTP_401") == "auth_pause"
    assert classify_error_retryability("FAILED_MEDIA_MISSING") == "media_missing"
    assert classify_error_retryability("HTTP_400") == "non_retryable"
    assert (
        compute_worker_exit_code(
            [
                PublishResult("j1", "PUBLISHED", "official_api", None, None),
                PublishResult("j2", "FAILED", "official_api", None, None),
                PublishResult("j3", "PAUSED_AUTH_REQUIRED", "official_api", None, None),
            ]
        )
        == 2
    )


@pytest.mark.asyncio
async def test_cancel_and_retry_job_lifecycle(tmp_path: Path) -> None:
    """cancel_job and retry_job follow FR-08 transition rules and issue fresh tokens."""
    db_path = tmp_path / "darui.db"
    init_db(db_path)

    job_id, _ = await _stage_and_schedule(tmp_path, db_path, fp_char="k")
    assert cancel_job(job_id, db_path=db_path, now=BASE_NOW) == "CANCELLED"
    assert _fetch_job_row(db_path, job_id)["status"] == "CANCELLED"

    # Cancelling already CANCELLED fails
    with pytest.raises(DaruiError) as exc_info:
        cancel_job(job_id, db_path=db_path, now=BASE_NOW)
    assert exc_info.value.code == "INVALID_STATE_TRANSITION"

    # Cancelling missing job fails
    with pytest.raises(DaruiError) as exc_info:
        cancel_job("job_nonexistent", db_path=db_path, now=BASE_NOW)
    assert exc_info.value.code == "JOB_NOT_FOUND"

    # Retry local_queue job with past scheduled_at bumps it to now and resets retry_count
    later = BASE_NOW + dt.timedelta(hours=1)
    _set_job_fields(db_path, job_id, retry_count=2, last_error_code="GRAPH_API_UNAVAILABLE")
    retried = retry_job(
        job_id,
        db_path=db_path,
        templates_dir=TEMPLATES_DIR,
        now=later,
    )
    row = _fetch_job_row(db_path, job_id)
    assert row["status"] == "PENDING_APPROVAL"
    assert row["retry_count"] == 0
    assert row["last_error_code"] is None
    assert row["scheduled_at_utc"] == format_utc(later)
    assert retried.payload_sha256 == row["payload_sha256"]
    assert retried.confirm_token
    assert retried.preview_caption

    # Confirming the fresh token succeeds
    conf = await confirm_job(job_id, retried.confirm_token, db_path=db_path, templates_dir=TEMPLATES_DIR, now=later)
    assert conf.status == "SCHEDULED"

    # ig_native cannot be cancelled via cancel_job
    ig_images = _make_images(tmp_path / "ig_retry")
    ig_payload = _make_payload(
        ig_images,
        schedule_mode="ig_native",
        schedule_at=format_utc(BASE_NOW + dt.timedelta(days=1)),
    )
    ig_staged = stage_job(
        ig_payload,
        ExecutionOptions(execution_mode="ig_native", dry_run=False),
        db_path=db_path,
        fingerprint_sha256="d" * 64,
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )
    _set_job_fields(db_path, ig_staged.job_id, status="SCHEDULED_ON_IG")
    with pytest.raises(DaruiError) as exc_info:
        cancel_job(ig_staged.job_id, db_path=db_path, now=BASE_NOW)
    assert exc_info.value.code == "JOB_CANCEL_ON_IG_REQUIRED"

    # ig_native retry requires new valid scheduled_at
    _set_job_fields(db_path, ig_staged.job_id, status="FAILED")
    with pytest.raises(DaruiError) as exc_info:
        retry_job(ig_staged.job_id, db_path=db_path, now=BASE_NOW)
    assert exc_info.value.code == "SCHEDULE_TIME_REQUIRED"

    new_sched = BASE_NOW + dt.timedelta(days=3)
    ig_retried = retry_job(ig_staged.job_id, db_path=db_path, scheduled_at=new_sched, now=BASE_NOW)
    ig_row = _fetch_job_row(db_path, ig_staged.job_id)
    assert ig_row["status"] == "PENDING_APPROVAL"
    assert ig_row["scheduled_at_utc"] == format_utc(new_sched)
    assert ig_retried.payload_sha256 == ig_row["payload_sha256"]


def test_nfr08_launchd_plist_generation_and_install(tmp_path: Path) -> None:
    """NFR-08: plistlib-serialized launchd plists with 300s / 30d intervals and log paths."""
    project_root = tmp_path / "proj"
    agents_dir = tmp_path / "LaunchAgents"
    worker = build_worker_plist(project_root=project_root, python_executable="/usr/bin/python3")
    refresh = build_token_refresh_plist(project_root=project_root, python_executable="/usr/bin/python3")

    assert worker["Label"] == WORKER_LABEL
    assert worker["StartInterval"] == WORKER_INTERVAL_SECONDS == 300
    assert worker["ProgramArguments"] == ["/usr/bin/python3", "-m", "darui.cli", "worker", "run-due"]
    assert ".runtime/logs/launchd_worker.out.log" in worker["StandardOutPath"]
    assert ".runtime/logs/launchd_worker.err.log" in worker["StandardErrorPath"]

    assert refresh["Label"] == TOKEN_REFRESH_LABEL
    assert refresh["StartInterval"] == TOKEN_REFRESH_INTERVAL_SECONDS == 30 * 86_400
    assert refresh["ProgramArguments"] == [
        "/usr/bin/python3",
        "-m",
        "darui.cli",
        "auth",
        "refresh-token",
    ]
    assert ".runtime/logs/launchd_token_refresh.out.log" in refresh["StandardOutPath"]
    assert ".runtime/logs/launchd_token_refresh.err.log" in refresh["StandardErrorPath"]

    # Round-trip valid XML via plistlib
    parsed = plistlib.loads(render_plist_xml(worker))
    assert parsed == worker

    with pytest.raises(ValueError):
        build_worker_plist(interval_seconds=0)
    with pytest.raises(ValueError):
        build_token_refresh_plist(interval_seconds=-1)

    # Not written until explicitly called
    assert not agents_dir.exists()
    installed = install_launchd_plists(
        launch_agents_dir=agents_dir,
        project_root=project_root,
        python_executable="/usr/bin/python3",
    )
    assert [p.name for p in installed] == [WORKER_PLIST_FILENAME, TOKEN_REFRESH_PLIST_FILENAME]
    for path in installed:
        assert path.is_file()
        assert stat.S_IMODE(path.stat().st_mode) == 0o644
        data = plistlib.loads(path.read_bytes())
        assert "ProgramArguments" in data
    assert (project_root / ".runtime" / "logs").is_dir()


def test_ec46_cli_auth_refresh_token_and_subcommands(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    """EC-46 & CLI: scan, verify, worker run-due, auth refresh-token, launchd install, tui."""
    # EC-46: timeout preserves original token and returns exit code 1
    token_path = tmp_path / "ig_api_token.json"
    orig_record = TokenRecord(
        access_token=FAKE_TOKEN,
        ig_user_id=IG_USER_ID,
        expires_at_utc=format_utc(BASE_NOW + dt.timedelta(days=10)),
    )
    save_token_atomic(orig_record, token_path)

    async def _raise_unavailable(**_kwargs: Any) -> TokenRecord:
        raise DaruiError(code="GRAPH_API_UNAVAILABLE", message=f"timeout with {FAKE_TOKEN}")

    monkeypatch.setattr("darui.cli.refresh_token", _raise_unavailable)
    rc = cli_main(["auth", "refresh-token", "--token-path", str(token_path), "--force"])
    assert rc == 1
    err = capsys.readouterr().err
    assert FAKE_TOKEN not in err
    assert load_token(token_path) == orig_record

    # Auth pause returns exit code 2
    async def _raise_auth(**_kwargs: Any) -> TokenRecord:
        raise DaruiError(code="PAUSED_AUTH_REQUIRED", message="token expired")

    monkeypatch.setattr("darui.cli.refresh_token", _raise_auth)
    assert cli_main(["auth", "refresh-token", "--token-path", str(token_path)]) == 2
    capsys.readouterr()

    # Success returns 0 without printing token
    async def _ok_refresh(**_kwargs: Any) -> TokenRecord:
        return orig_record

    monkeypatch.setattr("darui.cli.refresh_token", _ok_refresh)
    assert cli_main(["auth", "refresh-token", "--token-path", str(token_path)]) == 0
    out = capsys.readouterr().out
    assert FAKE_TOKEN not in out
    assert json.loads(out)["status"] == "ok"

    # worker run-due on fresh DB -> exit code 0 (EC-43)
    db_path = tmp_path / "cli.db"
    assert cli_main(["worker", "run-due", "--db-path", str(db_path), "--token-path", str(tmp_path / "missing.json")]) == 0
    assert json.loads(capsys.readouterr().out)["claimed_count"] == 0

    # launchd install via CLI
    agents_dir = tmp_path / "cli_agents"
    assert (
        cli_main(
            [
                "launchd",
                "install",
                "--launch-agents-dir",
                str(agents_dir),
                "--project-root",
                str(tmp_path),
            ]
        )
        == 0
    )
    assert len(json.loads(capsys.readouterr().out)["installed"]) == 2

    # scan & verify via CLI
    inbox = tmp_path / "inbox"
    batch_dir = inbox / "CWT74_Demo"
    _make_images(batch_dir, count=1)
    (batch_dir / "batch_meta.yaml").write_text(
        "\n".join(
            [
                "coser_handle: demo_coser",
                "year: 2026",
                "month_abbr: Dec.",
                "day: 25",
                "event_code: FF44",
                "day_num: 1",
                "extra_hashtags:",
                '  - "#FF44"',
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    assert (
        cli_main(
            [
                "scan",
                "--inbox-dir",
                str(inbox),
                "--db-path",
                str(db_path),
                "--calendar-path",
                str(CALENDAR_PATH),
            ]
        )
        == 0
    )
    scan_data = json.loads(capsys.readouterr().out)
    assert scan_data["batch_count"] == 1

    # verify missing batch -> 1
    assert (
        cli_main(
            [
                "verify",
                "nonexistent",
                "--inbox-dir",
                str(inbox),
                "--db-path",
                str(db_path),
                "--calendar-path",
                str(CALENDAR_PATH),
                "--templates-dir",
                str(TEMPLATES_DIR),
            ]
        )
        == 1
    )
    capsys.readouterr()

    # verify existing batch runs cleanly (returns 0 or 1 depending on calendar entry date)
    verify_rc = cli_main(
        [
            "verify",
            "CWT74_Demo",
            "--inbox-dir",
            str(inbox),
            "--db-path",
            str(db_path),
            "--calendar-path",
            str(CALENDAR_PATH),
            "--templates-dir",
            str(TEMPLATES_DIR),
        ]
    )
    verify_data = json.loads(capsys.readouterr().out)
    assert verify_data["batch_id"] == "CWT74_Demo"
    assert verify_rc in (0, 1)

    # tui lazy import (mocked module)
    fake_tui_mod = types.ModuleType("darui.tui.app")
    tui_called = {"ok": False}

    def _fake_run_tui() -> None:
        tui_called["ok"] = True

    fake_tui_mod.run_tui = _fake_run_tui  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "darui.tui.app", fake_tui_mod)
    assert cli_main(["tui"]) == 0
    assert tui_called["ok"] is True

    # tui when module missing returns 1 cleanly
    monkeypatch.setitem(sys.modules, "darui.tui.app", None)  # type: ignore[arg-type]
    assert cli_main(["tui"]) == 1
    capsys.readouterr()
