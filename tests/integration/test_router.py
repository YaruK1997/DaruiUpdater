"""Integration tests for CDP adapter and Hybrid Execution Router (AC-26, AC-28, EC-37..39, EC-42)."""

from __future__ import annotations

import datetime as dt
import json
from collections.abc import Sequence
from pathlib import Path
from typing import Any

import httpx
import pytest
from PIL import Image

from darui.core.schemas import DaruiError, ExecutionOptions, PostPayload, UserTag
from darui.execution.cdp_adapter import (
    CdpPublishResult,
    InstagramCdpAdapter,
    load_selector_map,
)
from darui.execution.ig_graph_client import IgGraphClient
from darui.execution.router import (
    compute_staggered_schedule,
    confirm_job,
    execute_job,
    stage_job,
)
from darui.storage.db import connect_db, format_utc, init_db
from darui.storage.history import list_publish_history, record_publish
from darui.storage.temp_storage import (
    LocalMockStorage,
    StorageHealth,
    TempUploadResult,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
SELECTORS_PATH = REPO_ROOT / "config" / "ig_selectors.yaml"
TEMPLATES_DIR = REPO_ROOT / "templates"
BASE_NOW = dt.datetime(2026, 12, 25, 10, 0, 0, tzinfo=dt.timezone.utc)
FAKE_TOKEN = "IGQVJ_ROUTER_TEST_TOKEN_SECRET"
IG_USER_ID = "17841400000000001"
FAKE_FP = "a" * 64


def _make_images(folder: Path, count: int = 3, *, size: tuple[int, int] = (200, 250)) -> list[Path]:
    folder.mkdir(parents=True, exist_ok=True)
    paths: list[Path] = []
    for idx in range(count):
        path = folder / f"photo_{idx:02d}.jpg"
        img = Image.new("RGB", size, (40 + idx * 40, 80, 160))
        img.save(path, format="JPEG", quality=85)
        paths.append(path)
    return paths


def _make_payload(
    media_paths: Sequence[Path],
    *,
    schedule_mode: str = "local_queue",
    schedule_at: str | None = None,
    schedule_start: str | None = None,
    schedule_interval_hours: float | None = None,
    collaborator: str | None = "yaru_tsukumo",
    photo_tag_handles: list[str] | None = None,
    photo_tag_scope: str = "first",
    user_tags: list[UserTag] | None = None,
    mention_mode: str = "typeahead",
    mentions: list[str] | None = None,
) -> PostPayload:
    return PostPayload(
        template_id="ig_cosplay_event_v1",
        coser_handle="demo_coser",
        collaborator=collaborator,
        photo_tag_handles=photo_tag_handles if photo_tag_handles is not None else [],
        photo_tag_scope=photo_tag_scope,  # type: ignore[arg-type]
        year=2026,
        month_abbr="Dec.",
        day=25,
        event_code="FF44",
        day_num=1,
        work_name="TestWork",
        character_name="TestChar",
        extra_hashtags=["#TestEvent"],
        mentions=mentions if mentions is not None else [],
        mention_mode=mention_mode,  # type: ignore[arg-type]
        media_paths=list(media_paths),
        aspect_ratio="4:5",
        user_tags=user_tags if user_tags is not None else [],
        schedule_mode=schedule_mode,  # type: ignore[arg-type]
        schedule_at=schedule_at,
        schedule_start=schedule_start,
        schedule_interval_hours=schedule_interval_hours,
    )


class FakePublishableStorage:
    """In-memory publishable ``TempMediaStorage`` tracking uploads and deletes."""

    backend = "fake_r2"

    def __init__(
        self,
        *,
        fail_upload_on: int | None = None,
        fail_delete: bool = False,
        publishable: bool = True,
    ) -> None:
        self.uploads: dict[str, bytes] = {}
        self.upload_calls: list[str] = []
        self.delete_calls: list[str] = []
        self._fail_upload_on = fail_upload_on
        self._fail_delete = fail_delete
        self._publishable = publishable

    async def upload(self, local_path: Path, object_key: str) -> TempUploadResult:
        self.upload_calls.append(object_key)
        if self._fail_upload_on is not None and len(self.upload_calls) == self._fail_upload_on:
            raise RuntimeError("simulated temp upload failure")
        self.uploads[object_key] = local_path.read_bytes()
        return TempUploadResult(
            object_key=object_key,
            public_url=f"https://www.instagram.com/mock-cdn/{object_key}",
            storage_backend=self.backend,
            cleanup_status="pending",
        )

    async def delete(self, object_key: str) -> None:
        self.delete_calls.append(object_key)
        if self._fail_delete:
            raise RuntimeError("simulated delete failure")
        self.uploads.pop(object_key, None)

    async def health_check(self) -> StorageHealth:
        return StorageHealth(
            backend=self.backend,
            ok=True,
            publishable=self._publishable,
            detail="fake storage",
        )


class StubCdpAdapter:
    """Minimal injectable adapter stub for router tests."""

    def __init__(
        self,
        publish_result: CdpPublishResult | None = None,
        schedule_result: CdpPublishResult | None = None,
    ) -> None:
        self.publish_calls: list[dict[str, Any]] = []
        self.schedule_calls: list[dict[str, Any]] = []
        self._publish_result = publish_result or CdpPublishResult(
            status="PUBLISHED",
            track_used="cdp_fallback",
            ig_media_id=None,
            ig_permalink=None,
        )
        self._schedule_result = schedule_result or CdpPublishResult(
            status="SCHEDULED_ON_IG",
            track_used="ig_native",
            ig_media_id=None,
            ig_permalink=None,
        )

    async def publish_post(self, **kwargs: Any) -> CdpPublishResult:
        self.publish_calls.append(kwargs)
        return self._publish_result

    async def schedule_native_post(self, **kwargs: Any) -> CdpPublishResult:
        self.schedule_calls.append(kwargs)
        return self._schedule_result


class FakeLocator:
    def __init__(
        self,
        page: FakePage,
        selector: str,
        items: list[dict[str, Any]] | None = None,
    ) -> None:
        self._page = page
        self._selector = selector
        self._items = items if items is not None else []

    @property
    def first(self) -> FakeLocator:
        return FakeLocator(self._page, self._selector, self._items[:1])

    def nth(self, idx: int) -> FakeLocator:
        return FakeLocator(self._page, self._selector, [self._items[idx]])

    async def count(self) -> int:
        return len(self._items)

    async def is_visible(self) -> bool:
        return bool(self._items and self._items[0].get("visible", True))

    async def click(self) -> None:
        self._page.clicks.append(self._selector)
        cb = self._items[0].get("on_click") if self._items else None
        if callable(cb):
            cb()

    async def fill(self, value: str) -> None:
        self._page.fills.append((self._selector, value))

    async def set_input_files(self, files: list[str]) -> None:
        self._page.uploaded_files.extend(files)

    async def inner_text(self) -> str:
        return str(self._items[0].get("text", "")) if self._items else ""


class FakeKeyboard:
    def __init__(self, page: FakePage) -> None:
        self._page = page

    async def insert_text(self, text: str) -> None:
        self._page.typed.append(text)

    async def press(self, key: str) -> None:
        self._page.keys.append(key)


class FakePage:
    def __init__(
        self,
        *,
        url: str = "https://www.instagram.com/",
        elements: dict[str, list[dict[str, Any]]] | None = None,
    ) -> None:
        self.url = url
        self.elements: dict[str, list[dict[str, Any]]] = elements or {}
        self.clicks: list[str] = []
        self.fills: list[tuple[str, str]] = []
        self.typed: list[str] = []
        self.keys: list[str] = []
        self.uploaded_files: list[str] = []
        self.screenshots: list[str] = []
        self.gotos: list[str] = []
        self.closed = False
        self.keyboard = FakeKeyboard(self)

    def locator(self, selector: str) -> FakeLocator:
        return FakeLocator(self, selector, self.elements.get(selector, []))

    async def goto(self, url: str, **_kwargs: Any) -> None:
        self.gotos.append(url)
        self.url = url

    async def screenshot(self, *, path: str) -> None:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(b"fake-png-bytes")
        self.screenshots.append(path)

    async def close(self) -> None:
        self.closed = True


def _build_happy_elements(
    selectors: dict[str, list[str]],
    *,
    include_schedule: bool = False,
    options: list[str] | None = None,
) -> dict[str, list[dict[str, Any]]]:
    els: dict[str, list[dict[str, Any]]] = {
        selectors["create_button"][0]: [{"visible": True}],
        selectors["post_submenu"][0]: [{"visible": True}],
        selectors["file_input"][0]: [{"visible": False}],
        selectors["next_button"][0]: [{"visible": True}],
        selectors["tag_people_button"][0]: [{"visible": True}],
        selectors["tag_input"][0]: [{"visible": True}],
        selectors["caption_input"][0]: [{"visible": True}],
        selectors["collaborator_button"][0]: [{"visible": True}],
        selectors["collaborator_input"][0]: [{"visible": True}],
        selectors["collaborator_done_button"][0]: [{"visible": True}],
        selectors["share_button"][0]: [{"visible": True}],
        selectors["publish_success_toast"][0]: [{"visible": True}],
    }
    if options is not None:
        els[selectors["mention_options"][0]] = [{"visible": True, "text": txt} for txt in options]
    if include_schedule:
        els[selectors["advanced_settings"][0]] = [{"visible": True}]
        els[selectors["schedule_toggle"][0]] = [{"visible": True}]
        els[selectors["schedule_datetime"][0]] = [{"visible": True}]
        els[selectors["schedule_datetime"][1]] = [{"visible": True}]
        els[selectors["schedule_button"][0]] = [{"visible": True}]
        els[selectors["schedule_success_toast"][0]] = [{"visible": True}]
    return els


def _read_job(db_path: Path, job_id: str) -> dict[str, Any]:
    conn = connect_db(db_path)
    try:
        row = conn.execute("SELECT * FROM schedule_jobs WHERE job_id = ?", (job_id,)).fetchone()
        assert row is not None
        return dict(row)
    finally:
        conn.close()


def _read_staging_logs(db_path: Path, job_id: str) -> list[dict[str, Any]]:
    conn = connect_db(db_path)
    try:
        rows = conn.execute(
            "SELECT * FROM media_staging_log WHERE job_id = ? ORDER BY id ASC",
            (job_id,),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def _make_graph_transport(
    requests_log: list[dict[str, Any]],
    *,
    poll_responses: dict[str, list[dict[str, Any]]] | None = None,
    fail_status: int | None = None,
    fail_json: dict[str, Any] | None = None,
) -> httpx.MockTransport:
    counters: dict[str, int] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        requests_log.append(
            {
                "method": request.method,
                "url": str(request.url),
                "authorization": request.headers.get("authorization"),
                "content_type": request.headers.get("content-type"),
                "body": body,
            }
        )
        if fail_status is not None:
            return httpx.Response(fail_status, json=fail_json or {"error": {"message": "boom"}})

        path = request.url.path
        if request.method == "POST" and path.endswith(f"/{IG_USER_ID}/media"):
            assert body is not None
            if body.get("media_type") == "CAROUSEL":
                return httpx.Response(200, json={"id": "parent_1"})
            idx = counters.get("child", 0) + 1
            counters["child"] = idx
            return httpx.Response(200, json={"id": f"child_{idx}"})
        if request.method == "GET" and "fields=status_code" in str(request.url):
            cid = path.rsplit("/", 1)[-1]
            seq = (poll_responses or {}).get(cid)
            if seq:
                attempt = counters.get(f"poll_{cid}", 0)
                counters[f"poll_{cid}"] = attempt + 1
                return httpx.Response(200, json=seq[min(attempt, len(seq) - 1)])
            return httpx.Response(200, json={"status_code": "FINISHED"})
        if request.method == "POST" and path.endswith(f"/{IG_USER_ID}/media_publish"):
            return httpx.Response(200, json={"id": "media_999"})
        if request.method == "GET" and path.endswith("/media_999"):
            return httpx.Response(
                200,
                json={"id": "media_999", "permalink": "https://www.instagram.com/p/DEMO999/"},
            )
        return httpx.Response(404, json={"error": {"message": "unexpected"}})

    return httpx.MockTransport(handler)


# ---------------------------------------------------------------------------
# AC-26: Official carousel end-to-end via Hybrid Execution Router
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac26_carousel_official_api_end_to_end_and_repost_seq(tmp_path: Path) -> None:
    """AC-26: 3-photo carousel with first-only user_tags, collaborator, staging cleanup, and repost_seq."""
    db_path = init_db(tmp_path / "darui.db", now=BASE_NOW)
    runtime_root = tmp_path / ".runtime"
    images = _make_images(tmp_path / "inbox" / "batch_01", count=3)
    payload = _make_payload(
        images,
        photo_tag_handles=["demo_coser"],
        photo_tag_scope="first",
        collaborator="yaru_tsukumo",
    )
    options = ExecutionOptions(execution_mode="official_api", dry_run=False)

    staged = stage_job(
        payload,
        options,
        db_path=db_path,
        fingerprint_sha256=FAKE_FP,
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )
    assert _read_job(db_path, staged.job_id)["status"] == "PENDING_APPROVAL"

    confirm_res = await confirm_job(
        staged.job_id,
        staged.confirm_token,
        db_path=db_path,
        runtime_root=runtime_root,
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )
    assert confirm_res.status == "SCHEDULED"
    assert confirm_res.track_used is None

    requests_log: list[dict[str, Any]] = []
    client = IgGraphClient(
        FAKE_TOKEN,
        IG_USER_ID,
        poll_interval_sec=0.0,
        retry_delays=(0.0, 0.0),
        transport=_make_graph_transport(
            requests_log,
            poll_responses={
                "child_1": [{"status_code": "IN_PROGRESS"}, {"status_code": "FINISHED"}]
            },
        ),
    )
    storage = FakePublishableStorage()

    pub_res = await execute_job(
        staged.job_id,
        db_path=db_path,
        storage=storage,
        graph_client=client,
        runtime_root=runtime_root,
        inbox_root=tmp_path / "inbox",
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )
    assert pub_res.status == "PUBLISHED"
    assert pub_res.track_used == "official_api"
    assert pub_res.ig_media_id == "media_999"
    assert pub_res.ig_permalink == "https://www.instagram.com/p/DEMO999/"

    # Verify HTTP headers and JSON bodies per FR-07 #4 / AC-26.
    for req in requests_log:
        assert req["authorization"] == f"Bearer {FAKE_TOKEN}"
        if req["method"] == "POST":
            assert req["content_type"] == "application/json"

    media_posts = [r["body"] for r in requests_log if r["method"] == "POST" and r["url"].endswith("/media")]
    assert len(media_posts) == 4
    assert media_posts[0]["user_tags"] == [{"username": "demo_coser", "x": 0.5, "y": 0.5}]
    assert "user_tags" not in media_posts[1]
    assert "user_tags" not in media_posts[2]
    parent = media_posts[3]
    assert parent["media_type"] == "CAROUSEL"
    assert parent["children"] == ["child_1", "child_2", "child_3"]
    assert parent["collaborators"] == ["yaru_tsukumo"]
    assert "user_tags" not in parent

    # Cleanup guarantees: storage.delete called 3 times, logs marked deleted, prepared dir removed.
    assert len(storage.delete_calls) == 3
    assert storage.uploads == {}
    logs = _read_staging_logs(db_path, staged.job_id)
    assert len(logs) == 3
    assert all(row["deleted_at_utc"] is not None for row in logs)
    assert not (runtime_root / "prepared" / staged.job_id).exists()

    history = list_publish_history(db_path, fingerprint_sha256=FAKE_FP)
    assert len(history) == 1
    assert history[0].repost_seq == 1

    # Duplicate blocked without force_redraft.
    with pytest.raises(DaruiError) as exc_info:
        stage_job(
            payload,
            options,
            db_path=db_path,
            fingerprint_sha256=FAKE_FP,
            templates_dir=TEMPLATES_DIR,
            now=BASE_NOW,
        )
    assert exc_info.value.code == "ALREADY_POSTED"

    # force_redraft=True increments repost_seq to 2.
    staged2 = stage_job(
        payload,
        ExecutionOptions(execution_mode="official_api", force_redraft=True),
        db_path=db_path,
        fingerprint_sha256=FAKE_FP,
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )
    requests_log.clear()
    storage2 = FakePublishableStorage()
    pub_res2 = await execute_job(
        staged2.job_id,
        db_path=db_path,
        storage=storage2,
        graph_client=client,
        runtime_root=runtime_root,
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )
    assert pub_res2.status == "PUBLISHED"
    history2 = list_publish_history(db_path, fingerprint_sha256=FAKE_FP)
    assert [h.repost_seq for h in history2] == [2, 1]


# ---------------------------------------------------------------------------
# AC-28, EC-37, EC-38: Tag limits, invalid coords, mock storage block
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac28_ec38_mock_storage_blocked_never_falls_back_to_cdp(tmp_path: Path) -> None:
    """AC-28 / EC-38: LocalMockStorage and non-publishable storage reject non-dry-run with no CDP fallback."""
    db_path = init_db(tmp_path / "darui.db", now=BASE_NOW)
    runtime_root = tmp_path / ".runtime"
    images = _make_images(tmp_path / "inbox" / "b1", count=1)
    payload = _make_payload(images)
    staged = stage_job(
        payload,
        ExecutionOptions(execution_mode="official_api", dry_run=False),
        db_path=db_path,
        fingerprint_sha256=FAKE_FP,
        allow_cdp_fallback=True,
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )
    cdp_stub = StubCdpAdapter()
    mock_storage = LocalMockStorage(runtime_root)

    with pytest.raises(DaruiError) as exc_info:
        await execute_job(
            staged.job_id,
            db_path=db_path,
            storage=mock_storage,
            cdp_adapter=cdp_stub,  # type: ignore[arg-type]
            allow_cdp_fallback=True,
            runtime_root=runtime_root,
            templates_dir=TEMPLATES_DIR,
            now=BASE_NOW,
        )
    assert exc_info.value.code == "MOCK_STORAGE_NOT_PUBLISHABLE"
    assert cdp_stub.publish_calls == []
    assert _read_job(db_path, staged.job_id)["status"] == "FAILED"
    assert _read_job(db_path, staged.job_id)["last_error_code"] == "MOCK_STORAGE_NOT_PUBLISHABLE"

    # Also test custom non-publishable backend reporting publishable=False.
    non_pub = FakePublishableStorage(publishable=False)
    with pytest.raises(DaruiError) as exc_info2:
        await execute_job(
            staged.job_id,
            db_path=db_path,
            storage=non_pub,
            cdp_adapter=cdp_stub,  # type: ignore[arg-type]
            allow_cdp_fallback=True,
            runtime_root=runtime_root,
            templates_dir=TEMPLATES_DIR,
            now=BASE_NOW,
        )
    assert exc_info2.value.code == "MOCK_STORAGE_NOT_PUBLISHABLE"
    assert cdp_stub.publish_calls == []


def test_ec37_user_tag_limit_exceeded_at_stage(tmp_path: Path) -> None:
    """EC-37: Merged explicit user_tags + photo_tag_handles > 20 raises USER_TAG_LIMIT_EXCEEDED."""
    db_path = init_db(tmp_path / "darui.db", now=BASE_NOW)
    images = _make_images(tmp_path / "inbox" / "b_tags", count=1)
    payload = _make_payload(
        images,
        user_tags=[UserTag(username="explicit_one", x=0.2, y=0.3)],
        photo_tag_handles=[f"tag_{i}" for i in range(20)],
    )
    with pytest.raises(DaruiError) as exc_info:
        stage_job(
            payload,
            ExecutionOptions(),
            db_path=db_path,
            fingerprint_sha256=FAKE_FP,
            templates_dir=TEMPLATES_DIR,
            now=BASE_NOW,
        )
    assert exc_info.value.code == "USER_TAG_LIMIT_EXCEEDED"


def test_ec38_invalid_tag_coord_rejected() -> None:
    """EC-38: Out-of-range user_tag coordinates rejected by strict schema."""
    with pytest.raises(DaruiError):
        UserTag(username="demo_coser", x=1.5, y=0.5)


# ---------------------------------------------------------------------------
# Schedule mode × execution mode matrix & staggered scheduling
# ---------------------------------------------------------------------------


def test_stage_matrix_and_staggered_schedule(tmp_path: Path) -> None:
    """Verify FR-07 schedule_mode × execution_mode matrix, ig_native normalization, and staggered helper."""
    db_path = init_db(tmp_path / "darui.db", now=BASE_NOW)
    images = _make_images(tmp_path / "inbox" / "b_matrix", count=1)

    # 1. local_queue + ig_native -> INCOMPATIBLE_EXECUTION_MODE
    with pytest.raises(DaruiError) as e1:
        stage_job(
            _make_payload(images, schedule_mode="local_queue"),
            ExecutionOptions(execution_mode="ig_native"),
            db_path=db_path,
            fingerprint_sha256=FAKE_FP,
            templates_dir=TEMPLATES_DIR,
            now=BASE_NOW,
        )
    assert e1.value.code == "INCOMPATIBLE_EXECUTION_MODE"

    # 2. local_queue + cdp_fallback disabled -> CDP_FALLBACK_DISABLED
    with pytest.raises(DaruiError) as e2:
        stage_job(
            _make_payload(images, schedule_mode="local_queue"),
            ExecutionOptions(execution_mode="cdp_fallback"),
            db_path=db_path,
            fingerprint_sha256=FAKE_FP,
            allow_cdp_fallback=False,
            templates_dir=TEMPLATES_DIR,
            now=BASE_NOW,
        )
    assert e2.value.code == "CDP_FALLBACK_DISABLED"

    # 3. local_queue + cdp_fallback enabled -> allowed
    s_cdp = stage_job(
        _make_payload(
            images,
            schedule_mode="local_queue",
            schedule_at=format_utc(BASE_NOW + dt.timedelta(hours=2)),
        ),
        ExecutionOptions(execution_mode="cdp_fallback"),
        db_path=db_path,
        fingerprint_sha256=FAKE_FP,
        allow_cdp_fallback=True,
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )
    assert _read_job(db_path, s_cdp.job_id)["status"] == "PENDING_APPROVAL"

    # 4. local_queue past schedule_at -> SCHEDULE_TIME_IN_PAST
    with pytest.raises(DaruiError) as e_past:
        stage_job(
            _make_payload(
                images,
                schedule_mode="local_queue",
                schedule_at=format_utc(BASE_NOW - dt.timedelta(minutes=1)),
            ),
            ExecutionOptions(),
            db_path=db_path,
            fingerprint_sha256=FAKE_FP,
            templates_dir=TEMPLATES_DIR,
            now=BASE_NOW,
        )
    assert e_past.value.code == "SCHEDULE_TIME_IN_PAST"

    # 5. ig_native + cdp_fallback -> INCOMPATIBLE_EXECUTION_MODE
    with pytest.raises(DaruiError) as e3:
        stage_job(
            _make_payload(
                images,
                schedule_mode="ig_native",
                schedule_at=format_utc(BASE_NOW + dt.timedelta(hours=1)),
            ),
            ExecutionOptions(execution_mode="cdp_fallback"),
            db_path=db_path,
            fingerprint_sha256=FAKE_FP,
            templates_dir=TEMPLATES_DIR,
            now=BASE_NOW,
        )
    assert e3.value.code == "INCOMPATIBLE_EXECUTION_MODE"

    # 6. ig_native without schedule_at -> SCHEDULE_TIME_REQUIRED
    with pytest.raises(DaruiError) as e4:
        stage_job(
            _make_payload(images, schedule_mode="ig_native", schedule_at=None),
            ExecutionOptions(execution_mode="official_api"),
            db_path=db_path,
            fingerprint_sha256=FAKE_FP,
            templates_dir=TEMPLATES_DIR,
            now=BASE_NOW,
        )
    assert e4.value.code == "SCHEDULE_TIME_REQUIRED"

    # 7. ig_native out of range (+10m and +76d) -> IG_NATIVE_SCHEDULE_OUT_OF_RANGE
    for delta in (dt.timedelta(minutes=10), dt.timedelta(days=76)):
        with pytest.raises(DaruiError) as e_rng:
            stage_job(
                _make_payload(
                    images,
                    schedule_mode="ig_native",
                    schedule_at=format_utc(BASE_NOW + delta),
                ),
                ExecutionOptions(execution_mode="official_api"),
                db_path=db_path,
                fingerprint_sha256=FAKE_FP,
                templates_dir=TEMPLATES_DIR,
                now=BASE_NOW,
            )
        assert e_rng.value.code == "IG_NATIVE_SCHEDULE_OUT_OF_RANGE"

    # 8. ig_native + default official_api normalizes to ig_native before hashing
    s_native = stage_job(
        _make_payload(
            images,
            schedule_mode="ig_native",
            schedule_at=format_utc(BASE_NOW + dt.timedelta(hours=2)),
        ),
        ExecutionOptions(execution_mode="official_api"),
        db_path=db_path,
        fingerprint_sha256=FAKE_FP,
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )
    saved_opts = json.loads(_read_job(db_path, s_native.job_id)["execution_options_json"])
    assert saved_opts["execution_mode"] == "ig_native"

    # 9. Unexpanded schedule_start + schedule_interval_hours rejected
    with pytest.raises(DaruiError) as e_unexp:
        stage_job(
            _make_payload(
                images,
                schedule_start=format_utc(BASE_NOW + dt.timedelta(hours=2)),
                schedule_interval_hours=4.0,
            ),
            ExecutionOptions(),
            db_path=db_path,
            fingerprint_sha256=FAKE_FP,
            templates_dir=TEMPLATES_DIR,
            now=BASE_NOW,
        )
    assert e_unexp.value.code == "UNEXPANDED_SCHEDULE_RANGE"

    # 10. compute_staggered_schedule ascending & ig_native bounds
    staggered = compute_staggered_schedule(
        ["b_02", "b_01"],
        BASE_NOW + dt.timedelta(hours=1),
        6.0,
        schedule_mode="ig_native",
        now=BASE_NOW,
    )
    assert staggered == {
        "b_01": format_utc(BASE_NOW + dt.timedelta(hours=1)),
        "b_02": format_utc(BASE_NOW + dt.timedelta(hours=7)),
    }
    with pytest.raises(DaruiError) as e_bad_int:
        compute_staggered_schedule(["b_01"], BASE_NOW, 0)
    assert e_bad_int.value.code == "INVALID_INTERVAL"
    with pytest.raises(DaruiError) as e_stagger_oob:
        compute_staggered_schedule(
            ["b_01", "b_02"],
            BASE_NOW + dt.timedelta(days=74, hours=20),
            12.0,
            schedule_mode="ig_native",
            now=BASE_NOW,
        )
    assert e_stagger_oob.value.code == "IG_NATIVE_SCHEDULE_OUT_OF_RANGE"


# ---------------------------------------------------------------------------
# dry_run, ig_native confirm, cdp_fallback direct, missing media
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_dry_run_skips_history_and_cleans_up(tmp_path: Path) -> None:
    """dry_run=True runs prep + upload/cleanup + request validation, sets DRY_RUN_DONE, skips publish_history."""
    db_path = init_db(tmp_path / "darui.db", now=BASE_NOW)
    runtime_root = tmp_path / ".runtime"
    images = _make_images(tmp_path / "inbox" / "b_dry", count=2)
    payload = _make_payload(images, photo_tag_handles=["demo_coser"])
    staged = stage_job(
        payload,
        ExecutionOptions(dry_run=True),
        db_path=db_path,
        fingerprint_sha256=FAKE_FP,
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )
    res = await confirm_job(
        staged.job_id,
        staged.confirm_token,
        db_path=db_path,
        runtime_root=runtime_root,
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )
    assert res.status == "DRY_RUN_DONE"
    assert res.track_used == "dry_run"
    assert list_publish_history(db_path) == []
    logs = _read_staging_logs(db_path, staged.job_id)
    assert len(logs) == 2
    assert all(row["deleted_at_utc"] is not None for row in logs)
    assert not (runtime_root / "prepared" / staged.job_id).exists()
    assert not (runtime_root / "mock_storage" / staged.job_id).exists()


@pytest.mark.asyncio
async def test_dry_run_single_photo_request_validation(tmp_path: Path) -> None:
    """Single-photo dry_run validates single body with collaborator and user_tags."""
    db_path = init_db(tmp_path / "darui.db", now=BASE_NOW)
    runtime_root = tmp_path / ".runtime"
    images = _make_images(tmp_path / "inbox" / "b_dry1", count=1)
    payload = _make_payload(images, collaborator="yaru_tsukumo", photo_tag_handles=["demo_coser"])
    staged = stage_job(
        payload,
        ExecutionOptions(dry_run=True),
        db_path=db_path,
        fingerprint_sha256=FAKE_FP,
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )
    res = await confirm_job(
        staged.job_id,
        staged.confirm_token,
        db_path=db_path,
        runtime_root=runtime_root,
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )
    assert res.status == "DRY_RUN_DONE"


@pytest.mark.asyncio
async def test_confirm_ig_native_sets_scheduled_on_ig(tmp_path: Path) -> None:
    """confirm_job on ig_native transitions RUNNING (+600s lease) -> CDP -> SCHEDULED_ON_IG."""
    db_path = init_db(tmp_path / "darui.db", now=BASE_NOW)
    images = _make_images(tmp_path / "inbox" / "b_nat", count=1)
    payload = _make_payload(
        images,
        schedule_mode="ig_native",
        schedule_at=format_utc(BASE_NOW + dt.timedelta(hours=3)),
    )
    staged = stage_job(
        payload,
        ExecutionOptions(execution_mode="official_api"),
        db_path=db_path,
        fingerprint_sha256=FAKE_FP,
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )
    cdp_stub = StubCdpAdapter()
    res = await confirm_job(
        staged.job_id,
        staged.confirm_token,
        db_path=db_path,
        cdp_adapter=cdp_stub,  # type: ignore[arg-type]
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )
    assert res.status == "SCHEDULED_ON_IG"
    assert res.track_used == "ig_native"
    assert res.ig_media_id is None
    assert res.ig_permalink is None
    assert len(cdp_stub.schedule_calls) == 1
    assert len(list_publish_history(db_path, fingerprint_sha256=FAKE_FP)) == 1
    assert _read_job(db_path, staged.job_id)["lease_until_utc"] is None


@pytest.mark.asyncio
async def test_execute_missing_media_and_direct_cdp_fallback(tmp_path: Path) -> None:
    """Missing source file -> FAILED_MEDIA_MISSING; direct cdp_fallback checks flag & adapter."""
    db_path = init_db(tmp_path / "darui.db", now=BASE_NOW)
    images = _make_images(tmp_path / "inbox" / "b_miss", count=1)
    staged = stage_job(
        _make_payload(images),
        ExecutionOptions(execution_mode="cdp_fallback"),
        db_path=db_path,
        fingerprint_sha256=FAKE_FP,
        allow_cdp_fallback=True,
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )
    # Disabled check at execute time
    with pytest.raises(DaruiError) as e_dis:
        images_ok = _make_images(tmp_path / "inbox" / "b_ok", count=1)
        staged_ok = stage_job(
            _make_payload(images_ok),
            ExecutionOptions(execution_mode="cdp_fallback"),
            db_path=db_path,
            fingerprint_sha256="b" * 64,
            allow_cdp_fallback=True,
            templates_dir=TEMPLATES_DIR,
            now=BASE_NOW,
        )
        await execute_job(
            staged_ok.job_id,
            db_path=db_path,
            allow_cdp_fallback=False,
            templates_dir=TEMPLATES_DIR,
            now=BASE_NOW,
        )
    assert e_dis.value.code == "CDP_FALLBACK_DISABLED"

    # Missing adapter check
    with pytest.raises(DaruiError) as e_no_cdp:
        await execute_job(
            staged_ok.job_id,
            db_path=db_path,
            allow_cdp_fallback=True,
            cdp_adapter=None,
            templates_dir=TEMPLATES_DIR,
            now=BASE_NOW,
        )
    assert e_no_cdp.value.code == "CDP_ADAPTER_REQUIRED"

    # Direct cdp_fallback success
    cdp_stub = StubCdpAdapter()
    direct_res = await execute_job(
        staged_ok.job_id,
        db_path=db_path,
        allow_cdp_fallback=True,
        cdp_adapter=cdp_stub,  # type: ignore[arg-type]
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )
    assert direct_res.status == "PUBLISHED"
    assert direct_res.track_used == "cdp_fallback"

    # Remove source image -> FAILED_MEDIA_MISSING
    images[0].unlink()
    miss_res = await execute_job(
        staged.job_id,
        db_path=db_path,
        allow_cdp_fallback=True,
        cdp_adapter=cdp_stub,  # type: ignore[arg-type]
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )
    assert miss_res.status == "FAILED_MEDIA_MISSING"
    assert _read_job(db_path, staged.job_id)["status"] == "FAILED_MEDIA_MISSING"


# ---------------------------------------------------------------------------
# EC-39 & EC-42: Fallback rules, retry backoff, cleanup errors, auth pause
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ec39_fallback_on_graph_unavailable_and_upload_failed(tmp_path: Path) -> None:
    """EC-39: GRAPH_API_UNAVAILABLE / TEMP_STORAGE_UPLOAD_FAILED fall back immediately to CDP when enabled."""
    db_path = init_db(tmp_path / "darui.db", now=BASE_NOW)
    runtime_root = tmp_path / ".runtime"
    images = _make_images(tmp_path / "inbox" / "b_fb", count=2)
    staged = stage_job(
        _make_payload(images),
        ExecutionOptions(execution_mode="official_api"),
        db_path=db_path,
        fingerprint_sha256=FAKE_FP,
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )

    # 1. Graph API 503 -> GRAPH_API_UNAVAILABLE -> immediate CDP fallback + staging cleanup
    requests_log: list[dict[str, Any]] = []
    failing_client = IgGraphClient(
        FAKE_TOKEN,
        IG_USER_ID,
        retry_delays=(0.0, 0.0),
        transport=_make_graph_transport(requests_log, fail_status=503),
    )
    storage = FakePublishableStorage(fail_delete=True)
    cdp_stub = StubCdpAdapter()
    res = await execute_job(
        staged.job_id,
        db_path=db_path,
        storage=storage,
        graph_client=failing_client,
        cdp_adapter=cdp_stub,  # type: ignore[arg-type]
        allow_cdp_fallback=True,
        runtime_root=runtime_root,
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )
    assert res.status == "PUBLISHED"
    assert res.track_used == "cdp_fallback"
    assert len(cdp_stub.publish_calls) == 1
    assert len(storage.delete_calls) == 2
    logs = _read_staging_logs(db_path, staged.job_id)
    assert all(row["cleanup_error"] is not None for row in logs)
    assert not (runtime_root / "prepared" / staged.job_id).exists()

    # 2. Temp storage upload failure on 2nd item -> cleans up 1st item + CDP fallback
    staged2 = stage_job(
        _make_payload(images),
        ExecutionOptions(execution_mode="official_api", force_redraft=True),
        db_path=db_path,
        fingerprint_sha256=FAKE_FP,
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )
    storage_fail = FakePublishableStorage(fail_upload_on=2)
    cdp_stub2 = StubCdpAdapter(
        publish_result=CdpPublishResult(
            status="FAILED",
            track_used="cdp_fallback",
            error_code="CDP_SUBMIT_UNCONFIRMED",
            error_message="no toast",
        )
    )
    res2 = await execute_job(
        staged2.job_id,
        db_path=db_path,
        storage=storage_fail,
        graph_client=failing_client,
        cdp_adapter=cdp_stub2,  # type: ignore[arg-type]
        allow_cdp_fallback=True,
        runtime_root=runtime_root,
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )
    assert res2.status == "FAILED"
    assert res2.error_code == "CDP_SUBMIT_UNCONFIRMED"
    assert len(storage_fail.delete_calls) == 1
    assert storage_fail.uploads == {}


@pytest.mark.asyncio
async def test_ec39_retry_backoff_and_non_retryable_no_fallback(tmp_path: Path) -> None:
    """EC-39: Without fallback, retryable error schedules backoff until max_retries; 400 fails immediately."""
    db_path = init_db(tmp_path / "darui.db", now=BASE_NOW)
    runtime_root = tmp_path / ".runtime"
    images = _make_images(tmp_path / "inbox" / "b_retry", count=1)
    staged = stage_job(
        _make_payload(images),
        ExecutionOptions(execution_mode="official_api"),
        db_path=db_path,
        fingerprint_sha256=FAKE_FP,
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )
    requests_log: list[dict[str, Any]] = []
    client_503 = IgGraphClient(
        FAKE_TOKEN,
        IG_USER_ID,
        retry_delays=(0.0, 0.0),
        transport=_make_graph_transport(requests_log, fail_status=503),
    )
    res1 = await execute_job(
        staged.job_id,
        db_path=db_path,
        storage=FakePublishableStorage(),
        graph_client=client_503,
        allow_cdp_fallback=False,
        runtime_root=runtime_root,
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )
    assert res1.status == "SCHEDULED"
    job = _read_job(db_path, staged.job_id)
    assert job["retry_count"] == 1
    assert job["scheduled_at_utc"] == format_utc(BASE_NOW + dt.timedelta(seconds=300))

    # Force retry_count=3 -> terminal FAILED
    conn = connect_db(db_path)
    try:
        conn.execute("UPDATE schedule_jobs SET retry_count = 3 WHERE job_id = ?", (staged.job_id,))
    finally:
        conn.close()
    res_final = await execute_job(
        staged.job_id,
        db_path=db_path,
        storage=FakePublishableStorage(),
        graph_client=client_503,
        allow_cdp_fallback=False,
        runtime_root=runtime_root,
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )
    assert res_final.status == "FAILED"

    # Non-retryable 400 must NOT fall back even if allow_cdp_fallback=True
    staged_400 = stage_job(
        _make_payload(images),
        ExecutionOptions(execution_mode="official_api"),
        db_path=db_path,
        fingerprint_sha256="c" * 64,
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )
    client_400 = IgGraphClient(
        FAKE_TOKEN,
        IG_USER_ID,
        retry_delays=(0.0, 0.0),
        transport=_make_graph_transport(requests_log, fail_status=400),
    )
    cdp_stub = StubCdpAdapter()
    res_400 = await execute_job(
        staged_400.job_id,
        db_path=db_path,
        storage=FakePublishableStorage(),
        graph_client=client_400,
        cdp_adapter=cdp_stub,  # type: ignore[arg-type]
        allow_cdp_fallback=True,
        runtime_root=runtime_root,
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )
    assert res_400.status == "FAILED"
    assert cdp_stub.publish_calls == []


@pytest.mark.asyncio
async def test_ec42_auth_pause_never_falls_back_from_api_or_cdp(tmp_path: Path) -> None:
    """EC-42: Graph API 401/190 sets PAUSED_AUTH_REQUIRED with zero CDP fallback; CDP pause propagates."""
    db_path = init_db(tmp_path / "darui.db", now=BASE_NOW)
    runtime_root = tmp_path / ".runtime"
    images = _make_images(tmp_path / "inbox" / "b_auth", count=1)
    staged = stage_job(
        _make_payload(images),
        ExecutionOptions(execution_mode="official_api"),
        db_path=db_path,
        fingerprint_sha256=FAKE_FP,
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )
    requests_log: list[dict[str, Any]] = []
    client_401 = IgGraphClient(
        FAKE_TOKEN,
        IG_USER_ID,
        retry_delays=(0.0, 0.0),
        transport=_make_graph_transport(
            requests_log,
            fail_status=401,
            fail_json={"error": {"code": 190, "message": "expired token"}},
        ),
    )
    cdp_stub = StubCdpAdapter()
    res = await execute_job(
        staged.job_id,
        db_path=db_path,
        storage=FakePublishableStorage(),
        graph_client=client_401,
        cdp_adapter=cdp_stub,  # type: ignore[arg-type]
        allow_cdp_fallback=True,
        runtime_root=runtime_root,
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )
    assert res.status == "PAUSED_AUTH_REQUIRED"
    assert res.error_code == "PAUSED_AUTH_REQUIRED"
    assert cdp_stub.publish_calls == []

    # ig_native CDP auth pause
    staged_nat = stage_job(
        _make_payload(
            images,
            schedule_mode="ig_native",
            schedule_at=format_utc(BASE_NOW + dt.timedelta(hours=2)),
        ),
        ExecutionOptions(execution_mode="official_api"),
        db_path=db_path,
        fingerprint_sha256="d" * 64,
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )
    cdp_auth = StubCdpAdapter(
        schedule_result=CdpPublishResult(
            status="PAUSED_AUTH_REQUIRED",
            track_used="ig_native",
            error_code="PAUSED_AUTH_REQUIRED",
            error_message="2FA required",
        )
    )
    res_nat = await confirm_job(
        staged_nat.job_id,
        staged_nat.confirm_token,
        db_path=db_path,
        cdp_adapter=cdp_auth,  # type: ignore[arg-type]
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )
    assert res_nat.status == "PAUSED_AUTH_REQUIRED"
    assert _read_job(db_path, staged_nat.job_id)["status"] == "PAUSED_AUTH_REQUIRED"


# ---------------------------------------------------------------------------
# InstagramCdpAdapter direct tests (selectors YAML, jitter, auth screenshot)
# ---------------------------------------------------------------------------


def test_cdp_adapter_rejects_non_localhost_endpoint() -> None:
    with pytest.raises(DaruiError) as exc_info:
        InstagramCdpAdapter(endpoint="http://evil.example.com:9222")
    assert exc_info.value.code == "INVALID_CDP_ENDPOINT"

    adapter = InstagramCdpAdapter(endpoint="http://localhost:9222", selectors_path=SELECTORS_PATH)
    assert adapter.endpoint == "http://localhost:9222"


@pytest.mark.asyncio
async def test_cdp_adapter_publish_and_native_schedule_use_yaml_selectors(tmp_path: Path) -> None:
    """Adapter reads all selectors from config/ig_selectors.yaml, calls human_jitter(0.6, 1.5)."""
    selectors = load_selector_map(SELECTORS_PATH)
    assert "create_button" in selectors
    assert "schedule_toggle" in selectors

    images = _make_images(tmp_path / "cdp_imgs", count=2)
    jitter_calls: list[tuple[float, float]] = []

    async def fake_jitter(min_s: float, max_s: float) -> None:
        jitter_calls.append((min_s, max_s))

    # 1. Immediate publish (typeahead mention + photo tags + collaborator + permalink)
    page = FakePage(
        url="https://www.instagram.com/p/CDP123/",
        elements=_build_happy_elements(
            selectors,
            include_schedule=False,
            options=["@demo_coser\nDemo", "@yaru_tsukumo\nYaru"],
        ),
    )

    async def page_factory() -> FakePage:
        return page

    adapter = InstagramCdpAdapter(
        endpoint="http://127.0.0.1:9222",
        selectors_path=SELECTORS_PATH,
        runtime_dir=tmp_path / ".runtime",
        page_factory=page_factory,
        jitter_fn=fake_jitter,
        now_fn=lambda: BASE_NOW,
    )
    res = await adapter.publish_post(
        media_paths=images,
        caption="Hello @demo_coser and @missing_user",
        mention_mode="typeahead",
        collaborator="yaru_tsukumo",
        photo_tags=["demo_coser", "nobody"],
    )
    assert res.status == "PUBLISHED"
    assert res.track_used == "cdp_fallback"
    assert res.ig_media_id == "CDP123"
    assert res.ig_permalink == "https://www.instagram.com/p/CDP123/"
    assert page.uploaded_files == [str(p) for p in images]
    assert jitter_calls and all(c == (0.6, 1.5) for c in jitter_calls)
    assert "Escape" in page.keys

    # 2. ig_native schedule via playwright_factory (fills Asia/Taipei date/time)
    sched_page = FakePage(
        url="about:blank",
        elements=_build_happy_elements(selectors, include_schedule=True),
    )

    class FakeBrowser:
        contexts: list[Any] = []

        async def new_context(self) -> Any:
            return self

        async def new_page(self) -> FakePage:
            return sched_page

    class FakeChromium:
        async def connect_over_cdp(self, endpoint: str) -> FakeBrowser:
            assert endpoint == "http://127.0.0.1:9222"
            return FakeBrowser()

    class FakePw:
        chromium = FakeChromium()

        async def __aenter__(self) -> FakePw:
            return self

        async def __aexit__(self, *_args: Any) -> None:
            return None

    adapter_nat = InstagramCdpAdapter(
        endpoint="http://127.0.0.1:9222",
        selectors_path=SELECTORS_PATH,
        runtime_dir=tmp_path / ".runtime",
        timezone_name="Asia/Taipei",
        playwright_factory=lambda: FakePw(),
        jitter_fn=fake_jitter,
    )
    nat_res = await adapter_nat.schedule_native_post(
        media_paths=images[:1],
        caption="Plain caption @demo_coser",
        schedule_at=dt.datetime(2026, 12, 26, 1, 30, tzinfo=dt.timezone.utc),
        mention_mode="plain",
    )
    assert nat_res.status == "SCHEDULED_ON_IG"
    assert nat_res.track_used == "ig_native"
    assert nat_res.ig_media_id is None
    assert nat_res.ig_permalink is None
    assert sched_page.closed is True
    # 01:30 UTC == 09:30 Asia/Taipei
    filled_values = [val for _, val in sched_page.fills]
    assert "2026-12-26" in filled_values
    assert "09:30" in filled_values


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "auth_url",
    [
        "https://www.instagram.com/accounts/login/",
        "https://www.instagram.com/challenge/123/",
        "https://www.instagram.com/two_factor/",
        "https://www.instagram.com/accounts/suspended/",
    ],
)
async def test_ec42_cdp_auth_detection_saves_screenshot_and_pauses(
    tmp_path: Path, auth_url: str
) -> None:
    """EC-42: Auth challenge triggers screenshot to .runtime/screenshots/auth_<ts>.png and PAUSED_AUTH_REQUIRED."""
    runtime_dir = tmp_path / ".runtime"
    images = _make_images(tmp_path / "cdp_auth", count=1)
    page = FakePage(url=auth_url)

    async def noop_jitter(_a: float, _b: float) -> None:
        return None

    adapter = InstagramCdpAdapter(
        endpoint="http://127.0.0.1:9222",
        selectors_path=SELECTORS_PATH,
        runtime_dir=runtime_dir,
        page_factory=lambda: _async_return(page),
        jitter_fn=noop_jitter,
        now_fn=lambda: BASE_NOW,
    )
    res = await adapter.publish_post(media_paths=images, caption="test")
    assert res.status == "PAUSED_AUTH_REQUIRED"
    assert res.error_code == "PAUSED_AUTH_REQUIRED"
    assert res.screenshot_path is not None
    assert res.screenshot_path.exists()
    assert res.screenshot_path.parent == runtime_dir / "screenshots"
    assert res.screenshot_path.name.startswith("auth_")


@pytest.mark.asyncio
async def test_cdp_adapter_failure_paths(tmp_path: Path) -> None:
    """Missing selectors or unconfirmed toast yield explicit FAILED codes."""
    selectors = load_selector_map(SELECTORS_PATH)
    images = _make_images(tmp_path / "cdp_fail", count=1)

    async def noop_jitter(_a: float, _b: float) -> None:
        return None

    def make_adapter(page: FakePage) -> InstagramCdpAdapter:
        return InstagramCdpAdapter(
            endpoint="http://127.0.0.1:9222",
            selectors_path=SELECTORS_PATH,
            runtime_dir=tmp_path / ".runtime",
            page_factory=lambda: _async_return(page),
            jitter_fn=noop_jitter,
        )

    # Missing create_button
    r1 = await make_adapter(FakePage(elements={})).publish_post(media_paths=images, caption="x")
    assert r1.error_code == "CDP_SELECTOR_NOT_FOUND"

    # Missing file_input
    r2 = await make_adapter(
        FakePage(elements={selectors["create_button"][0]: [{"visible": True}]})
    ).publish_post(media_paths=images, caption="x")
    assert r2.error_code == "CDP_SELECTOR_NOT_FOUND"

    # Missing share_button
    els_no_share = _build_happy_elements(selectors)
    els_no_share.pop(selectors["share_button"][0])
    r3 = await make_adapter(FakePage(elements=els_no_share)).publish_post(
        media_paths=images, caption="x"
    )
    assert r3.error_code == "CDP_SELECTOR_NOT_FOUND"

    # Unconfirmed publish toast
    els_no_toast = _build_happy_elements(selectors)
    els_no_toast.pop(selectors["publish_success_toast"][0])
    r4 = await make_adapter(FakePage(elements=els_no_toast)).publish_post(
        media_paths=images, caption="x"
    )
    assert r4.error_code == "CDP_SUBMIT_UNCONFIRMED"

    # Missing schedule_toggle in ig_native
    els_no_toggle = _build_happy_elements(selectors, include_schedule=True)
    els_no_toggle.pop(selectors["schedule_toggle"][0])
    r5 = await make_adapter(FakePage(elements=els_no_toggle)).schedule_native_post(
        media_paths=images,
        caption="x",
        schedule_at=BASE_NOW + dt.timedelta(hours=1),
    )
    assert r5.error_code == "IG_NATIVE_UNAVAILABLE"

    # Unconfirmed schedule toast
    els_no_st = _build_happy_elements(selectors, include_schedule=True)
    els_no_st.pop(selectors["schedule_success_toast"][0])
    els_no_st.pop(selectors["publish_success_toast"][0])
    r6 = await make_adapter(FakePage(elements=els_no_st)).schedule_native_post(
        media_paths=images,
        caption="x",
        schedule_at=BASE_NOW + dt.timedelta(hours=1),
    )
    assert r6.error_code == "CDP_SUBMIT_UNCONFIRMED"


async def _async_return(value: Any) -> Any:
    return value


@pytest.mark.asyncio
async def test_s2_002_ig_native_does_not_fallback_to_share_button(tmp_path: Path) -> None:
    """S2-002: Missing schedule_button fails closed; publish_success_toast alone cannot confirm ig_native."""
    images = _make_images(tmp_path / "inbox" / "s2_002", count=1)
    selectors = load_selector_map(SELECTORS_PATH)

    async def noop_jitter(_a: float, _b: float) -> None:
        return None

    def make_adapter(page: FakePage) -> InstagramCdpAdapter:
        return InstagramCdpAdapter(
            endpoint="http://127.0.0.1:9222",
            selectors_path=SELECTORS_PATH,
            runtime_dir=tmp_path / ".runtime",
            page_factory=lambda: _async_return(page),
            jitter_fn=noop_jitter,
        )

    # Case 1: schedule_button missing while share_button IS visible -> MUST fail closed
    els_no_sched_btn = _build_happy_elements(selectors, include_schedule=True)
    els_no_sched_btn.pop(selectors["schedule_button"][0])
    els_no_sched_btn[selectors["share_button"][0]] = [{"visible": True}]
    page1 = FakePage(elements=els_no_sched_btn)
    r1 = await make_adapter(page1).schedule_native_post(
        media_paths=images,
        caption="x",
        schedule_at=BASE_NOW + dt.timedelta(hours=1),
    )
    assert r1.status == "FAILED"
    assert r1.error_code == "CDP_SELECTOR_NOT_FOUND"
    assert not any(selectors["share_button"][0] in c for c in page1.clicks)

    # Case 2: only publish_success_toast present (no schedule_success_toast) -> unconfirmed
    els_only_pub_toast = _build_happy_elements(selectors, include_schedule=True)
    els_only_pub_toast.pop(selectors["schedule_success_toast"][0])
    els_only_pub_toast[selectors["publish_success_toast"][0]] = [{"visible": True}]
    page2 = FakePage(elements=els_only_pub_toast)
    r2 = await make_adapter(page2).schedule_native_post(
        media_paths=images,
        caption="x",
        schedule_at=BASE_NOW + dt.timedelta(hours=1),
    )
    assert r2.status == "FAILED"
    assert r2.error_code == "CDP_SUBMIT_UNCONFIRMED"


@pytest.mark.asyncio
async def test_s2_003_dry_run_exception_marks_job_failed(tmp_path: Path) -> None:
    """S2-003: Exception during dry-run transitions schedule_jobs.status to FAILED."""
    db_path = init_db(tmp_path / "darui.db", now=BASE_NOW)
    images = _make_images(tmp_path / "inbox" / "s2_003", count=1)
    staged = stage_job(
        _make_payload(images),
        ExecutionOptions(dry_run=True),
        db_path=db_path,
        fingerprint_sha256="d" * 64,
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )
    # Remove source image so prepare_media raises FAILED_MEDIA_MISSING inside _run_dry_run
    images[0].unlink()
    with pytest.raises(DaruiError) as exc_info:
        await confirm_job(
            staged.job_id,
            staged.confirm_token,
            db_path=db_path,
            storage=LocalMockStorage(tmp_path / "mock_storage"),
            runtime_root=tmp_path / "runtime",
            inbox_root=tmp_path / "inbox",
            templates_dir=TEMPLATES_DIR,
            now=BASE_NOW,
        )
    assert exc_info.value.code == "FAILED_MEDIA_MISSING"
    row = _read_job(db_path, staged.job_id)
    assert row["status"] == "FAILED"
    assert row["last_error_code"] == "FAILED_MEDIA_MISSING"


def test_stage_job_initializes_empty_db_schema(tmp_path: Path) -> None:
    """Hotfix: stage_job initializes schema when SQLite DB file exists with 0 tables."""
    db_path = tmp_path / "empty.db"
    connect_db(db_path).close()
    images = _make_images(tmp_path / "inbox" / "hotfix_empty_db", count=1)

    staged = stage_job(
        _make_payload(images),
        ExecutionOptions(),
        db_path=db_path,
        fingerprint_sha256="e" * 64,
        templates_dir=TEMPLATES_DIR,
        now=BASE_NOW,
    )

    assert staged.job_id.startswith("job_")
    row = _read_job(db_path, staged.job_id)
    assert row["status"] == "PENDING_APPROVAL"


