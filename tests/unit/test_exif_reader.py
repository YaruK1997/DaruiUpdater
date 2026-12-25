"""Unit tests for header-only GPS-redacted EXIF reader (FR-01, AC-01, AC-02, NFR-01, NFR-05, NFR-06)."""

from __future__ import annotations

import hashlib
import os
import stat
import time
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pillow_heif
import pytest
from PIL import ExifTags, Image
from PIL.TiffImagePlugin import IFDRational

from darui.core.exif_reader import (
    ExifSummary,
    _decode_str,
    _format_exposure_time,
    _parse_exif_datetime,
    _to_float,
    _to_int,
    inspect_image_exif,
    strip_gps_fields,
    summarize_batch_exif,
)

_FORBIDDEN_GPS_TOKENS = ("gpsinfo", "gps", "latitude", "longitude")


def _assert_no_gps_keys(obj: Any) -> None:
    if isinstance(obj, dict):
        for k, v in obj.items():
            key_lower = str(k).lower()
            for tok in _FORBIDDEN_GPS_TOKENS:
                assert tok not in key_lower, f"Forbidden GPS key leaked: {k!r}"
            _assert_no_gps_keys(v)
    elif isinstance(obj, (list, tuple, set)):
        for item in obj:
            _assert_no_gps_keys(item)


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_jpeg_with_exif(
    path: Path,
    *,
    size: tuple[int, int] = (200, 300),
    datetime_original: str | None = "2026:12:12 14:30:00",
    with_gps: bool = False,
    orientation: int | None = None,
    camera_make: str | None = None,
    camera_model: str | None = None,
    focal_length: tuple[int, int] | None = None,
    f_number: tuple[int, int] | None = None,
    exposure_time: tuple[int, int] | None = None,
    iso: int | None = None,
    lens_model: str | None = None,
    datetime_digitized: str | None = None,
    datetime_top: str | None = None,
) -> Path:
    img = Image.new("RGB", size, color=(120, 140, 160))
    exif = Image.Exif()
    if orientation is not None:
        exif[274] = orientation
    if camera_make is not None:
        exif[271] = camera_make
    if camera_model is not None:
        exif[272] = camera_model
    if datetime_top is not None:
        exif[306] = datetime_top

    exif_ifd = exif.get_ifd(ExifTags.IFD.Exif)
    if datetime_original is not None:
        exif_ifd[36867] = datetime_original
    if datetime_digitized is not None:
        exif_ifd[36868] = datetime_digitized
    if focal_length is not None:
        exif_ifd[37386] = focal_length
    if f_number is not None:
        exif_ifd[33437] = f_number
    if exposure_time is not None:
        exif_ifd[33434] = exposure_time
    if iso is not None:
        exif_ifd[34855] = iso
    if lens_model is not None:
        exif_ifd[42036] = lens_model

    if with_gps:
        gps_ifd = exif.get_ifd(ExifTags.IFD.GPSInfo)
        gps_ifd[1] = "N"
        gps_ifd[2] = (IFDRational(25, 1), IFDRational(2, 1), IFDRational(0, 1))
        gps_ifd[3] = "E"
        gps_ifd[4] = (IFDRational(121, 1), IFDRational(33, 1), IFDRational(0, 1))

    img.save(path, format="JPEG", exif=exif.tobytes())
    return path


def test_ac01_nfr05_gps_is_completely_stripped_and_file_unchanged(tmp_path: Path) -> None:
    """AC-01, NFR-05, NFR-06: GPS EXIF tags are stripped and source file SHA-256 is unchanged."""
    img_path = _make_jpeg_with_exif(
        tmp_path / "photo.jpg",
        size=(400, 600),
        datetime_original="2026:12:12 10:00:00",
        with_gps=True,
        camera_make="Sony\x00",
        camera_model="ILCE-7M4",
        focal_length=(50, 1),
        f_number=(14, 10),
        exposure_time=(1, 250),
        iso=400,
        lens_model="FE 50mm F1.4 GM",
    )
    before = _sha256(img_path)

    info = inspect_image_exif(img_path)

    assert _sha256(img_path) == before
    _assert_no_gps_keys(info)
    assert info["exif_status"] == "present"
    assert info["shot_date"] == date(2026, 12, 12)
    assert info["year"] == 2026
    assert info["month_abbr"] == "Dec."
    assert info["day"] == 12
    assert info["iso_date"] == "2026-12-12"
    assert info["width"] == 400
    assert info["height"] == 600
    assert info["orientation"] == "portrait"
    assert info["aspect_ratio"] == round(400 / 600, 3)
    assert info["camera_make"] == "Sony"
    assert info["camera_model"] == "ILCE-7M4"
    assert info["focal_length"] == 50.0
    assert info["f_number"] == 1.4
    assert info["exposure_time"] == "1/250"
    assert info["iso"] == 400
    assert info["lens_model"] == "FE 50mm F1.4 GM"


def test_strip_gps_fields_recursive_nfr05() -> None:
    """NFR-05: Recursive strip removes GPSInfo, gps, latitude, longitude, and tag 34853."""
    raw = {
        "Make": "Canon",
        "GPSInfo": {"1": "N"},
        "gps_data": {"lat": 25.0},
        "latitude": 25.03,
        "longitude": 121.56,
        34853: {"nested": True},
        "nested": {"keep": 1, "GPSLatitude": [25, 0, 0]},
        "items": [{"ok": True, "gps": "secret"}, "plain"],
    }
    cleaned = strip_gps_fields(raw)
    _assert_no_gps_keys(cleaned)
    assert cleaned["Make"] == "Canon"
    assert cleaned["nested"] == {"keep": 1}
    assert cleaned["items"] == [{"ok": True}, "plain"]


def test_orientation_rotation_and_square_and_landscape(tmp_path: Path) -> None:
    """AC-02: Orientation handles landscape, portrait, square, and EXIF rotation 5..8."""
    land = _make_jpeg_with_exif(tmp_path / "land.jpg", size=(600, 400), datetime_original=None)
    port_rot = _make_jpeg_with_exif(
        tmp_path / "rot.jpg",
        size=(600, 400),
        datetime_original=None,
        orientation=6,
    )
    sq = _make_jpeg_with_exif(tmp_path / "sq.jpg", size=(500, 500), datetime_original=None)

    assert inspect_image_exif(land)["orientation"] == "landscape"
    assert inspect_image_exif(land)["exif_status"] == "missing"
    rot_info = inspect_image_exif(port_rot)
    assert rot_info["orientation"] == "portrait"
    assert (rot_info["width"], rot_info["height"]) == (400, 600)
    assert inspect_image_exif(sq)["orientation"] == "square"


def test_datetime_fallback_and_month_abbr_alignment(tmp_path: Path) -> None:
    """FR-01: DateTimeOriginal falls back to Digitized/DateTime; month_abbr matches schemas."""
    dig = _make_jpeg_with_exif(
        tmp_path / "dig.jpg",
        datetime_original=None,
        datetime_digitized="2026:05:03 11:00:00",
    )
    top = _make_jpeg_with_exif(
        tmp_path / "top.jpg",
        datetime_original=None,
        datetime_top="2026:09:15 09:00:00",
    )
    dig_info = inspect_image_exif(dig)
    top_info = inspect_image_exif(top)
    assert dig_info["month_abbr"] == "May"
    assert dig_info["shot_date"] == date(2026, 5, 3)
    assert top_info["month_abbr"] == "Sept"
    assert top_info["shot_date"] == date(2026, 9, 15)


def test_summarize_batch_exif_min_max_and_per_file_dates(tmp_path: Path) -> None:
    """FR-01: Batch EXIF summary computes shot_date=min, min/max, per_file_dates, orientations."""
    p1 = _make_jpeg_with_exif(
        tmp_path / "a.jpg", size=(200, 300), datetime_original="2026:12:13 10:00:00"
    )
    p2 = _make_jpeg_with_exif(
        tmp_path / "b.jpg", size=(300, 200), datetime_original="2026:12:12 08:00:00"
    )
    p3 = _make_jpeg_with_exif(
        tmp_path / "c.jpg", size=(250, 250), datetime_original=None
    )

    summary = summarize_batch_exif([p1, p2, p3])
    assert isinstance(summary, ExifSummary)
    assert summary.shot_date == date(2026, 12, 12)
    assert summary.shot_date_min == date(2026, 12, 12)
    assert summary.shot_date_max == date(2026, 12, 13)
    assert summary.per_file_dates == {
        "a.jpg": date(2026, 12, 13),
        "b.jpg": date(2026, 12, 12),
        "c.jpg": None,
    }
    assert summary.orientations == {"portrait", "landscape", "square"}

    # Custom key function
    custom = summarize_batch_exif([p1], key_for_path=lambda p: f"batch/{p.name}")
    assert "batch/a.jpg" in custom.per_file_dates


def test_heic_header_read_supported(tmp_path: Path) -> None:
    """FR-01, NFR-08: HEIC image headers are readable via pillow-heif."""
    heic_path = tmp_path / "sample.heic"
    img = Image.new("RGB", (320, 480), color=(20, 60, 100))
    heif_file = pillow_heif.from_pillow(img)
    heif_file.save(str(heic_path))

    info = inspect_image_exif(heic_path)
    _assert_no_gps_keys(info)
    assert info["width"] == 320
    assert info["height"] == 480
    assert info["orientation"] == "portrait"


def test_ec03_ec05_ec06_error_states_never_raise(tmp_path: Path) -> None:
    """EC-03, EC-05, EC-06: Unsupported, corrupted, missing, and unreadable files degrade safely."""
    unsupported = tmp_path / "clip.mp4"
    unsupported.write_bytes(b"not-a-video")
    assert inspect_image_exif(unsupported)["exif_status"] == "unsupported"

    corrupted = tmp_path / "bad.jpg"
    corrupted.write_bytes(b"corrupted-bytes")
    assert inspect_image_exif(corrupted)["exif_status"] == "corrupted"

    missing = tmp_path / "gone.jpg"
    assert inspect_image_exif(missing)["exif_status"] == "missing"

    perm = tmp_path / "secret.jpg"
    _make_jpeg_with_exif(perm)
    with patch("darui.core.exif_reader.Image.open", side_effect=PermissionError("denied")):
        assert inspect_image_exif(perm)["exif_status"] == "permission_denied"

    # Also test real chmod when not running as root
    if os.geteuid() != 0:
        perm.chmod(0o000)
        try:
            assert inspect_image_exif(perm)["exif_status"] == "permission_denied"
        finally:
            perm.chmod(stat.S_IRUSR | stat.S_IWUSR)


def test_helper_parsers_edge_cases() -> None:
    """Edge cases for internal EXIF value parsers."""
    assert _decode_str(None) is None
    assert _decode_str(b"hello\x00 ") == "hello"
    assert _decode_str("  \x00 ") is None

    assert _to_float(None) is None
    assert _to_float(True) is None
    assert _to_float(3) == 3.0
    assert _to_float((1, 0)) is None
    assert _to_float(("bad", "den")) is None
    assert _to_float("2.5") == 2.5
    assert _to_float("nope") is None

    assert _to_int(None) is None
    assert _to_int(False) is None
    assert _to_int([200, 400]) == 200
    assert _to_int("abc") is None

    assert _format_exposure_time(None) is None
    assert _format_exposure_time(0) is None
    assert _format_exposure_time(2.0) == 2.0
    assert _format_exposure_time((1, 100)) == "1/100"

    assert _parse_exif_datetime(None) is None
    assert _parse_exif_datetime("bad-date") is None
    assert _parse_exif_datetime("2026:02:30 12:00:00") is None
    assert _parse_exif_datetime("2026-12-12 12:00:00") == date(2026, 12, 12)


def test_exif_ifd_failure_does_not_crash(tmp_path: Path) -> None:
    """Malformed EXIF IFD falls back cleanly without raising."""
    img_path = _make_jpeg_with_exif(tmp_path / "img.jpg")
    orig_getexif = Image.Image.getexif

    class BrokenExif:
        def get_ifd(self, _tag: int) -> Any:
            raise RuntimeError("corrupt ifd")

        def get(self, _tag: int) -> Any:
            return None

    with patch.object(Image.Image, "getexif", return_value=BrokenExif()):
        info = inspect_image_exif(img_path)
    assert info["exif_status"] == "missing"
    assert info["orientation"] == "portrait"
    assert orig_getexif is not None


def test_nfr01_200_images_header_scan_under_3000ms(tmp_path: Path) -> None:
    """NFR-01: Header-only EXIF reading of 200 images completes within 3000ms."""
    paths: list[Path] = []
    for idx in range(200):
        paths.append(
            _make_jpeg_with_exif(
                tmp_path / f"img_{idx:03d}.jpg",
                size=(100, 150) if idx % 2 == 0 else (150, 100),
                datetime_original="2026:12:12 12:00:00",
                with_gps=True,
            )
        )

    start = time.perf_counter()
    summary = summarize_batch_exif(paths)
    elapsed_ms = (time.perf_counter() - start) * 1000.0

    assert len(summary.per_file_dates) == 200
    assert summary.shot_date == date(2026, 12, 12)
    assert summary.orientations == {"portrait", "landscape"}
    assert elapsed_ms <= 3000.0, f"EXIF scan took {elapsed_ms:.1f}ms (> 3000ms)"
