"""Single-use CSPRNG approval tokens and canonical payload hashing (FR-07, §1.5, EC-36/40/41)."""

from __future__ import annotations

import datetime as dt
import hashlib
import hmac
import json
import secrets
import sqlite3
from dataclasses import dataclass
from pathlib import Path

from darui.core.schemas import DaruiError, ExecutionOptions, PostPayload
from darui.storage.db import DEFAULT_DB_PATH, connect_db, format_utc, transaction

TOKEN_BYTES = 32
TOKEN_TTL_SECONDS = 900


@dataclass(frozen=True)
class IssuedApprovalToken:
    """Result of issuing a new approval token (raw token is returned once, never stored)."""

    job_id: str
    confirm_token: str
    token_sha256: str
    payload_sha256: str
    created_at_utc: str
    expires_at_utc: str


@dataclass(frozen=True)
class ConsumedApproval:
    """Audit record returned after atomic single-use token consumption."""

    job_id: str
    token_sha256: str
    payload_sha256: str
    used_at_utc: str


def compute_payload_sha256(payload: PostPayload, options: ExecutionOptions) -> str:
    """Compute canonical SHA-256 hash binding ``PostPayload`` and ``ExecutionOptions`` (§1.5)."""
    canonical = {
        "payload": payload.model_dump(mode="json"),
        "options": options.model_dump(mode="json"),
    }
    encoded = json.dumps(
        canonical,
        sort_keys=True,
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def hash_confirm_token(confirm_token: str) -> str:
    """Compute lowercase hex SHA-256 digest for a raw ``confirm_token``."""
    return hashlib.sha256(confirm_token.encode("utf-8")).hexdigest()


def generate_confirm_token() -> tuple[str, str]:
    """Generate a CSPRNG 32-byte base64url token and return ``(raw_token, token_sha256)``."""
    raw_token = secrets.token_urlsafe(TOKEN_BYTES)
    return (raw_token, hash_confirm_token(raw_token))


def issue_approval_token_in_tx(
    conn: sqlite3.Connection,
    *,
    job_id: str,
    payload_sha256: str,
    ttl_seconds: int = TOKEN_TTL_SECONDS,
    now: dt.datetime | None = None,
) -> IssuedApprovalToken:
    """Insert a SHA-256 hashed approval token inside an active transaction."""
    if ttl_seconds <= 0:
        raise ValueError(f"ttl_seconds must be positive, got {ttl_seconds!r}.")
    current = dt.datetime.now(dt.timezone.utc) if now is None else now
    if current.tzinfo is None:
        current = current.replace(tzinfo=dt.timezone.utc)
    else:
        current = current.astimezone(dt.timezone.utc)

    created_at_utc = format_utc(current)
    expires_at_utc = format_utc(current + dt.timedelta(seconds=ttl_seconds))
    raw_token, token_sha256 = generate_confirm_token()

    conn.execute(
        """
        INSERT INTO approval_tokens (
            token_sha256, job_id, payload_sha256, expires_at_utc, used_at_utc, created_at_utc
        ) VALUES (?, ?, ?, ?, NULL, ?)
        """,
        (token_sha256, job_id, payload_sha256, expires_at_utc, created_at_utc),
    )
    return IssuedApprovalToken(
        job_id=job_id,
        confirm_token=raw_token,
        token_sha256=token_sha256,
        payload_sha256=payload_sha256,
        created_at_utc=created_at_utc,
        expires_at_utc=expires_at_utc,
    )


def issue_approval_token(
    db_path: Path | str = DEFAULT_DB_PATH,
    *,
    job_id: str,
    payload_sha256: str,
    ttl_seconds: int = TOKEN_TTL_SECONDS,
    now: dt.datetime | None = None,
) -> IssuedApprovalToken:
    """Issue and persist a SHA-256 hashed single-use approval token (900s default TTL)."""
    conn = connect_db(db_path)
    try:
        with transaction(conn, immediate=True):
            return issue_approval_token_in_tx(
                conn,
                job_id=job_id,
                payload_sha256=payload_sha256,
                ttl_seconds=ttl_seconds,
                now=now,
            )
    finally:
        conn.close()


def consume_approval_token_in_tx(
    conn: sqlite3.Connection,
    *,
    job_id: str,
    confirm_token: str | None,
    now: dt.datetime | None = None,
) -> ConsumedApproval:
    """Atomically verify and consume a single-use approval token inside ``BEGIN IMMEDIATE``."""
    if confirm_token is None or not isinstance(confirm_token, str) or not confirm_token.strip():
        raise DaruiError(
            code="TOKEN_REQUIRED",
            field="confirm_token",
            message="必須提供 confirm_token",
        )

    token_sha256 = hash_confirm_token(confirm_token)
    now_utc_str = format_utc(now)

    token_row = conn.execute(
        """
        SELECT token_sha256, job_id, payload_sha256, expires_at_utc, used_at_utc
        FROM approval_tokens
        WHERE token_sha256 = ?
        """,
        (token_sha256,),
    ).fetchone()
    if token_row is None:
        raise DaruiError(
            code="TOKEN_NOT_FOUND",
            field="confirm_token",
            message="找不到對應的核可 Token",
        )

    job_row = conn.execute(
        "SELECT job_id, payload_sha256 FROM schedule_jobs WHERE job_id = ?",
        (job_id,),
    ).fetchone()
    if job_row is None:
        raise DaruiError(
            code="TOKEN_NOT_FOUND",
            field="job_id",
            message=f"找不到對應的排程任務：{job_id}",
        )

    if token_row["used_at_utc"] is not None:
        raise DaruiError(
            code="TOKEN_ALREADY_USED",
            field="confirm_token",
            message="此 confirm_token 已被使用",
        )

    if token_row["job_id"] != job_id or not hmac.compare_digest(
        str(token_row["payload_sha256"]),
        str(job_row["payload_sha256"]),
    ):
        raise DaruiError(
            code="TOKEN_PAYLOAD_MISMATCH",
            field="payload_sha256",
            message="任務內容雜湊與核可 Token 不符",
        )

    if str(token_row["expires_at_utc"]) <= now_utc_str:
        raise DaruiError(
            code="TOKEN_EXPIRED",
            field="confirm_token",
            message="此 confirm_token 已逾時失效",
        )

    cursor = conn.execute(
        """
        UPDATE approval_tokens
        SET used_at_utc = ?
        WHERE token_sha256 = ?
          AND job_id = ?
          AND payload_sha256 = ?
          AND used_at_utc IS NULL
          AND expires_at_utc > ?
        """,
        (
            now_utc_str,
            token_sha256,
            job_id,
            str(job_row["payload_sha256"]),
            now_utc_str,
        ),
    )
    if cursor.rowcount != 1:
        raise DaruiError(
            code="TOKEN_ALREADY_USED",
            field="confirm_token",
            message="此 confirm_token 已被使用或已失效",
        )

    return ConsumedApproval(
        job_id=job_id,
        token_sha256=token_sha256,
        payload_sha256=str(job_row["payload_sha256"]),
        used_at_utc=now_utc_str,
    )


def consume_approval_token(
    db_path: Path | str = DEFAULT_DB_PATH,
    *,
    job_id: str,
    confirm_token: str | None,
    now: dt.datetime | None = None,
) -> ConsumedApproval:
    """Atomically verify and mark ``confirm_token`` used in SQLite ``BEGIN IMMEDIATE``."""
    conn = connect_db(db_path)
    try:
        with transaction(conn, immediate=True):
            return consume_approval_token_in_tx(
                conn,
                job_id=job_id,
                confirm_token=confirm_token,
                now=now,
            )
    finally:
        conn.close()
