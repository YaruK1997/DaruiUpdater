"""Unit tests for Jinja2 caption template engine and hashtag normalizer (FR-03, AC-11..13, EC-11..15)."""

from __future__ import annotations

import errno
import os
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from darui.core.schemas import DaruiValidationError, PostPayload
from darui.core.templates import (
    DEFAULT_TEMPLATES_DIR,
    MAX_CAPTION_LENGTH,
    build_mention_segments,
    load_template,
    normalize_hashtags,
    render_caption,
)


def _payload(**overrides: Any) -> PostPayload:
    base: dict[str, Any] = {
        "template_id": "ig_cosplay_event_v1",
        "coser_handle": "demo_coser",
        "year": 2026,
        "month_abbr": "Dec.",
        "day": 12,
        "event_code": "CWT74",
        "day_num": 1,
        "media_paths": [Path("batch/01.jpg")],
        "extra_hashtags": [],
        "mentions": [],
    }
    base.update(overrides)
    return PostPayload.model_validate(base)


def _write_template(tmp_path: Path, template_id: str, content: str) -> Path:
    path = tmp_path / f"{template_id}.yaml"
    path.write_text(content, encoding="utf-8")
    return path


def _minimal_template_yaml(
    template_id: str = "custom_v1",
    default_hashtags: str = '["#cosplay", "#{{ event_code_lower }}"]',
    body_block: str = "In Frame: @{{ coser_handle }}{% if mentions %} {{ mentions_inline }}{% endif %}",
    body_inline: str = "In Frame: @{{ coser_handle }}{% if mentions %} {{ mentions_inline }}{% endif %} {{ hashtags_inline }}",
    required_fields: str = '["coser_handle", "event_code"]',
) -> str:
    return (
        f'template_id: "{template_id}"\n'
        f"required_fields: {required_fields}\n"
        'optional_fields: ["work_name", "character_name", "extra_hashtags", "mentions"]\n'
        f"default_hashtags: {default_hashtags}\n"
        "body_block: |\n"
        f"  {body_block}\n"
        "body_inline: |\n"
        f"  {body_inline}\n"
    )


# ---------------------------------------------------------------------------
# AC-11: Normal rendering (block, inline, single @, dedup, mention_segments)
# ---------------------------------------------------------------------------


def test_ac11_block_render_dedup_and_separator() -> None:
    """AC-11: Render ig_cosplay_event_v1 in block mode with dedup and \\n\\n separator."""
    payload = _payload(
        work_name="葬送的芙莉蓮",
        character_name="芙莉蓮",
        extra_hashtags=["#Cosplay", "#cosplay", "#RoleA"],
        hashtag_placement="block",
    )
    rendered = render_caption("ig_cosplay_event_v1", payload)

    assert "@demo_coser" in rendered.text
    assert "@@demo_coser" not in rendered.text
    assert "#cwt74" in rendered.normalized_hashtags
    assert "#Cosplay" in rendered.normalized_hashtags
    assert "#cosplay" not in rendered.normalized_hashtags
    assert "#RoleA" in rendered.normalized_hashtags
    assert "#コスプレ" in rendered.normalized_hashtags
    assert rendered.normalized_hashtags == ["#Cosplay", "#RoleA", "#コスプレ", "#cwt74"]

    body, hashtag_block = rendered.text.split("\n\n", 1)
    assert "2026 Dec. 12 CWT74 Day1" in body
    assert "葬送的芙莉蓮 / 芙莉蓮" in body
    assert "In Frame: @demo_coser" in body
    assert hashtag_block == " ".join(rendered.normalized_hashtags)

    assert rendered.char_count == len(rendered.text)
    assert rendered.char_count <= MAX_CAPTION_LENGTH
    assert "{" not in rendered.text and "}" not in rendered.text
    assert rendered.mentions == []
    assert ("mention", "@demo_coser") in rendered.mention_segments
    assert "".join(chunk for _, chunk in rendered.mention_segments) == rendered.text


def test_ac11_inline_render_with_mentions_and_single_at_normalization() -> None:
    """AC-11: Inline placement joins hashtags inline and covers coser + mentions."""
    payload = _payload(
        work_name="Frieren",
        character_name=None,
        extra_hashtags=["#RoleB"],
        mentions=["friend_a", "friend_b"],
        hashtag_placement="inline",
        mention_mode="plain",
    )
    rendered = render_caption("ig_cosplay_event_v1", payload)

    assert "\n\n" not in rendered.text
    assert (
        rendered.text
        == "2026 Dec. 12 CWT74 Day1 Frieren In Frame: @demo_coser @friend_a @friend_b #RoleB #cosplay #コスプレ #cwt74"
    )
    assert rendered.mentions == ["friend_a", "friend_b"]
    mention_tokens = [txt for kind, txt in rendered.mention_segments if kind == "mention"]
    assert mention_tokens == ["@demo_coser", "@friend_a", "@friend_b"]
    assert "".join(chunk for _, chunk in rendered.mention_segments) == rendered.text


def test_ac11_character_only_and_no_optional_names_and_auto_single_at() -> None:
    """AC-11: Optional work/character omitted cleanly; leading @ never doubles to @@."""
    char_only = _payload(work_name=None, character_name="芙莉蓮")
    rendered_block = render_caption("ig_cosplay_event_v1", char_only, hashtag_placement="block")
    assert "\n芙莉蓮\nIn Frame: @demo_coser\n\n" in rendered_block.text

    rendered_inline = render_caption("ig_cosplay_event_v1", char_only, hashtag_placement="inline")
    assert "Day1 芙莉蓮 In Frame: @demo_coser" in rendered_inline.text

    # Leading single '@' stripped before rendering when bypassing Pydantic via model_construct
    raw_payload = PostPayload.model_construct(
        template_id="ig_cosplay_event_v1",
        coser_handle="@demo_coser",
        year=2026,
        month_abbr="Dec.",
        day=12,
        event_code="CWT74",
        day_num=1,
        work_name=None,
        character_name=None,
        extra_hashtags=["RoleX"],
        mentions=["@buddy_1"],
        hashtag_placement="block",
        mention_mode="typeahead",
    )
    rendered_single_at = render_caption("ig_cosplay_event_v1", raw_payload)
    assert "@demo_coser @buddy_1" in rendered_single_at.text
    assert "@@" not in rendered_single_at.text
    assert rendered_single_at.mentions == ["buddy_1"]
    assert "#RoleX" in rendered_single_at.normalized_hashtags


def test_ac11_load_default_template_and_mention_segment_email_exclusion() -> None:
    """AC-11: Default template loads cleanly and mention segment ignores email '@'."""
    tpl = load_template("ig_cosplay_event_v1", templates_dir=DEFAULT_TEMPLATES_DIR)
    assert tpl.template_id == "ig_cosplay_event_v1"
    assert "coser_handle" in tpl.required_fields
    assert "#{{ event_code_lower }}" in tpl.default_hashtags

    segs = build_mention_segments("contact a@b.com and @coser_1")
    assert segs == [
        ("text", "contact a@b.com and "),
        ("mention", "@coser_1"),
    ]


# ---------------------------------------------------------------------------
# AC-12, EC-11, EC-12: Hashtag count 0/31, mentions 21, caption 2201
# ---------------------------------------------------------------------------


def test_ec11_ac12_zero_hashtags_rejected(tmp_path: Path) -> None:
    """EC-11 / AC-12: Zero deduplicated hashtags raises HASHTAG_COUNT_OUT_OF_RANGE."""
    _write_template(tmp_path, "empty_tags", _minimal_template_yaml("empty_tags", default_hashtags="[]"))
    payload = _payload(template_id="empty_tags", extra_hashtags=[])

    with pytest.raises(DaruiValidationError) as exc_info:
        render_caption("empty_tags", payload, templates_dir=tmp_path)

    assert exc_info.value.code == "HASHTAG_COUNT_OUT_OF_RANGE"
    assert exc_info.value.to_envelope().status == "validation_error"


def test_ec12_ac12_31_hashtags_rejected() -> None:
    """EC-12 / AC-12: 31 unique hashtags raises HASHTAG_COUNT_OUT_OF_RANGE."""
    # ig_cosplay_event_v1 contributes 3 defaults (#cosplay, #コスプレ, #cwt74) + 28 extras = 31
    extras = [f"#tag{i}" for i in range(28)]
    payload = _payload(extra_hashtags=extras)

    with pytest.raises(DaruiValidationError) as exc_info:
        render_caption("ig_cosplay_event_v1", payload)

    assert exc_info.value.code == "HASHTAG_COUNT_OUT_OF_RANGE"


def test_ec12_ac12_30_hashtags_allowed_with_dedup() -> None:
    """EC-12 / AC-12: Exactly 30 unique hashtags (even with duplicate inputs) succeeds."""
    extras = [f"#tag{i}" for i in range(27)] + ["#COSPLAY", "#cwt74"]
    payload = _payload(extra_hashtags=extras)
    rendered = render_caption("ig_cosplay_event_v1", payload)
    assert len(rendered.normalized_hashtags) == 30


def test_ec12_ac12_21_mentions_rejected() -> None:
    """EC-12 / AC-12: 21 mentions raises MENTION_LIMIT_EXCEEDED."""
    raw_payload = PostPayload.model_construct(
        template_id="ig_cosplay_event_v1",
        coser_handle="demo_coser",
        year=2026,
        month_abbr="Dec.",
        day=12,
        event_code="CWT74",
        day_num=1,
        work_name=None,
        character_name=None,
        extra_hashtags=[],
        mentions=[f"user_{i}" for i in range(21)],
        hashtag_placement="block",
        mention_mode="typeahead",
    )

    with pytest.raises(DaruiValidationError) as exc_info:
        render_caption("ig_cosplay_event_v1", raw_payload)

    assert exc_info.value.code == "MENTION_LIMIT_EXCEEDED"


def test_ec12_ac13_caption_2201_chars_rejected(tmp_path: Path) -> None:
    """EC-12 / AC-13: Caption with len(text) == 2201 raises CAPTION_TOO_LONG."""
    _write_template(
        tmp_path,
        "long_tpl",
        _minimal_template_yaml(
            "long_tpl",
            default_hashtags='["#a"]',
            body_block="{{ work_name }}",
            body_inline="{{ work_name }} {{ hashtags_inline }}",
        ),
    )
    # body + "\n\n" + "#a" == body_len + 4 -> 2197 + 4 = 2201
    raw_payload = PostPayload.model_construct(
        template_id="long_tpl",
        coser_handle="demo_coser",
        year=2026,
        month_abbr="Dec.",
        day=12,
        event_code="CWT74",
        day_num=1,
        work_name="x" * 2197,
        character_name=None,
        extra_hashtags=[],
        mentions=[],
        hashtag_placement="block",
        mention_mode="typeahead",
    )

    with pytest.raises(DaruiValidationError) as exc_info:
        render_caption("long_tpl", raw_payload, templates_dir=tmp_path)

    assert exc_info.value.code == "CAPTION_TOO_LONG"

    # Boundary: exactly 2200 chars passes
    raw_payload_2200 = raw_payload.model_copy(update={"work_name": "x" * 2196})
    ok = render_caption("long_tpl", raw_payload_2200, templates_dir=tmp_path)
    assert ok.char_count == 2200


# ---------------------------------------------------------------------------
# AC-13, EC-13: Braces, Jinja2 syntax errors, StrictUndefined, bad hashtags
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("field_name", ["work_name", "character_name"])
def test_ec13_ac13_braces_in_optional_fields_rejected(field_name: str) -> None:
    """EC-13 / AC-13: Braces in work_name or character_name raise UNRESOLVED_TEMPLATE_BRACE."""
    kwargs: dict[str, Any] = {
        "template_id": "ig_cosplay_event_v1",
        "coser_handle": "demo_coser",
        "year": 2026,
        "month_abbr": "Dec.",
        "day": 12,
        "event_code": "CWT74",
        "day_num": 1,
        "work_name": None,
        "character_name": None,
        "extra_hashtags": [],
        "mentions": [],
        "hashtag_placement": "block",
        "mention_mode": "typeahead",
    }
    kwargs[field_name] = "literal {brace}"
    raw_payload = PostPayload.model_construct(**kwargs)

    with pytest.raises(DaruiValidationError) as exc_info:
        render_caption("ig_cosplay_event_v1", raw_payload)

    assert exc_info.value.code == "UNRESOLVED_TEMPLATE_BRACE"


def test_ec13_ac13_unresolved_single_brace_in_template_and_hashtag(tmp_path: Path) -> None:
    """EC-13 / AC-13: Unresolved single brace in rendered output or hashtag is rejected."""
    _write_template(
        tmp_path,
        "brace_body",
        _minimal_template_yaml("brace_body", body_block="Hello {name} @{{ coser_handle }}"),
    )
    with pytest.raises(DaruiValidationError) as exc_info:
        render_caption("brace_body", _payload(template_id="brace_body"), templates_dir=tmp_path)
    assert exc_info.value.code == "UNRESOLVED_TEMPLATE_BRACE"

    _write_template(
        tmp_path,
        "brace_tag",
        _minimal_template_yaml("brace_tag", default_hashtags='["#{event_code_lower}"]'),
    )
    with pytest.raises(DaruiValidationError) as exc_info:
        render_caption("brace_tag", _payload(template_id="brace_tag"), templates_dir=tmp_path)
    assert exc_info.value.code == "UNRESOLVED_TEMPLATE_BRACE"


def test_ec13_jinja_syntax_error_and_strict_undefined(tmp_path: Path) -> None:
    """EC-13: Jinja2 syntax errors and StrictUndefined variables raise TEMPLATE_SYNTAX_ERROR."""
    _write_template(
        tmp_path,
        "bad_syntax",
        _minimal_template_yaml("bad_syntax", body_block="{% if coser_handle %}missing endif"),
    )
    with pytest.raises(DaruiValidationError) as exc_info:
        load_template("bad_syntax", templates_dir=tmp_path)
    assert exc_info.value.code == "TEMPLATE_SYNTAX_ERROR"

    _write_template(
        tmp_path,
        "undef_var",
        _minimal_template_yaml("undef_var", body_block="Hi {{ does_not_exist }}"),
    )
    with pytest.raises(DaruiValidationError) as exc_info:
        render_caption("undef_var", _payload(template_id="undef_var"), templates_dir=tmp_path)
    assert exc_info.value.code == "TEMPLATE_SYNTAX_ERROR"


def test_ec13_malformed_yaml_and_schema_errors(tmp_path: Path) -> None:
    """EC-13: Malformed YAML or missing required template keys raise TEMPLATE_SYNTAX_ERROR."""
    _write_template(tmp_path, "bad_yaml", "template_id: [unclosed\n")
    with pytest.raises(DaruiValidationError) as exc_info:
        load_template("bad_yaml", templates_dir=tmp_path)
    assert exc_info.value.code == "TEMPLATE_SYNTAX_ERROR"

    _write_template(tmp_path, "not_mapping", "- item1\n- item2\n")
    with pytest.raises(DaruiValidationError) as exc_info:
        load_template("not_mapping", templates_dir=tmp_path)
    assert exc_info.value.code == "TEMPLATE_SYNTAX_ERROR"

    _write_template(tmp_path, "id_mismatch", _minimal_template_yaml("other_id"))
    with pytest.raises(DaruiValidationError) as exc_info:
        load_template("id_mismatch", templates_dir=tmp_path)
    assert exc_info.value.code == "TEMPLATE_SYNTAX_ERROR"

    _write_template(tmp_path, "no_body", 'template_id: "no_body"\nbody_inline: "x"\n')
    with pytest.raises(DaruiValidationError) as exc_info:
        load_template("no_body", templates_dir=tmp_path)
    assert exc_info.value.code == "TEMPLATE_SYNTAX_ERROR"

    _write_template(tmp_path, "no_inline", 'template_id: "no_inline"\nbody_block: "x"\n')
    with pytest.raises(DaruiValidationError) as exc_info:
        load_template("no_inline", templates_dir=tmp_path)
    assert exc_info.value.code == "TEMPLATE_SYNTAX_ERROR"

    _write_template(
        tmp_path,
        "bad_tags_type",
        'template_id: "bad_tags_type"\ndefault_hashtags: "not_a_list"\nbody_block: "x"\nbody_inline: "x"\n',
    )
    with pytest.raises(DaruiValidationError) as exc_info:
        load_template("bad_tags_type", templates_dir=tmp_path)
    assert exc_info.value.code == "TEMPLATE_SYNTAX_ERROR"


def test_ec13_invalid_hashtags_and_render_options(tmp_path: Path) -> None:
    """EC-13: Invalid hashtag regex, empty tags, and invalid render options are rejected."""
    for bad_tag in ["", "   ", "#", "#has space", "#two#hashes", "#" + "a" * 61]:
        with pytest.raises(DaruiValidationError) as exc_info:
            normalize_hashtags([bad_tag])
        assert exc_info.value.code == "INVALID_FORMAT"

    with pytest.raises(DaruiValidationError) as exc_info:
        normalize_hashtags([123])  # type: ignore[list-item]
    assert exc_info.value.code == "INVALID_TYPE"

    # Non-string mention/handle/placement/mention_mode guards
    payload = _payload()
    with pytest.raises(DaruiValidationError) as exc_info:
        render_caption("ig_cosplay_event_v1", payload, hashtag_placement="footer")  # type: ignore[arg-type]
    assert exc_info.value.code == "INVALID_FORMAT"

    with pytest.raises(DaruiValidationError) as exc_info:
        render_caption("ig_cosplay_event_v1", payload, mention_mode="auto")  # type: ignore[arg-type]
    assert exc_info.value.code == "INVALID_FORMAT"

    bad_mentions_type = payload.model_copy(update={"mentions": "not_a_list"})
    with pytest.raises(DaruiValidationError) as exc_info:
        render_caption("ig_cosplay_event_v1", bad_mentions_type)
    assert exc_info.value.code == "INVALID_TYPE"

    bad_handle_type = payload.model_copy(update={"coser_handle": 123})
    with pytest.raises(DaruiValidationError) as exc_info:
        render_caption("ig_cosplay_event_v1", bad_handle_type)
    assert exc_info.value.code == "INVALID_TYPE"

    missing_req = payload.model_copy(update={"event_code": ""})
    with pytest.raises(DaruiValidationError) as exc_info:
        render_caption("ig_cosplay_event_v1", missing_req)
    assert exc_info.value.code == "FIELD_REQUIRED"


def test_ec13_jinja_sandbox_blocks_unsafe_attribute_access(tmp_path: Path) -> None:
    """EC-13: SandboxedEnvironment blocks private/dunder attribute traversal."""
    _write_template(
        tmp_path,
        "sandbox_test",
        _minimal_template_yaml("sandbox_test", body_block="{{ coser_handle.__class__.__mro__ }}"),
    )
    with pytest.raises(DaruiValidationError) as exc_info:
        render_caption("sandbox_test", _payload(template_id="sandbox_test"), templates_dir=tmp_path)
    assert exc_info.value.code == "TEMPLATE_SYNTAX_ERROR"


# ---------------------------------------------------------------------------
# EC-14: Template not found / traversal
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("bad_id", ["nonexistent", "../secret", "sub/tpl", "sub\\tpl", ""])
def test_ec14_template_not_found(tmp_path: Path, bad_id: str) -> None:
    """EC-14: Missing or traversal template_id raises TEMPLATE_NOT_FOUND."""
    with pytest.raises(DaruiValidationError) as exc_info:
        load_template(bad_id, templates_dir=tmp_path)
    assert exc_info.value.code == "TEMPLATE_NOT_FOUND"


# ---------------------------------------------------------------------------
# EC-15: Template permission denied
# ---------------------------------------------------------------------------


def test_ec15_template_permission_denied(tmp_path: Path) -> None:
    """EC-15: Unreadable template file or directory raises TEMPLATE_PERMISSION_DENIED."""
    tpl_path = _write_template(tmp_path, "locked_tpl", _minimal_template_yaml("locked_tpl"))

    with patch.object(Path, "read_text", side_effect=PermissionError(errno.EACCES, "denied", str(tpl_path))):
        with pytest.raises(DaruiValidationError) as exc_info:
            load_template("locked_tpl", templates_dir=tmp_path)
        assert exc_info.value.code == "TEMPLATE_PERMISSION_DENIED"

    with patch.object(Path, "resolve", side_effect=PermissionError(errno.EACCES, "dir denied", str(tmp_path))):
        with pytest.raises(DaruiValidationError) as exc_info:
            load_template("locked_tpl", templates_dir=tmp_path)
        assert exc_info.value.code == "TEMPLATE_PERMISSION_DENIED"

    with patch.object(
        Path, "read_text", side_effect=OSError(errno.EPERM, "operation not permitted", str(tpl_path))
    ):
        with pytest.raises(DaruiValidationError) as exc_info:
            load_template("locked_tpl", templates_dir=tmp_path)
        assert exc_info.value.code == "TEMPLATE_PERMISSION_DENIED"

    with patch.object(
        Path, "read_text", side_effect=OSError(errno.EIO, "io error", str(tpl_path))
    ):
        with pytest.raises(DaruiValidationError) as exc_info:
            load_template("locked_tpl", templates_dir=tmp_path)
        assert exc_info.value.code == "TEMPLATE_SYNTAX_ERROR"

    # Real chmod check skipped if running as root
    if os.geteuid() != 0:
        tpl_path.chmod(0o000)
        try:
            with pytest.raises(DaruiValidationError) as exc_info:
                load_template("locked_tpl", templates_dir=tmp_path)
            assert exc_info.value.code == "TEMPLATE_PERMISSION_DENIED"
        finally:
            tpl_path.chmod(0o644)
