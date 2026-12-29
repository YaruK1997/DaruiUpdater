"""Command-line entry point for DaruiUpdater (headless browser mode, FR-08)."""

from __future__ import annotations

import argparse
import asyncio
import inspect
import json
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from darui.core.guards import redact_secrets
from darui.core.inbox_scanner import discover_inbox_batches
from darui.core.schemas import DaruiError, DaruiValidationError, PostPayload
from darui.core.settings import DEFAULT_SETTINGS_PATH, DaruiSettings, load_settings
from darui.core.templates import DEFAULT_TEMPLATES_DIR, render_caption
from darui.core.verifier import DEFAULT_CALENDAR_PATH, verify_post
from darui.execution.browser_adapter import InstagramBrowserAdapter
from darui.execution.router import confirm_job
from darui.scheduler.launchd import install_launchd_plists
from darui.scheduler.service import run_due_jobs
from darui.storage.db import DEFAULT_DB_PATH, init_db


def _print_json(data: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(data, ensure_ascii=False, indent=2) + "\n")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="darui",
        description="Deterministic CLI/TUI tool for cosplay event Instagram posting (Playwright headless).",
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
    p_confirm.add_argument("--profile-dir", type=Path, default=None)
    p_confirm.add_argument("--headed", action="store_true", help="Run browser visibly for debugging.")

    # worker run-due
    p_worker = subparsers.add_parser("worker", help="Background worker commands.")
    worker_sub = p_worker.add_subparsers(dest="worker_command", required=True)
    p_run_due = worker_sub.add_parser("run-due", help="Claim and execute due local_queue jobs.")
    p_run_due.add_argument("--settings", type=Path, default=DEFAULT_SETTINGS_PATH)
    p_run_due.add_argument("--db-path", type=Path, default=None)
    p_run_due.add_argument("--runtime-dir", type=Path, default=None)
    p_run_due.add_argument("--inbox-dir", type=Path, default=None)
    p_run_due.add_argument("--templates-dir", type=Path, default=None)
    p_run_due.add_argument("--profile-dir", type=Path, default=None)
    p_run_due.add_argument("--headed", action="store_true", help="Run browser visibly for debugging.")
    p_run_due.add_argument("--limit", type=int, default=50)

    # browser login / status
    p_browser = subparsers.add_parser("browser", help="Playwright persistent browser session commands.")
    browser_sub = p_browser.add_subparsers(dest="browser_command", required=True)
    p_login = browser_sub.add_parser(
        "login",
        help="Open a visible browser window to manually log into Instagram and save session.",
    )
    p_login.add_argument("--settings", type=Path, default=DEFAULT_SETTINGS_PATH)
    p_login.add_argument("--profile-dir", type=Path, default=None)
    p_login.add_argument("--timeout-seconds", type=int, default=300)

    p_status = browser_sub.add_parser(
        "status",
        help="Check Playwright browser profile existence and optional live login state.",
    )
    p_status.add_argument("--settings", type=Path, default=DEFAULT_SETTINGS_PATH)
    p_status.add_argument("--profile-dir", type=Path, default=None)
    p_status.add_argument("--live", action="store_true", help="Probe instagram.com headlessly.")

    # health check-selectors
    p_health_cmd = subparsers.add_parser("health", help="Read-only health diagnostics.")
    health_sub = p_health_cmd.add_subparsers(dest="health_command", required=True)
    p_check_sel = health_sub.add_parser(
        "check-selectors",
        help="Read-only audit of config/ig_selectors.yaml (0 writes, 0 clicks).",
    )
    p_check_sel.add_argument("--settings", type=Path, default=DEFAULT_SETTINGS_PATH)
    p_check_sel.add_argument("--profile-dir", type=Path, default=None)
    p_check_sel.add_argument("--live", action="store_true", help="Probe instagram.com headlessly.")

    # launchd install
    p_launchd = subparsers.add_parser("launchd", help="macOS launchd plist management.")
    launchd_sub = p_launchd.add_subparsers(dest="launchd_command", required=True)
    p_install = launchd_sub.add_parser("install", help="Install worker launchd plist into LaunchAgents.")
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


def _resolve_runtime_and_db(
    args: argparse.Namespace,
    settings: DaruiSettings,
) -> tuple[Path, Path]:
    runtime_dir = (
        Path(args.runtime_dir)
        if getattr(args, "runtime_dir", None) is not None
        else Path(settings.paths.runtime_dir)
    )
    db_path = (
        Path(args.db_path)
        if getattr(args, "db_path", None) is not None
        else (runtime_dir / "darui.db")
    )
    return runtime_dir, db_path


def _build_browser_adapter(
    settings: DaruiSettings,
    *,
    runtime_dir: Path,
    profile_dir: Path | None = None,
    headed: bool = False,
) -> InstagramBrowserAdapter:
    resolved_profile = (
        Path(profile_dir)
        if profile_dir is not None
        else Path(settings.browser.profile_dir)
    )
    return InstagramBrowserAdapter(
        profile_dir=resolved_profile,
        headless=False if headed else settings.browser.headless,
        selectors_path=settings.paths.selectors_path,
        runtime_dir=runtime_dir,
        timezone_name=settings.browser.timezone,
        action_timeout_ms=settings.browser.action_timeout_ms,
        viewport_width=settings.browser.viewport_width,
        viewport_height=settings.browser.viewport_height,
    )


def _scrub_confirm_token(message: str, confirm_token: str | None) -> str:
    safe = redact_secrets(message)
    if isinstance(confirm_token, str):
        stripped = confirm_token.strip()
        if stripped:
            safe = safe.replace(stripped, "[REDACTED]")
    return safe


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


def _cmd_worker_run_due(args: argparse.Namespace) -> int:
    settings = load_settings(args.settings)
    runtime_dir, db_path = _resolve_runtime_and_db(args, settings)
    templates_dir = (
        Path(args.templates_dir)
        if args.templates_dir is not None
        else Path(settings.paths.templates_dir)
    )
    init_db(db_path)
    adapter = _build_browser_adapter(
        settings,
        runtime_dir=runtime_dir,
        profile_dir=args.profile_dir,
        headed=bool(args.headed),
    )

    run_report = asyncio.run(
        run_due_jobs(
            db_path=db_path,
            browser_adapter=adapter,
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


def _cmd_confirm(args: argparse.Namespace) -> int:
    settings = load_settings(args.settings)
    runtime_dir, db_path = _resolve_runtime_and_db(args, settings)
    templates_dir = (
        Path(args.templates_dir)
        if args.templates_dir is not None
        else Path(settings.paths.templates_dir)
    )
    init_db(db_path)
    adapter = _build_browser_adapter(
        settings,
        runtime_dir=runtime_dir,
        profile_dir=args.profile_dir,
        headed=bool(args.headed),
    )

    try:
        result = asyncio.run(
            confirm_job(
                args.job_id,
                args.confirm_token,
                db_path=db_path,
                browser_adapter=adapter,
                runtime_root=runtime_dir,
                inbox_root=args.inbox_dir,
                templates_dir=templates_dir,
            )
        )
    except DaruiError as exc:
        safe_msg = _scrub_confirm_token(exc.message, args.confirm_token)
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


def _cmd_browser_login(args: argparse.Namespace) -> int:
    settings = load_settings(args.settings)
    runtime_dir = Path(settings.paths.runtime_dir)
    adapter = _build_browser_adapter(
        settings,
        runtime_dir=runtime_dir,
        profile_dir=args.profile_dir,
        headed=True,
    )
    result = asyncio.run(adapter.interactive_login(timeout_seconds=int(args.timeout_seconds)))
    _print_json(
        {
            "status": "ok" if result.ok else "timeout",
            "profile_dir": str(result.profile_dir),
            "message": result.message,
        }
    )
    return 0 if result.ok else 1


def _cmd_browser_status(args: argparse.Namespace) -> int:
    settings = load_settings(args.settings)
    runtime_dir = Path(settings.paths.runtime_dir)
    adapter = _build_browser_adapter(
        settings,
        runtime_dir=runtime_dir,
        profile_dir=args.profile_dir,
        headed=False,
    )
    health = asyncio.run(adapter.check_session_health(probe_live=bool(args.live)))
    _print_json(
        {
            "ok": health.ok,
            "profile_exists": health.profile_exists,
            "logged_in": health.logged_in,
            "profile_dir": str(health.profile_dir),
            "detail": health.detail,
        }
    )
    return 0 if health.ok else 2


def _cmd_health_check_selectors(args: argparse.Namespace) -> int:
    settings = load_settings(args.settings)
    runtime_dir = Path(settings.paths.runtime_dir)
    adapter = _build_browser_adapter(
        settings,
        runtime_dir=runtime_dir,
        profile_dir=args.profile_dir,
        headed=False,
    )
    report = asyncio.run(adapter.check_selectors_readonly(live=bool(args.live)))
    _print_json(
        {
            "ok": report.ok,
            "mode": report.mode,
            "auth_required": report.auth_required,
            "selectors_path": str(report.selectors_path),
            "detail": report.detail,
            "probes": [
                {
                    "key": p.key,
                    "status": p.status,
                    "candidate_count": p.candidate_count,
                    "matched_selector": p.matched_selector,
                    "detail": p.detail,
                }
                for p in report.probes
            ],
        }
    )
    if report.auth_required:
        return 2
    return 0 if report.ok else 1


def _cmd_launchd_install(args: argparse.Namespace) -> int:
    installed = install_launchd_plists(
        launch_agents_dir=args.launch_agents_dir,
        project_root=args.project_root,
        log_dir=args.log_dir,
    )
    _print_json({"installed": [str(p) for p in installed]})
    return 0


def _cmd_tui(args: argparse.Namespace) -> int:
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
        if args.command == "browser" and args.browser_command == "login":
            return _cmd_browser_login(args)
        if args.command == "browser" and args.browser_command == "status":
            return _cmd_browser_status(args)
        if args.command == "health" and args.health_command == "check-selectors":
            return _cmd_health_check_selectors(args)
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
