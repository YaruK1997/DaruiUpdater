"""Jinja2 sandboxed caption template engine and hashtag normalizer (FR-03, §4.6, §4.7)."""

from __future__ import annotations

import errno
import re
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

import yaml
from jinja2 import StrictUndefined, TemplateError, TemplateSyntaxError
from jinja2.sandbox import SandboxedEnvironment

from darui.core.schemas import (
    HASHTAG_PATTERN,
    DaruiValidationError,
    PostPayload,
    build_single_error_envelope,
    validate_handle,
)

DEFAULT_TEMPLATES_DIR = Path(__file__).resolve().parents[3] / "templates"

MAX_CAPTION_LENGTH = 2200
MIN_HASHTAGS = 1
MAX_HASHTAGS = 30
MAX_MENTIONS = 20

_MENTION_SEGMENT_RE = re.compile(r"(?<![A-Za-z0-9._@])@[A-Za-z0-9._]+")
_ALLOWED_PLACEMENTS = frozenset({"block", "inline"})
_ALLOWED_MENTION_MODES = frozenset({"typeahead", "plain"})

_JINJA_ENV = SandboxedEnvironment(
    undefined=StrictUndefined,
    autoescape=False,
)


@dataclass(frozen=True, slots=True)
class CaptionTemplate:
    """Validated YAML caption template definition (§4.6)."""

    template_id: str
    required_fields: tuple[str, ...]
    optional_fields: tuple[str, ...]
    default_hashtags: tuple[str, ...]
    body_block: str
    body_inline: str


@dataclass(frozen=True, slots=True)
class RenderedCaption:
    """Rendered Instagram caption with normalized hashtags and mention segments (§4.7)."""

    text: str
    char_count: int
    normalized_hashtags: list[str]
    mentions: list[str]
    mention_segments: list[tuple[Literal["text", "mention"], str]]


def _raise_error(
    code: str,
    field: str | None,
    message: str,
    expected_format: str | None = None,
) -> None:
    raise DaruiValidationError(
        build_single_error_envelope(
            code=code,
            field=field,
            message=message,
            expected_format=expected_format,
        )
    )


def _assert_no_braces(text: str, *, field: str) -> None:
    if "{" in text or "}" in text:
        _raise_error(
            "UNRESOLVED_TEMPLATE_BRACE",
            field,
            f"{field} 不可包含 '{{' 或 '}}'",
        )


def _validate_str_list(value: Any, *, field: str, default_empty: bool = False) -> tuple[str, ...]:
    if value is None and default_empty:
        return ()
    if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
        _raise_error(
            "TEMPLATE_SYNTAX_ERROR",
            field,
            f"範本欄位 {field!r} 必須為字串陣列",
        )
    return tuple(value)


def _validate_template_id(template_id: Any) -> str:
    if (
        not isinstance(template_id, str)
        or not template_id.strip()
        or "/" in template_id
        or "\\" in template_id
        or ".." in template_id
    ):
        _raise_error(
            "TEMPLATE_NOT_FOUND",
            "template_id",
            f"找不到文案範本：{template_id!r}",
        )
    return template_id


def _compile_jinja(source: str, *, label: str) -> Any:
    try:
        return _JINJA_ENV.from_string(source)
    except (TemplateSyntaxError, TemplateError) as exc:
        _raise_error(
            "TEMPLATE_SYNTAX_ERROR",
            "template",
            f"範本語法錯誤 ({label}): {exc}",
        )


def load_template(
    template_id: str,
    templates_dir: Path | str = DEFAULT_TEMPLATES_DIR,
) -> CaptionTemplate:
    """Load and validate a YAML caption template by ``template_id`` (EC-13..EC-15)."""
    tid = _validate_template_id(template_id)

    try:
        base = Path(templates_dir).expanduser().resolve()
    except PermissionError as exc:
        _raise_error(
            "TEMPLATE_PERMISSION_DENIED",
            "templates_dir",
            f"範本目錄無讀取權限：{templates_dir} ({exc})",
        )

    candidate = (base / f"{tid}.yaml").resolve()
    try:
        candidate.relative_to(base)
    except ValueError:
        _raise_error(
            "TEMPLATE_NOT_FOUND",
            "template_id",
            f"找不到文案範本：{tid!r}",
        )

    try:
        raw_text = candidate.read_text(encoding="utf-8")
    except PermissionError as exc:
        _raise_error(
            "TEMPLATE_PERMISSION_DENIED",
            "template_id",
            f"範本檔無讀取權限：{candidate} ({exc})",
        )
    except (FileNotFoundError, IsADirectoryError):
        _raise_error(
            "TEMPLATE_NOT_FOUND",
            "template_id",
            f"找不到文案範本：{tid!r}",
        )
    except (OSError, UnicodeDecodeError) as exc:
        if isinstance(exc, OSError) and exc.errno in (errno.EACCES, errno.EPERM):
            _raise_error(
                "TEMPLATE_PERMISSION_DENIED",
                "template_id",
                f"範本檔無讀取權限：{candidate} ({exc})",
            )
        _raise_error(
            "TEMPLATE_SYNTAX_ERROR",
            "template",
            f"無法讀取範本檔 {candidate}: {exc}",
        )

    try:
        data = yaml.safe_load(raw_text)
    except yaml.YAMLError as exc:
        _raise_error(
            "TEMPLATE_SYNTAX_ERROR",
            "template",
            f"範本 YAML 解析失敗 ({tid}): {exc}",
        )

    if not isinstance(data, dict):
        _raise_error(
            "TEMPLATE_SYNTAX_ERROR",
            "template",
            f"範本 {tid!r} 根節點必須為 YAML mapping",
        )

    declared_id = data.get("template_id")
    if not isinstance(declared_id, str) or not declared_id.strip() or declared_id != tid:
        _raise_error(
            "TEMPLATE_SYNTAX_ERROR",
            "template_id",
            f"範本 template_id {declared_id!r} 與檔名 {tid!r} 不符",
        )

    required_fields = _validate_str_list(
        data.get("required_fields"), field="required_fields", default_empty=True
    )
    optional_fields = _validate_str_list(
        data.get("optional_fields"), field="optional_fields", default_empty=True
    )
    default_hashtags = _validate_str_list(
        data.get("default_hashtags"), field="default_hashtags", default_empty=True
    )

    body_block = data.get("body_block")
    if not isinstance(body_block, str) or not body_block.strip():
        _raise_error(
            "TEMPLATE_SYNTAX_ERROR",
            "body_block",
            f"範本 {tid!r} 缺少有效的 body_block",
        )

    body_inline = data.get("body_inline")
    if not isinstance(body_inline, str) or not body_inline.strip():
        _raise_error(
            "TEMPLATE_SYNTAX_ERROR",
            "body_inline",
            f"範本 {tid!r} 缺少有效的 body_inline",
        )

    # Eagerly validate Jinja2 syntax across body and default hashtags.
    _compile_jinja(body_block, label="body_block")
    _compile_jinja(body_inline, label="body_inline")
    for idx, tag_expr in enumerate(default_hashtags):
        _compile_jinja(tag_expr, label=f"default_hashtags[{idx}]")

    return CaptionTemplate(
        template_id=declared_id,
        required_fields=required_fields,
        optional_fields=optional_fields,
        default_hashtags=default_hashtags,
        body_block=body_block,
        body_inline=body_inline,
    )


def _normalize_render_handle(value: Any, *, field: str) -> str:
    if not isinstance(value, str):
        _raise_error("INVALID_TYPE", field, f"{field} 必須為字串")
    cleaned = value.strip().removeprefix("@")
    return validate_handle(cleaned, field=field)


def _render_jinja(template_str: str, context: dict[str, Any], *, label: str) -> str:
    compiled = _compile_jinja(template_str, label=label)
    try:
        return compiled.render(**context)
    except TemplateError as exc:
        _raise_error(
            "TEMPLATE_SYNTAX_ERROR",
            "template",
            f"範本渲染失敗 ({label}): {exc}",
        )


def normalize_hashtags(raw_tags: Sequence[str]) -> list[str]:
    """Validate and case-insensitively deduplicate hashtags preserving first-seen casing."""
    normalized: list[str] = []
    seen: set[str] = set()

    for idx, raw_tag in enumerate(raw_tags):
        field = f"hashtags.{idx}"
        if not isinstance(raw_tag, str):
            _raise_error("INVALID_TYPE", field, "Hashtag 必須為字串")
        _assert_no_braces(raw_tag, field=field)
        stripped = raw_tag.strip()
        if not stripped:
            _raise_error(
                "INVALID_FORMAT",
                field,
                "Hashtag 不可為空",
                "^#[^\\s#]{1,60}$",
            )
        tag = stripped if stripped.startswith("#") else f"#{stripped}"
        if not HASHTAG_PATTERN.match(tag):
            _raise_error(
                "INVALID_FORMAT",
                field,
                f"Hashtag 格式無效：{raw_tag!r}",
                "^#[^\\s#]{1,60}$",
            )
        key = tag.casefold()
        if key in seen:
            continue
        seen.add(key)
        normalized.append(tag)

    if not (MIN_HASHTAGS <= len(normalized) <= MAX_HASHTAGS):
        _raise_error(
            "HASHTAG_COUNT_OUT_OF_RANGE",
            "hashtags",
            f"去重後 Hashtag 數量必須介於 {MIN_HASHTAGS}..{MAX_HASHTAGS}，目前為 {len(normalized)}",
            f"{MIN_HASHTAGS}..{MAX_HASHTAGS} items",
        )
    return normalized


def build_mention_segments(text: str) -> list[tuple[Literal["text", "mention"], str]]:
    """Split rendered caption text into ``('text' | 'mention', chunk)`` segments."""
    segments: list[tuple[Literal["text", "mention"], str]] = []
    cursor = 0
    for match in _MENTION_SEGMENT_RE.finditer(text):
        start, end = match.span()
        if start > cursor:
            segments.append(("text", text[cursor:start]))
        segments.append(("mention", match.group(0)))
        cursor = end
    if cursor < len(text):
        segments.append(("text", text[cursor:]))
    return segments


def render_caption(
    template_id: str,
    payload: PostPayload,
    *,
    templates_dir: Path | str = DEFAULT_TEMPLATES_DIR,
    hashtag_placement: Literal["block", "inline"] | None = None,
    mention_mode: Literal["typeahead", "plain"] | None = None,
) -> RenderedCaption:
    """Render ``payload`` with ``template_id`` via Jinja2 ``SandboxedEnvironment`` (FR-03)."""
    template = load_template(template_id, templates_dir=templates_dir)

    placement = payload.hashtag_placement if hashtag_placement is None else hashtag_placement
    if placement not in _ALLOWED_PLACEMENTS:
        _raise_error(
            "INVALID_FORMAT",
            "hashtag_placement",
            f"不合法的 hashtag_placement：{placement!r}",
            "block | inline",
        )

    resolved_mention_mode = payload.mention_mode if mention_mode is None else mention_mode
    if resolved_mention_mode not in _ALLOWED_MENTION_MODES:
        _raise_error(
            "INVALID_FORMAT",
            "mention_mode",
            f"不合法的 mention_mode：{resolved_mention_mode!r}",
            "typeahead | plain",
        )

    raw_mentions = payload.mentions
    if not isinstance(raw_mentions, list):
        _raise_error("INVALID_TYPE", "mentions", "mentions 必須為陣列")
    if len(raw_mentions) > MAX_MENTIONS:
        _raise_error(
            "MENTION_LIMIT_EXCEEDED",
            "mentions",
            f"mentions 數量上限為 {MAX_MENTIONS}，目前為 {len(raw_mentions)}",
            f"0..{MAX_MENTIONS} items",
        )

    coser_handle = _normalize_render_handle(payload.coser_handle, field="coser_handle")
    normalized_mentions = [
        _normalize_render_handle(item, field=f"mentions.{idx}")
        for idx, item in enumerate(raw_mentions)
    ]

    if payload.work_name is not None:
        _assert_no_braces(str(payload.work_name), field="work_name")
    if payload.character_name is not None:
        _assert_no_braces(str(payload.character_name), field="character_name")

    context: dict[str, Any] = {
        "coser_handle": coser_handle,
        "year": payload.year,
        "month_abbr": payload.month_abbr,
        "day": payload.day,
        "event_code": payload.event_code,
        "event_code_lower": payload.event_code.lower(),
        "day_num": payload.day_num,
        "work_name": payload.work_name,
        "character_name": payload.character_name,
        "extra_hashtags": list(payload.extra_hashtags),
        "mentions": normalized_mentions,
        "mentions_inline": " ".join(f"@{m}" for m in normalized_mentions),
        "hashtag_placement": placement,
        "mention_mode": resolved_mention_mode,
    }

    for req_field in template.required_fields:
        value = context.get(req_field)
        if value is None or (isinstance(value, str) and not value.strip()):
            _raise_error(
                "FIELD_REQUIRED",
                req_field,
                f"缺少範本必填欄位：{req_field!r}",
            )

    rendered_defaults = [
        _render_jinja(tag_expr, context, label=f"default_hashtags[{idx}]")
        for idx, tag_expr in enumerate(template.default_hashtags)
    ]
    # Place extra_hashtags before default_hashtags so user-specified casing
    # (e.g. '#Cosplay' in AC-11) wins over lowercase template defaults ('#cosplay').
    merged_raw_tags = [*payload.extra_hashtags, *rendered_defaults]
    normalized_hashtags = normalize_hashtags(merged_raw_tags)

    hashtags_joined = " ".join(normalized_hashtags)
    context["hashtags_inline"] = hashtags_joined

    if placement == "block":
        body = _render_jinja(template.body_block, context, label="body_block").strip()
        _assert_no_braces(body, field="caption")
        text = f"{body}\n\n{hashtags_joined}"
    else:
        text = _render_jinja(template.body_inline, context, label="body_inline").strip()

    _assert_no_braces(text, field="caption")

    char_count = len(text)
    if char_count > MAX_CAPTION_LENGTH:
        _raise_error(
            "CAPTION_TOO_LONG",
            "caption",
            f"文案長度上限為 {MAX_CAPTION_LENGTH} 字元，目前為 {char_count}",
            f"<= {MAX_CAPTION_LENGTH} chars",
        )

    mention_segments = build_mention_segments(text)

    return RenderedCaption(
        text=text,
        char_count=char_count,
        normalized_hashtags=normalized_hashtags,
        mentions=normalized_mentions,
        mention_segments=mention_segments,
    )
