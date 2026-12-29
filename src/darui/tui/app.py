"""Textual 4-view keyboard-driven TUI for DaruiUpdater (FR-10, AC-36..38, EC-56..62)."""

from __future__ import annotations

import asyncio
import datetime as dt
import fcntl
import hashlib
import json
import logging
import os
import stat
import tempfile
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal

import yaml
from rich.text import Text
from textual import events, on, work
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import ModalScreen
from textual.widgets import (
    Button,
    Checkbox,
    ContentSwitcher,
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    OptionList,
    Static,
)
from textual.widgets.option_list import Option

from darui.core.guards import redact_secrets
from darui.core.inbox_scanner import (
    CAROUSEL_WARNING_THRESHOLD,
    InboxBatch,
    discover_inbox_batches,
)
from darui.core.schemas import (
    DaruiError,
    DaruiValidationError,
    ExecutionOptions,
    PostPayload,
    ValidationErrorDetail,
    normalize_tui_handle,
)
from darui.core.settings import DaruiSettings
from darui.core.templates import (
    DEFAULT_TEMPLATES_DIR,
    MAX_CAPTION_LENGTH,
    RenderedCaption,
    render_caption,
)
from darui.core.verifier import (
    DEFAULT_CALENDAR_PATH,
    VerificationReport,
    verify_post,
)
from darui.execution.browser_adapter import (
    BrowserSessionHealth,
    InstagramBrowserAdapter,
    SelectorAuditReport,
)
from darui.execution.router import (
    DEFAULT_RUNTIME_ROOT,
    PublishResult,
    StageResult,
    compute_staggered_schedule,
    confirm_job,
    stage_job,
)
from darui.providers.base import SearchItem, SearchProvider, SearchResponse, SearchScope
from darui.providers.composite import CompositeSearchProvider
from darui.providers.ig_funnel import DEFAULT_BROWSER_PROFILE_DIR, DEFAULT_SELECTORS_PATH
from darui.scheduler.launchd import (
    DEFAULT_LAUNCH_AGENTS_DIR,
    WORKER_PLIST_FILENAME,
)
from darui.scheduler.service import cancel_job, retry_job
from darui.storage.db import DEFAULT_DB_PATH, connect_db, format_utc, init_db, parse_utc
from darui.storage.history import PublishHistoryEntry, list_publish_history
from darui.storage.known_handles import DEFAULT_KNOWN_HANDLES_PATH, KnownHandlesStore

logger = logging.getLogger(__name__)

DEFAULT_DEBOUNCE_SECONDS = 0.3
DEFAULT_EXTERNAL_TIMEOUT_MS = 5000
MIN_TERMINAL_WIDTH = 80
MIN_TERMINAL_HEIGHT = 24
DRAFT_FILE_MODE = 0o600
UTC_PLUS_8 = dt.timezone(dt.timedelta(hours=8))


def format_utc8(utc_value: str | None) -> str:
    """Convert a UTC ISO-8601 timestamp string to ``YYYY-MM-DD HH:MM:SS`` in UTC+8."""
    if not utc_value or not str(utc_value).strip():
        return "-"
    try:
        parsed = parse_utc(str(utc_value).strip())
    except ValueError:
        return str(utc_value)
    return parsed.astimezone(UTC_PLUS_8).strftime("%Y-%m-%d %H:%M:%S")


DEFAULT_SCHEDULE_OFFSET_MINUTES = 30


def _ensure_utc_now(now_fn: Callable[[], dt.datetime] | None) -> dt.datetime:
    current = now_fn() if now_fn is not None else dt.datetime.now(dt.timezone.utc)
    if current.tzinfo is None:
        return current.replace(tzinfo=dt.timezone.utc)
    return current.astimezone(dt.timezone.utc)


def parse_utc8_schedule_input(raw: str, *, now_utc: dt.datetime) -> str:
    """Parse manual UTC+8 schedule input; empty string defaults to ``now_utc + 30 min``."""
    cleaned = raw.strip()
    if not cleaned:
        return format_utc(now_utc + dt.timedelta(minutes=DEFAULT_SCHEDULE_OFFSET_MINUTES))

    normalized = cleaned.replace("/", "-")
    parsed: dt.datetime | None = None
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M", "%Y-%m-%dT%H:%M:%S"):
        try:
            parsed = dt.datetime.strptime(normalized, fmt).replace(tzinfo=UTC_PLUS_8)
            break
        except ValueError:
            continue
    if parsed is None:
        try:
            iso_dt = dt.datetime.fromisoformat(normalized.replace("Z", "+00:00"))
            parsed = iso_dt.replace(tzinfo=UTC_PLUS_8) if iso_dt.tzinfo is None else iso_dt
        except ValueError as exc:
            raise ValueError("時間格式錯誤，請輸入 YYYY-MM-DD HH:MM（UTC+8）或留空自動 +30 分鐘") from exc

    target_utc = parsed.astimezone(dt.timezone.utc)
    if target_utc <= now_utc:
        raise ValueError("發佈時間必須晚於目前時間（UTC+8）")
    return format_utc(target_utc)

SleepFn = Callable[[float], Awaitable[None]]
StageCallback = Callable[[PostPayload, ExecutionOptions, str, str], StageResult]
ConfirmCallback = Callable[[str, str], Awaitable[PublishResult]]
CdpHealthProbe = Callable[[], Awaitable[tuple[bool, str]]]
SelectorProbe = Callable[[str, list[str]], Awaitable[Literal["ok", "warn", "fail"]]]

_NUMERIC_FIELDS: tuple[str, ...] = ("year", "day", "day_num")


def _scrub_secret_text(message: str, *secrets_to_mask: str | None) -> str:
    safe = redact_secrets(message)
    for secret in secrets_to_mask:
        if isinstance(secret, str):
            stripped = secret.strip()
            if stripped:
                safe = safe.replace(stripped, "[REDACTED]")
    return safe


@dataclass(frozen=True)
class IgSearchSelection:
    """Result dismissed by ``IgSearchModal`` on Enter confirmation (AC-36)."""

    handle: str
    query: str
    source: str
    save_to_memory: bool


@dataclass(frozen=True)
class HealthProbeSnapshot:
    """Read-only diagnostic snapshot rendered by the Health view (FR-10)."""

    browser_health: BrowserSessionHealth
    headless: bool
    selector_probes: dict[str, tuple[str, int]] = field(default_factory=dict)
    worker_plist_installed: bool = False


def draft_path_for_batch(drafts_dir: Path, batch_id: str) -> Path:
    """Return ``<drafts_dir>/<sha256_prefix12(batch_id)>.json`` (AC-36)."""
    digest12 = hashlib.sha256(batch_id.encode("utf-8")).hexdigest()[:12]
    return Path(drafts_dir) / f"{digest12}.json"


def _lock_draft_file(lock_path: Path) -> int:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_RDWR, DRAFT_FILE_MODE)
    try:
        os.fchmod(lock_fd, DRAFT_FILE_MODE)
    except OSError:
        pass
    fcntl.flock(lock_fd, fcntl.LOCK_EX)
    return lock_fd


def save_draft_atomic(drafts_dir: Path, batch_id: str, data: dict[str, Any]) -> Path:
    """Atomically write a batch draft JSON with ``flock`` + ``os.replace`` + ``0o600`` (AC-36, NFR-04)."""
    target = draft_path_for_batch(drafts_dir, batch_id)
    lock_path = Path(f"{target}.lock")
    payload = dict(data)
    payload["batch_id"] = batch_id
    serialized = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"

    lock_fd: int | None = None
    tmp_path: str | None = None
    try:
        lock_fd = _lock_draft_file(lock_path)
        fd, tmp_path = tempfile.mkstemp(
            prefix=f".{target.name}.",
            suffix=".tmp",
            dir=str(target.parent),
        )
        os.fchmod(fd, DRAFT_FILE_MODE)
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(serialized)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
        tmp_path = None
        os.chmod(target, DRAFT_FILE_MODE)
        mode = stat.S_IMODE(target.stat().st_mode)
        if mode != DRAFT_FILE_MODE:
            raise DaruiError(
                code="DRAFT_PERMISSION_ERROR",
                field="drafts_dir",
                message=f"草稿權限為 {oct(mode)}，預期 0o600",
            )
        return target
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)


def load_draft(drafts_dir: Path, batch_id: str) -> dict[str, Any] | None:
    """Load saved draft JSON using the hashed ``batch_id`` filename if present."""
    candidate = draft_path_for_batch(drafts_dir, batch_id)
    if not candidate.is_file():
        return None
    try:
        raw = json.loads(candidate.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Failed to load draft %s: %s", candidate.name, exc)
        return None
    return raw if isinstance(raw, dict) else None


def _load_selector_health_keys(selectors_path: Path) -> tuple[list[str], dict[str, list[str]]]:
    """Read ``health_probe_keys`` and ``selectors`` map from ``config/ig_selectors.yaml`` (§4.6)."""
    if not selectors_path.is_file():
        return ([], {})
    try:
        raw = yaml.safe_load(selectors_path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        logger.warning("Unable to read selectors YAML %s: %s", selectors_path, exc)
        return ([], {})
    if not isinstance(raw, dict):
        return ([], {})
    keys_raw = raw.get("health_probe_keys")
    selectors_raw = raw.get("selectors")
    keys = [str(k) for k in keys_raw if isinstance(k, str) and k.strip()] if isinstance(keys_raw, list) else []
    selectors: dict[str, list[str]] = {}
    if isinstance(selectors_raw, dict):
        for name, vals in selectors_raw.items():
            if isinstance(vals, list):
                selectors[str(name)] = [str(v) for v in vals if isinstance(v, str) and v.strip()]
    return (keys, selectors)


def _list_schedule_jobs(db_path: Path) -> list[dict[str, Any]]:
    if not db_path.is_file():
        return []
    conn = connect_db(db_path)
    try:
        rows = conn.execute(
            """
            SELECT job_id, batch_id, schedule_mode, status, scheduled_at_utc,
                   track_used, last_error_code, retry_count
            FROM schedule_jobs
            ORDER BY scheduled_at_utc DESC, created_at_utc DESC
            LIMIT 200
            """
        ).fetchall()
        return [dict(row) for row in rows]
    finally:
        conn.close()


def _parse_csv_tokens(raw: str) -> list[str]:
    if not raw.strip():
        return []
    parts = [p.strip() for p in raw.replace("，", ",").replace(",", " ").split()]
    return [p for p in parts if p]


def _format_batch_label(batch: InboxBatch, *, has_error: bool = False) -> str:
    if batch.already_posted:
        marker = "[x]"
    elif batch.is_blocked or has_error or batch.required_prompts:
        marker = "[!]"
    elif "carousel_over_10_warning" in batch.warnings or len(batch.media_paths) > CAROUSEL_WARNING_THRESHOLD:
        marker = "[~]"
    else:
        marker = "[ ]"
    count = len(batch.media_paths)
    return f"{marker} {batch.batch_id} ({count})"


def _format_search_option(item: SearchItem) -> str:
    return f"[{item.source}] {item.label}  ({item.score:.2f})"


def _batch_media_missing(batch: InboxBatch) -> list[Path]:
    return [p for p in batch.media_paths if not Path(p).is_file()]


class HelpModal(ModalScreen[None]):
    """Keyboard shortcuts help overlay (``[?]``)."""

    BINDINGS = [
        Binding("escape", "dismiss", "關閉"),
        Binding("question_mark", "dismiss", "關閉"),
    ]

    def compose(self) -> ComposeResult:
        with Vertical(id="help-dialog"):
            yield Static("快捷鍵說明 / Keyboard Shortcuts", classes="section-title")
            yield Static(
                "\n".join(
                    [
                        "  [S]  IG Search Modal（搜尋並回填 coser_handle，自動去除 @）",
                        "  [E]  編輯當前批次欄位",
                        "  [Ctrl+S] 儲存當前批次草稿（於輸入框內亦可觸發）",
                        "  [Ctrl+R / F5] 重新整理當前視圖（重掃收件匣／佇列／健康狀態，輸入框內可觸發）",
                        "  [V]  重跑 FR-02~04 校驗並更新預覽與紅綠燈",
                        "  [P]  Stage 產生核可 Token（驗證失敗時阻擋，不寫入 DB）",
                        "  [Q]  切換 Schedule Queue & History 視圖",
                        "  [H]  切換 Health & Auth 視圖",
                        "  [I]  返回 Inbox & Drafts 主畫面",
                        "  [C]  Queue 視圖：取消選取任務",
                        "  [R]  Queue 視圖：人工重試選取任務（轉 PENDING_APPROVAL）",
                        "  [A]  Queue 視圖：核可選取的 PENDING_APPROVAL 任務",
                        "  [?]  開啟/關閉本說明",
                        "  [Ctrl+Q] 離開程式",
                    ]
                )
            )
            with Horizontal(id="stage-actions"):
                yield Button("關閉 (Esc)", id="btn-help-close", variant="primary")

    @on(Button.Pressed, "#btn-help-close")
    def _close_help(self) -> None:
        self.dismiss(None)


class StageResultModal(ModalScreen[PublishResult | None]):
    """Modal displaying one-time approval token and caption preview after ``stage_job`` (FR-07/10)."""

    BINDINGS = [
        Binding("escape", "close_later", "稍後核可"),
    ]

    def __init__(
        self,
        result: StageResult,
        *,
        scheduled_at_utc: str | None = None,
        confirm_handler: ConfirmCallback | None = None,
    ) -> None:
        super().__init__()
        self._result = result
        self._scheduled_at_utc = scheduled_at_utc
        self._confirm_handler = confirm_handler

    def compose(self) -> ComposeResult:
        with Vertical(id="stage-dialog"):
            yield Static("已建立核可任務（PENDING_APPROVAL）", classes="section-title")
            yield Static(f"Job ID: {self._result.job_id}")
            if self._scheduled_at_utc is not None:
                yield Static(f"Scheduled (UTC+8): {format_utc8(self._scheduled_at_utc)}")
            yield Static(f"Payload SHA-256: {self._result.payload_sha256[:16]}...")
            yield Static(f"Expires (UTC+8): {format_utc8(self._result.expires_at_utc)}")
            yield Static(f"Confirm Token (一次性核可): {self._result.confirm_token}")
            with VerticalScroll(id="stage-preview"):
                yield Static(self._result.preview_caption, markup=False)
            yield Static("", id="stage-confirm-error", markup=False)
            with Horizontal(id="stage-actions"):
                yield Button(
                    "立即核可 (Confirm)",
                    id="btn-stage-confirm",
                    variant="success",
                    disabled=self._confirm_handler is None,
                )
                yield Button("稍後核可 (Esc)", id="btn-stage-close", variant="default")

    def action_close_later(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#btn-stage-close")
    def _close(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#btn-stage-confirm")
    def _on_confirm_pressed(self) -> None:
        if self._confirm_handler is None:
            self.query_one("#stage-confirm-error", Static).update("尚未設定核可處理函式。")
            return
        self.query_one("#btn-stage-confirm", Button).disabled = True
        self.query_one("#stage-confirm-error", Static).update("")
        self._execute_confirm()

    @work(exclusive=True, group="stage_confirm")
    async def _execute_confirm(self) -> None:
        assert self._confirm_handler is not None
        try:
            pub_result = await self._confirm_handler(
                self._result.job_id,
                self._result.confirm_token,
            )
        except DaruiError as exc:
            safe = _scrub_secret_text(exc.message, self._result.confirm_token)
            self.query_one("#stage-confirm-error", Static).update(f"核可失敗 ({exc.code}): {safe}")
            self.query_one("#btn-stage-confirm", Button).disabled = False
            return
        except Exception as exc:
            safe = _scrub_secret_text(str(exc), self._result.confirm_token)
            self.query_one("#stage-confirm-error", Static).update(f"核可失敗: {safe}")
            self.query_one("#btn-stage-confirm", Button).disabled = False
            return
        self.dismiss(pub_result)


class ConfirmTokenModal(ModalScreen[PublishResult | None]):
    """Manual one-time confirm_token modal opened from Queue view (``[A]``)."""

    BINDINGS = [
        Binding("escape", "cancel", "取消"),
    ]

    def __init__(
        self,
        *,
        job_id: str,
        batch_id: str,
        confirm_handler: ConfirmCallback,
    ) -> None:
        super().__init__()
        self._job_id = job_id
        self._batch_id = batch_id
        self._confirm_handler = confirm_handler

    def compose(self) -> ComposeResult:
        with Vertical(id="confirm-token-dialog"):
            yield Static("手動核可任務（FR-07）", classes="section-title")
            yield Static(f"Job ID: {self._job_id}  ｜  Batch: {self._batch_id}", markup=False)
            yield Input(
                value="",
                placeholder="貼上一次性 confirm_token",
                password=True,
                id="confirm-token-input",
            )
            yield Static("", id="confirm-token-error", markup=False)
            with Horizontal(id="confirm-token-actions"):
                yield Button("確認核可 (Enter)", id="btn-confirm-token-submit", variant="success")
                yield Button("取消 (Esc)", id="btn-confirm-token-cancel", variant="default")

    def on_mount(self) -> None:
        self.query_one("#confirm-token-input", Input).focus()

    def action_cancel(self) -> None:
        self.dismiss(None)

    @on(Button.Pressed, "#btn-confirm-token-cancel")
    def _on_cancel_pressed(self) -> None:
        self.dismiss(None)

    def _submit(self) -> None:
        token = self.query_one("#confirm-token-input", Input).value.strip()
        if not token:
            self.query_one("#confirm-token-error", Static).update("請輸入一次性 confirm_token。")
            return
        self.query_one("#btn-confirm-token-submit", Button).disabled = True
        self.query_one("#confirm-token-error", Static).update("")
        self._execute_confirm(token)

    @on(Input.Submitted, "#confirm-token-input")
    def _on_input_submitted(self, _event: Input.Submitted) -> None:
        self._submit()

    @on(Button.Pressed, "#btn-confirm-token-submit")
    def _on_submit_pressed(self) -> None:
        self._submit()

    @work(exclusive=True, group="confirm_token")
    async def _execute_confirm(self, token: str) -> None:
        try:
            pub_result = await self._confirm_handler(self._job_id, token)
        except DaruiError as exc:
            safe = _scrub_secret_text(exc.message, token)
            self.query_one("#confirm-token-error", Static).update(f"核可失敗 ({exc.code}): {safe}")
            self.query_one("#btn-confirm-token-submit", Button).disabled = False
            return
        except Exception as exc:
            safe = _scrub_secret_text(str(exc), token)
            self.query_one("#confirm-token-error", Static).update(f"核可失敗: {safe}")
            self.query_one("#btn-confirm-token-submit", Button).disabled = False
            return
        self.dismiss(pub_result)


class ScheduleConfirmModal(ModalScreen[tuple[str, bool] | None]):
    """Mandatory manual publish time confirmation modal before staging a job to queue."""

    BINDINGS = [
        Binding("escape", "cancel", "取消"),
        Binding("enter", "confirm", "確認", priority=False),
    ]

    def __init__(
        self,
        *,
        batch_id: str,
        schedule_mode: str,
        now_fn: Callable[[], dt.datetime] | None = None,
        initial_time_utc8: str = "",
        initial_dry_run: bool = False,
        queue_progress: str = "",
    ) -> None:
        super().__init__()
        self._batch_id = batch_id
        self._schedule_mode = schedule_mode
        self._now_fn = now_fn
        self._initial_time_utc8 = initial_time_utc8
        self._initial_dry_run = bool(initial_dry_run)
        self._queue_progress = queue_progress

    def compose(self) -> ComposeResult:
        with Vertical(id="schedule-confirm-dialog"):
            title = (
                f"確認發佈時間（UTC+8）{self._queue_progress}"
                if self._queue_progress
                else "確認發佈時間（UTC+8）"
            )
            yield Static(title, classes="section-title")
            yield Static(f"批次：{self._batch_id}  ｜  模式：{self._schedule_mode}", markup=False)
            yield Static("預設空白供手動輸入；留空直接送出將自動帶入目前時間 +30 分鐘。", markup=False)
            yield Input(
                value=self._initial_time_utc8,
                placeholder="YYYY-MM-DD HH:MM（留空 = 現在 +30 分鐘）",
                id="schedule-time-input",
            )
            yield Checkbox(
                "Dry-Run 模擬模式（不實際發佈、不寫入 publish_history）",
                value=self._initial_dry_run,
                id="schedule-dry-run",
            )
            yield Static("", id="schedule-confirm-error", markup=False)
            with Horizontal(id="schedule-confirm-actions"):
                yield Button("確認加入 Queue (Enter)", id="btn-schedule-confirm", variant="primary")
                yield Button("取消 (Esc)", id="btn-schedule-cancel", variant="default")

    def on_mount(self) -> None:
        self.query_one("#schedule-time-input", Input).focus()

    def _submit(self) -> None:
        raw = self.query_one("#schedule-time-input", Input).value
        dry_run = bool(self.query_one("#schedule-dry-run", Checkbox).value)
        now_utc = _ensure_utc_now(self._now_fn)
        try:
            scheduled_at_utc = parse_utc8_schedule_input(raw, now_utc=now_utc)
        except ValueError as exc:
            self.query_one("#schedule-confirm-error", Static).update(str(exc))
            return
        self.dismiss((scheduled_at_utc, dry_run))

    @on(Input.Submitted, "#schedule-time-input")
    def _on_schedule_input_submitted(self, _event: Input.Submitted) -> None:
        self._submit()

    @on(Button.Pressed, "#btn-schedule-confirm")
    def _on_confirm_pressed(self) -> None:
        self._submit()

    def action_confirm(self) -> None:
        self._submit()

    @on(Button.Pressed, "#btn-schedule-cancel")
    def _on_cancel_pressed(self) -> None:
        self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class StaggeredScheduleModal(ModalScreen[tuple[list[tuple[str, str]], bool] | None]):
    """Preview staggered schedule assignments and queue per-batch manual confirmation (``[B]``)."""

    BINDINGS = [
        Binding("escape", "cancel", "取消"),
        Binding("enter", "confirm", "開始逐批確認", priority=False),
    ]

    def __init__(
        self,
        *,
        batch_ids: Sequence[str],
        scope_label: str,
        now_fn: Callable[[], dt.datetime] | None = None,
    ) -> None:
        super().__init__()
        self._batch_ids = sorted(batch_ids)
        self._scope_label = scope_label
        self._now_fn = now_fn

    def compose(self) -> ComposeResult:
        with Vertical(id="stagger-dialog"):
            yield Static("批量錯開排程試算（UTC+8）", classes="section-title")
            yield Static(
                f"對象：{self._scope_label}（共 {len(self._batch_ids)} 批，將逐批彈窗人工核可）",
                markup=False,
            )
            yield Static("起始時間（UTC+8，留空 = 現在 +30 分鐘）", markup=False)
            yield Input(
                value="",
                placeholder="YYYY-MM-DD HH:MM",
                id="stagger-start-input",
            )
            yield Static("間隔小時數（正數，例：24）", markup=False)
            yield Input(
                value="24",
                placeholder="24",
                id="stagger-interval-input",
            )
            yield Checkbox(
                "Dry-Run 模擬模式（不實際發佈、不寫入 publish_history）",
                value=False,
                id="stagger-dry-run",
            )
            yield Static("", id="stagger-preview", markup=False)
            yield Static("", id="stagger-error", markup=False)
            with Horizontal(id="stagger-actions"):
                yield Button("開始逐批確認 (Enter)", id="btn-stagger-confirm", variant="primary")
                yield Button("取消 (Esc)", id="btn-stagger-cancel", variant="default")

    def on_mount(self) -> None:
        self._refresh_preview()
        self.query_one("#stagger-start-input", Input).focus()

    def _compute_assignments(self) -> list[tuple[str, str]]:
        raw_start = self.query_one("#stagger-start-input", Input).value
        raw_interval = self.query_one("#stagger-interval-input", Input).value.strip()
        now_utc = _ensure_utc_now(self._now_fn)
        start_utc_str = parse_utc8_schedule_input(raw_start, now_utc=now_utc)
        try:
            interval = float(raw_interval)
        except ValueError as exc:
            raise ValueError("間隔小時數必須為正數。") from exc
        assigned = compute_staggered_schedule(
            self._batch_ids,
            start_utc_str,
            interval,
            schedule_mode="local_queue",
            now=now_utc,
        )
        return [(bid, assigned[bid]) for bid in sorted(assigned.keys())]

    def _refresh_preview(self) -> None:
        preview = self.query_one("#stagger-preview", Static)
        err = self.query_one("#stagger-error", Static)
        try:
            pairs = self._compute_assignments()
        except (ValueError, DaruiError) as exc:
            preview.update("")
            err.update(str(exc))
            return
        err.update("")
        lines = [f"  • {bid}  →  {format_utc8(ts)} UTC+8" for bid, ts in pairs]
        preview.update("\n".join(lines))

    @on(Input.Changed, "#stagger-start-input")
    @on(Input.Changed, "#stagger-interval-input")
    def _on_inputs_changed(self, _event: Input.Changed) -> None:
        self._refresh_preview()

    def _submit(self) -> None:
        try:
            pairs = self._compute_assignments()
        except (ValueError, DaruiError) as exc:
            self.query_one("#stagger-error", Static).update(str(exc))
            return
        dry_run = bool(self.query_one("#stagger-dry-run", Checkbox).value)
        self.dismiss((pairs, dry_run))

    @on(Button.Pressed, "#btn-stagger-confirm")
    def _on_confirm_pressed(self) -> None:
        self._submit()

    def action_confirm(self) -> None:
        self._submit()

    @on(Button.Pressed, "#btn-stagger-cancel")
    def _on_cancel_pressed(self) -> None:
        self.dismiss(None)

    def action_cancel(self) -> None:
        self.dismiss(None)


class IgSearchModal(ModalScreen[IgSearchSelection | None]):
    """Interactive IG Handle search modal (``[S]``, FR-10, AC-36)."""

    BINDINGS = [
        Binding("escape", "cancel", "取消"),
        Binding("enter", "confirm_selection", "確認", priority=False),
    ]

    def __init__(
        self,
        search_provider: SearchProvider,
        *,
        initial_query: str = "",
        timeout_ms: int = DEFAULT_EXTERNAL_TIMEOUT_MS,
    ) -> None:
        super().__init__()
        self._search_provider = search_provider
        self._initial_query = initial_query
        self._timeout_sec = max(0.1, float(timeout_ms) / 1000.0)
        self._items: list[SearchItem] = []

    def compose(self) -> ComposeResult:
        with Vertical(id="ig-search-dialog"):
            yield Static("IG 帳號搜尋（Enter 回填 coser_handle，自動去除 @）", classes="section-title")
            yield Input(
                value=self._initial_query,
                placeholder="輸入關鍵字（Coser 名稱 / 別名 / handle）",
                id="ig-search-input",
            )
            yield Static("按搜尋或輸入關鍵字查詢...", id="ig-search-status", markup=False)
            yield OptionList(id="ig-search-results")
            yield Checkbox(
                "記憶到 known_handles.local.yaml（0o600 + flock）",
                value=False,
                id="ig-save-memory",
            )
            with Horizontal(id="ig-search-actions"):
                yield Button("搜尋", id="btn-ig-search", variant="default")
                yield Button("確認 (Enter)", id="btn-ig-confirm", variant="primary")
                yield Button("取消 (Esc)", id="btn-ig-cancel", variant="error")

    def on_mount(self) -> None:
        self.query_one("#ig-search-input", Input).focus()
        if self._initial_query.strip():
            self._execute_search(self._initial_query.strip())

    def action_cancel(self) -> None:
        self.dismiss(None)

    @work(exclusive=True, group="ig_modal_search")
    async def _execute_search(self, query: str) -> None:
        status_widget = self.query_one("#ig-search-status", Static)
        results_list = self.query_one("#ig-search-results", OptionList)
        cleaned = query.strip()
        if not cleaned:
            self._items = []
            results_list.clear_options()
            status_widget.update("請輸入搜尋關鍵字。")
            return
        status_widget.update(f"搜尋中：{cleaned}...")
        try:
            response = await asyncio.wait_for(
                self._search_provider.search(cleaned, "ig_handle", expand_remote=True),
                timeout=self._timeout_sec,
            )
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            self._items = []
            results_list.clear_options()
            status_widget.update("搜尋逾時（degraded_sources: timeout），請稍後再試。")
            return
        except Exception as exc:
            logger.warning("IG modal search error: %s", redact_secrets(str(exc)))
            self._items = []
            results_list.clear_options()
            status_widget.update(f"搜尋失敗：{redact_secrets(str(exc))}")
            return

        self._items = list(response.items)
        results_list.set_options(
            [Option(Text(_format_search_option(item)), id=f"ig-{idx}") for idx, item in enumerate(self._items)]
        )
        if self._items:
            results_list.highlighted = 0
        notes: list[str] = [f"找到 {len(self._items)} 筆結果"]
        if response.status == "auth_required":
            notes.append("需先於 Chrome 登入 IG（auth_required）")
        if response.degraded_sources:
            notes.append(f"降級來源：{','.join(response.degraded_sources)}")
        if response.warnings:
            notes.append(f"警告：{','.join(response.warnings)}")
        status_widget.update(" | ".join(notes))

    @on(Button.Pressed, "#btn-ig-search")
    def _on_search_button(self) -> None:
        query = self.query_one("#ig-search-input", Input).value
        self._execute_search(query)

    @on(Button.Pressed, "#btn-ig-confirm")
    def _on_confirm_button(self) -> None:
        self.action_confirm_selection()

    @on(Button.Pressed, "#btn-ig-cancel")
    def _on_cancel_button(self) -> None:
        self.dismiss(None)

    @on(Input.Submitted, "#ig-search-input")
    def _on_input_submitted(self, event: Input.Submitted) -> None:
        if self._items and self.query_one("#ig-search-results", OptionList).highlighted is not None:
            self.action_confirm_selection()
        else:
            self._execute_search(event.value)

    @on(OptionList.OptionSelected, "#ig-search-results")
    def _on_option_selected(self, event: OptionList.OptionSelected) -> None:
        event.stop()
        self.action_confirm_selection()

    def action_confirm_selection(self) -> None:
        results_list = self.query_one("#ig-search-results", OptionList)
        status_widget = self.query_one("#ig-search-status", Static)
        idx = results_list.highlighted
        if idx is None or not (0 <= idx < len(self._items)):
            if self._items:
                idx = 0
            else:
                status_widget.update("尚未選取候選帳號。")
                return
        selected = self._items[idx]
        try:
            normalized = normalize_tui_handle(selected.value)
        except DaruiValidationError as exc:
            status_widget.update(f"Handle 格式無效：{exc.message}")
            return
        save_mem = self.query_one("#ig-save-memory", Checkbox).value
        query = self.query_one("#ig-search-input", Input).value.strip()
        self.dismiss(
            IgSearchSelection(
                handle=normalized,
                query=query,
                source=selected.source,
                save_to_memory=bool(save_mem),
            )
        )


class DaruiApp(App[None]):
    """4-view keyboard-driven Textual TUI for DaruiUpdater (FR-10)."""

    CSS_PATH = "styles.tcss"
    TITLE = "DaruiUpdater TUI"
    SUB_TITLE = "Inbox · Drafts · Queue · Health"

    BINDINGS = [
        Binding("s", "open_ig_search", "IG搜尋"),
        Binding("e", "focus_edit", "編輯"),
        Binding("ctrl+s", "save_draft", "儲存草稿", priority=True),
        Binding("ctrl+r", "refresh_current_view", "重新整理", priority=True),
        Binding("f5", "refresh_current_view", "重新整理", show=False, priority=True),
        Binding("v", "revalidate", "校驗"),
        Binding("p", "stage_current", "Stage"),
        Binding("b", "open_staggered_schedule", "批量排程"),
        Binding("q", "show_queue", "佇列/歷史"),
        Binding("h", "show_health", "健康/憑證"),
        Binding("i", "show_inbox", "收件匣"),
        Binding("c", "cancel_selected_job", "取消任務", show=False),
        Binding("r", "retry_selected_job", "重試任務", show=False),
        Binding("a", "approve_selected_job", "核可任務", show=False),
        Binding("question_mark", "show_help", "說明"),
        Binding("escape", "show_inbox", "返回", show=False),
        Binding("ctrl+q", "quit", "離開"),
    ]

    def __init__(
        self,
        *,
        settings: DaruiSettings | None = None,
        inbox_dir: Path | str | None = None,
        runtime_dir: Path | str | None = None,
        db_path: Path | str | None = None,
        calendar_path: Path | str | None = None,
        templates_dir: Path | str | None = None,
        known_handles_path: Path | str | None = None,
        selectors_path: Path | str | None = None,
        profile_dir: Path | str | None = None,
        headless: bool | None = None,
        launch_agents_dir: Path | str = DEFAULT_LAUNCH_AGENTS_DIR,
        browser_adapter: InstagramBrowserAdapter | None = None,
        browser_health_probe: Callable[[], Awaitable[BrowserSessionHealth]] | None = None,
        search_provider: SearchProvider | None = None,
        stage_callback: StageCallback | None = None,
        confirm_callback: ConfirmCallback | None = None,
        selector_probe: SelectorProbe | None = None,
        batches: Sequence[InboxBatch] | None = None,
        debounce_seconds: float = DEFAULT_DEBOUNCE_SECONDS,
        external_timeout_ms: int | None = None,
        sleep_fn: SleepFn = asyncio.sleep,
        now_fn: Callable[[], dt.datetime] | None = None,
    ) -> None:
        super().__init__()
        cfg = settings
        self.settings = cfg
        self.inbox_dir = Path(
            inbox_dir if inbox_dir is not None else (cfg.paths.inbox_dir if cfg else "media_inbox")
        )
        self.runtime_dir = Path(
            runtime_dir if runtime_dir is not None else (cfg.paths.runtime_dir if cfg else DEFAULT_RUNTIME_ROOT)
        )
        self.drafts_dir = self.runtime_dir / "drafts"
        self.db_path = Path(db_path) if db_path is not None else (self.runtime_dir / "darui.db")
        self.calendar_path = Path(
            calendar_path if calendar_path is not None else (cfg.paths.calendar_path if cfg else DEFAULT_CALENDAR_PATH)
        )
        self.templates_dir = Path(
            templates_dir if templates_dir is not None else (cfg.paths.templates_dir if cfg else DEFAULT_TEMPLATES_DIR)
        )
        self.known_handles_path = Path(
            known_handles_path
            if known_handles_path is not None
            else (cfg.paths.known_handles_path if cfg else DEFAULT_KNOWN_HANDLES_PATH)
        )
        self.selectors_path = Path(
            selectors_path if selectors_path is not None else (cfg.paths.selectors_path if cfg else DEFAULT_SELECTORS_PATH)
        )
        self.profile_dir = Path(
            profile_dir
            if profile_dir is not None
            else (cfg.browser.profile_dir if cfg else DEFAULT_BROWSER_PROFILE_DIR)
        )
        self.headless = (
            bool(headless)
            if headless is not None
            else (cfg.browser.headless if cfg else True)
        )
        self.launch_agents_dir = Path(launch_agents_dir)
        self.debounce_seconds = float(debounce_seconds)
        self.external_timeout_ms = int(
            external_timeout_ms
            if external_timeout_ms is not None
            else (cfg.search.external_timeout_ms if cfg else DEFAULT_EXTERNAL_TIMEOUT_MS)
        )
        self._sleep_fn = sleep_fn
        self._now_fn = now_fn

        self._known_handles_store = KnownHandlesStore(self.known_handles_path)
        self._search_provider: SearchProvider = (
            search_provider
            if search_provider is not None
            else CompositeSearchProvider(memory_store=self._known_handles_store)
        )
        if browser_adapter is not None:
            self._browser_adapter = browser_adapter
        else:
            self._browser_adapter = InstagramBrowserAdapter(
                profile_dir=self.profile_dir,
                headless=self.headless,
                selectors_path=self.selectors_path,
                runtime_dir=self.runtime_dir,
                timezone_name=cfg.browser.timezone if cfg else "Asia/Taipei",
                action_timeout_ms=cfg.browser.action_timeout_ms if cfg else 15_000,
                viewport_width=cfg.browser.viewport_width if cfg else 1280,
                viewport_height=cfg.browser.viewport_height if cfg else 900,
            )
        self._browser_health_probe = browser_health_probe
        self._stage_callback = stage_callback
        self._confirm_callback = confirm_callback
        self._selector_probe = selector_probe

        self._injected_batches = list(batches) if batches is not None else None
        self._batches: list[InboxBatch] = []
        self._selected_batch_idx: int | None = None
        self._suppress_input_events = False
        self._active_suggest_field: str | None = None
        self._active_suggest_query: str = ""
        self._suggest_items: list[SearchItem] = []
        self._last_validation_errors: list[str] = []
        self._last_report: VerificationReport | None = None
        self._jobs_cache: list[dict[str, Any]] = []
        self._history_cache: list[PublishHistoryEntry] = []
        self._stagger_queue: list[tuple[str, str, bool]] = []
        self._stagger_total: int = 0

    def compose(self) -> ComposeResult:
        yield Header(show_clock=False)
        yield Static(
            "視窗過小（最小需求 80×24），請放大終端機視窗以繼續操作。",
            id="min-size-overlay",
            markup=False,
        )
        yield Static(
            "就緒。",
            id="status-banner",
            markup=False,
        )
        with ContentSwitcher(initial="view-inbox", id="view-switcher"):
            # View 1: Inbox & Drafts
            with Vertical(id="view-inbox"):
                with Horizontal(id="inbox-top"):
                    with Vertical(id="left-pane"):
                        yield Static("批次清單 (media_inbox)", classes="section-title")
                        yield Static("", id="empty-state", classes="hidden", markup=False)
                        yield OptionList(id="batch-list")
                    with Vertical(id="right-pane"):
                        with VerticalScroll(id="edit-form"):
                            yield self._field_row("coser_handle", "Coser Handle", "不含 @")
                            yield self._field_row("year", "Year", "例：2026")
                            yield self._field_row("month_abbr", "Month Abbr", "例：Aug.")
                            yield self._field_row("day", "Day", "1..31")
                            yield self._field_row("event_code", "Event Code", "例：CWT74")
                            yield self._field_row("day_num", "Day Num", "例：1")
                            yield self._field_row("work_name", "Work (300ms)", "作品名稱")
                            yield self._field_row("character_name", "Character (300ms)", "角色名稱")
                            yield OptionList(id="suggestion-list")
                            yield self._field_row("extra_hashtags", "Extra Hashtags", "#tag1 #tag2")
                            yield self._field_row("mentions", "Mentions", "handle1 handle2")
                            yield self._field_row("collaborator", "Collaborator", "yaru_tsukumo")
                            yield self._field_row("exif_override_reason", "EXIF Override", "選填覆寫理由")
                        yield Static("校驗燈號：尚未選取批次", id="validation-lights", markup=False)
                with Vertical(id="preview-panel"):
                    yield Static(f"Jinja2 即時預覽 (0/{MAX_CAPTION_LENGTH})", id="preview-header", markup=False)
                    with VerticalScroll(id="preview-scroll"):
                        yield Static("", id="caption-preview", markup=False)

            # View 3: Schedule Queue & History
            with Vertical(id="view-queue"):
                yield Static("排程佇列與發布歷史", classes="section-title")
                with Horizontal(id="queue-toolbar"):
                    yield Button("核可任務 (A)", id="btn-approve-job", variant="success")
                    yield Button("取消任務 (C)", id="btn-cancel-job", variant="warning")
                    yield Button("人工重試 (R)", id="btn-retry-job", variant="primary")
                    yield Button("重新整理", id="btn-refresh-queue", variant="default")
                    yield Button("返回收件匣 (I)", id="btn-queue-back", variant="default")
                yield Static("schedule_jobs", classes="section-title")
                yield DataTable(id="jobs-table", cursor_type="row")
                yield Static("publish_history", classes="section-title")
                yield DataTable(id="history-table", cursor_type="row")

            # View 4: Health & Auth
            with VerticalScroll(id="view-health"):
                yield Static("系統健康狀態與憑證診斷", classes="section-title")
                with Horizontal(id="health-toolbar"):
                    yield Button("重新檢查", id="btn-refresh-health", variant="primary")
                    yield Button("即時巡檢 Selectors", id="btn-check-selectors-live", variant="warning")
                    yield Button("返回收件匣 (I)", id="btn-health-back", variant="default")
                yield Static("", id="health-browser-section", classes="health-section", markup=False)
                yield Static("", id="health-selectors-section", classes="health-section", markup=False)
                yield Static("", id="health-launchd-section", classes="health-section", markup=False)

        yield Footer()

    def _field_row(self, field_name: str, label: str, placeholder: str) -> Horizontal:
        return Horizontal(
            Label(label, classes="field-label"),
            Input(placeholder=placeholder, id=f"input-{field_name}", classes="field-input"),
            classes="field-row",
        )

    def on_mount(self) -> None:
        jobs_table = self.query_one("#jobs-table", DataTable)
        jobs_table.add_columns("Job ID", "Batch", "Mode", "Status", "Scheduled (UTC+8)", "Track", "Error")
        history_table = self.query_one("#history-table", DataTable)
        history_table.add_columns("Batch", "Coser", "Event", "Repost#", "Media ID", "Published (UTC+8)")

        self._apply_resize_guard(self.size.width, self.size.height)
        try:
            init_db(self.db_path, now=self._now_fn() if self._now_fn else None)
        except DaruiError as exc:
            self._set_banner(f"資料庫初始化失敗 ({exc.code}): {exc.message}", level="error")
        self.refresh_batches()

    def on_resize(self, event: events.Resize) -> None:
        self._apply_resize_guard(event.size.width, event.size.height)

    def _apply_resize_guard(self, width: int, height: int) -> None:
        overlay = self.query_one("#min-size-overlay", Static)
        too_small = width < MIN_TERMINAL_WIDTH or height < MIN_TERMINAL_HEIGHT
        if too_small:
            overlay.update(
                f"視窗過小（目前 {width}×{height}），最小需求為 {MIN_TERMINAL_WIDTH}×{MIN_TERMINAL_HEIGHT}。\n"
                "請放大終端機視窗以防止排版崩潰。"
            )
            overlay.add_class("visible")
        else:
            overlay.remove_class("visible")

    def _set_banner(
        self,
        message: str,
        *,
        level: Literal["info", "ok", "warning", "error"] = "info",
    ) -> None:
        banner = self.query_one("#status-banner", Static)
        banner.remove_class("ok", "warning", "error")
        if level in ("ok", "warning", "error"):
            banner.add_class(level)
        banner.update(redact_secrets(message))

    def refresh_batches(self, *, keep_batch_id: str | None = None) -> bool:
        """Scan ``media_inbox/`` (or load injected batches) and populate the OptionList."""
        scan_ok = True
        if self._injected_batches is not None:
            self._batches = list(self._injected_batches)
        else:
            try:
                report = discover_inbox_batches(
                    self.inbox_dir,
                    db_path=self.db_path if self.db_path.is_file() else None,
                    drafts_dir=self.drafts_dir,
                    calendar_path=self.calendar_path,
                )
            except DaruiError as exc:
                scan_ok = False
                self._batches = []
                self._set_banner(f"{exc.code}: {exc.message}", level="error")
            else:
                self._batches = list(report.batches)

        batch_list = self.query_one("#batch-list", OptionList)
        empty_state = self.query_one("#empty-state", Static)
        batch_list.clear_options()

        if not self._batches:
            self._selected_batch_idx = None
            batch_list.add_class("hidden")
            empty_state.remove_class("hidden")
            empty_state.update(
                "找不到任何圖片批次 (EC-56)。\n"
                f"掃描路徑：{self.inbox_dir}\n"
                "請在 media_inbox/<批次名稱>/ 放入靜態圖片 (.jpg/.png/.webp/.heic)。"
            )
            self.query_one("#validation-lights", Static).update("無可校驗批次")
            self.query_one("#caption-preview", Static).update("")
            return scan_ok

        empty_state.add_class("hidden")
        batch_list.remove_class("hidden")
        batch_list.set_options(
            [Option(Text(_format_batch_label(batch)), id=f"batch-{idx}") for idx, batch in enumerate(self._batches)]
        )

        target_idx = 0
        if keep_batch_id is not None:
            for idx, batch in enumerate(self._batches):
                if batch.batch_id == keep_batch_id:
                    target_idx = idx
                    break
        self._selected_batch_idx = target_idx
        batch_list.highlighted = target_idx
        self._load_batch_into_form(self._batches[target_idx])
        return scan_ok

    @property
    def current_batch(self) -> InboxBatch | None:
        if self._selected_batch_idx is None:
            return None
        if 0 <= self._selected_batch_idx < len(self._batches):
            return self._batches[self._selected_batch_idx]
        return None

    def _effective_fields_for_batch(self, batch: InboxBatch) -> dict[str, Any]:
        fields = dict(batch.merged_fields)
        draft = load_draft(self.drafts_dir, batch.batch_id)
        if draft:
            for key, value in draft.items():
                if key == "batch_id":
                    continue
                fields[key] = value
        return fields

    def _load_batch_into_form(self, batch: InboxBatch) -> None:
        fields = self._effective_fields_for_batch(batch)
        self._suppress_input_events = True
        try:
            self._set_input_value("coser_handle", str(fields.get("coser_handle") or ""))
            self._set_input_value("year", "" if fields.get("year") is None else str(fields["year"]))
            self._set_input_value("month_abbr", str(fields.get("month_abbr") or ""))
            self._set_input_value("day", "" if fields.get("day") is None else str(fields["day"]))
            self._set_input_value("event_code", str(fields.get("event_code") or ""))
            self._set_input_value("day_num", "" if fields.get("day_num") is None else str(fields["day_num"]))
            self._set_input_value("work_name", str(fields.get("work_name") or ""))
            self._set_input_value("character_name", str(fields.get("character_name") or ""))
            extra_tags = fields.get("extra_hashtags") or []
            self._set_input_value(
                "extra_hashtags",
                " ".join(str(t) for t in extra_tags) if isinstance(extra_tags, list) else str(extra_tags),
            )
            mentions = fields.get("mentions") or []
            self._set_input_value(
                "mentions",
                " ".join(str(m) for m in mentions) if isinstance(mentions, list) else str(mentions),
            )
            self._set_input_value("collaborator", str(fields.get("collaborator") or ""))
            self._set_input_value("exif_override_reason", str(fields.get("exif_override_reason") or ""))
        finally:
            self._suppress_input_events = False
        self._hide_suggestions()
        self._revalidate_current(check_disk=False)

    def _set_input_value(self, field_name: str, value: str) -> None:
        widget = self.query_one(f"#input-{field_name}", Input)
        if self._suppress_input_events:
            with widget.prevent(Input.Changed):
                widget.value = value
        else:
            widget.value = value

    def _get_input_value(self, field_name: str) -> str:
        return self.query_one(f"#input-{field_name}", Input).value

    def _collect_form_data(self, batch: InboxBatch) -> tuple[dict[str, Any], ExecutionOptions, list[ValidationErrorDetail]]:
        errors: list[ValidationErrorDetail] = []
        base = self._effective_fields_for_batch(batch)
        data: dict[str, Any] = {
            "template_id": base.get("template_id") or "ig_cosplay_event_v1",
            "photo_tag_handles": list(base.get("photo_tag_handles") or []),
            "photo_tag_scope": base.get("photo_tag_scope") or "first",
            "hashtag_placement": base.get("hashtag_placement") or "block",
            "mention_mode": base.get("mention_mode") or "typeahead",
            "aspect_ratio": base.get("aspect_ratio") or "original",
            "schedule_mode": base.get("schedule_mode") or "local_queue",
            "schedule_at": base.get("schedule_at"),
            "schedule_start": base.get("schedule_start"),
            "schedule_interval_hours": base.get("schedule_interval_hours"),
            "media_paths": list(batch.media_paths),
        }

        raw_handle = self._get_input_value("coser_handle").strip()
        data["coser_handle"] = raw_handle.removeprefix("@") if raw_handle else ""

        for num_field in _NUMERIC_FIELDS:
            raw_val = self._get_input_value(num_field).strip()
            input_widget = self.query_one(f"#input-{num_field}", Input)
            if not raw_val:
                data[num_field] = None
                input_widget.add_class("-invalid")
                errors.append(
                    ValidationErrorDetail(
                        field=num_field,
                        code="FIELD_REQUIRED",
                        message=f"{num_field} 不可為空",
                    )
                )
            elif not raw_val.isdigit():
                data[num_field] = raw_val
                input_widget.add_class("-invalid")
                errors.append(
                    ValidationErrorDetail(
                        field=num_field,
                        code="INVALID_TYPE",
                        message=f"{num_field} 必須為整數（收到 {raw_val!r}）",
                    )
                )
            else:
                input_widget.remove_class("-invalid")
                data[num_field] = int(raw_val)

        data["month_abbr"] = self._get_input_value("month_abbr").strip()
        data["event_code"] = self._get_input_value("event_code").strip()
        work_val = self._get_input_value("work_name").strip()
        char_val = self._get_input_value("character_name").strip()
        data["work_name"] = work_val or None
        data["character_name"] = char_val or None
        data["extra_hashtags"] = _parse_csv_tokens(self._get_input_value("extra_hashtags"))
        data["mentions"] = [m.removeprefix("@") for m in _parse_csv_tokens(self._get_input_value("mentions"))]
        collab_val = self._get_input_value("collaborator").strip().removeprefix("@")
        data["collaborator"] = collab_val or None

        override_reason = self._get_input_value("exif_override_reason").strip()
        options = ExecutionOptions(exif_override_reason=override_reason or None)
        return (data, options, errors)

    def _validate_current_state(
        self,
        *,
        check_disk: bool = True,
    ) -> tuple[PostPayload | None, ExecutionOptions | None, RenderedCaption | None, VerificationReport | None, list[str]]:
        batch = self.current_batch
        if batch is None:
            return (None, None, None, None, ["NO_BATCH_SELECTED: 尚未選取批次"])

        blocking: list[str] = []
        if check_disk and batch.media_paths:
            missing = _batch_media_missing(batch)
            if missing:
                names = ", ".join(p.name for p in missing[:3])
                self._set_banner(f"SCAN_MEDIA_MISSING: 批次 {batch.batch_id} 圖檔遺失 ({names})，已重整清單", level="error")
                self.refresh_batches()
                return (None, None, None, None, [f"SCAN_MEDIA_MISSING: {names}"])

        for err in batch.errors:
            blocking.append(f"{err.get('code', 'ERROR')}: {err.get('message', '')}")

        raw_data, options, pre_errors = self._collect_form_data(batch)
        if pre_errors:
            for detail in pre_errors:
                blocking.append(f"{detail.code} ({detail.field}): {detail.message}")
            return (None, options, None, None, blocking)

        try:
            payload = PostPayload.model_validate(raw_data)
        except DaruiValidationError as exc:
            for detail in exc.envelope.errors:
                blocking.append(f"{detail.code} ({detail.field}): {detail.message}")
            return (None, options, None, None, blocking)

        try:
            rendered = render_caption(
                payload.template_id,
                payload,
                templates_dir=self.templates_dir,
            )
        except DaruiValidationError as exc:
            for detail in exc.envelope.errors:
                blocking.append(f"{detail.code} ({detail.field}): {detail.message}")
            return (payload, options, None, None, blocking)

        report = verify_post(
            payload,
            rendered,
            batch.exif_summary,
            options=options,
            calendar_path=self.calendar_path,
        )
        for issue in report.blocking_errors:
            blocking.append(f"{issue.code} ({issue.field}): {issue.message}")
        return (payload, options, rendered, report, blocking)

    def _revalidate_current(self, *, check_disk: bool = True) -> bool:
        payload, _options, rendered, report, blocking = self._validate_current_state(check_disk=check_disk)
        self._last_validation_errors = list(blocking)
        self._last_report = report

        lights = self.query_one("#validation-lights", Static)
        preview_header = self.query_one("#preview-header", Static)
        preview = self.query_one("#caption-preview", Static)

        if rendered is not None:
            preview_header.update(f"Jinja2 即時預覽 ({rendered.char_count}/{MAX_CAPTION_LENGTH})")
            preview.update(rendered.text)
        else:
            preview_header.update(f"Jinja2 即時預覽 (0/{MAX_CAPTION_LENGTH})")
            preview.update("（修正驗證錯誤後顯示預覽）")

        lights.remove_class("ok", "error")
        if blocking:
            lights.add_class("error")
            lines = ["[RED] 阻擋錯誤（禁止 Stage）："]
            lines.extend(f"  - {line}" for line in blocking[:10])
            lights.update("\n".join(lines))
            return False

        lights.add_class("ok")
        warn_lines = [f"  [~] {w.code}: {w.message}" for w in (report.warnings if report else ())]
        if warn_lines:
            lights.update("\n".join(["[GREEN] FR-02~04 校驗通過（含警告）：", *warn_lines[:6]]))
        else:
            lights.update("[GREEN] FR-02~04 全部校驗通過，可按 [P] Stage。")
        return payload is not None

    def _persist_current_draft(self) -> Path | None:
        batch = self.current_batch
        if batch is None:
            return None
        draft = self._effective_fields_for_batch(batch)
        for key in (
            "coser_handle",
            "month_abbr",
            "event_code",
            "work_name",
            "character_name",
            "collaborator",
            "exif_override_reason",
        ):
            val = self._get_input_value(key).strip()
            if key in ("coser_handle", "collaborator"):
                val = val.removeprefix("@")
            draft[key] = val or None
        for num_field in _NUMERIC_FIELDS:
            raw_val = self._get_input_value(num_field).strip()
            draft[num_field] = int(raw_val) if raw_val.isdigit() else (raw_val or None)
        draft["extra_hashtags"] = _parse_csv_tokens(self._get_input_value("extra_hashtags"))
        draft["mentions"] = [m.removeprefix("@") for m in _parse_csv_tokens(self._get_input_value("mentions"))]
        return save_draft_atomic(self.drafts_dir, batch.batch_id, draft)

    def _hide_suggestions(self) -> None:
        sug_list = self.query_one("#suggestion-list", OptionList)
        sug_list.clear_options()
        sug_list.remove_class("visible")
        self._suggest_items = []

    @work(exclusive=True, group="suggest")
    async def _run_debounced_suggestion(self, field_name: str, query: str) -> None:
        """300ms debounced Wiki/Bangumi suggestion worker with exclusive cancellation (AC-37, EC-59/61)."""
        await self._sleep_fn(self.debounce_seconds)
        cleaned = query.strip()
        if not cleaned:
            self._hide_suggestions()
            return
        scope: SearchScope = "work" if field_name == "work_name" else "character"
        self._active_suggest_field = field_name
        self._active_suggest_query = cleaned
        try:
            response = await asyncio.wait_for(
                self._search_provider.search(cleaned, scope, expand_remote=True),
                timeout=max(0.1, self.external_timeout_ms / 1000.0),
            )
        except asyncio.CancelledError:
            raise
        except TimeoutError:
            self._set_banner("degraded_sources: timeout（建議搜尋逾時，未凍結 UI）", level="warning")
            return
        except Exception as exc:
            logger.warning("Suggestion search failed: %s", redact_secrets(str(exc)))
            self._set_banner(
                f"degraded_sources: error（建議搜尋失敗：{redact_secrets(str(exc))}）",
                level="warning",
            )
            return

        if response.degraded_sources:
            self._set_banner(
                f"degraded_sources: {', '.join(response.degraded_sources)}（外部建議降級）",
                level="warning",
            )
        elif response.warnings:
            self._set_banner(f"搜尋警告：{', '.join(response.warnings)}", level="warning")

        if self._active_suggest_query != cleaned or self._active_suggest_field != field_name:
            return
        self._suggest_items = list(response.items)
        sug_list = self.query_one("#suggestion-list", OptionList)
        if not self._suggest_items:
            sug_list.clear_options()
            sug_list.remove_class("visible")
            return
        sug_list.set_options(
            [Option(Text(_format_search_option(item)), id=f"sug-{idx}") for idx, item in enumerate(self._suggest_items)]
        )
        sug_list.add_class("visible")

    @on(OptionList.OptionHighlighted, "#batch-list")
    def _on_batch_highlighted(self, event: OptionList.OptionHighlighted) -> None:
        if event.option_index == self._selected_batch_idx:
            return
        if 0 <= event.option_index < len(self._batches):
            self._selected_batch_idx = event.option_index
            self._load_batch_into_form(self._batches[event.option_index])

    @on(OptionList.OptionSelected, "#suggestion-list")
    def _on_suggestion_selected(self, event: OptionList.OptionSelected) -> None:
        idx = event.option_index
        if self._active_suggest_field and 0 <= idx < len(self._suggest_items):
            chosen = self._suggest_items[idx]
            self._suppress_input_events = True
            try:
                self._set_input_value(self._active_suggest_field, chosen.value)
            finally:
                self._suppress_input_events = False
            self._hide_suggestions()
            self._revalidate_current(check_disk=False)

    @on(Input.Changed)
    def _on_any_input_changed(self, event: Input.Changed) -> None:
        if self._suppress_input_events:
            return
        input_id = event.input.id or ""
        if not input_id.startswith("input-"):
            return
        field_name = input_id.removeprefix("input-")
        if field_name in ("work_name", "character_name"):
            self._run_debounced_suggestion(field_name, event.value)
        self._revalidate_current(check_disk=False)

    # Actions
    def action_show_inbox(self) -> None:
        self.query_one("#view-switcher", ContentSwitcher).current = "view-inbox"

    def action_show_queue(self) -> None:
        self.query_one("#view-switcher", ContentSwitcher).current = "view-queue"
        self.refresh_queue_view()

    def action_show_health(self) -> None:
        self.query_one("#view-switcher", ContentSwitcher).current = "view-health"
        self._refresh_health_view()

    def action_show_help(self) -> None:
        self.push_screen(HelpModal())

    def action_focus_edit(self) -> None:
        self.action_show_inbox()
        self.query_one("#input-coser_handle", Input).focus()

    def action_save_draft(self) -> None:
        if self.current_batch is None:
            self._set_banner("尚未選取批次，無法儲存草稿。", level="warning")
            return
        try:
            draft_path = self._persist_current_draft()
        except DaruiError as exc:
            self._set_banner(f"草稿儲存失敗 ({exc.code}): {exc.message}", level="error")
            return
        if draft_path is not None:
            self._set_banner(f"已儲存草稿：{draft_path.name}", level="ok")

    def action_refresh_current_view(self) -> None:
        """Refresh active view: rescan inbox, reload queue/history, or re-probe health (v0.6.3)."""
        current_view = self.query_one("#view-switcher", ContentSwitcher).current
        if current_view == "view-queue":
            self.refresh_queue_view()
            self._set_banner("已重新整理佇列與發佈歷史。", level="ok")
            return
        if current_view == "view-health":
            self._refresh_health_view()
            self._set_banner("已重新整理系統健康狀態。", level="ok")
            return
        keep_id = self.current_batch.batch_id if self.current_batch is not None else None
        ok = self.refresh_batches(keep_batch_id=keep_id)
        if ok:
            self._set_banner(f"已重新整理收件匣（{len(self._batches)} 個批次）。", level="ok")

    def action_revalidate(self) -> None:
        ok = self._revalidate_current(check_disk=True)
        if ok:
            self._set_banner("FR-02~04 校驗通過。", level="ok")
        elif self._last_validation_errors:
            self._set_banner(f"校驗未通過（{len(self._last_validation_errors)} 項錯誤）。", level="error")

    def action_open_ig_search(self) -> None:
        batch = self.current_batch
        initial = ""
        if batch is not None:
            initial = " ".join(batch.query_tokens).strip() or self._get_input_value("coser_handle").strip()
        self.push_screen(
            IgSearchModal(
                self._search_provider,
                initial_query=initial,
                timeout_ms=self.external_timeout_ms,
            ),
            callback=self._handle_ig_search_result,
        )

    def _handle_ig_search_result(self, result: IgSearchSelection | None) -> None:
        if result is None:
            return
        self._suppress_input_events = True
        try:
            self._set_input_value("coser_handle", result.handle)
        finally:
            self._suppress_input_events = False
        batch = self.current_batch
        if batch is not None:
            draft_path = self._persist_current_draft()
            note = f"已回填 coser_handle={result.handle}"
            if draft_path is not None:
                note += f"（草稿 {draft_path.name}）"
        else:
            note = f"已回填 coser_handle={result.handle}"
        if result.save_to_memory:
            aliases = [result.query] if result.query and result.query.lower() != result.handle.lower() else []
            self._known_handles_store.upsert_handle(result.handle, aliases=aliases)
            note += "，已寫入 known_handles.local.yaml"
        self._set_banner(note, level="ok")
        self._revalidate_current(check_disk=False)

    def action_stage_current(self) -> None:
        payload, options, _rendered, _report, blocking = self._validate_current_state(check_disk=True)
        if blocking or payload is None or options is None:
            if any(err.startswith("SCAN_MEDIA_MISSING") for err in blocking):
                return
            self._revalidate_current(check_disk=False)
            self._set_banner(
                f"Stage 已阻擋：尚有 {len(blocking)} 項錯誤，未寫入 approval_tokens。",
                level="error",
            )
            return

        batch = self.current_batch
        if batch is None:
            return
        self.push_screen(
            ScheduleConfirmModal(
                batch_id=batch.batch_id,
                schedule_mode=payload.schedule_mode,
                now_fn=self._now_fn,
            ),
            lambda confirmed: self._finalize_stage(batch, payload, options, confirmed),
        )

    async def _run_confirm_job(self, job_id: str, confirm_token: str) -> PublishResult:
        if self._confirm_callback is not None:
            return await self._confirm_callback(job_id, confirm_token)

        return await confirm_job(
            job_id,
            confirm_token,
            db_path=self.db_path,
            browser_adapter=self._browser_adapter,
            runtime_root=self.runtime_dir,
            inbox_root=self.inbox_dir if self.inbox_dir.is_dir() else None,
            templates_dir=self.templates_dir,
            now=self._now_fn() if self._now_fn else None,
        )

    def action_open_staggered_schedule(self) -> None:
        eligible = [b for b in self._batches if not b.is_blocked and not b.already_posted]
        if len(eligible) < 2:
            self._set_banner("批量錯開排程至少需要 2 個未阻擋且未發佈的批次。", level="warning")
            return

        current = self.current_batch
        same_coser: list[InboxBatch] = []
        scope_label = "所有可排程批次"
        if current is not None:
            handle = (
                self._get_input_value("coser_handle")
                or str(current.merged_fields.get("coser_handle") or "")
            ).strip().lower()
            if handle:
                same_coser = [
                    b
                    for b in eligible
                    if str(b.merged_fields.get("coser_handle") or "").strip().lower() == handle
                ]
                if len(same_coser) >= 2:
                    eligible = same_coser
                    scope_label = f"@{handle}"

        self.push_screen(
            StaggeredScheduleModal(
                batch_ids=[b.batch_id for b in eligible],
                scope_label=scope_label,
                now_fn=self._now_fn,
            ),
            self._on_staggered_schedule_confirmed,
        )

    def _on_staggered_schedule_confirmed(
        self,
        result: tuple[list[tuple[str, str]], bool] | None,
    ) -> None:
        if result is None:
            self._set_banner("已取消批量錯開排程。", level="info")
            return
        pairs, dry_run = result
        self._stagger_queue = [(bid, ts, dry_run) for bid, ts in pairs]
        self._stagger_total = len(self._stagger_queue)
        self._advance_stagger_queue()

    def _advance_stagger_queue(self) -> None:
        if not self._stagger_queue:
            self._stagger_total = 0
            return
        bid, sched_utc_str, dry_run = self._stagger_queue.pop(0)
        done_idx = self._stagger_total - len(self._stagger_queue)
        target_idx = next(
            (idx for idx, b in enumerate(self._batches) if b.batch_id == bid),
            None,
        )
        if target_idx is None:
            self._set_banner(f"批量排程略過找不到的批次：{bid}", level="warning")
            self._advance_stagger_queue()
            return

        self._selected_batch_idx = target_idx
        self._load_batch_into_form(self._batches[target_idx])
        payload, options, _rendered, _report, blocking = self._validate_current_state(check_disk=True)
        if blocking or payload is None or options is None:
            self._stagger_queue.clear()
            self._stagger_total = 0
            self._revalidate_current(check_disk=False)
            self._set_banner(
                f"批量排程已暫停：批次 {bid} 尚有 {len(blocking)} 項校驗錯誤。",
                level="error",
            )
            return

        batch = self._batches[target_idx]
        # Format YYYY-MM-DD HH:MM in UTC+8 to pre-fill ScheduleConfirmModal
        initial_utc8 = format_utc8(sched_utc_str)[:16]
        self.push_screen(
            ScheduleConfirmModal(
                batch_id=batch.batch_id,
                schedule_mode=payload.schedule_mode,
                now_fn=self._now_fn,
                initial_time_utc8=initial_utc8,
                initial_dry_run=dry_run,
                queue_progress=f" ({done_idx}/{self._stagger_total})",
            ),
            lambda confirmed: self._finalize_stage(
                batch,
                payload,
                options,
                confirmed,
                continue_stagger=bool(self._stagger_queue),
            ),
        )

    def _on_stage_result_dismissed(
        self,
        pub_result: PublishResult | None,
        *,
        continue_stagger: bool = False,
    ) -> None:
        if pub_result is not None:
            if pub_result.status in ("SCHEDULED", "SCHEDULED_ON_IG", "DRY_RUN_DONE", "PUBLISHED"):
                level: Literal["info", "ok", "warning", "error"] = "ok"
            elif pub_result.status == "PAUSED_AUTH_REQUIRED":
                level = "warning"
            else:
                level = "error"
            msg = f"任務 {pub_result.job_id} 已核可 → {pub_result.status}"
            if pub_result.error_code:
                msg += f" ({pub_result.error_code})"
            self._set_banner(msg, level=level)
            self.refresh_queue_view()
        if continue_stagger and self._stagger_queue:
            self._advance_stagger_queue()

    def _finalize_stage(
        self,
        batch: InboxBatch,
        payload: PostPayload,
        options: ExecutionOptions,
        confirmed: tuple[str, bool] | None,
        *,
        continue_stagger: bool = False,
    ) -> None:
        if confirmed is None:
            if self._stagger_queue:
                self._stagger_queue.clear()
                self._stagger_total = 0
                self._set_banner("已取消剩餘批量錯開排程。", level="info")
            else:
                self._set_banner("已取消加入排程，未寫入任務。", level="info")
            return

        confirmed_schedule_at_utc, dry_run = confirmed
        staged_payload = payload.model_copy(update={"schedule_at": confirmed_schedule_at_utc})
        staged_options = options.model_copy(update={"dry_run": dry_run})
        self._persist_current_draft()

        try:
            if self._stage_callback is not None:
                result = self._stage_callback(
                    staged_payload,
                    staged_options,
                    batch.fingerprint_sha256,
                    batch.batch_id,
                )
            else:
                result = stage_job(
                    staged_payload,
                    staged_options,
                    db_path=self.db_path,
                    fingerprint_sha256=batch.fingerprint_sha256,
                    templates_dir=self.templates_dir,
                    batch_id=batch.batch_id,
                    now=self._now_fn() if self._now_fn else None,
                )
        except DaruiError as exc:
            self._stagger_queue.clear()
            self._stagger_total = 0
            self._set_banner(f"Stage 失敗 ({exc.code}): {exc.message}", level="error")
            return

        mode_label = " [DRY-RUN]" if dry_run else ""
        self._set_banner(
            f"已建立核可任務 {result.job_id}{mode_label}（排程 {format_utc8(confirmed_schedule_at_utc)} UTC+8）",
            level="ok",
        )
        self.push_screen(
            StageResultModal(
                result,
                scheduled_at_utc=confirmed_schedule_at_utc,
                confirm_handler=self._run_confirm_job,
            ),
            lambda pub_result: self._on_stage_result_dismissed(
                pub_result,
                continue_stagger=continue_stagger,
            ),
        )

    # Queue & History View
    def refresh_queue_view(self) -> None:
        jobs_table = self.query_one("#jobs-table", DataTable)
        history_table = self.query_one("#history-table", DataTable)
        jobs_table.clear()
        history_table.clear()

        try:
            self._jobs_cache = _list_schedule_jobs(self.db_path)
            self._history_cache = list_publish_history(self.db_path) if self.db_path.is_file() else []
        except DaruiError as exc:
            self._set_banner(f"讀取佇列失敗 ({exc.code}): {exc.message}", level="error")
            return

        for row in self._jobs_cache:
            jobs_table.add_row(
                str(row["job_id"]),
                str(row["batch_id"]),
                str(row["schedule_mode"]),
                str(row["status"]),
                format_utc8(str(row["scheduled_at_utc"])),
                str(row["track_used"] or "-"),
                str(row["last_error_code"] or "-"),
                key=str(row["job_id"]),
            )
        for entry in self._history_cache:
            history_table.add_row(
                entry.batch_id,
                f"@{entry.coser_handle}",
                entry.event_code,
                str(entry.repost_seq),
                entry.ig_media_id or "-",
                format_utc8(entry.published_at_utc),
                key=f"hist-{entry.id}",
            )

    def _selected_job_row(self) -> dict[str, Any] | None:
        jobs_table = self.query_one("#jobs-table", DataTable)
        if not self._jobs_cache:
            return None
        row_idx = jobs_table.cursor_row
        if row_idx is None or not (0 <= row_idx < len(self._jobs_cache)):
            return None
        return self._jobs_cache[row_idx]

    def _selected_job_id(self) -> str | None:
        row = self._selected_job_row()
        return str(row["job_id"]) if row is not None else None

    def action_approve_selected_job(self) -> None:
        if self.query_one("#view-switcher", ContentSwitcher).current != "view-queue":
            return
        row = self._selected_job_row()
        if row is None:
            self._set_banner("尚未選取任務。", level="warning")
            return
        job_id = str(row["job_id"])
        status = str(row["status"])
        if status != "PENDING_APPROVAL":
            self._set_banner(
                f"任務 {job_id} 狀態為 {status}，僅 PENDING_APPROVAL 任務可核可。",
                level="warning",
            )
            return
        self.push_screen(
            ConfirmTokenModal(
                job_id=job_id,
                batch_id=str(row["batch_id"]),
                confirm_handler=self._run_confirm_job,
            ),
            self._on_stage_result_dismissed,
        )

    def action_cancel_selected_job(self) -> None:
        if self.query_one("#view-switcher", ContentSwitcher).current != "view-queue":
            return
        job_id = self._selected_job_id()
        if not job_id:
            self._set_banner("尚未選取任務。", level="warning")
            return
        try:
            cancel_job(job_id, db_path=self.db_path, now=self._now_fn() if self._now_fn else None)
        except DaruiError as exc:
            self._set_banner(f"取消失敗 ({exc.code}): {exc.message}", level="error")
            return
        self._set_banner(f"已取消任務 {job_id}", level="ok")
        self.refresh_queue_view()

    def action_retry_selected_job(self) -> None:
        if self.query_one("#view-switcher", ContentSwitcher).current != "view-queue":
            return
        job_id = self._selected_job_id()
        if not job_id:
            self._set_banner("尚未選取任務。", level="warning")
            return
        try:
            res = retry_job(
                job_id,
                db_path=self.db_path,
                templates_dir=self.templates_dir,
                now=self._now_fn() if self._now_fn else None,
            )
        except DaruiError as exc:
            self._set_banner(f"重試失敗 ({exc.code}): {exc.message}", level="error")
            return
        self._set_banner(f"任務 {res.job_id} 已重設為 PENDING_APPROVAL", level="ok")
        self.refresh_queue_view()

    @on(Button.Pressed, "#btn-approve-job")
    def _btn_approve_job(self) -> None:
        self.action_approve_selected_job()

    @on(Button.Pressed, "#btn-cancel-job")
    def _btn_cancel_job(self) -> None:
        self.action_cancel_selected_job()

    @on(Button.Pressed, "#btn-retry-job")
    def _btn_retry_job(self) -> None:
        self.action_retry_selected_job()

    @on(Button.Pressed, "#btn-refresh-queue")
    def _btn_refresh_queue(self) -> None:
        self.refresh_queue_view()

    @on(Button.Pressed, "#btn-queue-back")
    def _btn_queue_back(self) -> None:
        self.action_show_inbox()

    @on(Button.Pressed, "#btn-health-back")
    def _btn_health_back(self) -> None:
        self.action_show_inbox()

    @on(Button.Pressed, "#btn-refresh-health")
    def _btn_refresh_health(self) -> None:
        self._refresh_health_view()

    @on(Button.Pressed, "#btn-check-selectors-live")
    def _btn_check_selectors_live(self) -> None:
        self._run_live_selector_audit()

    @work(exclusive=True, group="selector_audit")
    async def _run_live_selector_audit(self) -> None:
        widget = self.query_one("#health-selectors-section", Static)
        widget.update("Selector Health Probes (live 唯讀巡檢中…)")
        report: SelectorAuditReport = await self._browser_adapter.check_selectors_readonly(live=True)
        lines = [f"Selector Health Probes (live 唯讀巡檢) — {report.detail}"]
        if report.auth_required:
            lines.append("  [WARN] 需要人工登入驗證：請先執行 darui browser login")
        for entry in report.probes:
            light = {"ok": "[OK]", "warn": "[WARN]", "fail": "[FAIL]"}.get(entry.status, "[?]")
            lines.append(
                f"  {light} {entry.key}（{entry.candidate_count} 組）— {entry.detail}"
            )
        widget.update("\n".join(lines))

    # Health View
    async def collect_health_snapshot(self) -> HealthProbeSnapshot:
        """Collect read-only health diagnostics for Playwright headless browser mode."""
        if self._browser_health_probe is not None:
            browser_health = await self._browser_health_probe()
        else:
            browser_health = await self._browser_adapter.check_session_health(probe_live=False)

        probe_keys, selector_map = _load_selector_health_keys(self.selectors_path)
        selector_probes: dict[str, tuple[str, int]] = {}
        for key in probe_keys:
            candidates = selector_map.get(key, [])
            if not candidates:
                selector_probes[key] = ("fail", 0)
            elif self._selector_probe is not None:
                status = await self._selector_probe(key, candidates)
                selector_probes[key] = (status, len(candidates))
            else:
                selector_probes[key] = ("ok", len(candidates))

        worker_plist = (self.launch_agents_dir / WORKER_PLIST_FILENAME).is_file()
        return HealthProbeSnapshot(
            browser_health=browser_health,
            headless=self.headless,
            selector_probes=selector_probes,
            worker_plist_installed=worker_plist,
        )

    @work(exclusive=True, group="health")
    async def _refresh_health_view(self) -> None:
        snapshot = await self.collect_health_snapshot()
        bh = snapshot.browser_health
        b_light = "[OK]" if bh.ok else "[WARN]"
        mode_text = "無頭模式 (headless)" if snapshot.headless else "有頭模式 (headed)"
        login_text = (
            "已登入（即時探測）"
            if bh.logged_in is True
            else ("未登入／需重新登入" if bh.logged_in is False else "尚未即時探測（可執行 darui browser status --live）")
        )
        self.query_one("#health-browser-section", Static).update(
            "\n".join(
                [
                    "Playwright 無頭瀏覽器 (Instagram Web)",
                    f"  狀態：{b_light} {mode_text}",
                    f"  設定檔：{bh.profile_dir}",
                    f"  登入態：{login_text}",
                    f"  詳情：{redact_secrets(bh.detail)}",
                ]
            )
        )
        sel_lines = ["Selector Health Probes (config/ig_selectors.yaml)"]
        if snapshot.selector_probes:
            for key, (state, count) in snapshot.selector_probes.items():
                light = {"ok": "[OK]", "warn": "[WARN]", "fail": "[FAIL]"}.get(state, "[?]")
                sel_lines.append(f"  {light} {key}（{count} 組候選 selector）")
        else:
            sel_lines.append("  [FAIL] 找不到 health_probe_keys")
        self.query_one("#health-selectors-section", Static).update("\n".join(sel_lines))

        w_light = "[OK] 已安裝" if snapshot.worker_plist_installed else "[WARN] 未安裝"
        self.query_one("#health-launchd-section", Static).update(
            "\n".join(
                [
                    "macOS launchd plist 狀態",
                    f"  {WORKER_PLIST_FILENAME}：{w_light}",
                ]
            )
        )


def run_tui(**kwargs: Any) -> None:
    """Launch the interactive DaruiUpdater Textual application."""
    DaruiApp(**kwargs).run()
