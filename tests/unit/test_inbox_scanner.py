"""Unit tests for 2-level media_inbox scanner (FR-01, AC-01..05, EC-01..06, NFR-01, NFR-05, NFR-06)."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import stat
import time
from dataclasses import asdict
from datetime import date
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest
import yaml
from PIL import ExifTags, Image
from PIL.TiffImagePlugin import IFDRational

from darui.core.inbox_scanner import (
    MAX_BATCH_META_BYTES,
    MAX_SCAN_DEPTH,
    InboxBatch,
    ScanReport,
    compute_batch_fingerprint,
    discover_inbox_batches,
    draft_path_for_batch,
    extract_query_tokens,
    load_batch_meta,
    merge_batch_fields,
)
from darui.core.schemas import DaruiError, DaruiValidationError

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


def _snapshot_hashes(root: Path) -> dict[str, str]:
    hashes: dict[str, str] = {}
    for p in sorted(root.rglob("*")):
        if p.is_file():
            hashes[p.relative_to(root).as_posix()] = hashlib.sha256(
                p.read_bytes()
            ).hexdigest()
    return hashes


def _make_jpeg(
    path: Path,
    *,
    size: tuple[int, int] = (200, 300),
    datetime_original: str | None = "2026:12:12 12:00:00",
    with_gps: bool = False,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    img = Image.new("RGB", size, color=(80, 120, 180))
    exif = Image.Exif()
    if datetime_original is not None:
        exif_ifd = exif.get_ifd(ExifTags.IFD.Exif)
        exif_ifd[36867] = datetime_original
    if with_gps:
        gps_ifd = exif.get_ifd(ExifTags.IFD.GPSInfo)
        gps_ifd[1] = "N"
        gps_ifd[2] = (IFDRational(25, 1), IFDRational(2, 1), IFDRational(0, 1))
        gps_ifd[3] = "E"
        gps_ifd[4] = (IFDRational(121, 1), IFDRational(33, 1), IFDRational(0, 1))
    img.save(path, format="JPEG", exif=exif.tobytes())
    return path


def test_ac01_nfr05_scan_grandchild_batch_with_gps_and_meta(tmp_path: Path) -> None:
    """AC-01, NFR-05, NFR-06: Scan 乙醚/1 with 3 GPS JPEGs + batch_meta.yaml; zero mutation."""
    inbox = tmp_path / "media_inbox"
    batch_dir = inbox / "乙醚" / "1"
    _make_jpeg(batch_dir / "03.jpg", with_gps=True, datetime_original="2026:12:12 14:00:00")
    _make_jpeg(batch_dir / "01.jpg", with_gps=True, datetime_original="2026:12:12 10:00:00")
    _make_jpeg(batch_dir / "02.JPG", with_gps=True, datetime_original="2026:12:12 12:00:00")
    meta = {
        "coser_handle": "yite_cos",
        "event_code": "CWT74",
        "day_num": 1,
        "photo_tag_handle": "photo_friend",
    }
    (batch_dir / "batch_meta.yaml").write_text(
        yaml.safe_dump(meta, allow_unicode=True), encoding="utf-8"
    )
    (batch_dir / ".DS_Store").write_bytes(b"hidden")

    before_hashes = _snapshot_hashes(inbox)
    report = discover_inbox_batches(inbox)
    after_hashes = _snapshot_hashes(inbox)

    assert before_hashes == after_hashes
    assert isinstance(report, ScanReport)
    assert len(report.batches) == 1
    assert report.root_files_ignored == []
    assert report.depth_exceeded_ignored == []
    assert report.empty_batches == []

    batch = report.batches[0]
    assert isinstance(batch, InboxBatch)
    assert batch.batch_id == "乙醚/1"
    assert [p.name for p in batch.media_paths] == ["01.jpg", "02.JPG", "03.jpg"]
    assert all(p.name != "batch_meta.yaml" for p in batch.media_paths)
    assert batch.exif_summary.shot_date == date(2026, 12, 12)
    assert batch.exif_summary.shot_date_min == date(2026, 12, 12)
    assert batch.exif_summary.shot_date_max == date(2026, 12, 12)
    assert batch.is_blocked is False
    assert batch.errors == []
    assert batch.already_posted is False
    assert batch.merged_fields["coser_handle"] == "yite_cos"
    assert batch.merged_fields["photo_tag_handles"] == ["photo_friend"]
    assert batch.required_prompts == []
    assert batch.query_tokens == ["乙醚"]
    assert len(batch.fingerprint_sha256) == 64
    _assert_no_gps_keys(asdict(report))


def test_ac02_carousel_12_mixed_orientation_warnings_not_blocked(tmp_path: Path) -> None:
    """AC-02: 12 JPEGs with portrait and landscape emit both warnings and stay unblocked."""
    inbox = tmp_path / "media_inbox"
    batch_dir = inbox / "batch_12"
    for i in range(12):
        size = (200, 300) if i % 2 == 0 else (300, 200)
        _make_jpeg(batch_dir / f"p_{i:02d}.jpg", size=size)

    report = discover_inbox_batches(inbox)
    assert len(report.batches) == 1
    batch = report.batches[0]
    assert "carousel_over_10_warning" in batch.warnings
    assert "carousel_aspect_warning" in batch.warnings
    assert batch.is_blocked is False


def test_square_with_portrait_does_not_trigger_aspect_warning(tmp_path: Path) -> None:
    """FR-01: square combined with portrait or landscape must NOT emit carousel_aspect_warning."""
    inbox = tmp_path / "media_inbox"
    batch_dir = inbox / "sq_mix"
    _make_jpeg(batch_dir / "a.jpg", size=(200, 300))
    _make_jpeg(batch_dir / "b.jpg", size=(300, 300))

    batch = discover_inbox_batches(inbox).batches[0]
    assert "carousel_aspect_warning" not in batch.warnings


def test_ac03_merge_batch_fields_4_layer_shallow_override() -> None:
    """AC-03: 4-layer merge performs shallow override including list replacement and explicit null."""
    subdir_meta = {
        "event_code": "CWT74",
        "day_num": 1,
        "collaborator": "yaru_tsukumo",
        "extra_hashtags": ["#A"],
    }
    grandchild_meta = {
        "day_num": 2,
        "collaborator": None,
        "extra_hashtags": ["#B"],
    }
    merged = merge_batch_fields(
        subdir_meta=subdir_meta,
        grandchild_meta=grandchild_meta,
        saved_draft={"day_num": 3, "template_id": "draft_tpl"},
        explicit={"coser_handle": "demo_coser", "day_num": 2},
        auto_fields={"event_code": "FF47", "template_id": "auto_tpl", "year": 2026},
    )
    assert merged["event_code"] == "CWT74"
    assert merged["day_num"] == 2
    assert merged["collaborator"] is None
    assert merged["extra_hashtags"] == ["#B"]
    assert merged["coser_handle"] == "demo_coser"
    assert merged["template_id"] == "draft_tpl"
    assert merged["year"] == 2026

    # Verify mutating returned list does not mutate input list
    merged["extra_hashtags"].append("#C")
    assert grandchild_meta["extra_hashtags"] == ["#B"]


def test_ac04_ec02_ec03_21_images_and_video_blocked(tmp_path: Path) -> None:
    """AC-04, EC-02, EC-03: 21 images -> EXCEEDS_CAROUSEL_LIMIT; .mp4/.mov -> UNSUPPORTED_MEDIA_FORMAT."""
    inbox = tmp_path / "media_inbox"
    over_dir = inbox / "too_many"
    for i in range(21):
        _make_jpeg(over_dir / f"img_{i:02d}.jpg")

    vid_dir = inbox / "has_video"
    _make_jpeg(vid_dir / "cover.jpg")
    (vid_dir / "reel.mp4").write_bytes(b"fake-mp4")
    (vid_dir / "clip.MOV").write_bytes(b"fake-mov")

    report = discover_inbox_batches(inbox)
    by_id = {b.batch_id: b for b in report.batches}

    over = by_id["too_many"]
    assert over.is_blocked is True
    assert any(e["code"] == "EXCEEDS_CAROUSEL_LIMIT" for e in over.errors)

    vid = by_id["has_video"]
    assert vid.is_blocked is True
    assert any(e["code"] == "UNSUPPORTED_MEDIA_FORMAT" for e in vid.errors)


def test_ac05_ec03_unknown_meta_key_blocks_batch_and_raises_on_direct_load(tmp_path: Path) -> None:
    """AC-05, EC-03: Unknown batch_meta key raises on direct load, blocks single batch during scan."""
    inbox = tmp_path / "media_inbox"
    bad_dir = inbox / "bad_meta"
    good_dir = inbox / "good_batch"
    _make_jpeg(bad_dir / "01.jpg")
    _make_jpeg(good_dir / "01.jpg")
    meta_file = bad_dir / "batch_meta.yaml"
    meta_file.write_text("unknown_key: 1\ncoser_handle: demo_coser\n", encoding="utf-8")

    with pytest.raises(DaruiValidationError) as exc_info:
        load_batch_meta(meta_file)
    assert exc_info.value.code == "UNKNOWN_META_KEY"
    assert exc_info.value.field == "unknown_key"

    report = discover_inbox_batches(inbox)
    by_id = {b.batch_id: b for b in report.batches}
    assert by_id["bad_meta"].is_blocked is True
    assert any(e["code"] == "UNKNOWN_META_KEY" for e in by_id["bad_meta"].errors)
    assert by_id["good_batch"].is_blocked is False


def test_ec01_empty_batches_and_root_and_depth_ignored(tmp_path: Path) -> None:
    """EC-01 & v0.6.1: Empty dirs, root files, depth>=5 ignored; dual-level subdir+grandchild both discovered."""
    inbox = tmp_path / "media_inbox"
    inbox.mkdir()
    (inbox / "stray.jpg").write_bytes(b"root-file")
    (inbox / "batch_meta.yaml").write_text("year: 2026\n", encoding="utf-8")
    (inbox / ".hidden.jpg").write_bytes(b"hidden")

    (inbox / "empty_sub").mkdir()
    (inbox / "container" / "empty_gc").mkdir(parents=True)

    # Simultaneous subdir + grandchild media -> independent batches
    _make_jpeg(inbox / "乙醚" / "parent.jpg")
    _make_jpeg(inbox / "乙醚" / "1" / "child.jpg")

    # Depth >= 5 ignored (v0.6.1 supports up to 4 directory levels)
    deep_img = _make_jpeg(inbox / "乙醚" / "1" / "d3" / "d4" / "too_deep" / "deep.jpg")

    report = discover_inbox_batches(inbox)
    ids = [b.batch_id for b in report.batches]
    assert ids == ["乙醚", "乙醚/1"]
    assert [p.name for p in report.root_files_ignored] == ["stray.jpg"]
    assert report.depth_exceeded_ignored == [deep_img.resolve()]
    assert sorted(report.empty_batches) == ["container/empty_gc", "empty_sub", "乙醚/1/d3/d4"]


def test_ec02_ec03_meta_file_limits_and_yaml_errors(tmp_path: Path) -> None:
    """EC-02, EC-03: Over-64KB meta, corrupted YAML, non-mapping YAML, empty YAML, UTF-8 error."""
    big = tmp_path / "big.yaml"
    big.write_text("#" * (MAX_BATCH_META_BYTES + 1), encoding="utf-8")
    with pytest.raises(DaruiValidationError) as exc:
        load_batch_meta(big)
    assert exc.value.code == "META_FILE_TOO_LARGE"

    broken = tmp_path / "broken.yaml"
    broken.write_text("coser_handle: [unclosed", encoding="utf-8")
    with pytest.raises(DaruiValidationError) as exc:
        load_batch_meta(broken)
    assert exc.value.code == "INVALID_YAML"

    non_map = tmp_path / "list.yaml"
    non_map.write_text("- a\n- b\n", encoding="utf-8")
    with pytest.raises(DaruiValidationError) as exc:
        load_batch_meta(non_map)
    assert exc.value.code == "INVALID_YAML"

    empty = tmp_path / "empty.yaml"
    empty.write_text("", encoding="utf-8")
    assert load_batch_meta(empty) == {}

    bad_utf8 = tmp_path / "utf8.yaml"
    bad_utf8.write_bytes(b"\xff\xfe\xfd")
    with pytest.raises(DaruiValidationError) as exc:
        load_batch_meta(bad_utf8)
    assert exc.value.code == "INVALID_YAML"

    missing = tmp_path / "missing.yaml"
    with pytest.raises(DaruiValidationError) as exc:
        load_batch_meta(missing)
    assert exc.value.code == "META_FILE_MISSING"


def test_ec04_missing_inbox_raises_error(tmp_path: Path) -> None:
    """EC-04: Non-existent media_inbox raises DaruiError with code INBOX_NOT_FOUND."""
    with pytest.raises(DaruiError) as exc_info:
        discover_inbox_batches(tmp_path / "does_not_exist")
    assert exc_info.value.code == "INBOX_NOT_FOUND"


def test_ec05_concurrent_file_deletion_marks_single_batch_only(tmp_path: Path) -> None:
    """EC-05: File disappearing mid-scan marks SCAN_MEDIA_MISSING without aborting scan."""
    inbox = tmp_path / "media_inbox"
    p_vanish = _make_jpeg(inbox / "vanish" / "gone.jpg")
    _make_jpeg(inbox / "stable" / "ok.jpg")

    orig_inspect = __import__("darui.core.inbox_scanner", fromlist=["inspect_image_exif"]).inspect_image_exif

    def _delete_then_inspect(path: Path, **kwargs: Any) -> dict[str, Any]:
        if path == p_vanish and path.exists():
            path.unlink()
        return orig_inspect(path, **kwargs)

    with patch("darui.core.inbox_scanner.inspect_image_exif", side_effect=_delete_then_inspect):
        report = discover_inbox_batches(inbox)

    by_id = {b.batch_id: b for b in report.batches}
    assert by_id["vanish"].is_blocked is True
    assert any(e["code"] == "SCAN_MEDIA_MISSING" for e in by_id["vanish"].errors)
    assert by_id["stable"].is_blocked is False


def test_ec06_permission_denied_handled(tmp_path: Path) -> None:
    """EC-06: PermissionError on inbox_root raises; on child dir/file records MEDIA_PERMISSION_DENIED."""
    inbox = tmp_path / "media_inbox"
    sub = inbox / "locked_batch"
    _make_jpeg(sub / "a.jpg")
    _make_jpeg(inbox / "ok_batch" / "b.jpg")

    with patch("pathlib.Path.iterdir", side_effect=PermissionError("no read")):
        with pytest.raises(DaruiError) as exc_info:
            discover_inbox_batches(inbox)
    assert exc_info.value.code == "MEDIA_PERMISSION_DENIED"

    meta = sub / "batch_meta.yaml"
    meta.write_text("year: 2026\n", encoding="utf-8")
    with patch("pathlib.Path.read_text", side_effect=PermissionError("no read")):
        with pytest.raises(DaruiValidationError) as exc:
            load_batch_meta(meta)
    assert exc.value.code == "MEDIA_PERMISSION_DENIED"

    # Real chmod test when not root
    if os.geteuid() != 0:
        meta.chmod(0o000)
        try:
            report = discover_inbox_batches(inbox)
            by_id = {b.batch_id: b for b in report.batches}
            assert by_id["locked_batch"].is_blocked is True
            assert any(e["code"] == "MEDIA_PERMISSION_DENIED" for e in by_id["locked_batch"].errors)
            assert by_id["ok_batch"].is_blocked is False
        finally:
            meta.chmod(stat.S_IRUSR | stat.S_IWUSR)


def test_query_tokens_folder_only_never_filename(tmp_path: Path) -> None:
    """FR-01: Query tokens strip dates, event codes, day markers, and ignore filenames."""
    assert extract_query_tokens("2026-12-12_CWT74_Day1_乙醚") == ["乙醚"]
    assert extract_query_tokens("20261212-FF47-D2-芙莉蓮_cos") == ["芙莉蓮", "cos"]
    assert extract_query_tokens("2026.12.13 CWT74 Day2 小美") == ["小美"]
    assert extract_query_tokens("") == []

    inbox = tmp_path / "media_inbox"
    _make_jpeg(inbox / "2026-12-12_CWT74_Day1_乙醚" / "FILENAME_SHOULD_NOT_APPEAR.jpg")
    batch = discover_inbox_batches(inbox).batches[0]
    assert batch.query_tokens == ["乙醚"]
    assert "FILENAME_SHOULD_NOT_APPEAR" not in batch.query_tokens
    assert batch.merged_fields["event_code"] == "CWT74"
    assert batch.merged_fields["day_num"] == 1


def test_fingerprint_order_independent_and_preserves_duplicates(tmp_path: Path) -> None:
    """§1.5: fingerprint_sha256 is order-independent and preserves duplicate-content files."""
    assert compute_batch_fingerprint([]) == ""
    a = tmp_path / "a.jpg"
    b = tmp_path / "b.jpg"
    dup = tmp_path / "dup.jpg"
    a.write_bytes(b"aaa")
    b.write_bytes(b"bbb")
    dup.write_bytes(b"aaa")

    assert compute_batch_fingerprint([a, b]) == compute_batch_fingerprint([b, a])
    assert compute_batch_fingerprint([a, dup]) != compute_batch_fingerprint([a])


def test_db_path_already_posted_drafts_dir_and_calendar_lookup(tmp_path: Path) -> None:
    """FR-01: Optional db_path, drafts_dir, and calendar_path integrate cleanly."""
    inbox = tmp_path / "media_inbox"
    batch_dir = inbox / "乙醚"
    img = _make_jpeg(batch_dir / "01.jpg", datetime_original="2026:12:12 10:00:00")
    fp = compute_batch_fingerprint([img])

    db_path = tmp_path / "darui.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE publish_history (id INTEGER PRIMARY KEY, fingerprint_sha256 TEXT NOT NULL)"
    )
    conn.execute("INSERT INTO publish_history (fingerprint_sha256) VALUES (?)", (fp,))
    conn.commit()
    conn.close()

    import hashlib
    drafts_dir = tmp_path / "drafts"
    drafts_dir.mkdir()
    draft_name = f"{hashlib.sha256('乙醚'.encode('utf-8')).hexdigest()[:12]}.json"
    (drafts_dir / draft_name).write_text(
        json.dumps({"coser_handle": "draft_coser", "extra_hashtags": ["#draft"]}),
        encoding="utf-8",
    )

    cal_path = tmp_path / "events_calendar.yaml"
    cal_path.write_text(
        yaml.safe_dump({"events": {"CWT74": {"days": {1: "2026-12-12"}}}}),
        encoding="utf-8",
    )

    report = discover_inbox_batches(
        inbox, db_path=db_path, drafts_dir=drafts_dir, calendar_path=cal_path
    )
    batch = report.batches[0]
    assert batch.already_posted is True
    assert batch.merged_fields["coser_handle"] == "draft_coser"
    assert batch.merged_fields["extra_hashtags"] == ["#draft"]
    assert batch.merged_fields["event_code"] == "CWT74"
    assert batch.merged_fields["day_num"] == 1
    assert batch.required_prompts == []


def test_nfr01_scan_200_images_under_3000ms(tmp_path: Path) -> None:
    """NFR-01: Scanning 200 images across 20 batches completes within 3000ms."""
    inbox = tmp_path / "media_inbox"
    for b in range(20):
        batch_dir = inbox / f"coser_{b:02d}"
        for i in range(10):
            _make_jpeg(
                batch_dir / f"img_{i:02d}.jpg",
                size=(100, 150) if i % 2 == 0 else (150, 100),
                datetime_original="2026:12:12 10:00:00",
                with_gps=True,
            )

    start = time.perf_counter()
    report = discover_inbox_batches(inbox)
    elapsed_ms = (time.perf_counter() - start) * 1000.0

    assert len(report.batches) == 20
    assert sum(len(b.media_paths) for b in report.batches) == 200
    assert elapsed_ms <= 3000.0, f"Inbox scan took {elapsed_ms:.1f}ms (> 3000ms)"


def test_scanner_defensive_paths_symlinks_calendar_db_draft_and_permissions(
    tmp_path: Path,
) -> None:
    """Cover symlink escape, malformed calendar/db/draft, string day keys, and mid-hash errors."""
    inbox = tmp_path / "media_inbox"
    inbox.mkdir()
    outside = tmp_path / "outside.jpg"
    _make_jpeg(outside)

    # Root symlink escaping inbox is ignored
    (inbox / "escape_root.jpg").symlink_to(outside)

    # Subdir containing escaping symlink + valid image
    sub = inbox / "sym_batch"
    _make_jpeg(sub / "ok.jpg", datetime_original="2026:12:12 09:00:00")
    (sub / "escape.jpg").symlink_to(outside)

    # Calendar with string day key "Day2" + non-matching / malformed entries
    cal_str = tmp_path / "cal_str.yaml"
    cal_str.write_text(
        yaml.safe_dump(
            {
                "events": {
                    "BAD": "not-a-dict",
                    "BAD2": {"days": "not-a-dict"},
                    "FF47": {"days": {"Day2": "2026-12-12"}},
                }
            }
        ),
        encoding="utf-8",
    )
    # Corrupted SQLite db & invalid JSON draft degrade gracefully
    bad_db = tmp_path / "bad.db"
    bad_db.write_bytes(b"not-a-sqlite-db")
    bad_drafts = tmp_path / "bad_drafts"
    bad_drafts.mkdir()
    (bad_drafts / "sym_batch.json").write_text("{broken", encoding="utf-8")

    report = discover_inbox_batches(
        inbox,
        db_path=bad_db,
        drafts_dir=bad_drafts,
        calendar_path=cal_str,
    )
    sym_batch = report.batches[0]
    assert sym_batch.is_blocked is True
    assert any(e["code"] == "MEDIA_PATH_ESCAPE" for e in sym_batch.errors)
    assert sym_batch.already_posted is False
    assert sym_batch.merged_fields["event_code"] == "FF47"
    assert sym_batch.merged_fields["day_num"] == 2

    # Missing calendar / bad YAML calendar / non-dict calendar
    assert (
        discover_inbox_batches(inbox, calendar_path=tmp_path / "nope.yaml")
        .batches[0]
        .merged_fields.get("event_code")
        is None
    )
    bad_cal = tmp_path / "bad_cal.yaml"
    bad_cal.write_text("events: [broken", encoding="utf-8")
    discover_inbox_batches(inbox, calendar_path=bad_cal)
    list_cal = tmp_path / "list_cal.yaml"
    list_cal.write_text("- a\n", encoding="utf-8")
    discover_inbox_batches(inbox, calendar_path=list_cal)

    # Bad subdir meta with no images & no grandchildren still reports blocked batch
    meta_only = inbox / "meta_only"
    meta_only.mkdir()
    (meta_only / "batch_meta.yaml").write_text("unknown_x: 1\n", encoding="utf-8")
    report2 = discover_inbox_batches(inbox)
    by_id2 = {b.batch_id: b for b in report2.batches}
    assert by_id2["meta_only"].is_blocked is True

    # Mid-hash FileNotFoundError and PermissionError
    clean_inbox = tmp_path / "clean_inbox"
    _make_jpeg(clean_inbox / "b1" / "01.jpg")
    _make_jpeg(clean_inbox / "b2" / "01.jpg")
    with patch("darui.core.inbox_scanner._sha256_file", side_effect=FileNotFoundError):
        r_miss = discover_inbox_batches(clean_inbox)
        assert all(
            any(e["code"] == "SCAN_MEDIA_MISSING" for e in b.errors)
            for b in r_miss.batches
        )
    with patch("darui.core.inbox_scanner._sha256_file", side_effect=PermissionError):
        r_perm = discover_inbox_batches(clean_inbox)
        assert all(
            any(e["code"] == "MEDIA_PERMISSION_DENIED" for e in b.errors)
            for b in r_perm.batches
        )

    # Permission denied during EXIF read
    with patch(
        "darui.core.inbox_scanner.inspect_image_exif",
        return_value={"exif_status": "permission_denied"},
    ):
        r_exif_perm = discover_inbox_batches(clean_inbox)
        assert all(
            any(e["code"] == "MEDIA_PERMISSION_DENIED" for e in b.errors)
            for b in r_exif_perm.batches
        )

    # Subdir iterdir raises PermissionError / FileNotFoundError
    orig_iterdir = Path.iterdir

    def _fail_subdir_iterdir(self: Path) -> Any:
        if self.name == "b1":
            raise PermissionError("locked")
        if self.name == "b2":
            raise FileNotFoundError("gone")
        return orig_iterdir(self)

    with patch.object(Path, "iterdir", _fail_subdir_iterdir):
        r_dir_err = discover_inbox_batches(clean_inbox)
        by_dir_err = {b.batch_id: b for b in r_dir_err.batches}
        assert any(e["code"] == "MEDIA_PERMISSION_DENIED" for e in by_dir_err["b1"].errors)
        assert any(e["code"] == "SCAN_MEDIA_MISSING" for e in by_dir_err["b2"].errors)

    # Depth-5 directory with escaping symlink is ignored safely (v0.6.1 MAX_SCAN_DEPTH=4)
    d5_inbox = tmp_path / "d5_inbox"
    d5_dir = d5_inbox / "a" / "b" / "c" / "d" / "e"
    d5_dir.mkdir(parents=True)
    (d5_dir / "esc.jpg").symlink_to(outside)
    (d5_dir / ".hidden.jpg").write_bytes(b"h")
    _make_jpeg(d5_inbox / "a" / "b" / "c" / "d" / "valid.jpg")
    r_d5 = discover_inbox_batches(d5_inbox)
    assert r_d5.depth_exceeded_ignored == []


def test_v061_four_level_hierarchy_meta_inheritance_and_depth5_ignored(tmp_path: Path) -> None:
    """v0.6.1: Support up to 4 levels with L1<L2<L3<L4 meta merge, hints, drafts, and depth>=5 ignored."""
    assert MAX_SCAN_DEPTH == 4
    inbox = tmp_path / "media_inbox"
    drafts_dir = tmp_path / "drafts"
    drafts_dir.mkdir()

    l1 = inbox / "2026"
    l2 = l1 / "CWT74"
    l3 = l2 / "Day1"
    l4 = l3 / "乙醚"
    _make_jpeg(l4 / "01.jpg", datetime_original=None)
    _make_jpeg(l3 / "overview.jpg", datetime_original=None)

    # Empty leaf at depth 4
    (l2 / "Day2" / "EmptyCoser").mkdir(parents=True)

    # Depth 5 overflow ignored
    overflow_img = _make_jpeg(l4 / "raw_overflow" / "extra.jpg", datetime_original=None)

    # Meta inheritance L1 < L2 < L3 < L4 (including list override and explicit None)
    (l1 / "batch_meta.yaml").write_text(
        yaml.safe_dump(
            {"year": 2026, "collaborator": "from_l1", "extra_hashtags": ["#L1"]},
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    (l2 / "batch_meta.yaml").write_text(
        yaml.safe_dump(
            {"month_abbr": "Dec.", "collaborator": "from_l2", "extra_hashtags": ["#L2"]},
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    (l3 / "batch_meta.yaml").write_text(
        yaml.safe_dump(
            {"day": 12, "collaborator": None, "extra_hashtags": ["#L3"]},
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    (l4 / "batch_meta.yaml").write_text(
        yaml.safe_dump(
            {"coser_handle": "yite_cos", "extra_hashtags": ["#L4"]},
            allow_unicode=True,
        ),
        encoding="utf-8",
    )

    # Saved draft works seamlessly with 4-level batch_id containing '/'
    target_id = "2026/CWT74/Day1/乙醚"
    draft_path_for_batch(drafts_dir, target_id).write_text(
        json.dumps({"aspect_ratio": "4:5"}, ensure_ascii=False),
        encoding="utf-8",
    )

    report = discover_inbox_batches(inbox, drafts_dir=drafts_dir)
    by_id = {b.batch_id: b for b in report.batches}

    assert set(by_id.keys()) == {"2026/CWT74/Day1", target_id}
    assert report.depth_exceeded_ignored == [overflow_img.resolve()]
    assert report.empty_batches == ["2026/CWT74/Day2/EmptyCoser"]

    b4 = by_id[target_id]
    assert b4.is_blocked is False
    assert b4.query_tokens == ["乙醚"]
    assert b4.merged_fields["year"] == 2026
    assert b4.merged_fields["month_abbr"] == "Dec."
    assert b4.merged_fields["day"] == 12
    assert b4.merged_fields["event_code"] == "CWT74"
    assert b4.merged_fields["day_num"] == 1
    assert b4.merged_fields["coser_handle"] == "yite_cos"
    assert b4.merged_fields["collaborator"] is None
    assert b4.merged_fields["extra_hashtags"] == ["#L4"]
    assert b4.merged_fields["aspect_ratio"] == "4:5"
    assert b4.required_prompts == []

    # Invalid parent meta at L2 propagates blocking error down to L4 batch
    (l2 / "batch_meta.yaml").write_text("bad_unknown: 123\n", encoding="utf-8")
    blocked_report = discover_inbox_batches(inbox)
    blocked_by_id = {b.batch_id: b for b in blocked_report.batches}
    assert blocked_by_id[target_id].is_blocked is True
    assert any(e["code"] == "UNKNOWN_META_KEY" for e in blocked_by_id[target_id].errors)

    # Pure-digit single-level folder keeps its token
    digit_inbox = tmp_path / "digit_inbox"
    _make_jpeg(digit_inbox / "007" / "shot.jpg", datetime_original=None)
    assert discover_inbox_batches(digit_inbox).batches[0].query_tokens == ["007"]

    # Invalid max_depth rejected cleanly
    with pytest.raises(DaruiError) as exc_depth:
        discover_inbox_batches(inbox, max_depth=0)
    assert exc_depth.value.code == "INVALID_SCAN_DEPTH"
