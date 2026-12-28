"""Command-line entry point for DaruiUpdater (FR-08)."""

from __future__ import annotations

import asyncio
import argparse
import datetime as dt
import getpass
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from darui.core.guards import redact_secrets
from darui.core.inbox_scanner import discover_inbox_batches
from darui.core.schemas import DaruiError, DaruiValidationError, PostPayload
from darui.core.settings import DEFAULT_SETTINGS_PATH, build_temp_storage, load_settings
from darui.core.templates import DEFAULT_TEMPLATES_DIR, render_caption
from darui.core.verifier import DEFAULT_CALENDAR_PATH, verify_post
from darui.execution.ig_graph_client import (
    DEFAULT_REFRESH_THRESHOLD_DAYS,
    DEFAULT_TOKEN_PATH,
    UTC_FORMAT,
    IgGraphClient,
    TokenRecord,
    refresh_token,
    save_token_atomic,
    verify_token,
)
from darui.execution.router import DEFAULT_RUNTIME_ROOT, confirm_job
from darui.scheduler.launchd import install_launchd_plists
from darui.scheduler.service import run_due_jobs
from darui.storage.db import DEFAULT_DB_PATH, init_db
from darui.storage.temp_storage import (
    DEFAULT_ORPHAN_OLDER_THAN_MINUTES,
    TempMediaStorage,
    cleanup_orphan_staging_objects,
)

DEFAULT_AUTH_EXPIRES_IN_DAYS = 60


def _print_json(data: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="darui",
        description="Deterministic CLI/TUI tool for cosplay event Instagram posting.",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    # scan
    p_scan = subparsers.add_parser("scan", help="Read-only scan of media_inbox batches.")
    p_scan.add_argument("--inbox-dir", type=Path, default=Path("media_inbox"))
    p_scan.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH)
    p_scan.add_argument("--calendar-path", type=Path, default=DEFAULT_CALENDAR_PATH)

    # verify
    p_verify = subparsers.add_parser("verify", help="Verify a single batch by batch_id.")
    p_verify.add_argument("batch_id", type=str)
    p_verify.add_argument("--inbox-dir", type=Path, default=Path("media_inbox"))
    p_verify.add_argument("--db-path", type=Path, default=DEFAULT_DB_PATH)
    p_verify.add_argument("--calendar-path", type=Path, default=DEFAULT_CALENDAR_PATH)
    p_verify.add_argument("--templates-dir", type=Path, default=DEFAULT_TEMPLATES_DIR)

    # confirm
    p_confirm = subparsers.add_parser(
        "confirm",
        help="Consume a one-time confirm_token and dispatch a PENDING_APPROVAL job.",
    )
    p_confirm.add_argument("job_id", type=str)
    p_confirm.add_argument("confirm_token", type=str)
    p_confirm.add_argument("--settings", type=Path, default=DEFAULT_SETTINGS_PATH)
    p_confirm.add_argument("--db-path", type=Path, default=None)
    p_confirm.add_argument("--runtime-dir", type=Path, default=None)
    p_confirm.add_argument("--inbox-dir", type=Path, default=None)
    p_confirm.add_argument("--templates-dir", type=Path, default=None)
    p_confirm.add_argument("--token-path", type=Path, default=None)
    p_confirm.add_argument("--allow-cdp-fallback", action="store_true", default=None)

    # worker run-due
    p_worker = subparsers.add_parser("worker", help="Background worker commands.")
    worker_sub = p_worker.add_subparsers(dest="worker_command", required=True)
    p_run_due = worker_sub.add_parser("run-due", help="Claim and execute due local_queue jobs.")
    p_run_due.add_argument("--settings", type=Path, default=DEFAULT_SETTINGS_PATH)
    p_run_due.add_argument("--db-path", type=Path, default=None)
    p_run_due.add_argument("--runtime-dir", type=Path, default=None)
    p_run_due.add_argument("--inbox-dir", type=Path, default=None)
    p_run_due.add_argument("--templates-dir", type=Path, default=None)
    p_run_due.add_argument("--token-path", type=Path, default=None)
    p_run_due.add_argument("--allow-cdp-fallback", action="store_true", default=None)
    p_run_due.add_argument("--limit", type=int, default=50)

    # storage cleanup-orphans
    p_storage = subparsers.add_parser("storage", help="Temporary cloud media storage commands.")
    storage_sub = p_storage.add_subparsers(dest="storage_command", required=True)
    p_cleanup = storage_sub.add_parser(
        "cleanup-orphans",
        help="Delete un-cleaned media_staging_log objects older than the cutoff.",
    )
    p_cleanup.add_argument("--settings", type=Path, default=DEFAULT_SETTINGS_PATH)
    p_cleanup.add_argument("--db-path", type=Path, default=None)
    p_cleanup.add_argument("--runtime-dir", type=Path, default=None)
    p_cleanup.add_argument(
        "--older-than-minutes",
        type=int,
        default=DEFAULT_ORPHAN_OLDER_THAN_MINUTES,
    )

    # auth init / refresh-token
    p_auth = subparsers.add_parser("auth", help="Instagram token lifecycle commands.")
    auth_sub = p_auth.add_subparsers(dest="auth_command", required=True)
    p_auth_init = auth_sub.add_parser(
        "init",
        help="Atomically initialize .runtime/ig_api_token.json (0o600 + flock).",
    )
    p_auth_init.add_argument("--ig-user-id", type=str, required=True)
    p_auth_init.add_argument("--token-stdin", action="store_true")
    p_auth_init.add_argument("--expires-at-utc", type=str, default=None)
    p_auth_init.add_argument("--expires-in-days", type=int, default=DEFAULT_AUTH_EXPIRES_IN_DAYS)
    p_auth_init.add_argument("--verify", action="store_true")
    p_auth_init.add_argument("--fb-ig-user-id", type=str, default=None)
    p_auth_init.add_argument("--fb-token-stdin", action="store_true")
    p_auth_init.add_argument("--settings", type=Path, default=DEFAULT_SETTINGS_PATH)
    p_auth_init.add_argument("--token-path", type=Path, default=None)

    p_refresh = auth_sub.add_parser("refresh-token", help="Refresh long-lived IG access token.")
    p_refresh.add_argument("--settings", type=Path, default=DEFAULT_SETTINGS_PATH)
    p_refresh.add_argument("--force", action="store_true")
    p_refresh.add_argument("--token-path", type=Path, default=None)
    p_refresh.add_argument("--threshold-days", type=int, default=None)

    # launchd install
    p_launchd = subparsers.add_parser("launchd", help="macOS launchd plist management.")
    launchd_sub = p_launchd.add_subparsers(dest="launchd_command", required=True)
    p_install = launchd_sub.add_parser("install", help="Install launchd plists into LaunchAgents.")
    p_install.add_argument("--launch-agents-dir", type=Path, default=None)
    p_install.add_argument("--project-root", type=Path, default=None)
    p_install.add_argument("--log-dir", type=Path, default=None)

    # tui
    p_tui = subparsers.add_parser("tui", help="Launch interactive Textual TUI.")
    p_tui.add_argument("--settings", type=Path, default=DEFAULT_SETTINGS_PATH)

    # health-serve
    p_health = subparsers.add_parser("health-serve", help="Serve HTTP /healthz readiness probe.")
    p_health.add_argument("--host", default="127.0.0.1")
    p_health.add_argument("--port", type=int, default=8080)

    return parser


def _cmd_scan(args: argparse.Namespace) -> int:
    report = discover_inbox_batches(
        args.inbox_dir,
        db_path=args.db_path if args.db_path.exists() else None,
        calendar_path=args.calendar_path,
    )
    _print_json(
        {
            "batch_count": len(report.batches),
            "empty_batches": report.empty_batches,
            "batches": [
                {
                    "batch_id": b.batch_id,
                    "media_count": len(b.media_paths),
                    "already_posted": b.already_posted,
                    "is_blocked": b.is_blocked,
                    "warnings": b.warnings,
                    "errors": b.errors,
                    "required_prompts": b.required_prompts,
                }
                for b in report.batches
            ],
        }
    )
    return 0


def _cmd_verify(args: argparse.Namespace) -> int:
    report = discover_inbox_batches(
        args.inbox_dir,
        db_path=args.db_path if args.db_path.exists() else None,
        calendar_path=args.calendar_path,
    )
    matched = next((b for b in report.batches if b.batch_id == args.batch_id), None)
    if matched is None:
        sys.stderr.write(f"ERROR: batch_id not found: {args.batch_id}\n")
        return 1

    fields = dict(matched.merged_fields)
    fields["media_paths"] = matched.media_paths
    payload = PostPayload.model_validate(fields)
    caption = render_caption(
        payload.template_id,
        payload,
        templates_dir=args.templates_dir,
    )
    ver = verify_post(
        payload,
        caption,
        matched.exif_summary,
        calendar_path=args.calendar_path,
    )
    _print_json(
        {
            "batch_id": matched.batch_id,
            "passed": ver.passed,
            "blocking_errors": [
                {"code": e.code, "field": e.field, "message": e.message}
                for e in ver.blocking_errors
            ],
            "warnings": [
                {"code": w.code, "field": w.field, "message": w.message}
                for w in ver.warnings
            ],
        }
    )
    return 0 if ver.passed else 1


def _resolve_runtime_and_db(
    args: argparse.Namespace,
    settings_runtime_dir: str,
) -> tuple[Path, Path]:
    runtime_dir = (
        Path(args.runtime_dir)
        if args.runtime_dir is not None
        else Path(settings_runtime_dir)
    )
    db_path = (
        Path(args.db_path)
        if args.db_path is not None
        else (runtime_dir / "darui.db")
    )
    return runtime_dir, db_path


def _resolve_token_path(args: argparse.Namespace, settings_runtime_dir: str) -> Path:
    if args.token_path is not None:
        return Path(args.token_path)
    if getattr(args, "runtime_dir", None) is not None:
        return Path(args.runtime_dir) / "ig_api_token.json"
    return Path(settings_runtime_dir) / "ig_api_token.json"


def _scrub_secret_values(message: str, *secrets: str | None) -> str:
    safe = redact_secrets(message)
    for secret in secrets:
        if isinstance(secret, str):
            stripped = secret.strip()
            if stripped:
                safe = safe.replace(stripped, "[REDACTED]")
    return safe


def _build_storage_or_none(
    settings_path: Path,
    *,
    runtime_dir: Path,
) -> tuple[Any, TempMediaStorage]:
    settings = load_settings(settings_path)
    storage = build_temp_storage(settings, runtime_root=runtime_dir)
    return settings, storage


def _cmd_worker_run_due(args: argparse.Namespace) -> int:
    settings = load_settings(args.settings)
    runtime_dir, db_path = _resolve_runtime_and_db(args, settings.paths.runtime_dir)
    templates_dir = (
        Path(args.templates_dir)
        if args.templates_dir is not None
        else Path(settings.paths.templates_dir)
    )
    token_path = _resolve_token_path(args, settings.paths.runtime_dir)
    allow_cdp_fallback = (
        bool(args.allow_cdp_fallback)
        if args.allow_cdp_fallback is not None
        else settings.execution.allow_cdp_fallback
    )

    init_db(db_path)

    storage: TempMediaStorage | None = None
    if settings.execution.storage_backend != "local_mock":
        storage = build_temp_storage(settings, runtime_root=runtime_dir)

    graph_client: IgGraphClient | None = None
    if token_path.is_file():
        try:
            graph_client = IgGraphClient.from_token_file(
                token_path,
                enable_business_discovery=settings.search.enable_business_discovery,
            )
        except DaruiError as exc:
            sys.stderr.write(
                f"WARNING: unable to load IG token ({exc.code}): {redact_secrets(exc.message)}\n"
            )

    run_report = asyncio.run(
        run_due_jobs(
            db_path=db_path,
            storage=storage,
            graph_client=graph_client,
            allow_cdp_fallback=allow_cdp_fallback,
            runtime_root=runtime_dir,
            inbox_root=args.inbox_dir,
            templates_dir=templates_dir,
            limit=args.limit,
        )
    )
    _print_json(
        {
            "recycled_ig_native": run_report.recycled_ig_native,
            "claimed_count": run_report.claimed_count,
            "exit_code": run_report.exit_code,
            "results": [
                {
                    "job_id": r.job_id,
                    "status": r.status,
                    "track_used": r.track_used,
                    "error_code": r.error_code,
                }
                for r in run_report.results
            ],
        }
    )
    return run_report.exit_code


def _scrub_token_file_secrets(message: str, token_path: Path) -> str:
    safe = redact_secrets(message)
    if token_path.is_file():
        try:
            raw = json.loads(token_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return safe
        if isinstance(raw, dict):
            for key in ("access_token", "fb_graph_token"):
                secret = raw.get(key)
                if isinstance(secret, str) and secret.strip():
                    safe = safe.replace(secret.strip(), "[REDACTED]")
    return safe


def _scrub_cli_secrets(
    message: str,
    *,
    token_path: Path | None = None,
    confirm_token: str | None = None,
) -> str:
    safe = _scrub_token_file_secrets(message, token_path) if token_path is not None else redact_secrets(message)
    if isinstance(confirm_token, str):
        stripped = confirm_token.strip()
        if stripped:
            safe = safe.replace(stripped, "[REDACTED]")
    return safe


def _cmd_confirm(args: argparse.Namespace) -> int:
    settings = load_settings(args.settings)
    runtime_dir, db_path = _resolve_runtime_and_db(args, settings.paths.runtime_dir)
    templates_dir = (
        Path(args.templates_dir)
        if args.templates_dir is not None
        else Path(settings.paths.templates_dir)
    )
    token_path = _resolve_token_path(args, settings.paths.runtime_dir)
    allow_cdp_fallback = (
        bool(args.allow_cdp_fallback)
        if args.allow_cdp_fallback is not None
        else settings.execution.allow_cdp_fallback
    )

    init_db(db_path)

    storage: TempMediaStorage | None = None
    if settings.execution.storage_backend != "local_mock":
        try:
            storage = build_temp_storage(settings, runtime_root=runtime_dir)
        except DaruiError as exc:
            safe_msg = _scrub_cli_secrets(
                exc.message,
                token_path=token_path,
                confirm_token=args.confirm_token,
            )
            sys.stderr.write(f"ERROR ({exc.code}): {safe_msg}\n")
            return 1

    graph_client: IgGraphClient | None = None
    if token_path.is_file():
        try:
            graph_client = IgGraphClient.from_token_file(
                token_path,
                enable_business_discovery=settings.search.enable_business_discovery,
            )
        except DaruiError as exc:
            safe_warn = _scrub_cli_secrets(
                exc.message,
                token_path=token_path,
                confirm_token=args.confirm_token,
            )
            sys.stderr.write(f"WARNING: unable to load IG token ({exc.code}): {safe_warn}\n")

    try:
        result = asyncio.run(
            confirm_job(
                args.job_id,
                args.confirm_token,
                db_path=db_path,
                storage=storage,
                graph_client=graph_client,
                allow_cdp_fallback=allow_cdp_fallback,
                runtime_root=runtime_dir,
                inbox_root=args.inbox_dir,
                templates_dir=templates_dir,
            )
        )
    except DaruiError as exc:
        safe_msg = _scrub_cli_secrets(
            exc.message,
            token_path=token_path,
            confirm_token=args.confirm_token,
        )
        sys.stderr.write(f"ERROR ({exc.code}): {safe_msg}\n")
        return 2 if exc.code == "PAUSED_AUTH_REQUIRED" else 1

    _print_json(
        {
            "job_id": result.job_id,
            "status": result.status,
            "track_used": result.track_used,
            "ig_media_id": result.ig_media_id,
            "ig_permalink": result.ig_permalink,
            "error_code": result.error_code,
        }
    )
    if result.status == "PAUSED_AUTH_REQUIRED":
        return 2
    if result.status in ("SCHEDULED", "SCHEDULED_ON_IG", "DRY_RUN_DONE", "PUBLISHED"):
        return 0
    return 1


def _cmd_storage_cleanup_orphans(args: argparse.Namespace) -> int:
    settings = load_settings(args.settings)
    runtime_dir, db_path = _resolve_runtime_and_db(args, settings.paths.runtime_dir)
    if not db_path.exists():
        init_db(db_path)
    storage = build_temp_storage(settings, runtime_root=runtime_dir)
    summary = asyncio.run(
        cleanup_orphan_staging_objects(
            db_path,
            storage,
            older_than_minutes=args.older_than_minutes,
        )
    )
    _print_json(
        {
            "backend": settings.execution.storage_backend,
            "older_than_minutes": args.older_than_minutes,
            "scanned": summary.scanned,
            "deleted": summary.deleted,
            "failed": summary.failed,
            "errors": summary.errors,
        }
    )
    return 0 if summary.failed == 0 else 1


def _read_secret_input(*, use_stdin: bool, prompt: str) -> str:
    if use_stdin:
        return sys.stdin.read().strip()
    return getpass.getpass(prompt).strip()


def _resolve_expires_at_utc(
    expires_at_utc: str | None,
    expires_in_days: int,
) -> str:
    if expires_at_utc is not None and expires_at_utc.strip():
        raw = expires_at_utc.strip()
        normalized = raw[:-1] + "+00:00" if raw.endswith("Z") else raw
        try:
            parsed = dt.datetime.fromisoformat(normalized)
        except ValueError as exc:
            raise DaruiError(
                code="TOKEN_INVALID",
                field="expires_at_utc",
                message="expires_at_utc 必須為合法 ISO-8601 時間",
            ) from exc
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=dt.timezone.utc)
        return parsed.astimezone(dt.timezone.utc).strftime(UTC_FORMAT)
    if expires_in_days < 1:
        raise DaruiError(
            code="TOKEN_INVALID",
            field="expires_in_days",
            message="expires_in_days 必須 >= 1",
        )
    target = dt.datetime.now(dt.timezone.utc) + dt.timedelta(days=expires_in_days)
    return target.strftime(UTC_FORMAT)


def _cmd_auth_init(args: argparse.Namespace) -> int:
    settings = load_settings(args.settings)
    token_path = _resolve_token_path(args, settings.paths.runtime_dir)

    raw_token = ""
    raw_fb_token: str | None = None
    try:
        ig_user_id = args.ig_user_id.strip()
        if not ig_user_id:
            raise DaruiError(
                code="TOKEN_INVALID",
                field="ig_user_id",
                message="ig_user_id 不可為空",
            )

        raw_token = _read_secret_input(
            use_stdin=bool(args.token_stdin),
            prompt="Enter Instagram long-lived access_token: ",
        )
        if not raw_token:
            raise DaruiError(
                code="TOKEN_INVALID",
                field="access_token",
                message="access_token 不可為空",
            )

        fb_ig_user_id: str | None = (
            args.fb_ig_user_id.strip()
            if isinstance(args.fb_ig_user_id, str) and args.fb_ig_user_id.strip()
            else None
        )
        if args.fb_token_stdin:
            fb_val = _read_secret_input(
                use_stdin=True,
                prompt="",
            )
            raw_fb_token = fb_val or None
            if raw_fb_token and not fb_ig_user_id:
                raise DaruiError(
                    code="TOKEN_INVALID",
                    field="fb_ig_user_id",
                    message="提供 fb_graph_token 時必須同時指定 --fb-ig-user-id",
                )

        expires_at_utc = _resolve_expires_at_utc(
            args.expires_at_utc,
            int(args.expires_in_days),
        )

        verified = False
        verified_username: str | None = None
        if args.verify:
            me = asyncio.run(verify_token(raw_token))
            verified = True
            verified_username = me.get("username")

        record = TokenRecord(
            access_token=raw_token,
            ig_user_id=ig_user_id,
            expires_at_utc=expires_at_utc,
            fb_graph_token=raw_fb_token,
            fb_ig_user_id=fb_ig_user_id,
        )
        save_token_atomic(record, token_path)
    except DaruiError as exc:
        safe_msg = _scrub_secret_values(exc.message, raw_token, raw_fb_token)
        sys.stderr.write(f"ERROR ({exc.code}): {safe_msg}\n")
        return 2 if exc.code == "PAUSED_AUTH_REQUIRED" else 1

    _print_json(
        {
            "status": "ok",
            "token_path": str(token_path),
            "ig_user_id": record.ig_user_id,
            "expires_at_utc": record.expires_at_utc,
            "verified": verified,
            "verified_username": verified_username,
            "has_business_discovery": record.has_business_discovery,
        }
    )
    return 0


def _cmd_auth_refresh_token(args: argparse.Namespace) -> int:
    settings = load_settings(args.settings)
    token_path = _resolve_token_path(args, settings.paths.runtime_dir)
    threshold_days = (
        int(args.threshold_days)
        if args.threshold_days is not None
        else settings.execution.token_refresh_threshold_days
    )
    try:
        updated = asyncio.run(
            refresh_token(
                token_path=token_path,
                force=args.force,
                threshold_days=threshold_days,
            )
        )
    except DaruiError as exc:
        safe_msg = _scrub_token_file_secrets(exc.message, token_path)
        sys.stderr.write(f"ERROR ({exc.code}): {safe_msg}\n")
        return 2 if exc.code == "PAUSED_AUTH_REQUIRED" else 1
    _print_json(
        {
            "status": "ok",
            "ig_user_id": updated.ig_user_id,
            "expires_at_utc": updated.expires_at_utc,
        }
    )
    return 0


def _cmd_launchd_install(args: argparse.Namespace) -> int:
    installed = install_launchd_plists(
        launch_agents_dir=args.launch_agents_dir,
        project_root=args.project_root,
        log_dir=args.log_dir,
    )
    _print_json({"installed": [str(p) for p in installed]})
    return 0


def _cmd_tui(args: argparse.Namespace) -> int:
    import inspect

    try:
        from darui.tui.app import run_tui  # type: ignore[import-not-found]
    except ImportError as exc:
        sys.stderr.write(f"ERROR: TUI module is not available: {exc}\n")
        return 1
    settings = load_settings(args.settings)
    sig = inspect.signature(run_tui)
    if "settings" in sig.parameters or any(
        p.kind == inspect.Parameter.VAR_KEYWORD for p in sig.parameters.values()
    ):
        run_tui(settings=settings)
    else:
        run_tui()
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for the ``darui`` CLI."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        if args.command == "scan":
            return _cmd_scan(args)
        if args.command == "verify":
            return _cmd_verify(args)
        if args.command == "confirm":
            return _cmd_confirm(args)
        if args.command == "worker" and args.worker_command == "run-due":
            return _cmd_worker_run_due(args)
        if args.command == "storage" and args.storage_command == "cleanup-orphans":
            return _cmd_storage_cleanup_orphans(args)
        if args.command == "auth" and args.auth_command == "init":
            return _cmd_auth_init(args)
        if args.command == "auth" and args.auth_command == "refresh-token":
            return _cmd_auth_refresh_token(args)
        if args.command == "launchd" and args.launchd_command == "install":
            return _cmd_launchd_install(args)
        if args.command == "tui":
            return _cmd_tui(args)
        if args.command == "health-serve":
            from darui.health import serve_health

            serve_health(host=args.host, port=args.port)
            return 0
    except DaruiValidationError as exc:
        sys.stderr.write(f"VALIDATION_ERROR: {exc.envelope.model_dump_json()}\n")
        return 1
    except DaruiError as exc:
        sys.stderr.write(f"ERROR ({exc.code}): {redact_secrets(exc.message)}\n")
        return 1
    return 1


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
