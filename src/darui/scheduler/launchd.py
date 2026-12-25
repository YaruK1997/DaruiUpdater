"""macOS launchd plist template generation and explicit installation (FR-08, NFR-08)."""

from __future__ import annotations

import os
import plistlib
import sys
import tempfile
from pathlib import Path
from typing import Any

WORKER_LABEL = "com.daruiupdater.worker"
TOKEN_REFRESH_LABEL = "com.daruiupdater.token-refresh"

WORKER_PLIST_FILENAME = f"{WORKER_LABEL}.plist"
TOKEN_REFRESH_PLIST_FILENAME = f"{TOKEN_REFRESH_LABEL}.plist"

WORKER_INTERVAL_SECONDS = 300
TOKEN_REFRESH_INTERVAL_SECONDS = 30 * 86_400

DEFAULT_LAUNCH_AGENTS_DIR = Path.home() / "Library" / "LaunchAgents"
PLIST_FILE_MODE = 0o644


def _resolve_log_dir(project_root: Path, log_dir: Path | None) -> Path:
    if log_dir is not None:
        return Path(log_dir).resolve()
    return (project_root / ".runtime" / "logs").resolve()


def _resolve_python(python_executable: str | None) -> str:
    return python_executable if python_executable else sys.executable


def build_worker_plist(
    *,
    project_root: Path | None = None,
    log_dir: Path | None = None,
    python_executable: str | None = None,
    interval_seconds: int = WORKER_INTERVAL_SECONDS,
    run_at_load: bool = False,
) -> dict[str, Any]:
    """Build plist dictionary for ``com.daruiupdater.worker`` (300s interval)."""
    if interval_seconds <= 0:
        raise ValueError(f"interval_seconds must be positive, got {interval_seconds!r}.")
    root = (Path(project_root) if project_root is not None else Path.cwd()).resolve()
    logs = _resolve_log_dir(root, log_dir)
    return {
        "Label": WORKER_LABEL,
        "ProgramArguments": [_resolve_python(python_executable), "-m", "darui.cli", "worker", "run-due"],
        "WorkingDirectory": str(root),
        "StartInterval": int(interval_seconds),
        "RunAtLoad": bool(run_at_load),
        "StandardOutPath": str(logs / "launchd_worker.out.log"),
        "StandardErrorPath": str(logs / "launchd_worker.err.log"),
    }


def build_token_refresh_plist(
    *,
    project_root: Path | None = None,
    log_dir: Path | None = None,
    python_executable: str | None = None,
    interval_seconds: int = TOKEN_REFRESH_INTERVAL_SECONDS,
    run_at_load: bool = False,
) -> dict[str, Any]:
    """Build plist dictionary for ``com.daruiupdater.token-refresh`` (30-day interval)."""
    if interval_seconds <= 0:
        raise ValueError(f"interval_seconds must be positive, got {interval_seconds!r}.")
    root = (Path(project_root) if project_root is not None else Path.cwd()).resolve()
    logs = _resolve_log_dir(root, log_dir)
    return {
        "Label": TOKEN_REFRESH_LABEL,
        "ProgramArguments": [
            _resolve_python(python_executable),
            "-m",
            "darui.cli",
            "auth",
            "refresh-token",
        ],
        "WorkingDirectory": str(root),
        "StartInterval": int(interval_seconds),
        "RunAtLoad": bool(run_at_load),
        "StandardOutPath": str(logs / "launchd_token_refresh.out.log"),
        "StandardErrorPath": str(logs / "launchd_token_refresh.err.log"),
    }


def render_plist_xml(plist_data: dict[str, Any]) -> bytes:
    """Serialize a plist dictionary to safe XML bytes via ``plistlib``."""
    return plistlib.dumps(plist_data, fmt=plistlib.FMT_XML, sort_keys=True)


def _write_file_atomic(target: Path, content: bytes, mode: int = PLIST_FILE_MODE) -> None:
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, target)
        tmp_path = None
    finally:
        if tmp_path is not None:
            tmp_path.unlink(missing_ok=True)


def install_launchd_plists(
    *,
    launch_agents_dir: Path | None = None,
    project_root: Path | None = None,
    log_dir: Path | None = None,
    python_executable: str | None = None,
) -> list[Path]:
    """Explicitly write worker and token-refresh launchd plists and create log directory."""
    root = (Path(project_root) if project_root is not None else Path.cwd()).resolve()
    logs = _resolve_log_dir(root, log_dir)
    agents_dir = (
        Path(launch_agents_dir) if launch_agents_dir is not None else DEFAULT_LAUNCH_AGENTS_DIR
    )

    logs.mkdir(parents=True, exist_ok=True)
    agents_dir.mkdir(parents=True, exist_ok=True)

    worker_plist = build_worker_plist(
        project_root=root,
        log_dir=logs,
        python_executable=python_executable,
    )
    refresh_plist = build_token_refresh_plist(
        project_root=root,
        log_dir=logs,
        python_executable=python_executable,
    )

    worker_path = agents_dir / WORKER_PLIST_FILENAME
    refresh_path = agents_dir / TOKEN_REFRESH_PLIST_FILENAME

    _write_file_atomic(worker_path, render_plist_xml(worker_plist))
    _write_file_atomic(refresh_path, render_plist_xml(refresh_plist))
    return [worker_path, refresh_path]
