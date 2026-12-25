"""Order-independent SHA-256 media fingerprinting and SQLite publish_history ledger (FR-08, §1.5, AC-30).

Ported from ``local-agent-up/src/social/publish_history.py`` and adapted to:
- Join sorted per-file SHA-256 digests with ``"\\n"`` (preserving duplicate files).
- Persist entries in SQLite ``publish_history`` with incrementing ``repost_seq``.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import sqlite3
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path

from darui.storage.db import DEFAULT_DB_PATH, connect_db, format_utc, transaction

DEFAULT_CHUNK_SIZE = 65536


@dataclass(frozen=True)
class PublishHistoryEntry:
    """Single row in the SQLite ``publish_history`` table (§4.5)."""

    id: int
    fingerprint_sha256: str
    repost_seq: int
    job_id: str
    batch_id: str
    coser_handle: str
    event_code: str
    ig_media_id: str | None
    ig_permalink: str | None
    published_at_utc: str


def compute_file_sha256(path: str | Path, chunk_size: int = DEFAULT_CHUNK_SIZE) -> str:
    """Compute read-only lowercase hex SHA-256 digest of a file using chunked streaming."""
    if chunk_size <= 0:
        raise ValueError(f"chunk_size must be positive, got {chunk_size!r}.")
    file_path = Path(path)
    digest = hashlib.sha256()
    with file_path.open("rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def compute_batch_fingerprint(
    media_paths: Iterable[str | Path],
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> tuple[str, list[str]]:
    """Compute an order-independent SHA-256 set fingerprint keeping duplicates (§1.5).

    Sorted lowercase hex digests are joined with ``"\\n"`` before hashing UTF-8 bytes.
    Returns ``("", [])`` when ``media_paths`` is empty. Never modifies input files.
    """
    paths = list(media_paths)
    if not paths:
        return ("", [])
    hashes = [compute_file_sha256(p, chunk_size=chunk_size) for p in paths]
    sorted_hashes = sorted(hashes)
    fingerprint = hashlib.sha256("\n".join(sorted_hashes).encode("utf-8")).hexdigest()
    return (fingerprint, sorted_hashes)


def compute_fingerprint_sha256(
    media_paths: Iterable[str | Path],
    chunk_size: int = DEFAULT_CHUNK_SIZE,
) -> str:
    """Return only the order-independent ``fingerprint_sha256`` string."""
    fingerprint, _ = compute_batch_fingerprint(media_paths, chunk_size=chunk_size)
    return fingerprint


def _row_to_entry(row: sqlite3.Row) -> PublishHistoryEntry:
    return PublishHistoryEntry(
        id=int(row["id"]),
        fingerprint_sha256=str(row["fingerprint_sha256"]),
        repost_seq=int(row["repost_seq"]),
        job_id=str(row["job_id"]),
        batch_id=str(row["batch_id"]),
        coser_handle=str(row["coser_handle"]),
        event_code=str(row["event_code"]),
        ig_media_id=row["ig_media_id"],
        ig_permalink=row["ig_permalink"],
        published_at_utc=str(row["published_at_utc"]),
    )


def has_published(
    db_path: Path | str = DEFAULT_DB_PATH,
    fingerprint_sha256: str = "",
) -> bool:
    """Return ``True`` if ``fingerprint_sha256`` already exists in ``publish_history``."""
    fp = (fingerprint_sha256 or "").strip()
    if not fp:
        return False
    conn = connect_db(db_path)
    try:
        row = conn.execute(
            "SELECT 1 FROM publish_history WHERE fingerprint_sha256 = ? LIMIT 1",
            (fp,),
        ).fetchone()
        return row is not None
    finally:
        conn.close()


def _next_repost_seq_on_conn(conn: sqlite3.Connection, fingerprint_sha256: str) -> int:
    row = conn.execute(
        "SELECT COALESCE(MAX(repost_seq), 0) AS max_seq FROM publish_history WHERE fingerprint_sha256 = ?",
        (fingerprint_sha256,),
    ).fetchone()
    return int(row["max_seq"]) + 1 if row is not None else 1


def next_repost_seq(
    db_path: Path | str = DEFAULT_DB_PATH,
    fingerprint_sha256: str = "",
) -> int:
    """Return the next ``repost_seq`` (``MAX(repost_seq) + 1``, or ``1`` if never posted)."""
    fp = (fingerprint_sha256 or "").strip()
    if not fp:
        raise ValueError("fingerprint_sha256 must be a non-empty string.")
    conn = connect_db(db_path)
    try:
        return _next_repost_seq_on_conn(conn, fp)
    finally:
        conn.close()


def record_publish(
    db_path: Path | str = DEFAULT_DB_PATH,
    *,
    fingerprint_sha256: str,
    job_id: str,
    batch_id: str,
    coser_handle: str,
    event_code: str,
    ig_media_id: str | None = None,
    ig_permalink: str | None = None,
    published_at: dt.datetime | str | None = None,
) -> PublishHistoryEntry:
    """Append a publish record with atomically incremented ``repost_seq`` (no UNIQUE constraint)."""
    fp = (fingerprint_sha256 or "").strip()
    if not fp:
        raise ValueError("fingerprint_sha256 must be a non-empty string.")

    if isinstance(published_at, str) and published_at.strip():
        published_at_utc = published_at.strip()
    elif isinstance(published_at, dt.datetime):
        published_at_utc = format_utc(published_at)
    else:
        published_at_utc = format_utc()

    conn = connect_db(db_path)
    try:
        with transaction(conn, immediate=True):
            repost_seq = _next_repost_seq_on_conn(conn, fp)
            cursor = conn.execute(
                """
                INSERT INTO publish_history (
                    fingerprint_sha256,
                    repost_seq,
                    job_id,
                    batch_id,
                    coser_handle,
                    event_code,
                    ig_media_id,
                    ig_permalink,
                    published_at_utc
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    fp,
                    repost_seq,
                    job_id,
                    batch_id,
                    coser_handle,
                    event_code,
                    ig_media_id,
                    ig_permalink,
                    published_at_utc,
                ),
            )
            row_id = int(cursor.lastrowid or 0)
            return PublishHistoryEntry(
                id=row_id,
                fingerprint_sha256=fp,
                repost_seq=repost_seq,
                job_id=job_id,
                batch_id=batch_id,
                coser_handle=coser_handle,
                event_code=event_code,
                ig_media_id=ig_media_id,
                ig_permalink=ig_permalink,
                published_at_utc=published_at_utc,
            )
    finally:
        conn.close()


def list_publish_history(
    db_path: Path | str = DEFAULT_DB_PATH,
    *,
    fingerprint_sha256: str | None = None,
) -> list[PublishHistoryEntry]:
    """Return publish history rows ordered newest-first, optionally filtered by fingerprint."""
    conn = connect_db(db_path)
    try:
        if fingerprint_sha256 is not None:
            rows = conn.execute(
                """
                SELECT * FROM publish_history
                WHERE fingerprint_sha256 = ?
                ORDER BY repost_seq DESC, id DESC
                """,
                (fingerprint_sha256.strip(),),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM publish_history ORDER BY published_at_utc DESC, id DESC"
            ).fetchall()
        return [_row_to_entry(row) for row in rows]
    finally:
        conn.close()
