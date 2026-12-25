"""Unit tests for Pillow media preparation pipeline (FR-06, AC-22, AC-24, EC-29..EC-35, NFR-05, NFR-06)."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from unittest.mock import patch

import pytest
from PIL import Image
from PIL.TiffImagePlugin import IFDRational

from darui.core import media_prep
from darui.core.media_prep import (
    ASPECT_RATIO_WARNING,
    prepare_media,
)
from darui.core.schemas import DaruiError


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_exif_with_gps_and_orientation(orientation: int = 1) -> bytes:
    exif = Image.Exif()
    exif[274] = orientation  # Orientation
    exif[34853] = {
        1: "N",
        2: (IFDRational(25, 1), IFDRational(2, 1), IFDRational(0, 1)),
    }  # GPSInfo IFD pointer
    return exif.tobytes()


def test_ac22_nfr05_nfr06_15mb_rgba_png_to_4_5_jpeg(tmp_path: Path) -> None:
    """AC-22 / NFR-05 / NFR-06: 15MB RGBA PNG with GPS EXIF -> <=8MB RGB 4:5 JPEG, source intact."""
    inbox = tmp_path / "media_inbox"
    runtime = tmp_path / ".runtime"
    inbox.mkdir()

    # 2100x1900 RGBA incompressible random pixels (~15.96 MB uncompressed PNG).
    width, height = 2100, 1900
    raw = os.urandom(width * height * 4)
    img = Image.frombytes("RGBA", (width, height), raw)
    src = inbox / "big_rgba.png"
    exif_bytes = _make_exif_with_gps_and_orientation(orientation=1)
    img.save(
        src,
        format="PNG",
        compress_level=0,
        exif=exif_bytes,
        icc_profile=b"fake-icc-profile-bytes",
    )
    assert src.stat().st_size > 15 * 1024 * 1024
    with Image.open(src) as check_src:
        assert 34853 in check_src.getexif()
        assert "icc_profile" in check_src.info

    original_sha = _sha256_file(src)

    result = prepare_media(
        [src],
        "job_ac22",
        aspect_ratio="4:5",
        runtime_root=runtime,
        inbox_root=inbox,
    )

    assert len(result.items) == 1
    assert result.warnings == []
    item = result.items[0]
    assert item.source_path == src.resolve()
    assert item.prepared_path == runtime / "prepared" / "job_ac22" / "00.jpg"
    assert item.prepared_path.is_file()
    assert item.size_bytes <= 8 * 1024 * 1024
    assert item.size_bytes == item.prepared_path.stat().st_size
    assert item.sha256 == _sha256_file(item.prepared_path)

    with Image.open(item.prepared_path) as out:
        assert out.format == "JPEG"
        assert out.mode == "RGB"
        assert abs(out.width - out.height * 0.8) <= 1
        assert 34853 not in out.getexif()
        assert "icc_profile" not in out.info
        assert "exif" not in out.info

    # Original source file must remain byte-for-byte identical.
    assert _sha256_file(src) == original_sha


def test_ac22_nfr05_alpha_modes_composite_to_white(tmp_path: Path) -> None:
    """AC-22 / NFR-05: RGBA, LA, and transparent P images flatten onto #FFFFFF."""
    inbox = tmp_path / "inbox"
    runtime = tmp_path / ".runtime"
    inbox.mkdir()

    rgba_path = inbox / "rgba.png"
    Image.new("RGBA", (100, 100), (0, 0, 0, 0)).save(rgba_path, format="PNG")

    la_path = inbox / "la.png"
    Image.new("LA", (100, 100), (0, 0)).save(la_path, format="PNG")

    p_path = inbox / "palette.png"
    p_img = Image.new("P", (100, 100), 0)
    p_img.putpalette([10, 20, 30] * 256)
    p_img.save(p_path, format="PNG", transparency=0)

    result = prepare_media(
        [rgba_path, la_path, p_path],
        "job_alpha",
        aspect_ratio="original",
        runtime_root=runtime,
        inbox_root=inbox,
    )

    assert len(result.items) == 3
    for item in result.items:
        with Image.open(item.prepared_path) as out:
            assert out.mode == "RGB"
            r, g, b = out.getpixel((50, 50))
            assert (r, g, b) == (255, 255, 255)


def test_exif_transpose_and_strip_gps(tmp_path: Path) -> None:
    """NFR-05 / FR-06: EXIF orientation 6 transposes dimensions and strips GPS EXIF."""
    src = tmp_path / "rotated.jpg"
    img = Image.new("RGB", (200, 100), (120, 30, 200))
    img.save(src, format="JPEG", exif=_make_exif_with_gps_and_orientation(orientation=6))

    result = prepare_media([src], "job_rot", runtime_root=tmp_path / ".runtime")
    item = result.items[0]
    assert (item.width, item.height) == (100, 200)
    with Image.open(item.prepared_path) as out:
        assert 34853 not in out.getexif()
        assert 274 not in out.getexif()


def test_aspect_ratios_and_original_out_of_range_warning(tmp_path: Path) -> None:
    """FR-06: 1:1 / 16:9 center crop and ASPECT_RATIO_OUT_OF_IG_RANGE warning for original."""
    runtime = tmp_path / ".runtime"
    wide = tmp_path / "wide.jpg"
    tall = tmp_path / "tall.jpg"
    square = tmp_path / "square.jpg"
    Image.new("RGB", (500, 200), (10, 20, 30)).save(wide, format="JPEG")
    Image.new("RGB", (200, 500), (40, 50, 60)).save(tall, format="JPEG")
    Image.new("RGB", (300, 300), (70, 80, 90)).save(square, format="JPEG")

    res_1_1 = prepare_media([wide], "job_1_1", aspect_ratio="1:1", runtime_root=runtime)
    assert res_1_1.items[0].width == res_1_1.items[0].height == 200
    assert res_1_1.warnings == []

    res_16_9 = prepare_media([tall], "job_16_9", aspect_ratio="16:9", runtime_root=runtime)
    assert abs(res_16_9.items[0].width / res_16_9.items[0].height - (16 / 9)) < 0.02

    res_exact = prepare_media([square], "job_exact", aspect_ratio="1:1", runtime_root=runtime)
    assert (res_exact.items[0].width, res_exact.items[0].height) == (300, 300)

    res_warn = prepare_media([wide, tall], "job_warn", aspect_ratio="original", runtime_root=runtime)
    assert res_warn.warnings == [ASPECT_RATIO_WARNING]

    res_ok = prepare_media([square], "job_ok", aspect_ratio="original", runtime_root=runtime)
    assert res_ok.warnings == []


def test_heic_support_via_pillow_heif(tmp_path: Path) -> None:
    """FR-06: pillow-heif opener reads .heic static image cleanly."""
    import pillow_heif

    pillow_heif.register_heif_opener()
    heic_path = tmp_path / "sample.heic"
    Image.new("RGB", (128, 128), (10, 120, 200)).save(heic_path, format="HEIF")

    result = prepare_media([heic_path], "job_heic", runtime_root=tmp_path / ".runtime")
    assert len(result.items) == 1
    with Image.open(result.items[0].prepared_path) as out:
        assert out.format == "JPEG"
        assert out.mode == "RGB"


def test_heif_registration_fallback_handles_runtime_error() -> None:
    """FR-06: _ensure_heif_registered safely ignores RuntimeError."""
    with (
        patch.object(media_prep, "_HEIF_REGISTERED", False),
        patch("pillow_heif.register_heif_opener", side_effect=RuntimeError("boom")),
    ):
        media_prep._ensure_heif_registered()
        assert media_prep._HEIF_REGISTERED is False


def test_ec29_empty_media_list(tmp_path: Path) -> None:
    """EC-29: Empty media_paths raises EMPTY_MEDIA_LIST."""
    with pytest.raises(DaruiError) as exc_info:
        prepare_media([], "job_ec29", runtime_root=tmp_path / ".runtime")
    assert exc_info.value.code == "EMPTY_MEDIA_LIST"

    inbox = tmp_path / "inbox"
    inbox.mkdir()
    with pytest.raises(DaruiError) as exc_info2:
        prepare_media([], "job_ec29", runtime_root=tmp_path / ".runtime", inbox_root=inbox)
    assert exc_info2.value.code == "EMPTY_MEDIA_LIST"


def test_ec30_media_file_too_large_and_prepared_too_large(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """EC-30: Source > 100 MB -> MEDIA_FILE_TOO_LARGE; 1080px/Q60 > limit -> PREPARED_MEDIA_TOO_LARGE."""
    inbox = tmp_path / "inbox"
    runtime = tmp_path / ".runtime"
    inbox.mkdir()

    huge = inbox / "huge.jpg"
    with huge.open("wb") as fh:
        fh.truncate(100 * 1024 * 1024 + 1)

    with pytest.raises(DaruiError) as exc_info:
        prepare_media([huge], "job_huge", runtime_root=runtime, inbox_root=inbox)
    assert exc_info.value.code == "MEDIA_FILE_TOO_LARGE"

    with pytest.raises(DaruiError) as exc_info_no_inbox:
        prepare_media([huge], "job_huge", runtime_root=runtime)
    assert exc_info_no_inbox.value.code == "MEDIA_FILE_TOO_LARGE"

    # Force adaptive downscale (1440 -> 1080) and quality drop to fail threshold.
    noisy = inbox / "noisy.png"
    Image.frombytes("RGB", (1800, 1200), os.urandom(1800 * 1200 * 3)).save(
        noisy, format="PNG", compress_level=0
    )
    monkeypatch.setattr(media_prep, "MAX_PREPARED_BYTES", 100)
    with pytest.raises(DaruiError) as exc_prep:
        prepare_media([noisy], "job_too_large", runtime_root=runtime, inbox_root=inbox)
    assert exc_prep.value.code == "PREPARED_MEDIA_TOO_LARGE"
    assert not (runtime / "prepared" / "job_too_large").exists()
    assert not list((runtime / "prepared").glob(".tmp_*"))


def test_ec31_invalid_and_empty_image_file(tmp_path: Path) -> None:
    """EC-31: Corrupt bytes or 0-byte image raises INVALID_IMAGE_FILE."""
    corrupt = tmp_path / "fake.jpg"
    corrupt.write_bytes(b"not-a-real-jpeg")
    with pytest.raises(DaruiError) as exc_corrupt:
        prepare_media([corrupt], "job_corrupt", runtime_root=tmp_path / ".runtime")
    assert exc_corrupt.value.code == "INVALID_IMAGE_FILE"

    empty = tmp_path / "empty.png"
    empty.write_bytes(b"")
    with pytest.raises(DaruiError) as exc_empty:
        prepare_media([empty], "job_empty", runtime_root=tmp_path / ".runtime")
    assert exc_empty.value.code == "INVALID_IMAGE_FILE"


def test_ec33_missing_source_file(tmp_path: Path) -> None:
    """EC-33: Deleted/missing source file raises FAILED_MEDIA_MISSING."""
    missing = tmp_path / "gone.jpg"
    with pytest.raises(DaruiError) as exc_info:
        prepare_media([missing], "job_missing", runtime_root=tmp_path / ".runtime")
    assert exc_info.value.code == "FAILED_MEDIA_MISSING"

    existing = tmp_path / "vanish.jpg"
    Image.new("RGB", (50, 50), (1, 2, 3)).save(existing, format="JPEG")
    with patch("darui.core.media_prep.Image.open", side_effect=FileNotFoundError("gone")):
        with pytest.raises(DaruiError) as exc_race:
            prepare_media([existing], "job_race", runtime_root=tmp_path / ".runtime")
    assert exc_race.value.code == "FAILED_MEDIA_MISSING"


def test_ec34_atomic_swap_and_rollback(tmp_path: Path) -> None:
    """EC-34: Re-running same job_id atomically replaces non-empty dir and rolls back on failure."""
    runtime = tmp_path / ".runtime"
    img1 = tmp_path / "a.jpg"
    img2 = tmp_path / "b.jpg"
    Image.new("RGB", (80, 80), (10, 20, 30)).save(img1, format="JPEG")
    Image.new("RGB", (80, 80), (40, 50, 60)).save(img2, format="JPEG")

    res1 = prepare_media([img1, img2], "job_swap", runtime_root=runtime)
    assert len(res1.items) == 2
    target_dir = runtime / "prepared" / "job_swap"
    assert (target_dir / "00.jpg").is_file()
    assert (target_dir / "01.jpg").is_file()

    # Pre-create stale .tmp_ and .bak_ dirs to verify cleanup path.
    pid = os.getpid()
    (runtime / "prepared" / f".tmp_job_swap_{pid}").mkdir()
    (runtime / "prepared" / f".bak_job_swap_{pid}").mkdir()

    res2 = prepare_media([img1], "job_swap", runtime_root=runtime)
    assert len(res2.items) == 1
    assert (target_dir / "00.jpg").is_file()
    assert not (target_dir / "01.jpg").exists()
    assert not list((runtime / "prepared").glob(".tmp_*"))
    assert not list((runtime / "prepared").glob(".bak_*"))

    # Simulate failure on second os.replace -> previous target_dir restored intact.
    tmp_dir = runtime / "prepared" / ".tmp_rollback"
    bak_dir = runtime / "prepared" / ".bak_rollback"
    tmp_dir.mkdir()
    (tmp_dir / "new.jpg").write_bytes(b"new")
    real_replace = os.replace
    calls = {"n": 0}

    def flaky_replace(src: Path | str, dst: Path | str) -> None:
        calls["n"] += 1
        if calls["n"] == 2:
            raise OSError("simulated swap failure")
        real_replace(src, dst)

    with patch("darui.core.media_prep.os.replace", side_effect=flaky_replace):
        with pytest.raises(OSError, match="simulated swap failure"):
            media_prep._atomic_swap_dir(tmp_dir, target_dir, bak_dir)
    assert (target_dir / "00.jpg").is_file()
    assert not tmp_dir.exists()


def test_ac24_ec35_path_escape_symlink_unsupported_and_permission(tmp_path: Path) -> None:
    """AC-24 / EC-35: Traversal, escaping symlink, .mp4, and PermissionError."""
    inbox = tmp_path / "inbox"
    outside = tmp_path / "outside"
    runtime = tmp_path / ".runtime"
    inbox.mkdir()
    outside.mkdir()

    secret = outside / "secret.jpg"
    Image.new("RGB", (60, 60), (90, 90, 90)).save(secret, format="JPEG")

    # Relative '..' traversal with and without inbox_root.
    with pytest.raises(DaruiError) as exc_dotdot:
        prepare_media([Path("../outside/secret.jpg")], "job_esc", runtime_root=runtime, inbox_root=inbox)
    assert exc_dotdot.value.code == "MEDIA_PATH_ESCAPE"

    with pytest.raises(DaruiError) as exc_dotdot2:
        prepare_media([Path("../outside/secret.jpg")], "job_esc", runtime_root=runtime)
    assert exc_dotdot2.value.code == "MEDIA_PATH_ESCAPE"

    # Symlink escaping inbox_root.
    link = inbox / "link.jpg"
    link.symlink_to(secret)
    with pytest.raises(DaruiError) as exc_sym:
        prepare_media([link], "job_sym", runtime_root=runtime, inbox_root=inbox)
    assert exc_sym.value.code == "MEDIA_PATH_ESCAPE"

    # Unsupported extension .mp4.
    mp4 = inbox / "clip.mp4"
    mp4.write_bytes(b"fake mp4")
    with pytest.raises(DaruiError) as exc_mp4:
        prepare_media([mp4], "job_mp4", runtime_root=runtime, inbox_root=inbox)
    assert exc_mp4.value.code == "UNSUPPORTED_MEDIA_FORMAT"

    with pytest.raises(DaruiError) as exc_mp4_no_inbox:
        prepare_media([mp4], "job_mp4", runtime_root=runtime)
    assert exc_mp4_no_inbox.value.code == "UNSUPPORTED_MEDIA_FORMAT"

    # PermissionError during image open.
    valid = inbox / "valid.jpg"
    Image.new("RGB", (60, 60), (1, 2, 3)).save(valid, format="JPEG")
    with patch("darui.core.media_prep.Image.open", side_effect=PermissionError("denied")):
        with pytest.raises(DaruiError) as exc_perm:
            prepare_media([valid], "job_perm", runtime_root=runtime, inbox_root=inbox)
    assert exc_perm.value.code == "MEDIA_PERMISSION_DENIED"


def test_validation_guards_job_id_aspect_carousel_blank_and_cleanup(tmp_path: Path) -> None:
    """Validation errors for job_id, aspect_ratio, >20 items, blank path, and mid-batch failure cleanup."""
    runtime = tmp_path / ".runtime"
    valid = tmp_path / "ok.jpg"
    bad = tmp_path / "bad.jpg"
    Image.new("RGB", (40, 40), (1, 2, 3)).save(valid, format="JPEG")
    bad.write_bytes(b"corrupt")

    with pytest.raises(DaruiError) as exc_job:
        prepare_media([valid], "../bad", runtime_root=runtime)
    assert exc_job.value.code == "INVALID_JOB_ID"

    with pytest.raises(DaruiError) as exc_ar:
        prepare_media([valid], "job_ar", aspect_ratio="21:9", runtime_root=runtime)  # type: ignore[arg-type]
    assert exc_ar.value.code == "INVALID_ASPECT_RATIO"

    with pytest.raises(DaruiError) as exc_many:
        prepare_media([valid] * 21, "job_many", runtime_root=runtime)
    assert exc_many.value.code == "EXCEEDS_CAROUSEL_LIMIT"

    with pytest.raises(DaruiError) as exc_blank:
        prepare_media(["   "], "job_blank", runtime_root=runtime)
    assert exc_blank.value.code == "INVALID_MEDIA_PATH"

    with pytest.raises(DaruiError) as exc_mid:
        prepare_media([valid, bad], "job_mid", runtime_root=runtime)
    assert exc_mid.value.code == "INVALID_IMAGE_FILE"
    assert not (runtime / "prepared" / "job_mid").exists()
    assert not list((runtime / "prepared").glob(".tmp_*"))
