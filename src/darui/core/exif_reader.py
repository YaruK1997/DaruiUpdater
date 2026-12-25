"""Header-only EXIF metadata reader with mandatory GPS privacy stripping (FR-01, NFR-01, NFR-05, NFR-06)."""

from __future__ import annotations

import re
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path
from typing import Any, Literal

from PIL import ExifTags, Image, UnidentifiedImageError

from darui.core.schemas import ALLOWED_MEDIA_EXTENSIONS, MONTH_ABBR_TO_NUM

try:  # pragma: no cover - optional runtime guard; pillow-heif is a project dependency
    from pillow_heif import register_heif_opener as _register_heif_opener
except ImportError:  # pragma: no cover
    _register_heif_opener = None

Orientation = Literal["portrait", "landscape", "square"]

_NUM_TO_MONTH_ABBR: dict[int, str] = {num: abbr for abbr, num in MONTH_ABBR_TO_NUM.items()}

_EXIF_DATE_RE = re.compile(
    r"^(\d{4})[:\-](\d{2})[:\-](\d{2})(?:\s+\d{2}:\d{2}:\d{2})?"
)

# Standard EXIF tag IDs
_TAG_MAKE = 271
_TAG_MODEL = 272
_TAG_ORIENTATION = 274
_TAG_DATETIME = 306
_TAG_EXPOSURE_TIME = 33434
_TAG_F_NUMBER = 33437
_TAG_ISO = 34855
_TAG_DATETIME_ORIGINAL = 36867
_TAG_DATETIME_DIGITIZED = 36868
_TAG_FOCAL_LENGTH = 37386
_TAG_LENS_MODEL = 42036
_TAG_GPS_INFO = 34853  # 0x8825 — ALWAYS stripped for privacy (FR-01, NFR-05)

_TAG_NAME_BY_ID: dict[int, str] = dict(ExifTags.TAGS)
_EXIF_IFD_ID: int = int(getattr(ExifTags.IFD, "Exif", 0x8769))

_FORBIDDEN_KEY_SUBSTRINGS: tuple[str, ...] = ("gpsinfo", "gps", "latitude", "longitude")
_HEIF_REGISTERED = False


def _ensure_heif_opener() -> None:
    """Register pillow-heif opener once so ``Image.open`` can read HEIC headers."""
    global _HEIF_REGISTERED
    if not _HEIF_REGISTERED and _register_heif_opener is not None:
        _register_heif_opener()
        _HEIF_REGISTERED = True


@dataclass
class ExifSummary:
    """Aggregated GPS-free EXIF summary for a single batch (§4.7)."""

    shot_date: date | None = None
    shot_date_min: date | None = None
    shot_date_max: date | None = None
    per_file_dates: dict[str, date | None] = field(default_factory=dict)
    orientations: set[Orientation] = field(default_factory=set)


def _is_forbidden_gps_key(key: Any) -> bool:
    if isinstance(key, int):
        if key == _TAG_GPS_INFO:
            return True
        tag_name = _TAG_NAME_BY_ID.get(key, "").lower()
        return any(tok in tag_name for tok in _FORBIDDEN_KEY_SUBSTRINGS)
    text = str(key).lower()
    return any(tok in text for tok in _FORBIDDEN_KEY_SUBSTRINGS)


def strip_gps_fields(data: dict[Any, Any]) -> dict[Any, Any]:
    """Recursively remove ``GPSInfo``, ``gps``, ``latitude``, and ``longitude`` keys."""
    cleaned: dict[Any, Any] = {}
    for key, value in data.items():
        if _is_forbidden_gps_key(key):
            continue
        if isinstance(value, dict):
            cleaned[key] = strip_gps_fields(value)
        elif isinstance(value, list):
            cleaned[key] = [
                strip_gps_fields(item) if isinstance(item, dict) else item
                for item in value
            ]
        else:
            cleaned[key] = value
    return cleaned


def _decode_str(raw: Any) -> str | None:
    if raw is None:
        return None
    text = raw.decode("utf-8", errors="ignore") if isinstance(raw, bytes) else str(raw)
    cleaned = text.replace("\x00", "").strip()
    return cleaned or None


def _to_float(raw: Any) -> float | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (int, float)):
        return float(raw)
    if isinstance(raw, tuple) and len(raw) == 2:
        num, den = raw
        try:
            den_f = float(den)
            return float(num) / den_f if den_f != 0 else None
        except (TypeError, ValueError):
            return None
    try:
        return float(raw)
    except (TypeError, ValueError, ZeroDivisionError):
        return None


def _to_int(raw: Any) -> int | None:
    if raw is None or isinstance(raw, bool):
        return None
    if isinstance(raw, (list, tuple)) and raw:
        raw = raw[0]
    try:
        return int(raw)
    except (TypeError, ValueError):
        return None


def _format_exposure_time(raw: Any) -> str | float | None:
    val = _to_float(raw)
    if val is None or val <= 0:
        return None
    if val < 1.0:
        denom = round(1.0 / val)
        if denom >= 1:
            return f"1/{denom}"
    return round(val, 4)


def _parse_exif_datetime(raw_dt: str | None) -> date | None:
    if not raw_dt:
        return None
    match = _EXIF_DATE_RE.match(raw_dt)
    if not match:
        return None
    try:
        return date(int(match.group(1)), int(match.group(2)), int(match.group(3)))
    except ValueError:
        return None


def _orientation_from_dimensions(width: int | None, height: int | None) -> Orientation | None:
    if width is None or height is None or width <= 0 or height <= 0:
        return None
    if width > height:
        return "landscape"
    if height > width:
        return "portrait"
    return "square"


def _empty_result(path: Path, exif_status: str) -> dict[str, Any]:
    return {
        "file": str(path),
        "exif_status": exif_status,
        "datetime_original": None,
        "shot_date": None,
        "year": None,
        "month_abbr": None,
        "day": None,
        "iso_date": None,
        "width": None,
        "height": None,
        "aspect_ratio": None,
        "orientation": None,
        "camera_make": None,
        "camera_model": None,
        "lens_model": None,
        "focal_length": None,
        "f_number": None,
        "exposure_time": None,
        "iso": None,
    }


def _read_exif_ifd(exif: Any) -> dict[int, Any]:
    if not exif:
        return {}
    try:
        raw_ifd = exif.get_ifd(_EXIF_IFD_ID)
    except Exception:
        return {}
    if not isinstance(raw_ifd, dict):
        return {}
    return {k: v for k, v in raw_ifd.items() if not _is_forbidden_gps_key(k)}


def inspect_image_exif(
    image_path: Path | str,
    *,
    include_camera_exif: bool = True,
) -> dict[str, Any]:
    """Read image header geometry and EXIF metadata in read-only mode without GPS data.

    Does NOT decode full pixel buffers (header-only access via ``img.size`` and
    ``img.getexif()``) to satisfy NFR-01 scan latency and NFR-06 immutability.
    Never returns ``GPSInfo``, ``gps``, ``latitude``, or ``longitude`` keys (NFR-05).
    """
    _ensure_heif_opener()
    path = Path(image_path)

    if path.suffix.lower() not in ALLOWED_MEDIA_EXTENSIONS:
        return _empty_result(path, "unsupported")

    try:
        with Image.open(path) as img:
            width, height = img.size
            exif = img.getexif()
    except PermissionError:
        return _empty_result(path, "permission_denied")
    except FileNotFoundError:
        return _empty_result(path, "missing")
    except (UnidentifiedImageError, OSError, ValueError):
        return _empty_result(path, "corrupted")

    exif_ifd = _read_exif_ifd(exif)

    # Respect EXIF Orientation tags 5, 6, 7, 8 (90/270-degree rotations swap width & height).
    orientation_tag = _to_int(exif.get(_TAG_ORIENTATION)) if exif else None
    if orientation_tag in {5, 6, 7, 8}:
        width, height = height, width

    aspect_ratio = round(width / height, 3) if height > 0 else None
    orientation = _orientation_from_dimensions(width, height)

    # Priority: DateTimeOriginal -> DateTimeDigitized -> DateTime
    raw_dt: str | None = None
    for tag_id in (_TAG_DATETIME_ORIGINAL, _TAG_DATETIME_DIGITIZED, _TAG_DATETIME):
        candidate = (
            exif_ifd.get(tag_id)
            if tag_id in exif_ifd
            else (exif.get(tag_id) if exif else None)
        )
        decoded = _decode_str(candidate)
        if decoded:
            raw_dt = decoded
            break

    parsed_date = _parse_exif_datetime(raw_dt)
    year = parsed_date.year if parsed_date else None
    month_abbr = _NUM_TO_MONTH_ABBR[parsed_date.month] if parsed_date else None
    day = parsed_date.day if parsed_date else None
    iso_date = parsed_date.isoformat() if parsed_date else None

    camera_make: str | None = None
    camera_model: str | None = None
    lens_model: str | None = None
    focal_length: float | None = None
    f_number: float | None = None
    exposure_time: str | float | None = None
    iso_val: int | None = None

    if include_camera_exif and (exif or exif_ifd):
        camera_make = _decode_str(exif.get(_TAG_MAKE)) if exif else None
        camera_model = _decode_str(exif.get(_TAG_MODEL)) if exif else None
        lens_model = _decode_str(
            exif_ifd.get(_TAG_LENS_MODEL)
            if _TAG_LENS_MODEL in exif_ifd
            else (exif.get(_TAG_LENS_MODEL) if exif else None)
        )
        fl_val = _to_float(
            exif_ifd.get(_TAG_FOCAL_LENGTH)
            if _TAG_FOCAL_LENGTH in exif_ifd
            else (exif.get(_TAG_FOCAL_LENGTH) if exif else None)
        )
        focal_length = round(fl_val, 2) if fl_val is not None else None

        fn_val = _to_float(
            exif_ifd.get(_TAG_F_NUMBER)
            if _TAG_F_NUMBER in exif_ifd
            else (exif.get(_TAG_F_NUMBER) if exif else None)
        )
        f_number = round(fn_val, 2) if fn_val is not None else None

        raw_et = (
            exif_ifd.get(_TAG_EXPOSURE_TIME)
            if _TAG_EXPOSURE_TIME in exif_ifd
            else (exif.get(_TAG_EXPOSURE_TIME) if exif else None)
        )
        exposure_time = _format_exposure_time(raw_et)

        raw_iso = (
            exif_ifd.get(_TAG_ISO)
            if _TAG_ISO in exif_ifd
            else (exif.get(_TAG_ISO) if exif else None)
        )
        iso_val = _to_int(raw_iso)

    has_camera_meta = any(
        v is not None
        for v in (
            camera_make,
            camera_model,
            lens_model,
            focal_length,
            f_number,
            exposure_time,
            iso_val,
        )
    )
    exif_status = "present" if (parsed_date is not None or has_camera_meta) else "missing"

    result: dict[str, Any] = {
        "file": str(path),
        "exif_status": exif_status,
        "datetime_original": raw_dt,
        "shot_date": parsed_date,
        "year": year,
        "month_abbr": month_abbr,
        "day": day,
        "iso_date": iso_date,
        "width": width,
        "height": height,
        "aspect_ratio": aspect_ratio,
        "orientation": orientation,
        "camera_make": camera_make,
        "camera_model": camera_model,
        "lens_model": lens_model,
        "focal_length": focal_length,
        "f_number": f_number,
        "exposure_time": exposure_time,
        "iso": iso_val,
    }
    return strip_gps_fields(result)


def summarize_batch_exif(
    media_paths: Sequence[Path],
    *,
    key_for_path: Callable[[Path], str] | None = None,
) -> ExifSummary:
    """Aggregate EXIF dates and orientations across a batch of static images."""
    per_file_dates: dict[str, date | None] = {}
    orientations: set[Orientation] = set()
    valid_dates: list[date] = []

    for path in media_paths:
        info = inspect_image_exif(path, include_camera_exif=False)
        file_key = key_for_path(path) if key_for_path is not None else path.name
        shot: date | None = info.get("shot_date")
        per_file_dates[file_key] = shot
        if shot is not None:
            valid_dates.append(shot)
        orient = info.get("orientation")
        if orient in ("portrait", "landscape", "square"):
            orientations.add(orient)

    shot_min = min(valid_dates) if valid_dates else None
    shot_max = max(valid_dates) if valid_dates else None
    return ExifSummary(
        shot_date=shot_min,
        shot_date_min=shot_min,
        shot_date_max=shot_max,
        per_file_dates=per_file_dates,
        orientations=orientations,
    )
