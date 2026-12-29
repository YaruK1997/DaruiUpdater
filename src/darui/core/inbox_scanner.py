"""Read-only media_inbox scanner (up to 4 directory levels) with multi-layer metadata merge (FR-01, §4.2, §4.7, EC-01..06)."""

from __future__ import annotations

import hashlib
import json
import re
import sqlite3
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any

import yaml

from darui.core.exif_reader import ExifSummary, inspect_image_exif
from darui.core.guards import MAX_CAROUSEL_ITEMS
from darui.core.schemas import (
    ALLOWED_MEDIA_EXTENSIONS,
    BATCH_META_ALLOWED_KEYS,
    MONTH_ABBR_TO_NUM,
    BatchMeta,
    DaruiError,
    DaruiValidationError,
    ValidationErrorDetail,
    build_error_envelope,
    build_single_error_envelope,
)

BATCH_META_FILENAME = "batch_meta.yaml"
MAX_BATCH_META_BYTES = 65_536  # 64 KB (§4.2, EC-02)
MAX_SCAN_DEPTH = 4
CAROUSEL_WARNING_THRESHOLD = 10
UNSUPPORTED_VIDEO_EXTENSIONS: frozenset[str] = frozenset({".mp4", ".mov"})

_NUM_TO_MONTH_ABBR: dict[int, str] = {num: abbr for abbr, num in MONTH_ABBR_TO_NUM.items()}
_REQUIRED_PROMPT_FIELDS: tuple[str, ...] = (
    "coser_handle",
    "year",
    "month_abbr",
    "day",
    "event_code",
    "day_num",
)

_DASH_DATE_RE = re.compile(r"(?<!\d)\d{4}-\d{2}-\d{2}(?!\d)")
_DOT_DATE_RE = re.compile(r"(?<!\d)\d{4}\.\d{2}\.\d{2}(?!\d)")
_COMPACT_DATE_RE = re.compile(r"(?<!\d)\d{8}(?!\d)")
_SPLIT_RE = re.compile(r"[_\-\s]+")
_EVENT_CODE_TOKEN_RE = re.compile(r"^[A-Za-z]{1,8}[0-9]{1,4}$")
_DAY_TOKEN_RE = re.compile(r"^(?:Day|D)\d+$", re.IGNORECASE)
_PURE_DIGITS_RE = re.compile(r"^\d+$")
_DAY_NUM_EXTRACT_RE = re.compile(r"^(?:Day|D)(\d+)$", re.IGNORECASE)

_HASH_CHUNK_SIZE = 65_536


@dataclass
class InboxBatch:
    """Single post batch discovered from ``media_inbox/`` (§4.7)."""

    batch_id: str
    media_paths: list[Path]
    fingerprint_sha256: str
    exif_summary: ExifSummary
    query_tokens: list[str]
    warnings: list[str] = field(default_factory=list)
    errors: list[dict[str, str]] = field(default_factory=list)
    merged_fields: dict[str, Any] = field(default_factory=dict)
    already_posted: bool = False
    required_prompts: list[str] = field(default_factory=list)
    is_blocked: bool = False


@dataclass
class ScanReport:
    """Result returned by ``discover_inbox_batches`` (§4.7)."""

    batches: list[InboxBatch] = field(default_factory=list)
    empty_batches: list[str] = field(default_factory=list)
    root_files_ignored: list[Path] = field(default_factory=list)
    depth_exceeded_ignored: list[Path] = field(default_factory=list)


def _error_dict(
    *,
    code: str,
    field: str | None,
    message: str,
    expected_format: str | None = None,
) -> dict[str, str]:
    return {
        "field": field or "",
        "code": code,
        "message": message,
        "expected_format": expected_format or "",
    }


def _validation_error_to_dicts(exc: DaruiValidationError) -> list[dict[str, str]]:
    return [
        _error_dict(
            code=err.code,
            field=err.field,
            message=err.message,
            expected_format=err.expected_format,
        )
        for err in exc.envelope.errors
    ]


def _is_inside_root(candidate: Path, inbox_root: Path) -> bool:
    try:
        candidate.resolve().relative_to(inbox_root)
    except ValueError:
        return False
    return True


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(_HASH_CHUNK_SIZE):
            digest.update(chunk)
    return digest.hexdigest()


def compute_batch_fingerprint(media_paths: Sequence[Path]) -> str:
    """Compute order-independent SHA-256 fingerprint preserving duplicates (§1.5)."""
    if not media_paths:
        return ""
    file_hashes = sorted(_sha256_file(p) for p in media_paths)
    return hashlib.sha256("\n".join(file_hashes).encode("utf-8")).hexdigest()


def extract_query_tokens(folder_name: str) -> list[str]:
    """Extract search query tokens from a folder name only (never filenames) (FR-01).

    Removes date strings (``YYYY-MM-DD``, ``YYYYMMDD``, ``YYYY.MM.DD``), event codes
    (``^[A-Za-z]{1,8}[0-9]{1,4}$``), and day markers (``Day\\d+``, ``D\\d+``).
    """
    text = (folder_name or "").strip()
    if not text:
        return []
    cleaned = _DASH_DATE_RE.sub(" ", text)
    cleaned = _DOT_DATE_RE.sub(" ", cleaned)
    cleaned = _COMPACT_DATE_RE.sub(" ", cleaned)
    tokens: list[str] = []
    for raw in _SPLIT_RE.split(cleaned):
        tok = raw.strip()
        if not tok:
            continue
        if _DAY_TOKEN_RE.match(tok):
            continue
        if _EVENT_CODE_TOKEN_RE.match(tok):
            continue
        tokens.append(tok)
    return tokens


def _extract_hints_from_folder(folder_name: str) -> tuple[str | None, int | None]:
    text = (folder_name or "").strip()
    if not text:
        return None, None
    cleaned = _DASH_DATE_RE.sub(" ", text)
    cleaned = _DOT_DATE_RE.sub(" ", cleaned)
    cleaned = _COMPACT_DATE_RE.sub(" ", cleaned)
    event_code: str | None = None
    day_num: int | None = None
    for raw in _SPLIT_RE.split(cleaned):
        tok = raw.strip()
        if not tok:
            continue
        day_match = _DAY_NUM_EXTRACT_RE.match(tok)
        if day_match:
            if day_num is None:
                day_num = int(day_match.group(1))
            continue
        if event_code is None and _EVENT_CODE_TOKEN_RE.match(tok):
            event_code = tok
    return event_code, day_num


def _extract_hints_from_folders(folder_parts: Sequence[str]) -> tuple[str | None, int | None]:
    event_code: str | None = None
    day_num: int | None = None
    for part in folder_parts:
        part_event, part_day = _extract_hints_from_folder(part)
        if part_event is not None:
            event_code = part_event
        if part_day is not None:
            day_num = part_day
    return event_code, day_num


def _combine_folder_query_tokens(
    folder_parts: Sequence[str] | str,
    grandchild_name: str | None = None,
) -> list[str]:
    if isinstance(folder_parts, str):
        parts: list[str] = [folder_parts]
        if grandchild_name:
            parts.append(grandchild_name)
    else:
        parts = [p for p in folder_parts if p]

    if not parts:
        return []

    per_part = [extract_query_tokens(part) for part in parts]
    has_non_digit = any(
        not _PURE_DIGITS_RE.match(tok) for toks in per_part for tok in toks
    )
    tokens: list[str] = []
    multi_level = len(parts) > 1
    for idx, part_tokens in enumerate(per_part):
        for tok in part_tokens:
            if _PURE_DIGITS_RE.match(tok) and (idx > 0 or (multi_level and has_non_digit)):
                continue
            if tok not in tokens:
                tokens.append(tok)
    return tokens


def load_batch_meta(meta_path: Path) -> dict[str, Any]:
    """Load and strictly validate a 16-key ``batch_meta.yaml`` (<= 64 KB, ``yaml.safe_load``).

    Raises ``DaruiValidationError`` on size limit, YAML syntax error, unknown keys,
    or strict schema violations (§4.2, AC-05, EC-02, EC-03, EC-06).
    """
    try:
        size = meta_path.stat().st_size
    except PermissionError as exc:
        raise DaruiValidationError(
            build_single_error_envelope(
                code="MEDIA_PERMISSION_DENIED",
                field=BATCH_META_FILENAME,
                message=f"無權限讀取 {meta_path}",
            )
        ) from exc
    except FileNotFoundError as exc:
        raise DaruiValidationError(
            build_single_error_envelope(
                code="META_FILE_MISSING",
                field=BATCH_META_FILENAME,
                message=f"找不到 {meta_path}",
            )
        ) from exc

    if size > MAX_BATCH_META_BYTES:
        raise DaruiValidationError(
            build_single_error_envelope(
                code="META_FILE_TOO_LARGE",
                field=BATCH_META_FILENAME,
                message=f"{BATCH_META_FILENAME} 大小 {size} bytes 超過上限 {MAX_BATCH_META_BYTES} bytes",
                expected_format=f"<= {MAX_BATCH_META_BYTES} bytes",
            )
        )

    try:
        raw_text = meta_path.read_text(encoding="utf-8")
    except PermissionError as exc:
        raise DaruiValidationError(
            build_single_error_envelope(
                code="MEDIA_PERMISSION_DENIED",
                field=BATCH_META_FILENAME,
                message=f"無權限讀取 {meta_path}",
            )
        ) from exc
    except UnicodeDecodeError as exc:
        raise DaruiValidationError(
            build_single_error_envelope(
                code="INVALID_YAML",
                field=BATCH_META_FILENAME,
                message=f"{BATCH_META_FILENAME} 不是合法 UTF-8：{exc}",
            )
        ) from exc

    try:
        parsed = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        raise DaruiValidationError(
            build_single_error_envelope(
                code="INVALID_YAML",
                field=BATCH_META_FILENAME,
                message=f"{BATCH_META_FILENAME} YAML 解析失敗：{exc}",
            )
        ) from exc

    if parsed is None:
        return {}
    if not isinstance(parsed, dict):
        raise DaruiValidationError(
            build_single_error_envelope(
                code="INVALID_YAML",
                field=BATCH_META_FILENAME,
                message=f"{BATCH_META_FILENAME} 根節點必須為 YAML mapping",
            )
        )

    unknown_keys = [key for key in parsed.keys() if not isinstance(key, str) or key not in BATCH_META_ALLOWED_KEYS]
    if unknown_keys:
        details = [
            ValidationErrorDetail(
                field=str(key),
                code="UNKNOWN_META_KEY",
                message=f"不允許的 batch_meta.yaml 欄位：{key!r}",
                expected_format=",".join(sorted(BATCH_META_ALLOWED_KEYS)),
            )
            for key in unknown_keys
        ]
        raise DaruiValidationError(build_error_envelope(details))

    meta = BatchMeta.model_validate(parsed)
    return meta.to_payload_fields()


def merge_batch_fields(
    subdir_meta: dict[str, Any] | None = None,
    grandchild_meta: dict[str, Any] | None = None,
    saved_draft: dict[str, Any] | None = None,
    explicit: dict[str, Any] | None = None,
    auto_fields: dict[str, Any] | None = None,
    *,
    meta_layers: Sequence[dict[str, Any] | None] | None = None,
) -> dict[str, Any]:
    """Merge batch metadata layers with shallow key override (FR-01, AC-03).

    When ``meta_layers`` is provided, priority (lowest -> highest) is:
    ``auto_fields`` < ``meta_layers[0]`` < ... < ``meta_layers[-1]`` < ``saved_draft`` < ``explicit``.
    Otherwise maintains backward-compatible order:
    ``auto_fields`` < ``subdir_meta`` < ``grandchild_meta`` < ``saved_draft`` < ``explicit``.
    Present keys in a higher layer completely overwrite lower values, including lists
    and explicit ``None`` values.
    """
    layers: list[dict[str, Any] | None] = [auto_fields]
    if meta_layers is not None:
        layers.extend(meta_layers)
    else:
        layers.extend((subdir_meta, grandchild_meta))
    layers.extend((saved_draft, explicit))

    merged: dict[str, Any] = {}
    for layer in layers:
        if not layer:
            continue
        for key, value in layer.items():
            merged[key] = list(value) if isinstance(value, list) else value
    return merged


def _lookup_calendar_event(
    shot_date: date | None,
    calendar_path: Path | None,
) -> tuple[str | None, int | None]:
    if shot_date is None or calendar_path is None:
        return None, None
    cal_file = Path(calendar_path)
    if not cal_file.is_file():
        return None, None
    try:
        data = yaml.safe_load(cal_file.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError):
        return None, None
    if not isinstance(data, dict):
        return None, None
    events = data.get("events")
    if not isinstance(events, dict):
        return None, None
    iso_target = shot_date.isoformat()
    for event_code, entry in events.items():
        if not isinstance(entry, dict):
            continue
        days_map = entry.get("days")
        if not isinstance(days_map, dict):
            continue
        for day_key, raw_date in days_map.items():
            if str(raw_date).strip() == iso_target:
                try:
                    day_num = int(day_key)
                except (TypeError, ValueError):
                    day_match = re.search(r"(\d+)", str(day_key))
                    day_num = int(day_match.group(1)) if day_match else 1
                return str(event_code), day_num
    return None, None


def _lookup_already_posted(fingerprint: str, db_path: Path | None) -> bool:
    if not fingerprint or db_path is None:
        return False
    db_file = Path(db_path)
    if not db_file.is_file():
        return False
    uri = f"file:{db_file.resolve()}?mode=ro"
    conn: sqlite3.Connection | None = None
    try:
        conn = sqlite3.connect(uri, uri=True)
        row = conn.execute(
            "SELECT 1 FROM publish_history WHERE fingerprint_sha256 = ? LIMIT 1",
            (fingerprint,),
        ).fetchone()
        return row is not None
    except sqlite3.Error:
        return False
    finally:
        if conn is not None:
            conn.close()


def draft_path_for_batch(drafts_dir: Path, batch_id: str) -> Path:
    """Return canonical draft path ``<drafts_dir>/<sha256_prefix12(batch_id)>.json`` (AC-36)."""
    digest12 = hashlib.sha256(batch_id.encode("utf-8")).hexdigest()[:12]
    return Path(drafts_dir) / f"{digest12}.json"


def _load_saved_draft(batch_id: str, drafts_dir: Path | None) -> dict[str, Any] | None:
    if drafts_dir is None:
        return None
    root = Path(drafts_dir)
    if not root.is_dir():
        return None
    candidate = draft_path_for_batch(root, batch_id)
    if not candidate.is_file():
        return None
    try:
        data = json.loads(candidate.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _collect_depth_exceeded_files(
    directory: Path,
    inbox_root: Path,
    out: list[Path],
) -> None:
    """Collect media files residing beyond ``MAX_SCAN_DEPTH`` relative to ``inbox_root``."""
    try:
        entries = sorted(directory.iterdir(), key=lambda p: p.name)
    except (PermissionError, FileNotFoundError, OSError):
        return
    for entry in entries:
        if entry.name.startswith("."):
            continue
        if not _is_inside_root(entry, inbox_root):
            continue
        try:
            if entry.is_dir():
                _collect_depth_exceeded_files(entry, inbox_root, out)
            elif entry.is_file() and entry.name != BATCH_META_FILENAME:
                if entry.suffix.lower() in (ALLOWED_MEDIA_EXTENSIONS | UNSUPPORTED_VIDEO_EXTENSIONS):
                    out.append(entry)
        except (PermissionError, FileNotFoundError, OSError):
            continue


def _build_batch(
    *,
    batch_id: str,
    folder_parts: Sequence[str],
    media_files: list[Path],
    video_files: list[Path],
    meta_layers: Sequence[dict[str, Any] | None],
    inherited_errors: list[dict[str, str]],
    db_path: Path | None,
    drafts_dir: Path | None,
    calendar_path: Path | None,
    template_id: str,
) -> InboxBatch:
    sorted_media = sorted(media_files, key=lambda p: p.name)
    sorted_videos = sorted(video_files, key=lambda p: p.name)
    warnings: list[str] = []
    errors: list[dict[str, str]] = list(inherited_errors)

    # Unsupported video format (FR-01, AC-04, EC-03)
    if sorted_videos:
        names = ", ".join(p.name for p in sorted_videos)
        errors.append(
            _error_dict(
                code="UNSUPPORTED_MEDIA_FORMAT",
                field="media_paths",
                message=f"不支援影片格式：{names}",
                expected_format=",".join(sorted(ALLOWED_MEDIA_EXTENSIONS)),
            )
        )

    # Carousel count warnings & hard limits (AC-02, AC-04, EC-02)
    media_count = len(sorted_media)
    if media_count > MAX_CAROUSEL_ITEMS:
        errors.append(
            _error_dict(
                code="EXCEEDS_CAROUSEL_LIMIT",
                field="media_paths",
                message=f"批次圖片數量 {media_count} 超過上限 {MAX_CAROUSEL_ITEMS}",
                expected_format=f"1..{MAX_CAROUSEL_ITEMS}",
            )
        )
    elif media_count > CAROUSEL_WARNING_THRESHOLD:
        warnings.append("carousel_over_10_warning")

    # Header-only EXIF read + SHA-256 fingerprint with concurrent-deletion/permission handling
    per_file_dates: dict[str, date | None] = {}
    orientations: set[Any] = set()
    valid_dates: list[date] = []
    file_hashes: list[str] = []

    for media_path in sorted_media:
        info = inspect_image_exif(media_path, include_camera_exif=False)
        exif_status = info.get("exif_status")
        if exif_status == "missing":
            # Missing only when FileNotFoundError occurred (not just absent EXIF tags).
            if not media_path.exists():
                errors.append(
                    _error_dict(
                        code="SCAN_MEDIA_MISSING",
                        field="media_paths",
                        message=f"掃描期間圖檔遺失：{media_path.name}",
                    )
                )
                continue
        elif exif_status == "permission_denied":
            errors.append(
                _error_dict(
                    code="MEDIA_PERMISSION_DENIED",
                    field="media_paths",
                    message=f"無權限讀取圖檔：{media_path.name}",
                )
            )
            continue

        shot: date | None = info.get("shot_date")
        per_file_dates[media_path.name] = shot
        if shot is not None:
            valid_dates.append(shot)
        orient = info.get("orientation")
        if orient in ("portrait", "landscape", "square"):
            orientations.add(orient)

        try:
            file_hashes.append(_sha256_file(media_path))
        except FileNotFoundError:
            errors.append(
                _error_dict(
                    code="SCAN_MEDIA_MISSING",
                    field="media_paths",
                    message=f"掃描期間圖檔遺失：{media_path.name}",
                )
            )
        except PermissionError:
            errors.append(
                _error_dict(
                    code="MEDIA_PERMISSION_DENIED",
                    field="media_paths",
                    message=f"無權限讀取圖檔：{media_path.name}",
                )
            )

    shot_min = min(valid_dates) if valid_dates else None
    shot_max = max(valid_dates) if valid_dates else None
    exif_summary = ExifSummary(
        shot_date=shot_min,
        shot_date_min=shot_min,
        shot_date_max=shot_max,
        per_file_dates=per_file_dates,
        orientations=orientations,
    )

    # Mixed portrait & landscape warning; square does NOT trigger warning (FR-01, AC-02)
    if "portrait" in orientations and "landscape" in orientations:
        warnings.append("carousel_aspect_warning")

    fingerprint = (
        hashlib.sha256("\n".join(sorted(file_hashes)).encode("utf-8")).hexdigest()
        if file_hashes
        else ""
    )
    already_posted = _lookup_already_posted(fingerprint, db_path)

    # Build auto_fields layer
    auto_fields: dict[str, Any] = {
        "template_id": template_id,
        "collaborator": "yaru_tsukumo",
        "photo_tag_scope": "first",
        "schedule_mode": "local_queue",
        "aspect_ratio": "original",
    }
    if shot_min is not None:
        auto_fields["year"] = shot_min.year
        auto_fields["month_abbr"] = _NUM_TO_MONTH_ABBR[shot_min.month]
        auto_fields["day"] = shot_min.day

    cal_event, cal_day = _lookup_calendar_event(shot_min, calendar_path)
    folder_event, folder_day = _extract_hints_from_folders(folder_parts)
    if cal_event is not None:
        auto_fields["event_code"] = cal_event
        auto_fields["day_num"] = cal_day
    else:
        if folder_event is not None:
            auto_fields["event_code"] = folder_event
        if folder_day is not None:
            auto_fields["day_num"] = folder_day

    saved_draft = _load_saved_draft(batch_id, drafts_dir)
    merged_fields = merge_batch_fields(
        meta_layers=meta_layers,
        saved_draft=saved_draft,
        explicit=None,
        auto_fields=auto_fields,
    )

    required_prompts = [
        key
        for key in _REQUIRED_PROMPT_FIELDS
        if merged_fields.get(key) is None
        or (isinstance(merged_fields.get(key), str) and not merged_fields[key].strip())
    ]

    return InboxBatch(
        batch_id=batch_id,
        media_paths=sorted_media,
        fingerprint_sha256=fingerprint,
        exif_summary=exif_summary,
        query_tokens=_combine_folder_query_tokens(folder_parts),
        warnings=warnings,
        errors=errors,
        merged_fields=merged_fields,
        already_posted=already_posted,
        required_prompts=required_prompts,
        is_blocked=bool(errors),
    )


def _try_load_meta(meta_path: Path) -> tuple[dict[str, Any] | None, list[dict[str, str]]]:
    try:
        return load_batch_meta(meta_path), []
    except DaruiValidationError as exc:
        return None, _validation_error_to_dicts(exc)


def _scan_dir_contents(
    directory: Path,
    inbox_root: Path,
) -> tuple[list[Path], list[Path], list[Path], Path | None, list[dict[str, str]]]:
    """Read immediate non-hidden entries inside ``directory``."""
    media_files: list[Path] = []
    video_files: list[Path] = []
    child_dirs: list[Path] = []
    meta_path: Path | None = None
    dir_errors: list[dict[str, str]] = []

    try:
        entries = sorted(directory.iterdir(), key=lambda p: p.name)
    except PermissionError:
        dir_errors.append(
            _error_dict(
                code="MEDIA_PERMISSION_DENIED",
                field="media_paths",
                message=f"無權限讀取目錄：{directory}",
            )
        )
        return media_files, video_files, child_dirs, meta_path, dir_errors
    except FileNotFoundError:
        dir_errors.append(
            _error_dict(
                code="SCAN_MEDIA_MISSING",
                field="media_paths",
                message=f"掃描期間目錄遺失：{directory}",
            )
        )
        return media_files, video_files, child_dirs, meta_path, dir_errors

    for entry in entries:
        if entry.name.startswith("."):
            continue
        if not _is_inside_root(entry, inbox_root):
            dir_errors.append(
                _error_dict(
                    code="MEDIA_PATH_ESCAPE",
                    field="media_paths",
                    message=f"路徑超出 media_inbox 目錄：{entry}",
                )
            )
            continue
        if entry.name == BATCH_META_FILENAME:
            if entry.is_file():
                meta_path = entry
            continue
        try:
            if entry.is_dir():
                child_dirs.append(entry)
            elif entry.is_file():
                suffix = entry.suffix.lower()
                if suffix in ALLOWED_MEDIA_EXTENSIONS:
                    media_files.append(entry)
                elif suffix in UNSUPPORTED_VIDEO_EXTENSIONS:
                    video_files.append(entry)
        except PermissionError:
            dir_errors.append(
                _error_dict(
                    code="MEDIA_PERMISSION_DENIED",
                    field="media_paths",
                    message=f"無權限讀取項目：{entry.name}",
                )
            )
        except FileNotFoundError:
            dir_errors.append(
                _error_dict(
                    code="SCAN_MEDIA_MISSING",
                    field="media_paths",
                    message=f"掃描期間項目遺失：{entry.name}",
                )
            )

    return media_files, video_files, child_dirs, meta_path, dir_errors


def _walk_inbox_dir(
    current_dir: Path,
    *,
    resolved_root: Path,
    rel_parts: tuple[str, ...],
    inherited_metas: tuple[dict[str, Any] | None, ...],
    inherited_meta_errors: tuple[dict[str, str], ...],
    max_depth: int,
    report: ScanReport,
    db_path: Path | None,
    drafts_dir: Path | None,
    calendar_path: Path | None,
    template_id: str,
) -> None:
    depth = len(rel_parts)
    batch_id = "/".join(rel_parts)
    media_files, video_files, child_dirs, meta_path, dir_errors = _scan_dir_contents(
        current_dir, resolved_root
    )

    local_meta: dict[str, Any] | None = None
    local_meta_errors: list[dict[str, str]] = []
    if meta_path is not None:
        local_meta, local_meta_errors = _try_load_meta(meta_path)

    current_metas = (*inherited_metas, local_meta)
    batch_errors = [*inherited_meta_errors, *dir_errors, *local_meta_errors]
    next_meta_errors = (*inherited_meta_errors, *local_meta_errors)

    if depth >= max_depth:
        for extra_dir in child_dirs:
            _collect_depth_exceeded_files(
                extra_dir, resolved_root, report.depth_exceeded_ignored
            )
        scannable_children: list[Path] = []
    else:
        scannable_children = child_dirs

    has_content = bool(media_files or video_files)
    if has_content or dir_errors or (not scannable_children and batch_errors):
        report.batches.append(
            _build_batch(
                batch_id=batch_id,
                folder_parts=rel_parts,
                media_files=media_files,
                video_files=video_files,
                meta_layers=current_metas,
                inherited_errors=batch_errors,
                db_path=db_path,
                drafts_dir=drafts_dir,
                calendar_path=calendar_path,
                template_id=template_id,
            )
        )
    elif not scannable_children:
        report.empty_batches.append(batch_id)

    for child_dir in scannable_children:
        _walk_inbox_dir(
            child_dir,
            resolved_root=resolved_root,
            rel_parts=(*rel_parts, child_dir.name),
            inherited_metas=current_metas,
            inherited_meta_errors=next_meta_errors,
            max_depth=max_depth,
            report=report,
            db_path=db_path,
            drafts_dir=drafts_dir,
            calendar_path=calendar_path,
            template_id=template_id,
        )


def discover_inbox_batches(
    inbox_root: Path,
    *,
    db_path: Path | None = None,
    drafts_dir: Path | None = None,
    calendar_path: Path | None = None,
    template_id: str = "ig_cosplay_event_v1",
    max_depth: int = MAX_SCAN_DEPTH,
) -> ScanReport:
    """Read-only recursive scan of ``media_inbox/`` up to ``max_depth`` levels (default 4).

    Never raises on single-batch errors (writes ``InboxBatch.errors`` and sets
    ``is_blocked=True``). Raises ``DaruiError`` only when ``inbox_root`` itself does
    not exist (``INBOX_NOT_FOUND``), cannot be read (``MEDIA_PERMISSION_DENIED``),
    or ``max_depth < 1`` (``INVALID_SCAN_DEPTH``).
    """
    if isinstance(max_depth, bool) or not isinstance(max_depth, int) or max_depth < 1:
        raise DaruiError(
            code="INVALID_SCAN_DEPTH",
            field="max_depth",
            message=f"max_depth 必須為 >= 1 的整數：{max_depth!r}",
        )

    raw_root = Path(inbox_root).expanduser()
    if not raw_root.exists() or not raw_root.is_dir():
        raise DaruiError(
            code="INBOX_NOT_FOUND",
            field="inbox_root",
            message=f"找不到 media_inbox 目錄：{raw_root}",
        )
    resolved_root = raw_root.resolve()

    try:
        top_entries = sorted(resolved_root.iterdir(), key=lambda p: p.name)
    except PermissionError as exc:
        raise DaruiError(
            code="MEDIA_PERMISSION_DENIED",
            field="inbox_root",
            message=f"無權限讀取 media_inbox 目錄：{resolved_root}",
        ) from exc

    report = ScanReport()
    for entry in top_entries:
        if entry.name.startswith("."):
            continue
        if not _is_inside_root(entry, resolved_root):
            continue
        try:
            if entry.is_file():
                if entry.name == BATCH_META_FILENAME:
                    continue
                if entry.suffix.lower() in (ALLOWED_MEDIA_EXTENSIONS | UNSUPPORTED_VIDEO_EXTENSIONS):
                    report.root_files_ignored.append(entry)
                continue
            if not entry.is_dir():
                continue
        except (PermissionError, FileNotFoundError, OSError):
            continue

        _walk_inbox_dir(
            entry,
            resolved_root=resolved_root,
            rel_parts=(entry.name,),
            inherited_metas=(),
            inherited_meta_errors=(),
            max_depth=max_depth,
            report=report,
            db_path=db_path,
            drafts_dir=drafts_dir,
            calendar_path=calendar_path,
            template_id=template_id,
        )

    return report
