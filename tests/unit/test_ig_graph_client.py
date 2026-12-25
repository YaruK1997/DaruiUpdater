"""Unit tests for Instagram Graph API v22.0 client and token lifecycle (AC-26, AC-34, EC-53..EC-55)."""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import os
import stat
from pathlib import Path
from typing import Any

import httpx
import pytest

from darui.core.guards import DomainGuard
from darui.core.schemas import DaruiError, UserTag
from darui.execution.ig_graph_client import (
    IG_GRAPH_BASE_URL,
    IgGraphClient,
    TokenRecord,
    check_token_health,
    load_token,
    merge_user_tags,
    refresh_token,
    save_token_atomic,
)

FAKE_TOKEN = "IGQVJ_SUPER_SECRET_TOKEN_123456"
FAKE_NEW_TOKEN = "IGQVJ_REFRESHED_SECRET_TOKEN_987654"
FAKE_FB_TOKEN = "EAA_SECRET_FB_TOKEN_555666"
IG_USER_ID = "17841400000000001"
FB_IG_USER_ID = "17841499999999999"


def _write_token_file(
    path: Path,
    *,
    access_token: str = FAKE_TOKEN,
    expires_at_utc: str = "2027-02-08T12:00:00Z",
    mode: int = 0o600,
    fb_graph_token: str | None = None,
    fb_ig_user_id: str | None = None,
) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = {
        "access_token": access_token,
        "ig_user_id": IG_USER_ID,
        "expires_at_utc": expires_at_utc,
        "fb_graph_token": fb_graph_token,
        "fb_ig_user_id": fb_ig_user_id,
    }
    path.write_text(json.dumps(payload), encoding="utf-8")
    os.chmod(path, mode)
    return path


def _json_response(status_code: int, body: dict[str, Any]) -> httpx.Response:
    return httpx.Response(status_code, json=body)


# ---------------------------------------------------------------------------
# merge_user_tags (FR-07 #3, EC-37, EC-38)
# ---------------------------------------------------------------------------


def test_merge_user_tags_first_scope_dedup_and_coords() -> None:
    explicit = [UserTag(username="Demo_Coser", x=0.2, y=0.8)]
    result = merge_user_tags(
        user_tags=explicit,
        photo_tag_handles=["demo_coser", "second_coser", "SECOND_COSER"],
        scope="first",
        photo_count=3,
    )
    assert result == [
        [
            {"username": "Demo_Coser", "x": 0.2, "y": 0.8},
            {"username": "second_coser", "x": 0.5, "y": 0.5},
        ],
        [],
        [],
    ]


def test_merge_user_tags_all_scope_with_dict_inputs() -> None:
    result = merge_user_tags(
        user_tags=[{"username": "alpha_cos", "x": 0.1, "y": 0.9}],
        photo_tag_handles=["beta_cos"],
        scope="all",
        photo_count=2,
    )
    expected = [
        {"username": "alpha_cos", "x": 0.1, "y": 0.9},
        {"username": "beta_cos", "x": 0.5, "y": 0.5},
    ]
    assert result == [expected, expected]


def test_merge_user_tags_ec37_limit_exceeded() -> None:
    handles = [f"coser_{i}" for i in range(21)]
    with pytest.raises(DaruiError) as exc_info:
        merge_user_tags(photo_tag_handles=handles, scope="first", photo_count=1)
    assert exc_info.value.code == "USER_TAG_LIMIT_EXCEEDED"


def test_merge_user_tags_ec38_invalid_coord() -> None:
    with pytest.raises(DaruiError) as exc_info:
        merge_user_tags(
            user_tags=[{"username": "alpha_cos", "x": 1.2, "y": 0.5}],
            scope="first",
        )
    assert exc_info.value.code == "INVALID_TAG_COORD"

    with pytest.raises(DaruiError) as exc_info2:
        merge_user_tags(
            user_tags=[{"username": "alpha_cos", "x": float("nan"), "y": 0.5}],
            scope="first",
        )
    assert exc_info2.value.code == "INVALID_TAG_COORD"


def test_merge_user_tags_invalid_scope_and_photo_count() -> None:
    with pytest.raises(DaruiError) as exc_info:
        merge_user_tags(scope="invalid")  # type: ignore[arg-type]
    assert exc_info.value.code == "INVALID_FORMAT"

    with pytest.raises(DaruiError) as exc_info2:
        merge_user_tags(photo_count=0)
    assert exc_info2.value.code == "EMPTY_MEDIA_LIST"

    with pytest.raises(DaruiError) as exc_info3:
        merge_user_tags(user_tags=["not_a_tag"])  # type: ignore[list-item]
    assert exc_info3.value.code == "INVALID_FORMAT"

    with pytest.raises(DaruiError) as exc_info4:
        merge_user_tags(user_tags=[{"username": "alpha_cos", "x": True, "y": 0.5}])
    assert exc_info4.value.code == "INVALID_TAG_COORD"


# ---------------------------------------------------------------------------
# AC-26: Carousel 2-phase publish & single photo publish
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_ac26_carousel_publish_contract_and_ordering() -> None:
    calls: list[tuple[str, str, dict[str, str], dict[str, Any] | None]] = []
    poll_counts: dict[str, int] = {}
    create_seq = ["child_1", "child_2", "child_3", "parent_1"]

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content.decode("utf-8")) if request.content else None
        calls.append((request.method, str(request.url), dict(request.headers), body))

        assert request.headers["authorization"] == f"Bearer {FAKE_TOKEN}"
        assert "access_token" not in str(request.url)

        if request.method == "POST" and request.url.path.endswith("/media"):
            assert request.headers["content-type"].startswith("application/json")
            cid = create_seq.pop(0)
            return _json_response(200, {"id": cid})

        if request.method == "GET" and "fields=status_code" in str(request.url):
            cid = request.url.path.rsplit("/", 1)[-1]
            poll_counts[cid] = poll_counts.get(cid, 0) + 1
            # Return IN_PROGRESS on 1st poll, FINISHED on 2nd poll (AC-26)
            status = "IN_PROGRESS" if poll_counts[cid] == 1 else "FINISHED"
            return _json_response(200, {"status_code": status, "status": status})

        if request.method == "POST" and request.url.path.endswith("/media_publish"):
            assert request.headers["content-type"].startswith("application/json")
            assert body == {"creation_id": "parent_1"}
            return _json_response(200, {"id": "media_999"})

        if request.method == "GET" and request.url.path.endswith("/media_999"):
            return _json_response(
                200,
                {"id": "media_999", "permalink": "https://www.instagram.com/p/DEMO999/"},
            )

        raise AssertionError(f"Unexpected request: {request.method} {request.url}")

    client = IgGraphClient(
        access_token=FAKE_TOKEN,
        ig_user_id=IG_USER_ID,
        retry_delays=(0.0, 0.0),
        poll_interval_sec=0.0,
        poll_max_attempts=5,
        transport=httpx.MockTransport(handler),
    )

    result = await client.publish(
        image_urls=[
            "https://cdn.example.com/1.jpg",
            "https://cdn.example.com/2.jpg",
            "https://cdn.example.com/3.jpg",
        ],
        caption="2026 Dec. 12 CWT74 Day1",
        collaborator="yaru_tsukumo",
        photo_tag_handles=["demo_coser"],
        photo_tag_scope="first",
    )

    assert result.media_id == "media_999"
    assert result.permalink == "https://www.instagram.com/p/DEMO999/"
    assert result.creation_id == "parent_1"
    assert result.child_creation_ids == ("child_1", "child_2", "child_3")

    post_media_bodies = [
        body for method, url, _, body in calls if method == "POST" and url.endswith("/media")
    ]
    assert len(post_media_bodies) == 4
    # Child 1 has user_tags
    assert post_media_bodies[0] == {
        "image_url": "https://cdn.example.com/1.jpg",
        "is_carousel_item": True,
        "user_tags": [{"username": "demo_coser", "x": 0.5, "y": 0.5}],
    }
    # Child 2 & 3 omit user_tags key
    assert "user_tags" not in (post_media_bodies[1] or {})
    assert "user_tags" not in (post_media_bodies[2] or {})
    assert post_media_bodies[1]["is_carousel_item"] is True
    assert post_media_bodies[2]["is_carousel_item"] is True
    # Parent container has CAROUSEL, children, collaborators, and NO user_tags key
    assert post_media_bodies[3] == {
        "media_type": "CAROUSEL",
        "children": ["child_1", "child_2", "child_3"],
        "caption": "2026 Dec. 12 CWT74 Day1",
        "collaborators": ["yaru_tsukumo"],
    }
    assert "user_tags" not in post_media_bodies[3]

    # Verify ordering: create child -> poll FINISHED before next child -> parent -> poll -> publish -> permalink
    sequence = [(m, u.split("?")[0].replace(IG_GRAPH_BASE_URL, "")) for m, u, _, _ in calls]
    assert sequence == [
        ("POST", f"/{IG_USER_ID}/media"),
        ("GET", "/child_1"),
        ("GET", "/child_1"),
        ("POST", f"/{IG_USER_ID}/media"),
        ("GET", "/child_2"),
        ("GET", "/child_2"),
        ("POST", f"/{IG_USER_ID}/media"),
        ("GET", "/child_3"),
        ("GET", "/child_3"),
        ("POST", f"/{IG_USER_ID}/media"),
        ("GET", "/parent_1"),
        ("GET", "/parent_1"),
        ("POST", f"/{IG_USER_ID}/media_publish"),
        ("GET", "/media_999"),
    ]


@pytest.mark.asyncio
async def test_single_photo_omits_optional_keys_when_empty() -> None:
    captured_bodies: list[dict[str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/media"):
            captured_bodies.append(json.loads(request.content.decode("utf-8")))
            return _json_response(200, {"id": "single_1"})
        if request.method == "GET" and request.url.path.endswith("/single_1"):
            return _json_response(200, {"status_code": "FINISHED"})
        if request.method == "POST" and request.url.path.endswith("/media_publish"):
            return _json_response(200, {"id": "media_1"})
        if request.method == "GET" and request.url.path.endswith("/media_1"):
            return _json_response(200, {"id": "media_1", "permalink": "https://www.instagram.com/p/S1/"})
        raise AssertionError(f"Unexpected: {request.method} {request.url}")

    client = IgGraphClient(
        access_token=FAKE_TOKEN,
        ig_user_id=IG_USER_ID,
        poll_interval_sec=0.0,
        retry_delays=(0.0, 0.0),
        transport=httpx.MockTransport(handler),
    )
    res = await client.publish(["https://cdn.example.com/only.jpg"], "hello")
    assert res.media_id == "media_1"
    assert res.permalink == "https://www.instagram.com/p/S1/"
    assert captured_bodies == [{"image_url": "https://cdn.example.com/only.jpg", "caption": "hello"}]
    assert "collaborators" not in captured_bodies[0]
    assert "user_tags" not in captured_bodies[0]


@pytest.mark.asyncio
async def test_publish_validation_errors() -> None:
    client = IgGraphClient(access_token=FAKE_TOKEN, ig_user_id=IG_USER_ID)
    with pytest.raises(DaruiError) as exc1:
        await client.publish([], "cap")
    assert exc1.value.code == "EMPTY_MEDIA_LIST"

    with pytest.raises(DaruiError) as exc2:
        await client.publish([f"https://cdn.example.com/{i}.jpg" for i in range(21)], "cap")
    assert exc2.value.code == "EXCEEDS_CAROUSEL_LIMIT"

    with pytest.raises(DaruiError) as exc3:
        await client.publish_carousel(["https://cdn.example.com/1.jpg"], "cap")
    assert exc3.value.code == "INVALID_CAROUSEL_COUNT"

    with pytest.raises(DaruiError) as exc4:
        await client.publish_single("   ", "cap")
    assert exc4.value.code == "INVALID_URL"


# ---------------------------------------------------------------------------
# Polling, retries, EC-39, EC-42, DomainGuard, secret redaction
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
@pytest.mark.parametrize("terminal_status", ["ERROR", "EXPIRED"])
async def test_poll_container_terminal_error_aborts(terminal_status: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return _json_response(
            200,
            {"status_code": terminal_status, "status": f"bad {FAKE_TOKEN}"},
        )

    client = IgGraphClient(
        access_token=FAKE_TOKEN,
        ig_user_id=IG_USER_ID,
        poll_interval_sec=0.0,
        poll_max_attempts=3,
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(DaruiError) as exc_info:
        await client.poll_container_status("c_bad")
    assert exc_info.value.code == "CONTAINER_FAILED"
    assert FAKE_TOKEN not in exc_info.value.message


@pytest.mark.asyncio
async def test_ec39_poll_timeout_raises_unavailable() -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _json_response(200, {"status_code": "IN_PROGRESS"})

    client = IgGraphClient(
        access_token=FAKE_TOKEN,
        ig_user_id=IG_USER_ID,
        poll_interval_sec=0.0,
        poll_max_attempts=3,
        transport=httpx.MockTransport(handler),
    )
    with pytest.raises(DaruiError) as exc_info:
        await client.poll_container_status("c_slow")
    assert exc_info.value.code == "GRAPH_API_UNAVAILABLE"
    assert calls == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "status_code,body",
    [
        (401, {"error": {"code": 1, "message": f"Unauthorized Authorization: Bearer {FAKE_TOKEN}"}}),
        (400, {"error": {"code": 190, "message": f"Invalid token access_token={FAKE_TOKEN}"}}),
    ],
)
async def test_ec42_auth_failure_raises_paused_without_retry(
    status_code: int,
    body: dict[str, Any],
    caplog: pytest.LogCaptureFixture,
) -> None:
    calls = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return _json_response(status_code, body)

    client = IgGraphClient(
        access_token=FAKE_TOKEN,
        ig_user_id=IG_USER_ID,
        retry_delays=(0.0, 0.0),
        transport=httpx.MockTransport(handler),
    )
    with caplog.at_level(logging.WARNING):
        with pytest.raises(DaruiError) as exc_info:
            await client.create_media_container({"image_url": "https://cdn.example.com/a.jpg"})
    assert calls == 1
    assert exc_info.value.code == "PAUSED_AUTH_REQUIRED"
    assert FAKE_TOKEN not in exc_info.value.message
    assert FAKE_TOKEN not in caplog.text


@pytest.mark.asyncio
async def test_ec39_retryable_429_5xx_and_timeout_exhausted(
    caplog: pytest.LogCaptureFixture,
) -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return _json_response(429, {"error": {"message": "rate limited"}})
        if attempts == 2:
            raise httpx.ReadTimeout(f"timeout with {FAKE_TOKEN}")
        return _json_response(503, {"error": {"message": "service down"}})

    client = IgGraphClient(
        access_token=FAKE_TOKEN,
        ig_user_id=IG_USER_ID,
        retry_delays=(0.0, 0.0),
        transport=httpx.MockTransport(handler),
    )
    with caplog.at_level(logging.WARNING):
        with pytest.raises(DaruiError) as exc_info:
            await client.create_media_container({"image_url": "https://cdn.example.com/a.jpg"})
    assert attempts == 3
    assert exc_info.value.code == "GRAPH_API_UNAVAILABLE"
    assert FAKE_TOKEN not in exc_info.value.message
    assert FAKE_TOKEN not in caplog.text


@pytest.mark.asyncio
async def test_retryable_recovers_on_second_attempt() -> None:
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return _json_response(502, {"error": {"message": "bad gateway"}})
        return _json_response(200, {"id": "ok_1"})

    client = IgGraphClient(
        access_token=FAKE_TOKEN,
        ig_user_id=IG_USER_ID,
        retry_delays=(0.0, 0.0),
        transport=httpx.MockTransport(handler),
    )
    cid = await client.create_media_container({"image_url": "https://cdn.example.com/a.jpg"})
    assert cid == "ok_1"
    assert attempts == 2


@pytest.mark.asyncio
async def test_non_retryable_400_and_redirect_domain_guard() -> None:
    def bad_400(request: httpx.Request) -> httpx.Response:
        return _json_response(400, {"error": {"code": 100, "message": "bad param"}})

    client = IgGraphClient(
        access_token=FAKE_TOKEN,
        ig_user_id=IG_USER_ID,
        retry_delays=(0.0, 0.0),
        transport=httpx.MockTransport(bad_400),
    )
    with pytest.raises(DaruiError) as exc_info:
        await client.create_media_container({"image_url": "https://cdn.example.com/a.jpg"})
    assert exc_info.value.code == "GRAPH_API_ERROR"

    evil_client = IgGraphClient(
        access_token=FAKE_TOKEN,
        ig_user_id=IG_USER_ID,
        base_url="https://evil.example.com/v22.0",
        domain_guard=DomainGuard(),
        transport=httpx.MockTransport(bad_400),
    )
    with pytest.raises(DaruiError) as exc_info2:
        await evil_client.create_media_container({"image_url": "https://cdn.example.com/a.jpg"})
    assert exc_info2.value.code == "DOMAIN_NOT_ALLOWED"

    def evil_redirect(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://evil.example.com/steal"})

    redirect_client = IgGraphClient(
        access_token=FAKE_TOKEN,
        ig_user_id=IG_USER_ID,
        transport=httpx.MockTransport(evil_redirect),
    )
    with pytest.raises(DaruiError) as exc_info3:
        await redirect_client.create_media_container({"image_url": "https://cdn.example.com/a.jpg"})
    assert exc_info3.value.code == "DOMAIN_NOT_ALLOWED"


# ---------------------------------------------------------------------------
# Optional L2 business_discovery
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_business_discovery_skipped_when_disabled_or_unconfigured() -> None:
    called = False

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal called
        called = True
        return _json_response(200, {})

    c1 = IgGraphClient(
        access_token=FAKE_TOKEN,
        ig_user_id=IG_USER_ID,
        enable_business_discovery=False,
        fb_graph_token=FAKE_FB_TOKEN,
        fb_ig_user_id=FB_IG_USER_ID,
        transport=httpx.MockTransport(handler),
    )
    assert await c1.business_discovery("demo_coser") is None

    c2 = IgGraphClient(
        access_token=FAKE_TOKEN,
        ig_user_id=IG_USER_ID,
        enable_business_discovery=True,
        fb_graph_token=None,
        fb_ig_user_id=None,
        transport=httpx.MockTransport(handler),
    )
    assert await c2.business_discovery("demo_coser") is None
    assert not called


@pytest.mark.asyncio
async def test_business_discovery_uses_fb_graph_and_bearer_header() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.host == "graph.facebook.com"
        assert request.url.path == f"/v22.0/{FB_IG_USER_ID}"
        assert request.headers["authorization"] == f"Bearer {FAKE_FB_TOKEN}"
        assert "access_token" not in str(request.url)
        return _json_response(
            200,
            {
                "business_discovery": {
                    "username": "demo_coser",
                    "name": "Demo Coser",
                    "followers_count": 12345,
                }
            },
        )

    client = IgGraphClient(
        access_token=FAKE_TOKEN,
        ig_user_id=IG_USER_ID,
        enable_business_discovery=True,
        fb_graph_token=FAKE_FB_TOKEN,
        fb_ig_user_id=FB_IG_USER_ID,
        transport=httpx.MockTransport(handler),
    )
    profile = await client.business_discovery("demo_coser")
    assert profile is not None
    assert profile.username == "demo_coser"
    assert profile.name == "Demo Coser"
    assert profile.followers_count == 12345


# ---------------------------------------------------------------------------
# Token lifecycle: AC-34, EC-53, EC-54, EC-55
# ---------------------------------------------------------------------------


def test_ec53_token_missing_health_and_load(tmp_path: Path) -> None:
    missing = tmp_path / "ig_api_token.json"
    with pytest.raises(DaruiError) as exc_info:
        load_token(missing)
    assert exc_info.value.code == "TOKEN_MISSING"

    status = check_token_health(missing)
    assert not status.ok
    assert status.code == "TOKEN_MISSING"


def test_ec55_token_permission_auto_tightened_to_0600(tmp_path: Path) -> None:
    token_path = _write_token_file(tmp_path / "ig_api_token.json", mode=0o644)
    assert stat.S_IMODE(token_path.stat().st_mode) == 0o644

    record = load_token(token_path)
    assert record.access_token == FAKE_TOKEN
    assert stat.S_IMODE(token_path.stat().st_mode) == 0o600
    assert FAKE_TOKEN not in repr(record)


def test_ec55_token_permission_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    token_path = _write_token_file(tmp_path / "ig_api_token.json", mode=0o644)

    def fail_chmod(path: Path, mode: int) -> None:
        raise PermissionError("operation not permitted")

    monkeypatch.setattr(os, "chmod", fail_chmod)
    with pytest.raises(DaruiError) as exc_info:
        load_token(token_path)
    assert exc_info.value.code == "TOKEN_PERMISSION_ERROR"


def test_token_expiring_soon_and_healthy(tmp_path: Path) -> None:
    now = dt.datetime(2026, 12, 25, 12, 0, 0, tzinfo=dt.timezone.utc)
    soon_path = _write_token_file(
        tmp_path / "soon.json",
        expires_at_utc="2027-01-05T12:00:00Z",  # 11 days
    )
    status = check_token_health(soon_path, warn_days=14, now=now)
    assert status.ok is True
    assert status.expiring_soon is True
    assert status.code == "TOKEN_EXPIRING_SOON"

    expired_path = _write_token_file(
        tmp_path / "expired.json",
        expires_at_utc="2026-12-20T12:00:00Z",
    )
    exp_status = check_token_health(expired_path, warn_days=14, now=now)
    assert exp_status.ok is False
    assert exp_status.code == "TOKEN_EXPIRING_SOON"

    ok_path = _write_token_file(
        tmp_path / "ok.json",
        expires_at_utc="2027-02-08T12:00:00Z",  # 45 days
        fb_graph_token=FAKE_FB_TOKEN,
        fb_ig_user_id=FB_IG_USER_ID,
    )
    ok_status = check_token_health(ok_path, warn_days=14, now=now)
    assert ok_status.ok is True
    assert ok_status.code is None
    assert ok_status.has_business_discovery is True


def test_token_invalid_json_and_fields(tmp_path: Path) -> None:
    empty_path = tmp_path / "empty.json"
    empty_path.write_text("   ", encoding="utf-8")
    os.chmod(empty_path, 0o600)
    with pytest.raises(DaruiError) as exc1:
        load_token(empty_path)
    assert exc1.value.code == "TOKEN_INVALID"

    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not-json", encoding="utf-8")
    os.chmod(bad_json, 0o600)
    with pytest.raises(DaruiError) as exc2:
        load_token(bad_json)
    assert exc2.value.code == "TOKEN_INVALID"

    bad_root = tmp_path / "root.json"
    bad_root.write_text("[]", encoding="utf-8")
    os.chmod(bad_root, 0o600)
    with pytest.raises(DaruiError) as exc3:
        load_token(bad_root)
    assert exc3.value.code == "TOKEN_INVALID"


def test_ec54_save_token_atomic_concurrent_0600(tmp_path: Path) -> None:
    token_path = tmp_path / "ig_api_token.json"

    async def write_one(idx: int) -> None:
        rec = TokenRecord(
            access_token=f"TOK_{idx:03d}_SECRET",
            ig_user_id=IG_USER_ID,
            expires_at_utc="2027-02-23T12:00:00Z",
        )
        await asyncio.to_thread(save_token_atomic, rec, token_path)

    async def run_all() -> None:
        await asyncio.gather(*(write_one(i) for i in range(10)))

    asyncio.run(run_all())
    loaded = load_token(token_path)
    assert loaded.access_token.startswith("TOK_")
    assert stat.S_IMODE(token_path.stat().st_mode) == 0o600
    # Ensure no leftover .tmp files
    assert list(tmp_path.glob("*.tmp")) == []


@pytest.mark.asyncio
async def test_ac34_refresh_token_force_updates_0600_no_leak(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = dt.datetime(2026, 12, 25, 12, 0, 0, tzinfo=dt.timezone.utc)
    token_path = _write_token_file(
        tmp_path / "ig_api_token.json",
        expires_at_utc="2027-02-08T12:00:00Z",  # 45 days remaining
        fb_graph_token=FAKE_FB_TOKEN,
        fb_ig_user_id=FB_IG_USER_ID,
    )
    called_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        called_urls.append(str(request.url))
        assert request.method == "GET"
        assert request.url.host == "graph.instagram.com"
        assert request.url.path == "/refresh_access_token"
        assert request.url.params["grant_type"] == "ig_refresh_token"
        assert request.url.params["access_token"] == FAKE_TOKEN
        return _json_response(
            200,
            {"access_token": FAKE_NEW_TOKEN, "token_type": "bearer", "expires_in": 5184000},
        )

    # Without --force when 45 days remaining (> 30): skipped
    skipped = await refresh_token(
        token_path,
        force=False,
        now=now,
        retry_delays=(0.0, 0.0),
        transport=httpx.MockTransport(handler),
    )
    assert skipped.access_token == FAKE_TOKEN
    assert called_urls == []

    # With --force: refreshes atomically, keeps 0o600, preserves fb_* fields, leaks nothing
    with caplog.at_level(logging.DEBUG):
        updated = await refresh_token(
            token_path,
            force=True,
            now=now,
            retry_delays=(0.0, 0.0),
            transport=httpx.MockTransport(handler),
        )

    assert len(called_urls) == 1
    assert updated.access_token == FAKE_NEW_TOKEN
    assert updated.fb_graph_token == FAKE_FB_TOKEN
    assert updated.fb_ig_user_id == FB_IG_USER_ID
    assert stat.S_IMODE(token_path.stat().st_mode) == 0o600
    reloaded = load_token(token_path)
    assert reloaded.access_token == FAKE_NEW_TOKEN
    assert FAKE_TOKEN not in caplog.text
    assert FAKE_NEW_TOKEN not in caplog.text
    assert FAKE_FB_TOKEN not in caplog.text


@pytest.mark.asyncio
async def test_refresh_token_retries_and_preserves_file_on_failure(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    now = dt.datetime(2026, 12, 25, 12, 0, 0, tzinfo=dt.timezone.utc)
    token_path = _write_token_file(tmp_path / "ig_api_token.json")
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise httpx.ConnectTimeout(f"timeout {request.url}")
        return _json_response(503, {"error": {"message": f"down access_token={FAKE_TOKEN}"}})

    with caplog.at_level(logging.WARNING):
        with pytest.raises(DaruiError) as exc_info:
            await refresh_token(
                token_path,
                force=True,
                now=now,
                retry_delays=(0.0, 0.0),
                transport=httpx.MockTransport(handler),
            )
    assert attempts == 3
    assert exc_info.value.code == "GRAPH_API_UNAVAILABLE"
    assert FAKE_TOKEN not in exc_info.value.message
    assert FAKE_TOKEN not in caplog.text
    # Original token file preserved untouched
    assert load_token(token_path).access_token == FAKE_TOKEN


@pytest.mark.asyncio
async def test_refresh_token_auth_error_no_retry(tmp_path: Path) -> None:
    token_path = _write_token_file(tmp_path / "ig_api_token.json")
    attempts = 0

    def handler(request: httpx.Request) -> httpx.Response:
        nonlocal attempts
        attempts += 1
        return _json_response(401, {"error": {"code": 190, "message": f"expired {FAKE_TOKEN}"}})

    with pytest.raises(DaruiError) as exc_info:
        await refresh_token(
            token_path,
            force=True,
            retry_delays=(0.0, 0.0),
            transport=httpx.MockTransport(handler),
        )
    assert attempts == 1
    assert exc_info.value.code == "PAUSED_AUTH_REQUIRED"
    assert FAKE_TOKEN not in exc_info.value.message


def test_client_from_token_file(tmp_path: Path) -> None:
    token_path = _write_token_file(
        tmp_path / "ig_api_token.json",
        fb_graph_token=FAKE_FB_TOKEN,
        fb_ig_user_id=FB_IG_USER_ID,
    )
    client = IgGraphClient.from_token_file(token_path)
    assert client is not None


def test_load_token_invalid_field_variants(tmp_path: Path) -> None:
    dir_path = tmp_path / "a_dir"
    dir_path.mkdir()
    with pytest.raises(DaruiError) as exc_dir:
        load_token(dir_path)
    assert exc_dir.value.code == "TOKEN_INVALID"

    cases = [
        {"access_token": "", "ig_user_id": IG_USER_ID, "expires_at_utc": "2027-02-08T12:00:00Z"},
        {"access_token": FAKE_TOKEN, "ig_user_id": "", "expires_at_utc": "2027-02-08T12:00:00Z"},
        {"access_token": FAKE_TOKEN, "ig_user_id": IG_USER_ID, "expires_at_utc": "not-a-date"},
        {
            "access_token": FAKE_TOKEN,
            "ig_user_id": IG_USER_ID,
            "expires_at_utc": "2027-02-08T12:00:00Z",
            "fb_graph_token": 123,
        },
        {
            "access_token": FAKE_TOKEN,
            "ig_user_id": IG_USER_ID,
            "expires_at_utc": "2027-02-08T12:00:00Z",
            "fb_ig_user_id": 456,
        },
    ]
    for idx, payload in enumerate(cases):
        p = tmp_path / f"case_{idx}.json"
        p.write_text(json.dumps(payload), encoding="utf-8")
        os.chmod(p, 0o600)
        with pytest.raises(DaruiError) as exc:
            load_token(p)
        assert exc.value.code == "TOKEN_INVALID"


@pytest.mark.asyncio
async def test_refresh_token_error_branches(tmp_path: Path) -> None:
    token_path = _write_token_file(tmp_path / "ig_api_token.json")

    def redirect_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(302, headers={"Location": "https://evil.example.com/x"})

    with pytest.raises(DaruiError) as exc_redir:
        await refresh_token(
            token_path,
            force=True,
            retry_delays=(0.0, 0.0),
            transport=httpx.MockTransport(redirect_handler),
        )
    assert exc_redir.value.code == "DOMAIN_NOT_ALLOWED"

    def bad_400(request: httpx.Request) -> httpx.Response:
        return _json_response(400, {"error": {"message": "bad grant"}})

    with pytest.raises(DaruiError) as exc_400:
        await refresh_token(
            token_path,
            force=True,
            retry_delays=(0.0, 0.0),
            transport=httpx.MockTransport(bad_400),
        )
    assert exc_400.value.code == "GRAPH_API_ERROR"

    def bad_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="not-json")

    with pytest.raises(DaruiError) as exc_json:
        await refresh_token(
            token_path,
            force=True,
            retry_delays=(0.0, 0.0),
            transport=httpx.MockTransport(bad_json),
        )
    assert exc_json.value.code == "GRAPH_API_UNAVAILABLE"

    def missing_tok(request: httpx.Request) -> httpx.Response:
        return _json_response(200, {"expires_in": 3600})

    with pytest.raises(DaruiError) as exc_tok:
        await refresh_token(
            token_path,
            force=True,
            retry_delays=(0.0, 0.0),
            transport=httpx.MockTransport(missing_tok),
        )
    assert exc_tok.value.code == "TOKEN_INVALID"

    def bad_exp(request: httpx.Request) -> httpx.Response:
        return _json_response(200, {"access_token": FAKE_NEW_TOKEN, "expires_in": -1})

    with pytest.raises(DaruiError) as exc_exp:
        await refresh_token(
            token_path,
            force=True,
            retry_delays=(0.0, 0.0),
            transport=httpx.MockTransport(bad_exp),
        )
    assert exc_exp.value.code == "TOKEN_INVALID"


@pytest.mark.asyncio
async def test_client_invalid_init_and_malformed_responses() -> None:
    with pytest.raises(DaruiError) as exc1:
        IgGraphClient(access_token="", ig_user_id=IG_USER_ID)
    assert exc1.value.code == "TOKEN_INVALID"

    with pytest.raises(DaruiError) as exc2:
        IgGraphClient(access_token=FAKE_TOKEN, ig_user_id="")
    assert exc2.value.code == "TOKEN_INVALID"

    def no_id(request: httpx.Request) -> httpx.Response:
        return _json_response(200, {"ok": True})

    c_no_id = IgGraphClient(
        access_token=FAKE_TOKEN,
        ig_user_id=IG_USER_ID,
        retry_delays=(0.0, 0.0),
        transport=httpx.MockTransport(no_id),
    )
    with pytest.raises(DaruiError) as exc3:
        await c_no_id.create_media_container({"image_url": "https://cdn.example.com/a.jpg"})
    assert exc3.value.code == "GRAPH_API_UNAVAILABLE"

    with pytest.raises(DaruiError) as exc4:
        await c_no_id.publish_media_container("c1")
    assert exc4.value.code == "GRAPH_API_UNAVAILABLE"

    def non_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text="<html>oops</html>")

    c_non_json = IgGraphClient(
        access_token=FAKE_TOKEN,
        ig_user_id=IG_USER_ID,
        transport=httpx.MockTransport(non_json),
    )
    with pytest.raises(DaruiError) as exc5:
        await c_non_json.create_media_container({"image_url": "https://cdn.example.com/a.jpg"})
    assert exc5.value.code == "GRAPH_API_UNAVAILABLE"

    def list_json(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=["unexpected"])

    c_list = IgGraphClient(
        access_token=FAKE_TOKEN,
        ig_user_id=IG_USER_ID,
        transport=httpx.MockTransport(list_json),
    )
    with pytest.raises(DaruiError) as exc6:
        await c_list.create_media_container({"image_url": "https://cdn.example.com/a.jpg"})
    assert exc6.value.code == "GRAPH_API_UNAVAILABLE"

    def empty_bd(request: httpx.Request) -> httpx.Response:
        return _json_response(200, {})

    c_bd = IgGraphClient(
        access_token=FAKE_TOKEN,
        ig_user_id=IG_USER_ID,
        enable_business_discovery=True,
        fb_graph_token=FAKE_FB_TOKEN,
        fb_ig_user_id=FB_IG_USER_ID,
        transport=httpx.MockTransport(empty_bd),
    )
    assert await c_bd.business_discovery("demo_coser") is None
