"""SQLite storage layer for DaruiUpdater (FR-08, §4.5, EC-45, EC-49, NFR-04)."""

from __future__ import annotations

import datetime as dt
import logging
import os
import sqlite3
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from darui.core.schemas import DaruiError

logger = logging.getLogger(__name__)

DEFAULT_DB_PATH = Path(".runtime/darui.db")
DB_FILE_MODE = 0o600
BUSY_TIMEOUT_MS = 5000
UTC_FORMAT = "%Y-%m-%dT%H:%M:%SZ"

EXPECTED_TABLES: frozenset[str] = frozenset(
    {
        "schedule_jobs",
        "publish_history",
        "approval_tokens",
        "search_cache",
        "media_staging_log",
    }
)

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS schedule_jobs (
    job_id TEXT PRIMARY KEY,
    batch_id TEXT NOT NULL,
    fingerprint_sha256 TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    execution_options_json TEXT NOT NULL,
    payload_sha256 TEXT NOT NULL,
    schedule_mode TEXT NOT NULL CHECK(schedule_mode IN ('local_queue', 'ig_native')),
    scheduled_at_utc TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN (
        'PENDING_APPROVAL','SCHEDULED','SCHEDULED_ON_IG','DRY_RUN_DONE','RUNNING',
        'PUBLISHED','FAILED','FAILED_MEDIA_MISSING','PAUSED_AUTH_REQUIRED','CANCELLED'
    )),
    lease_until_utc TEXT,
    track_used TEXT,
    ig_media_id TEXT,
    ig_permalink TEXT,
    retry_count INTEGER NOT NULL DEFAULT 0,
    max_retries INTEGER NOT NULL DEFAULT 3,
    last_error_code TEXT,
    last_error_message TEXT,
    created_at_utc TEXT NOT NULL,
    updated_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS publish_history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    fingerprint_sha256 TEXT NOT NULL,
    repost_seq INTEGER NOT NULL DEFAULT 1,
    job_id TEXT NOT NULL,
    batch_id TEXT NOT NULL,
    coser_handle TEXT NOT NULL,
    event_code TEXT NOT NULL,
    ig_media_id TEXT,
    ig_permalink TEXT,
    published_at_utc TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_publish_history_fp ON publish_history(fingerprint_sha256);

CREATE TABLE IF NOT EXISTS approval_tokens (
    token_sha256 TEXT PRIMARY KEY,
    job_id TEXT NOT NULL REFERENCES schedule_jobs(job_id) ON DELETE CASCADE,
    payload_sha256 TEXT NOT NULL,
    expires_at_utc TEXT NOT NULL,
    used_at_utc TEXT,
    created_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS search_cache (
    cache_key TEXT PRIMARY KEY,
    source TEXT NOT NULL,
    results_json TEXT NOT NULL,
    expires_at_utc TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS media_staging_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    job_id TEXT NOT NULL REFERENCES schedule_jobs(job_id) ON DELETE CASCADE,
    storage_backend TEXT NOT NULL,
    object_key TEXT NOT NULL,
    public_url TEXT NOT NULL,
    uploaded_at_utc TEXT NOT NULL,
    deleted_at_utc TEXT,
    cleanup_error TEXT
);
"""

_PERMISSION_ERROR_MARKERS = (
    "readonly",
    "permission denied",
    "unable to open database file",
    "attempt to write a readonly database",
)
_LOCKED_ERROR_MARKERS = ("locked", "busy")


def format_utc(value: dt.datetime | None = None) -> str:
    """Format a datetime as canonical UTC ISO-8601 ``YYYY-MM-DDTHH:MM:SSZ`` (§1.5)."""
    target = dt.datetime.now(dt.timezone.utc) if value is None else value
    if target.tzinfo is None:
        target = target.replace(tzinfo=dt.timezone.utc)
    else:
        target = target.astimezone(dt.timezone.utc)
    return target.strftime(UTC_FORMAT)


def parse_utc(value: str) -> dt.datetime:
    """Parse a UTC ISO-8601 timestamp string into a timezone-aware UTC ``datetime``."""
    parsed = dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        return parsed.replace(tzinfo=dt.timezone.utc)
    return parsed.astimezone(dt.timezone.utc)


def _sidecar_paths(db_path: Path) -> tuple[Path, Path]:
    return (Path(f"{db_path}-wal"), Path(f"{db_path}-shm"))


def enforce_db_permissions(db_path: Path) -> None:
    """Ensure SQLite DB file (and WAL/SHM sidecars if present) have mode ``0o600`` (EC-49, NFR-04)."""
    for target in (db_path, *_sidecar_paths(db_path)):
        if not target.exists():
            continue
        try:
            current_mode = stat.S_IMODE(target.stat().st_mode)
            if current_mode != DB_FILE_MODE:
                os.chmod(target, DB_FILE_MODE)
                current_mode = stat.S_IMODE(target.stat().st_mode)
        except OSError as exc:
            raise DaruiError(
                code="DB_PERMISSION_ERROR",
                field="db_path",
                message=f"無法將資料庫檔案權限收緊至 0600：{target.name} ({exc})",
            ) from exc
        if current_mode != DB_FILE_MODE:
            raise DaruiError(
                code="DB_PERMISSION_ERROR",
                field="db_path",
                message=(
                    f"資料庫檔案權限為 {oct(current_mode)}，預期為 {oct(DB_FILE_MODE)}：{target.name}"
                ),
            )


def _backup_corrupt_db(db_path: Path, *, now: dt.datetime | None = None) -> Path:
    """Rename a corrupted SQLite DB (and sidecars) to ``<name>.corrupt.<timestamp>`` (EC-45)."""
    ts = (
        dt.datetime.now(dt.timezone.utc)
        if now is None
        else (
            now.replace(tzinfo=dt.timezone.utc)
            if now.tzinfo is None
            else now.astimezone(dt.timezone.utc)
        )
    ).strftime("%Y%m%dT%H%M%SZ")
    backup_path = Path(f"{db_path}.corrupt.{ts}")
    counter = 1
    while backup_path.exists():
        backup_path = Path(f"{db_path}.corrupt.{ts}_{counter}")
        counter += 1

    os.replace(db_path, backup_path)
    try:
        os.chmod(backup_path, DB_FILE_MODE)
    except OSError as exc:
        logger.debug("Unable to chmod backup DB %s: %s", backup_path.name, exc)

    for suffix, sidecar in zip(("-wal", "-shm"), _sidecar_paths(db_path)):
        if sidecar.exists():
            sidecar_backup = Path(f"{backup_path}{suffix}")
            os.replace(sidecar, sidecar_backup)
            try:
                os.chmod(sidecar_backup, DB_FILE_MODE)
            except OSError as exc:
                logger.debug("Unable to chmod backup sidecar %s: %s", sidecar_backup.name, exc)
    return backup_path


def _is_permission_sqlite_error(exc: sqlite3.Error) -> bool:
    msg = str(exc).lower()
    return any(marker in msg for marker in _PERMISSION_ERROR_MARKERS)


def _is_locked_sqlite_error(exc: sqlite3.Error) -> bool:
    msg = str(exc).lower()
    return any(marker in msg for marker in _LOCKED_ERROR_MARKERS)


def _handle_sqlite_open_error(
    db_path: Path,
    exc: Exception,
    *,
    now: dt.datetime | None = None,
) -> None:
    if isinstance(exc, PermissionError):
        raise DaruiError(
            code="DB_PERMISSION_ERROR",
            field="db_path",
            message=f"無權限存取資料庫檔案：{db_path.name}",
        ) from exc
    if isinstance(exc, sqlite3.Error):
        if _is_permission_sqlite_error(exc):
            raise DaruiError(
                code="DB_PERMISSION_ERROR",
                field="db_path",
                message=f"資料庫無法寫入或權限不足：{exc}",
            ) from exc
        if _is_locked_sqlite_error(exc):
            raise exc
        if isinstance(exc, sqlite3.DatabaseError) and db_path.exists():
            backup_path = _backup_corrupt_db(db_path, now=now)
            raise DaruiError(
                code="DB_CORRUPTED",
                field="db_path",
                message=f"SQLite 資料庫損毀，已備份至 {backup_path.name}，停止自動寫入",
            ) from exc
    raise exc


def _configure_connection(conn: sqlite3.Connection) -> None:
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON;")
    conn.execute(f"PRAGMA busy_timeout = {BUSY_TIMEOUT_MS};")
    conn.execute("PRAGMA journal_mode = WAL;")


def _verify_integrity(conn: sqlite3.Connection, db_path: Path, *, now: dt.datetime | None) -> None:
    row = conn.execute("PRAGMA quick_check;").fetchone()
    status = str(row[0]) if row is not None else ""
    if status.lower() != "ok":
        conn.close()
        backup_path = _backup_corrupt_db(db_path, now=now)
        raise DaruiError(
            code="DB_CORRUPTED",
            field="db_path",
            message=f"SQLite 完整性檢查失敗 ({status})，已備份至 {backup_path.name}，停止自動寫入",
        )


def connect_db(
    db_path: Path | str = DEFAULT_DB_PATH,
    *,
    check_integrity: bool = False,
    now: dt.datetime | None = None,
) -> sqlite3.Connection:
    """Open a WAL-mode SQLite connection with ``foreign_keys=ON`` and ``0o600`` permissions."""
    path = Path(db_path)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise DaruiError(
            code="DB_PERMISSION_ERROR",
            field="db_path",
            message=f"無法建立資料庫目錄：{path.parent} ({exc})",
        ) from exc

    existed_before = path.exists()
    if existed_before:
        enforce_db_permissions(path)

    conn: sqlite3.Connection | None = None
    old_umask = os.umask(0o077)
    try:
        conn = sqlite3.connect(
            str(path),
            timeout=BUSY_TIMEOUT_MS / 1000.0,
            isolation_level=None,
        )
        _configure_connection(conn)
        if check_integrity and existed_before:
            _verify_integrity(conn, path, now=now)
        enforce_db_permissions(path)
        return conn
    except DaruiError:
        if conn is not None:
            conn.close()
        raise
    except (PermissionError, sqlite3.Error) as exc:
        if conn is not None:
            conn.close()
        _handle_sqlite_open_error(path, exc, now=now)
        raise  # pragma: no cover
    finally:
        os.umask(old_umask)


def init_db(
    db_path: Path | str = DEFAULT_DB_PATH,
    *,
    now: dt.datetime | None = None,
) -> Path:
    """Initialize `.runtime/darui.db` with all 5 tables, index, WAL mode, and ``0o600`` mode."""
    path = Path(db_path)
    conn = connect_db(path, check_integrity=True, now=now)
    try:
        conn.executescript(SCHEMA_SQL)
        conn.execute("PRAGMA foreign_keys = ON;")
        enforce_db_permissions(path)
    except (PermissionError, sqlite3.Error) as exc:
        conn.close()
        _handle_sqlite_open_error(path, exc, now=now)
        raise  # pragma: no cover
    finally:
        try:
            conn.close()
        except sqlite3.Error as exc:
            logger.debug("Error closing SQLite connection for %s: %s", path.name, exc)
    return path.resolve()


@contextmanager
def transaction(
    conn: sqlite3.Connection,
    *,
    immediate: bool = True,
) -> Iterator[sqlite3.Connection]:
    """Run an explicit SQLite transaction (defaults to ``BEGIN IMMEDIATE``)."""
    begin_sql = "BEGIN IMMEDIATE" if immediate else "BEGIN"
    conn.execute(begin_sql)
    try:
        yield conn
    except BaseException:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise
    else:
        if conn.in_transaction:
            conn.execute("COMMIT")
