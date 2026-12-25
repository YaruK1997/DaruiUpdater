"""Pillow image preparation pipeline with atomic staging (FR-06, EC-29..EC-35)."""

from __future__ import annotations

import hashlib
import io
import os
import re
import shutil
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from PIL import Image, ImageOps, UnidentifiedImageError

from darui.core.guards import MAX_CAROUSEL_ITEMS, MAX_MEDIA_BYTES, MediaGuard
from darui.core.schemas import ALLOWED_MEDIA_EXTENSIONS, DaruiError

AspectRatio = Literal["original", "1:1", "4:5", "16:9"]

MAX_PREPARED_BYTES = 8 * 1024 * 1024  # 8 MiB
QUALITY_STEPS: tuple[int, ...] = (92, 86, 80, 74, 68, 62, 60)
DOWNSCALE_LONG_EDGES: tuple[int | None, ...] = (None, 1440, 1080)
IG_MIN_ASPECT_RATIO = 0.8
IG_MAX_ASPECT_RATIO = 1.91
ASPECT_RATIO_WARNING = "ASPECT_RATIO_OUT_OF_IG_RANGE"

_ASPECT_RATIO_TARGETS: dict[str, tuple[int, int]] = {
    "1:1": (1, 1),
    "4:5": (4, 5),
    "16:9": (16, 9),
}
_VALID_ASPECT_RATIOS: frozenset[str] = frozenset({"original", *_ASPECT_RATIO_TARGETS})
_JOB_ID_PATTERN = re.compile(r"^[A-Za-z0-9._-]+$")
_HEIF_REGISTERED = False


@dataclass(frozen=True)
class PreparedMedia:
    """Single prepared JPEG output derived read-only from a source image (§4.7)."""

    source_path: Path
    prepared_path: Path
    width: int
    height: int
    size_bytes: int
    sha256: str


@dataclass(frozen=True)
class PrepareMediaResult:
    """Output bundle from ``prepare_media()`` (§4.7)."""

    items: list[PreparedMedia]
    warnings: list[str]


def _ensure_heif_registered() -> None:
    """Safely register ``pillow-heif`` opener once if available."""
    global _HEIF_REGISTERED
    if _HEIF_REGISTERED:
        return
    try:
        import pillow_heif

        pillow_heif.register_heif_opener()
    except (ImportError, RuntimeError):
        return
    _HEIF_REGISTERED = True


def _validate_job_id(job_id: str) -> str:
    if (
        not isinstance(job_id, str)
        or not job_id.strip()
        or ".." in job_id
        or not _JOB_ID_PATTERN.match(job_id)
    ):
        raise DaruiError(
            code="INVALID_JOB_ID",
            field="job_id",
            message=f"job_id 格式無效：{job_id!r}",
            expected_format="^[A-Za-z0-9._-]+$ (no '..')",
        )
    return job_id


def _validate_source_paths(
    media_paths: Sequence[Path | str],
    inbox_root: Path | None,
) -> list[Path]:
    if not media_paths:
        raise DaruiError(
            code="EMPTY_MEDIA_LIST",
            field="media_paths",
            message="至少需要 1 個媒體檔案",
        )
    if inbox_root is not None:
        return MediaGuard(inbox_root).validate_files(media_paths)

    if len(media_paths) > MAX_CAROUSEL_ITEMS:
        raise DaruiError(
            code="EXCEEDS_CAROUSEL_LIMIT",
            field="media_paths",
            message=f"媒體檔案數量 ({len(media_paths)}) 超過上限 ({MAX_CAROUSEL_ITEMS})",
        )

    validated: list[Path] = []
    for raw in media_paths:
        if isinstance(raw, str) and not raw.strip():
            raise DaruiError(
                code="INVALID_MEDIA_PATH",
                field="media_paths",
                message="媒體路徑不可為空",
            )
        raw_path = Path(raw)
        if ".." in raw_path.parts:
            raise DaruiError(
                code="MEDIA_PATH_ESCAPE",
                field="media_paths",
                message=f"媒體路徑禁止包含 '..'：{raw!r}",
            )
        resolved = raw_path.resolve()
        if not resolved.exists() or not resolved.is_file():
            raise DaruiError(
                code="FAILED_MEDIA_MISSING",
                field="media_paths",
                message=f"找不到媒體檔案：{resolved}",
            )
        suffix = resolved.suffix.lower()
        if suffix not in ALLOWED_MEDIA_EXTENSIONS:
            raise DaruiError(
                code="UNSUPPORTED_MEDIA_FORMAT",
                field="media_paths",
                message=f"不支援的媒體格式 {suffix!r}，僅允許 {sorted(ALLOWED_MEDIA_EXTENSIONS)}",
            )
        try:
            size = resolved.stat().st_size
        except PermissionError as exc:
            raise DaruiError(
                code="MEDIA_PERMISSION_DENIED",
                field="media_paths",
                message=f"無權限讀取媒體檔案：{resolved}",
            ) from exc
        if size == 0:
            raise DaruiError(
                code="INVALID_IMAGE_FILE",
                field="media_paths",
                message=f"媒體檔案為空：{resolved.name}",
            )
        if size > MAX_MEDIA_BYTES:
            raise DaruiError(
                code="MEDIA_FILE_TOO_LARGE",
                field="media_paths",
                message=(
                    f"媒體檔案 {resolved.name} ({size} bytes) 超過上限 "
                    f"({MAX_MEDIA_BYTES} bytes)"
                ),
            )
        validated.append(resolved)
    return validated


def _to_white_rgb(image: Image.Image) -> Image.Image:
    """Flatten alpha/palette transparency onto ``#FFFFFF`` and return a fresh RGB image."""
    has_transparency = image.mode in ("RGBA", "LA") or (
        image.mode == "P" and "transparency" in image.info
    )
    if has_transparency:
        rgba = image.convert("RGBA")
        canvas = Image.new("RGB", rgba.size, (255, 255, 255))
        canvas.paste(rgba, mask=rgba.getchannel("A"))
        return canvas
    rgb = image.convert("RGB")
    # Rebuild pixels onto a fresh image so no EXIF/ICC/XMP metadata carries over.
    clean = Image.new("RGB", rgb.size)
    clean.paste(rgb)
    return clean


def _center_crop(image: Image.Image, aspect_ratio: str) -> Image.Image:
    """Center-crop ``image`` to the target ratio (within <= 1 px rounding)."""
    target_w, target_h = _ASPECT_RATIO_TARGETS[aspect_ratio]
    target_ratio = target_w / target_h
    width, height = image.size
    current_ratio = width / height
    if current_ratio > target_ratio:
        new_width = max(1, round(height * target_ratio))
        left = (width - new_width) // 2
        return image.crop((left, 0, left + new_width, height))
    if current_ratio < target_ratio:
        new_height = max(1, round(width / target_ratio))
        top = (height - new_height) // 2
        return image.crop((0, top, width, top + new_height))
    return image


def _encode_jpeg_adaptive(image: Image.Image) -> tuple[bytes, int, int]:
    """Encode RGB image as clean JPEG within ``MAX_PREPARED_BYTES``."""
    base_w, base_h = image.size
    for max_edge in DOWNSCALE_LONG_EDGES:
        if max_edge is None or max(base_w, base_h) <= max_edge:
            candidate = image
        else:
            candidate = image.copy()
            candidate.thumbnail((max_edge, max_edge), Image.Resampling.LANCZOS)
        for quality in QUALITY_STEPS:
            buf = io.BytesIO()
            candidate.save(buf, format="JPEG", quality=quality)
            payload = buf.getvalue()
            if len(payload) <= MAX_PREPARED_BYTES:
                return payload, candidate.width, candidate.height
    raise DaruiError(
        code="PREPARED_MEDIA_TOO_LARGE",
        field="media_paths",
        message=f"轉檔縮至 1080px / 品質 60 後仍超過上限 {MAX_PREPARED_BYTES} bytes",
    )


def _process_single_image(
    source_path: Path,
    aspect_ratio: AspectRatio,
) -> tuple[bytes, int, int, list[str]]:
    warnings: list[str] = []
    try:
        with Image.open(source_path) as opened:
            transposed = ImageOps.exif_transpose(opened)
            rgb = _to_white_rgb(transposed)
    except FileNotFoundError as exc:
        raise DaruiError(
            code="FAILED_MEDIA_MISSING",
            field="media_paths",
            message=f"找不到媒體檔案：{source_path}",
        ) from exc
    except PermissionError as exc:
        raise DaruiError(
            code="MEDIA_PERMISSION_DENIED",
            field="media_paths",
            message=f"無權限讀取媒體檔案：{source_path}",
        ) from exc
    except (UnidentifiedImageError, OSError, SyntaxError, ValueError, Image.DecompressionBombError) as exc:
        raise DaruiError(
            code="INVALID_IMAGE_FILE",
            field="media_paths",
            message=f"無法解碼圖片檔案 {source_path.name}：{exc}",
        ) from exc

    if aspect_ratio == "original":
        ratio = rgb.width / rgb.height
        if ratio < IG_MIN_ASPECT_RATIO or ratio > IG_MAX_ASPECT_RATIO:
            warnings.append(ASPECT_RATIO_WARNING)
        framed = rgb
    else:
        framed = _center_crop(rgb, aspect_ratio)

    jpeg_bytes, width, height = _encode_jpeg_adaptive(framed)
    return jpeg_bytes, width, height, warnings


def _atomic_swap_dir(tmp_dir: Path, target_dir: Path, bak_dir: Path) -> None:
    """Atomically replace ``target_dir`` with ``tmp_dir`` via ``.bak_`` rename."""
    moved_backup = False
    try:
        if bak_dir.exists():
            shutil.rmtree(bak_dir)
        if target_dir.exists():
            try:
                os.replace(target_dir, bak_dir)
                moved_backup = True
            except FileNotFoundError:
                moved_backup = False
        os.replace(tmp_dir, target_dir)
    except Exception:
        if moved_backup and not target_dir.exists() and bak_dir.exists():
            os.replace(bak_dir, target_dir)
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise
    else:
        if moved_backup and bak_dir.exists():
            shutil.rmtree(bak_dir, ignore_errors=True)


def prepare_media(
    media_paths: Sequence[Path | str],
    job_id: str,
    *,
    aspect_ratio: AspectRatio = "original",
    runtime_root: Path = Path(".runtime"),
    inbox_root: Path | None = None,
) -> PrepareMediaResult:
    """Prepare 1..20 static images into clean RGB JPEGs under ``<runtime>/prepared/<job_id>/``."""
    _validate_job_id(job_id)
    if aspect_ratio not in _VALID_ASPECT_RATIOS:
        raise DaruiError(
            code="INVALID_ASPECT_RATIO",
            field="aspect_ratio",
            message=f"不支援的長寬比：{aspect_ratio!r}",
            expected_format="original | 1:1 | 4:5 | 16:9",
        )

    validated_paths = _validate_source_paths(media_paths, inbox_root)
    _ensure_heif_registered()

    prepared_root = Path(runtime_root) / "prepared"
    prepared_root.mkdir(parents=True, exist_ok=True)
    pid = os.getpid()
    tmp_dir = prepared_root / f".tmp_{job_id}_{pid}"
    target_dir = prepared_root / job_id
    bak_dir = prepared_root / f".bak_{job_id}_{pid}"

    if tmp_dir.exists():
        shutil.rmtree(tmp_dir)
    tmp_dir.mkdir(parents=True, exist_ok=True)

    staged_meta: list[tuple[Path, str, int, int, int, str]] = []
    warnings: list[str] = []
    try:
        for index, source_path in enumerate(validated_paths):
            jpeg_bytes, width, height, img_warnings = _process_single_image(
                source_path, aspect_ratio
            )
            for warning in img_warnings:
                if warning not in warnings:
                    warnings.append(warning)
            filename = f"{index:02d}.jpg"
            (tmp_dir / filename).write_bytes(jpeg_bytes)
            sha256 = hashlib.sha256(jpeg_bytes).hexdigest()
            staged_meta.append(
                (source_path, filename, width, height, len(jpeg_bytes), sha256)
            )
    except Exception:
        shutil.rmtree(tmp_dir, ignore_errors=True)
        raise

    _atomic_swap_dir(tmp_dir, target_dir, bak_dir)

    items = [
        PreparedMedia(
            source_path=source_path,
            prepared_path=target_dir / filename,
            width=width,
            height=height,
            size_bytes=size_bytes,
            sha256=sha256,
        )
        for source_path, filename, width, height, size_bytes, sha256 in staged_meta
    ]
    return PrepareMediaResult(items=items, warnings=warnings)
