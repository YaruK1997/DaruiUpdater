"""Unit tests for SQLite storage, single-use approval tokens, and publish history.

Covers: AC-25, AC-27, AC-29, AC-30, EC-36, EC-40, EC-41, EC-45, EC-49, NFR-04.
"""

from __future__ import annotations

import base64
import concurrent.futures
import datetime as dt
import hashlib
import json
import os
import sqlite3
import stat
import threading
from pathlib import Path
from unittest.mock import patch

import pytest

from darui.core.schemas import DaruiError, ExecutionOptions, PostPayload
from darui.storage.approvals import (
    TOKEN_TTL_SECONDS,
    compute_payload_sha256,
    consume_approval_token,
    generate_confirm_token,
    hash_confirm_token,
    issue_approval_token,
)
from darui.storage.db import (
    BUSY_TIMEOUT_MS,
    DB_FILE_MODE,
    EXPECTED_TABLES,
    connect_db,
    enforce_db_permissions,
    format_utc,
    init_db,
    parse_utc,
    transaction,
)
from darui.storage.history import (
    compute_batch_fingerprint,
    compute_file_sha256,
    compute_fingerprint_sha256,
    has_published,
    list_publish_history,
    next_repost_seq,
    record_publish,
)


def _sample_payload(media_names: list[str] | None = None) -> PostPayload:
    names = media_names or ["01.jpg", "02.jpg"]
    return PostPayload(
        coser_handle="demo_coser",
        year=2026,
        month_abbr="Aug.",
        day=15,
        event_code="CWT74",
        day_num=1,
        media_paths=[Path(f"media_inbox/demo/{name}") for name in names],
    )


def _insert_job(
    db_path: Path,
    *,
    job_id: str = "job-001",
    batch_id: str = "demo",
    fingerprint_sha256: str = "a" * 64,
    payload: PostPayload | None = None,
    options: ExecutionOptions | None = None,
    schedule_mode: str = "local_queue",
    status: str = "PENDING_APPROVAL",
    now: dt.datetime | None = None,
) -> tuple[str, str]:
    p = payload or _sample_payload()
    opts = options or ExecutionOptions()
    payload_sha256 = compute_payload_sha256(p, opts)
    ts = format_utc(now or dt.datetime(2026, 12, 25, 12, 0, 0, tzinfo=dt.timezone.utc))

    conn = connect_db(db_path)
    try:
        with transaction(conn, immediate=True):
            conn.execute(
                """
                INSERT INTO schedule_jobs (
                    job_id, batch_id, fingerprint_sha256, payload_json,
                    execution_options_json, payload_sha256, schedule_mode,
                    scheduled_at_utc, status, lease_until_utc,
                    created_at_utc, updated_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                """,
                (
                    job_id,
                    batch_id,
                    fingerprint_sha256,
                    p.model_dump_json(),
                    opts.model_dump_json(),
                    payload_sha256,
                    schedule_mode,
                    ts,
                    status,
                    ts,
                    ts,
                ),
            )
    finally:
        conn.close()
    return (job_id, payload_sha256)


# ---------------------------------------------------------------------------
# DB initialization, schema, WAL, permissions, corruption (AC-29, EC-45, EC-49, NFR-04)
# ---------------------------------------------------------------------------


def test_ac29_nfr04_init_db_schema_wal_and_0600_mode(tmp_path: Path) -> None:
    """AC-29 / NFR-04: init_db creates 0o600 WAL DB with 5 tables and idx_publish_history_fp."""
    db_path = tmp_path / ".runtime" / "darui.db"
    resolved = init_db(db_path)
    assert resolved == db_path.resolve()
    assert stat.S_IMODE(db_path.stat().st_mode) == DB_FILE_MODE == 0o600

    conn = connect_db(db_path)
    try:
        assert conn.execute("PRAGMA journal_mode;").fetchone()[0].lower() == "wal"
        assert conn.execute("PRAGMA foreign_keys;").fetchone()[0] == 1
        assert conn.execute("PRAGMA busy_timeout;").fetchone()[0] == BUSY_TIMEOUT_MS

        tables = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%'"
            ).fetchall()
        }
        assert tables == EXPECTED_TABLES

        indexes = {
            row["name"]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='publish_history'"
            ).fetchall()
        }
        assert "idx_publish_history_fp" in indexes

        # Verify no UNIQUE constraint on publish_history.fingerprint_sha256
        index_list = conn.execute("PRAGMA index_list('publish_history')").fetchall()
        for idx in index_list:
            if idx["unique"]:
                cols = [
                    r["name"]
                    for r in conn.execute(f"PRAGMA index_info('{idx['name']}')").fetchall()
                ]
                assert "fingerprint_sha256" not in cols

        # Verify required schedule_jobs columns including lease_until_utc & execution_options_json
        job_cols = {
            row["name"] for row in conn.execute("PRAGMA table_info('schedule_jobs')").fetchall()
        }
        assert {"lease_until_utc", "execution_options_json", "payload_sha256", "status"} <= job_cols

        # Verify CHECK constraint accepts SCHEDULED_ON_IG and DRY_RUN_DONE
        ts = "2026-12-25T12:00:00Z"
        for idx, st in enumerate(("SCHEDULED_ON_IG", "DRY_RUN_DONE")):
            conn.execute(
                """
                INSERT INTO schedule_jobs (
                    job_id, batch_id, fingerprint_sha256, payload_json,
                    execution_options_json, payload_sha256, schedule_mode,
                    scheduled_at_utc, status, created_at_utc, updated_at_utc
                ) VALUES (?, 'b', ?, '{}', '{}', ?, ?, ?, ?, ?, ?)
                """,
                (
                    f"j-{idx}",
                    "f" * 64,
                    "p" * 64,
                    "ig_native" if st == "SCHEDULED_ON_IG" else "local_queue",
                    ts,
                    st,
                    ts,
                    ts,
                ),
            )
    finally:
        conn.close()


def test_format_and_parse_utc_helpers() -> None:
    """§1.5: UTC timestamps use exact YYYY-MM-DDTHH:MM:SSZ format."""
    naive = dt.datetime(2026, 12, 26, 12, 0, 0)
    assert format_utc(naive) == "2026-12-26T12:00:00Z"

    tpe = dt.timezone(dt.timedelta(hours=8))
    aware_tpe = dt.datetime(2026, 12, 26, 20, 0, 0, tzinfo=tpe)
    assert format_utc(aware_tpe) == "2026-12-26T12:00:00Z"

    assert parse_utc("2026-12-26T12:00:00Z") == dt.datetime(
        2026, 12, 26, 12, 0, 0, tzinfo=dt.timezone.utc
    )
    assert parse_utc("2026-12-26T12:00:00") == dt.datetime(
        2026, 12, 26, 12, 0, 0, tzinfo=dt.timezone.utc
    )
    assert format_utc().endswith("Z")


def test_transaction_rolls_back_on_error(tmp_path: Path) -> None:
    """transaction() rolls back changes when an exception propagates."""
    db_path = tmp_path / "darui.db"
    init_db(db_path)
    conn = connect_db(db_path)
    try:
        with pytest.raises(RuntimeError, match="boom"):
            with transaction(conn, immediate=False):
                conn.execute(
                    "INSERT INTO search_cache VALUES ('k1', 'bangumi', '[]', '2026-12-26T00:00:00Z')"
                )
                raise RuntimeError("boom")
        assert conn.execute("SELECT COUNT(*) FROM search_cache").fetchone()[0] == 0
    finally:
        conn.close()


def test_ec45_corrupt_db_backed_up_and_raises_db_corrupted(tmp_path: Path) -> None:
    """EC-45: Corrupted SQLite file is backed up to darui.db.corrupt.<timestamp> and raises DB_CORRUPTED."""
    db_path = tmp_path / "darui.db"
    db_path.write_bytes(b"THIS IS NOT A VALID SQLITE DATABASE" * 10)
    os.chmod(db_path, 0o600)

    fixed_now = dt.datetime(2026, 12, 25, 15, 30, 0, tzinfo=dt.timezone.utc)
    with pytest.raises(DaruiError) as exc_info:
        init_db(db_path, now=fixed_now)
    assert exc_info.value.code == "DB_CORRUPTED"

    expected_backup = tmp_path / "darui.db.corrupt.20261225T153000Z"
    assert expected_backup.exists()
    assert not db_path.exists()
    assert stat.S_IMODE(expected_backup.stat().st_mode) == 0o600

    # Collision appends counter suffix instead of overwriting first backup
    db_path.write_bytes(b"CORRUPT AGAIN")
    os.chmod(db_path, 0o600)
    with pytest.raises(DaruiError) as exc_info2:
        init_db(db_path, now=fixed_now)
    assert exc_info2.value.code == "DB_CORRUPTED"
    assert (tmp_path / "darui.db.corrupt.20261225T153000Z_1").exists()


def test_ec45_quick_check_failure_backs_up_db_and_sidecars(tmp_path: Path) -> None:
    """EC-45: Non-'ok' PRAGMA quick_check result backs up DB and existing WAL sidecar."""
    db_path = tmp_path / "darui.db"
    init_db(db_path)
    wal_path = tmp_path / "darui.db-wal"
    wal_path.write_bytes(b"wal-bytes")
    os.chmod(wal_path, 0o600)

    class _FakeCursor:
        def fetchone(self) -> tuple[str]:
            return ("*** in database main ***",)

    orig_connect = sqlite3.connect

    def _patched_connect(*args, **kwargs):
        real_conn = orig_connect(*args, **kwargs)
        orig_execute = real_conn.execute

        class _Proxy:
            def __getattr__(self, name: str):
                return getattr(real_conn, name)

            def execute(self, sql: str, *p, **kw):
                if "quick_check" in sql.lower():
                    return _FakeCursor()
                return orig_execute(sql, *p, **kw)

        return _Proxy()

    fixed_now = dt.datetime(2026, 12, 25, 16, 0, 0, tzinfo=dt.timezone.utc)
    with patch("darui.storage.db.sqlite3.connect", side_effect=_patched_connect):
        with pytest.raises(DaruiError) as exc_info:
            init_db(db_path, now=fixed_now)
    assert exc_info.value.code == "DB_CORRUPTED"
    assert (tmp_path / "darui.db.corrupt.20261225T160000Z").exists()
    # If SQLite left the WAL sidecar intact, it must be backed up with 0o600
    wal_backup = tmp_path / "darui.db.corrupt.20261225T160000Z-wal"
    if not wal_path.exists() and wal_backup.exists():
        assert stat.S_IMODE(wal_backup.stat().st_mode) == 0o600


def test_ec45_backup_preserves_wal_sidecar_and_locked_error_propagates(tmp_path: Path) -> None:
    """EC-45: _backup_corrupt_db moves WAL/SHM sidecars; locked errors are not treated as corrupt."""
    from darui.storage.db import _backup_corrupt_db

    db_path = tmp_path / "darui.db"
    db_path.write_bytes(b"db")
    wal_path = tmp_path / "darui.db-wal"
    wal_path.write_bytes(b"wal")
    fixed_now = dt.datetime(2026, 12, 25, 17, 0, 0)  # naive UTC
    backup = _backup_corrupt_db(db_path, now=fixed_now)
    assert backup.name == "darui.db.corrupt.20261225T170000Z"
    assert (tmp_path / "darui.db.corrupt.20261225T170000Z-wal").exists()

    # Locked error propagates directly without backing up a valid DB
    init_db(db_path)
    with patch(
        "darui.storage.db.sqlite3.connect",
        side_effect=sqlite3.OperationalError("database is locked"),
    ):
        with pytest.raises(sqlite3.OperationalError, match="locked"):
            connect_db(db_path)
    assert db_path.exists()


def test_ec49_nfr04_tightens_loose_permissions_and_reports_error(tmp_path: Path) -> None:
    """EC-49 / NFR-04: Loose DB permissions (0o644) are tightened to 0o600; failures raise DB_PERMISSION_ERROR."""
    db_path = tmp_path / "darui.db"
    init_db(db_path)
    os.chmod(db_path, 0o644)
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o644

    enforce_db_permissions(db_path)
    assert stat.S_IMODE(db_path.stat().st_mode) == 0o600

    # chmod raises OSError -> DB_PERMISSION_ERROR
    os.chmod(db_path, 0o644)
    with patch("darui.storage.db.os.chmod", side_effect=PermissionError("denied")):
        with pytest.raises(DaruiError) as exc_info:
            enforce_db_permissions(db_path)
    assert exc_info.value.code == "DB_PERMISSION_ERROR"

    # chmod is a no-op leaving mode != 0o600 -> DB_PERMISSION_ERROR
    with patch("darui.storage.db.os.chmod"):
        with pytest.raises(DaruiError) as exc_info2:
            enforce_db_permissions(db_path)
    assert exc_info2.value.code == "DB_PERMISSION_ERROR"

    # Restore clean mode and verify mkdir failure -> DB_PERMISSION_ERROR
    os.chmod(db_path, 0o600)
    with patch("darui.storage.db.Path.mkdir", side_effect=PermissionError("ro fs")):
        with pytest.raises(DaruiError) as exc_info3:
            connect_db(tmp_path / "no_perm" / "darui.db")
    assert exc_info3.value.code == "DB_PERMISSION_ERROR"

    # SQLite readonly operational error -> DB_PERMISSION_ERROR
    with patch(
        "darui.storage.db.sqlite3.connect",
        side_effect=sqlite3.OperationalError("attempt to write a readonly database"),
    ):
        with pytest.raises(DaruiError) as exc_info4:
            init_db(db_path)
    assert exc_info4.value.code == "DB_PERMISSION_ERROR"

    # PermissionError on sqlite3.connect -> DB_PERMISSION_ERROR
    with patch("darui.storage.db.sqlite3.connect", side_effect=PermissionError("denied")):
        with pytest.raises(DaruiError) as exc_info5:
            connect_db(db_path)
    assert exc_info5.value.code == "DB_PERMISSION_ERROR"

    # executescript OperationalError(readonly) during init_db -> DB_PERMISSION_ERROR
    orig_connect = sqlite3.connect

    def _ro_script_connect(*args, **kwargs):
        real_conn = orig_connect(*args, **kwargs)

        class _Proxy:
            def __getattr__(self, name: str):
                return getattr(real_conn, name)

            def executescript(self, _sql: str):
                raise sqlite3.OperationalError("attempt to write a readonly database")

        return _Proxy()

    with patch("darui.storage.db.sqlite3.connect", side_effect=_ro_script_connect):
        with pytest.raises(DaruiError) as exc_info6:
            init_db(db_path)
    assert exc_info6.value.code == "DB_PERMISSION_ERROR"


# ---------------------------------------------------------------------------
# Single-use approval tokens (AC-25, AC-27, EC-36, EC-40, EC-41)
# ---------------------------------------------------------------------------


def test_compute_payload_sha256_canonical_and_deterministic() -> None:
    """§1.5: payload_sha256 matches canonical sorted compact JSON SHA-256."""
    payload = _sample_payload()
    options = ExecutionOptions(dry_run=False, execution_mode="headless_browser")
    expected_obj = {
        "payload": payload.model_dump(mode="json"),
        "options": options.model_dump(mode="json"),
    }
    expected_bytes = json.dumps(
        expected_obj, sort_keys=True, ensure_ascii=False, separators=(",", ":")
    ).encode("utf-8")
    assert compute_payload_sha256(payload, options) == hashlib.sha256(expected_bytes).hexdigest()

    # Changing options changes the hash
    alt_options = ExecutionOptions(dry_run=True, execution_mode="headless_browser")
    assert compute_payload_sha256(payload, alt_options) != compute_payload_sha256(payload, options)


def test_generate_confirm_token_csprng_32_bytes_base64url() -> None:
    """FR-07: generate_confirm_token produces 32-byte CSPRNG base64url token and SHA-256."""
    raw, digest = generate_confirm_token()
    padded = raw + "=" * (-len(raw) % 4)
    assert len(base64.urlsafe_b64decode(padded)) == 32
    assert digest == hash_confirm_token(raw)
    assert raw != digest


def test_ac25_issue_and_consume_approval_token_stores_hash_only(tmp_path: Path) -> None:
    """AC-25: Issue 900s token storing SHA-256 only; consume writes used_at_utc."""
    db_path = tmp_path / "darui.db"
    init_db(db_path)
    t0 = dt.datetime(2026, 12, 25, 12, 0, 0, tzinfo=dt.timezone.utc)
    job_id, payload_sha = _insert_job(db_path, now=t0)

    issued = issue_approval_token(
        db_path,
        job_id=job_id,
        payload_sha256=payload_sha,
        ttl_seconds=TOKEN_TTL_SECONDS,
        now=t0,
    )
    assert issued.expires_at_utc == "2026-12-25T12:15:00Z"

    # Raw token must never be persisted in SQLite
    conn = connect_db(db_path)
    try:
        row = conn.execute("SELECT * FROM approval_tokens").fetchone()
        assert row["token_sha256"] == issued.token_sha256
        assert row["token_sha256"] != issued.confirm_token
        assert row["used_at_utc"] is None
        assert issued.confirm_token not in str(dict(row))
    finally:
        conn.close()

    # Naive UTC datetime also accepted
    naive_now = dt.datetime(2026, 12, 25, 13, 0, 0)
    issued_naive = issue_approval_token(
        db_path, job_id=job_id, payload_sha256=payload_sha, now=naive_now
    )
    assert issued_naive.created_at_utc == "2026-12-25T13:00:00Z"
    assert issued_naive.expires_at_utc == "2026-12-25T13:15:00Z"

    with pytest.raises(ValueError, match="ttl_seconds"):
        issue_approval_token(db_path, job_id=job_id, payload_sha256=payload_sha, ttl_seconds=0)

    t_ok = t0 + dt.timedelta(seconds=899)
    consumed = consume_approval_token(
        db_path,
        job_id=job_id,
        confirm_token=issued.confirm_token,
        now=t_ok,
    )
    assert consumed.job_id == job_id
    assert consumed.payload_sha256 == payload_sha
    assert consumed.used_at_utc == format_utc(t_ok)

    conn = connect_db(db_path)
    try:
        row = conn.execute(
            "SELECT used_at_utc FROM approval_tokens WHERE token_sha256 = ?",
            (issued.token_sha256,),
        ).fetchone()
        assert row["used_at_utc"] == format_utc(t_ok)
    finally:
        conn.close()


def test_ac27_ec36_ec40_token_error_codes_leave_job_pending(tmp_path: Path) -> None:
    """AC-27 / EC-36 / EC-40: Validate TOKEN_REQUIRED, TOKEN_NOT_FOUND, TOKEN_ALREADY_USED, TOKEN_EXPIRED, TOKEN_PAYLOAD_MISMATCH."""
    db_path = tmp_path / "darui.db"
    init_db(db_path)
    t0 = dt.datetime(2026, 12, 25, 12, 0, 0, tzinfo=dt.timezone.utc)
    job_id, payload_sha = _insert_job(db_path, now=t0)

    # EC-36: None, empty, whitespace
    for bad in (None, "", "   "):
        with pytest.raises(DaruiError) as exc_req:
            consume_approval_token(db_path, job_id=job_id, confirm_token=bad, now=t0)
        assert exc_req.value.code == "TOKEN_REQUIRED"

    # EC-40: unknown token
    with pytest.raises(DaruiError) as exc_missing:
        consume_approval_token(db_path, job_id=job_id, confirm_token="nonexistent", now=t0)
    assert exc_missing.value.code == "TOKEN_NOT_FOUND"

    # EC-40: missing job_id row for existing token
    issued_ok = issue_approval_token(db_path, job_id=job_id, payload_sha256=payload_sha, now=t0)
    with pytest.raises(DaruiError) as exc_missing_job:
        consume_approval_token(
            db_path, job_id="missing-job", confirm_token=issued_ok.confirm_token, now=t0
        )
    assert exc_missing_job.value.code == "TOKEN_NOT_FOUND"

    # AC-27: already used
    consume_approval_token(db_path, job_id=job_id, confirm_token=issued_ok.confirm_token, now=t0)
    with pytest.raises(DaruiError) as exc_used:
        consume_approval_token(db_path, job_id=job_id, confirm_token=issued_ok.confirm_token, now=t0)
    assert exc_used.value.code == "TOKEN_ALREADY_USED"

    # AC-27: expired (exact boundary 900s and beyond)
    issued_exp = issue_approval_token(db_path, job_id=job_id, payload_sha256=payload_sha, now=t0)
    with pytest.raises(DaruiError) as exc_exp:
        consume_approval_token(
            db_path,
            job_id=job_id,
            confirm_token=issued_exp.confirm_token,
            now=t0 + dt.timedelta(seconds=TOKEN_TTL_SECONDS),
        )
    assert exc_exp.value.code == "TOKEN_EXPIRED"

    # AC-27: tampered payload_sha256 on schedule_jobs
    issued_tamper = issue_approval_token(db_path, job_id=job_id, payload_sha256=payload_sha, now=t0)
    conn = connect_db(db_path)
    try:
        with transaction(conn, immediate=True):
            conn.execute(
                "UPDATE schedule_jobs SET payload_sha256 = ? WHERE job_id = ?",
                ("0" * 64, job_id),
            )
    finally:
        conn.close()

    with pytest.raises(DaruiError) as exc_mismatch:
        consume_approval_token(
            db_path, job_id=job_id, confirm_token=issued_tamper.confirm_token, now=t0
        )
    assert exc_mismatch.value.code == "TOKEN_PAYLOAD_MISMATCH"

    # Job status must remain PENDING_APPROVAL after all rejected confirms
    conn = connect_db(db_path)
    try:
        assert (
            conn.execute("SELECT status FROM schedule_jobs WHERE job_id = ?", (job_id,)).fetchone()[
                0
            ]
            == "PENDING_APPROVAL"
        )
    finally:
        conn.close()


def test_ec41_concurrent_double_confirm_allows_strictly_one_winner(tmp_path: Path) -> None:
    """EC-41: Concurrent BEGIN IMMEDIATE confirms allow only 1 thread to consume the token."""
    db_path = tmp_path / "darui.db"
    init_db(db_path)
    t0 = dt.datetime(2026, 12, 25, 12, 0, 0, tzinfo=dt.timezone.utc)
    job_id, payload_sha = _insert_job(db_path, now=t0)
    issued = issue_approval_token(db_path, job_id=job_id, payload_sha256=payload_sha, now=t0)

    workers = 6
    barrier = threading.Barrier(workers)

    def _attempt() -> str:
        barrier.wait()
        try:
            consume_approval_token(
                db_path,
                job_id=job_id,
                confirm_token=issued.confirm_token,
                now=t0 + dt.timedelta(seconds=10),
            )
            return "OK"
        except DaruiError as exc:
            return exc.code

    with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
        results = list(pool.map(lambda _: _attempt(), range(workers)))

    assert results.count("OK") == 1
    assert results.count("TOKEN_ALREADY_USED") == workers - 1


# ---------------------------------------------------------------------------
# Fingerprinting and publish_history ledger (AC-30, §1.5)
# ---------------------------------------------------------------------------


def test_ac30_fingerprint_order_independent_newline_joined_keeps_duplicates(tmp_path: Path) -> None:
    """AC-30 / §1.5: Fingerprint sorts SHA-256 digests, keeps duplicates, and joins with '\\n'."""
    img_a = tmp_path / "a.jpg"
    img_b = tmp_path / "b.jpg"
    img_c = tmp_path / "c.jpg"
    img_a_dup = tmp_path / "a_dup.jpg"

    img_a.write_bytes(b"image-alpha")
    img_b.write_bytes(b"image-beta")
    img_c.write_bytes(b"image-gamma")
    img_a_dup.write_bytes(b"image-alpha")

    fp_abc, hashes_abc = compute_batch_fingerprint([img_a, img_b, img_c])
    fp_cab, hashes_cab = compute_batch_fingerprint([img_c, img_a, img_b])
    assert fp_abc == fp_cab
    assert hashes_abc == hashes_cab
    assert fp_abc == compute_fingerprint_sha256([img_c, img_a, img_b])

    # Verify exact '\n' delimiter contract (different from ':' used in legacy repo)
    expected = hashlib.sha256("\n".join(sorted(hashes_abc)).encode("utf-8")).hexdigest()
    legacy_colon = hashlib.sha256(":".join(sorted(hashes_abc)).encode("utf-8")).hexdigest()
    assert fp_abc == expected
    assert fp_abc != legacy_colon

    # Duplicate content files are preserved (not deduplicated)
    fp_single = compute_fingerprint_sha256([img_a])
    fp_dup = compute_fingerprint_sha256([img_a, img_a_dup])
    assert fp_single != fp_dup
    h_a = compute_file_sha256(img_a)
    assert fp_dup == hashlib.sha256(f"{h_a}\n{h_a}".encode("utf-8")).hexdigest()

    # Empty input and invalid chunk_size
    assert compute_batch_fingerprint([]) == ("", [])
    with pytest.raises(ValueError, match="chunk_size"):
        compute_file_sha256(img_a, chunk_size=0)


def test_ac30_publish_history_repost_seq_and_queries(tmp_path: Path) -> None:
    """AC-30: has_published, next_repost_seq, and record_publish support force_redraft reposts."""
    db_path = tmp_path / "darui.db"
    init_db(db_path)

    img_a = tmp_path / "a.jpg"
    img_b = tmp_path / "b.jpg"
    img_c = tmp_path / "c.jpg"
    img_a.write_bytes(b"alpha")
    img_b.write_bytes(b"beta")
    img_c.write_bytes(b"gamma")

    fp1 = compute_fingerprint_sha256([img_a, img_b, img_c])
    fp2 = compute_fingerprint_sha256([img_c, img_a, img_b])
    assert fp1 == fp2

    assert has_published(db_path, "") is False
    assert has_published(db_path, fp1) is False
    assert next_repost_seq(db_path, fp1) == 1

    with pytest.raises(ValueError, match="fingerprint_sha256"):
        next_repost_seq(db_path, "")
    with pytest.raises(ValueError, match="fingerprint_sha256"):
        record_publish(
            db_path,
            fingerprint_sha256="   ",
            job_id="j",
            batch_id="b",
            coser_handle="demo",
            event_code="CWT74",
        )

    t1 = dt.datetime(2026, 12, 25, 12, 0, 0, tzinfo=dt.timezone.utc)
    entry1 = record_publish(
        db_path,
        fingerprint_sha256=fp1,
        job_id="job-1",
        batch_id="batch-1",
        coser_handle="demo_coser",
        event_code="CWT74",
        ig_media_id="1001",
        ig_permalink="https://www.instagram.com/p/1001/",
        published_at=t1,
    )
    assert entry1.repost_seq == 1
    assert entry1.published_at_utc == "2026-12-25T12:00:00Z"

    # Reordered batch detects already posted
    assert has_published(db_path, fp2) is True
    assert next_repost_seq(db_path, fp2) == 2

    # Second publish succeeds with repost_seq == 2 (no IntegrityError)
    entry2 = record_publish(
        db_path,
        fingerprint_sha256=fp2,
        job_id="job-2",
        batch_id="batch-2",
        coser_handle="demo_coser",
        event_code="CWT74",
        published_at="2026-12-26T12:00:00Z",
    )
    assert entry2.repost_seq == 2
    assert entry2.id != entry1.id

    # Third publish with default published_at (now)
    entry3 = record_publish(
        db_path,
        fingerprint_sha256=fp1,
        job_id="job-3",
        batch_id="batch-3",
        coser_handle="demo_coser",
        event_code="CWT74",
    )
    assert entry3.repost_seq == 3
    assert entry3.published_at_utc.endswith("Z")

    by_fp = list_publish_history(db_path, fingerprint_sha256=fp1)
    assert [e.repost_seq for e in by_fp] == [3, 2, 1]
    all_entries = list_publish_history(db_path)
    assert len(all_entries) == 3
