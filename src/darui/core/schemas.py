"""Strict Pydantic v2 schemas and unified validation error envelopes (FR-02, §4.1–§4.3)."""

from __future__ import annotations

import datetime as dt
import math
import re
from pathlib import Path
from typing import Any, ClassVar, Literal, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    ValidationError as PydanticValidationError,
    field_validator,
    model_validator,
)

HANDLE_PATTERN = re.compile(r"^[A-Za-z0-9._]{1,30}$")
HANDLE_EXPECTED_FORMAT = "^[A-Za-z0-9._]{1,30}$ (no '..', no trailing '.')"

EVENT_CODE_PATTERN = re.compile(r"^[A-Za-z]{1,8}[0-9]{1,4}$")
HASHTAG_PATTERN = re.compile(r"^#[^\s#]{1,60}$")

MONTH_ABBR_TO_NUM: dict[str, int] = {
    "Jan.": 1,
    "Feb.": 2,
    "Mar.": 3,
    "Apr.": 4,
    "May": 5,
    "June": 6,
    "July": 7,
    "Aug.": 8,
    "Sept": 9,
    "Oct.": 10,
    "Nov.": 11,
    "Dec.": 12,
}
ALLOWED_MONTH_ABBRS: tuple[str, ...] = tuple(MONTH_ABBR_TO_NUM.keys())

ALLOWED_MEDIA_EXTENSIONS: frozenset[str] = frozenset(
    {".jpg", ".jpeg", ".png", ".webp", ".heic"}
)

BATCH_META_ALLOWED_KEYS: frozenset[str] = frozenset(
    {
        "template_id",
        "coser_handle",
        "year",
        "month_abbr",
        "day",
        "event_code",
        "day_num",
        "extra_hashtags",
        "collaborator",
        "photo_tag_handle",
        "photo_tag_scope",
        "aspect_ratio",
        "schedule_mode",
        "schedule_at",
        "schedule_start",
        "schedule_interval_hours",
    }
)

_TYPE_ERROR_PREFIXES = (
    "int_",
    "float_",
    "bool_",
    "string_type",
    "list_type",
    "dict_type",
    "bytes_type",
    "literal_error",
    "model_type",
)
_RANGE_ERROR_TYPES = frozenset(
    {
        "greater_than",
        "greater_than_equal",
        "less_than",
        "less_than_equal",
        "too_short",
        "too_long",
        "string_too_short",
        "string_too_long",
    }
)
_REQUIRED_POST_FIELDS: frozenset[str] = frozenset(
    {"coser_handle", "year", "month_abbr", "day", "event_code", "day_num", "media_paths"}
)


class ValidationErrorDetail(BaseModel):
    """Single validation error item inside ``ValidationErrorEnvelope`` (§4.3)."""

    model_config = ConfigDict(strict=True, extra="forbid")

    field: str | None = None
    code: str
    message: str
    expected_format: str | None = None


class ValidationErrorEnvelope(BaseModel):
    """Unified JSON error envelope serialized at CLI/TUI boundaries (§4.3)."""

    model_config = ConfigDict(strict=True, extra="forbid")

    status: Literal["validation_error"] = "validation_error"
    errors: list[ValidationErrorDetail]

    def to_dict(self) -> dict[str, Any]:
        return self.model_dump(mode="json")

    def to_json(self) -> str:
        return self.model_dump_json()


def build_error_envelope(
    errors: list[ValidationErrorDetail],
) -> ValidationErrorEnvelope:
    """Build a ``ValidationErrorEnvelope`` from a list of error details."""
    return ValidationErrorEnvelope(errors=errors)


def build_single_error_envelope(
    code: str,
    field: str | None,
    message: str,
    expected_format: str | None = None,
) -> ValidationErrorEnvelope:
    """Build a ``ValidationErrorEnvelope`` containing a single error detail."""
    return ValidationErrorEnvelope(
        errors=[
            ValidationErrorDetail(
                field=field,
                code=code,
                message=message,
                expected_format=expected_format,
            )
        ]
    )


class DaruiError(Exception):
    """Base structured exception carrying error code, field, and message (§4.3)."""

    def __init__(
        self,
        code: str,
        message: str,
        field: str | None = None,
        expected_format: str | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.field = field
        self.message = message
        self.expected_format = expected_format

    def to_envelope(self) -> ValidationErrorEnvelope:
        return build_single_error_envelope(
            code=self.code,
            field=self.field,
            message=self.message,
            expected_format=self.expected_format,
        )

    def to_json(self) -> str:
        return self.to_envelope().to_json()


class DaruiValidationError(DaruiError):
    """Structured validation exception wrapping a ``ValidationErrorEnvelope`` (§4.3)."""

    def __init__(self, envelope: ValidationErrorEnvelope) -> None:
        self.envelope = envelope
        first = envelope.errors[0] if envelope.errors else None
        super().__init__(
            code=first.code if first else "VALIDATION_ERROR",
            message=first.message if first else "Validation failed",
            field=first.field if first else None,
            expected_format=first.expected_format if first else None,
        )

    def to_envelope(self) -> ValidationErrorEnvelope:
        return self.envelope


def _raise_validation_error(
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


def _map_pydantic_error_detail(
    err: dict[str, Any],
    *,
    required_fields: frozenset[str],
) -> ValidationErrorDetail:
    loc_parts = [str(part) for part in err.get("loc", ())]
    field_name = ".".join(loc_parts) if loc_parts else None
    err_type = str(err.get("type", ""))
    raw_input = err.get("input")
    message = str(err.get("msg", "Validation failed"))

    if err_type == "missing":
        code = "FIELD_REQUIRED"
    elif err_type == "extra_forbidden":
        code = "UNKNOWN_META_KEY"
    elif field_name in required_fields and (
        raw_input is None or (isinstance(raw_input, str) and not raw_input.strip())
    ):
        code = "FIELD_REQUIRED"
    elif err_type in _RANGE_ERROR_TYPES:
        code = "OUT_OF_RANGE"
    elif err_type.startswith(_TYPE_ERROR_PREFIXES):
        code = "INVALID_TYPE"
    else:
        code = "INVALID_FORMAT"

    return ValidationErrorDetail(field=field_name, code=code, message=message)


def _pydantic_error_to_darui(
    exc: PydanticValidationError,
    *,
    required_fields: frozenset[str] = frozenset(),
) -> DaruiValidationError:
    details = [
        _map_pydantic_error_detail(err, required_fields=required_fields)
        for err in exc.errors()
    ]
    return DaruiValidationError(build_error_envelope(details))


class _StrictDaruiModel(BaseModel):
    """Base model enforcing strict mode, no extra keys, and DaruiValidationError."""

    model_config = ConfigDict(strict=True, extra="forbid")
    _required_field_names: ClassVar[frozenset[str]] = frozenset()

    def __init__(self, **data: Any) -> None:
        try:
            super().__init__(**data)
        except PydanticValidationError as exc:
            raise _pydantic_error_to_darui(
                exc, required_fields=type(self)._required_field_names
            ) from exc

    @classmethod
    def model_validate(cls, obj: Any, **kwargs: Any) -> Self:
        try:
            return super().model_validate(obj, **kwargs)
        except PydanticValidationError as exc:
            raise _pydantic_error_to_darui(
                exc, required_fields=cls._required_field_names
            ) from exc


def validate_handle(value: Any, *, field: str = "coser_handle") -> str:
    """Strictly validate an IG handle without leading ``@`` (§1.4, FR-02)."""
    if value is None:
        _raise_validation_error("FIELD_REQUIRED", field, "Handle 不可為空", HANDLE_EXPECTED_FORMAT)
    if not isinstance(value, str):
        _raise_validation_error("INVALID_TYPE", field, "Handle 必須為字串", HANDLE_EXPECTED_FORMAT)
    if not value.strip():
        _raise_validation_error("FIELD_REQUIRED", field, "Handle 不可為空白", HANDLE_EXPECTED_FORMAT)
    if "@" in value:
        _raise_validation_error(
            "INVALID_FORMAT",
            field,
            "Handle 不可包含 '@'",
            HANDLE_EXPECTED_FORMAT,
        )
    if ".." in value or value.endswith(".") or not HANDLE_PATTERN.match(value):
        _raise_validation_error(
            "INVALID_FORMAT",
            field,
            "Handle 格式無效，不可包含連續 '.' 或以 '.' 結尾",
            HANDLE_EXPECTED_FORMAT,
        )
    return value


def normalize_tui_handle(
    raw_handle: str | None = None,
    *,
    coser_handle: str | None = None,
    field: str = "coser_handle",
) -> str:
    """Normalize interactive TUI handle input by stripping at most one leading ``@`` (§1.4, AC-09, AC-39)."""
    if raw_handle is not None and coser_handle is not None:
        if not isinstance(raw_handle, str) or not isinstance(coser_handle, str):
            _raise_validation_error(
                "INVALID_TYPE", field, "Handle 必須為字串", HANDLE_EXPECTED_FORMAT
            )
        norm_raw = raw_handle.strip().removeprefix("@")
        norm_coser = coser_handle.strip().removeprefix("@")
        if norm_raw != norm_coser:
            _raise_validation_error(
                "CONFLICTING_HANDLE_INPUT",
                "coser_handle",
                f"傳入兩組不一致的 handle：{raw_handle!r} 與 {coser_handle!r}",
                HANDLE_EXPECTED_FORMAT,
            )
        candidate = norm_raw
    else:
        chosen = raw_handle if raw_handle is not None else coser_handle
        if chosen is None:
            _raise_validation_error(
                "FIELD_REQUIRED", field, "Handle 不可為空", HANDLE_EXPECTED_FORMAT
            )
        if not isinstance(chosen, str):
            _raise_validation_error(
                "INVALID_TYPE", field, "Handle 必須為字串", HANDLE_EXPECTED_FORMAT
            )
        candidate = chosen.strip().removeprefix("@")

    return validate_handle(candidate, field=field)


def _validate_optional_text(value: Any, *, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        _raise_validation_error("INVALID_TYPE", field, f"{field} 必須為字串或 null")
    stripped = value.strip()
    if len(stripped) > 120:
        _raise_validation_error(
            "OUT_OF_RANGE", field, f"{field} 長度上限為 120 字元", "0..120 chars"
        )
    if "{" in stripped or "}" in stripped:
        _raise_validation_error(
            "INVALID_TEMPLATE_CHAR",
            field,
            f"{field} 不可包含 '{{' 或 '}}'",
        )
    return stripped


def _validate_iso_datetime(value: Any, *, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str):
        _raise_validation_error("INVALID_TYPE", field, f"{field} 必須為 ISO-8601 字串")
    if not value.strip():
        _raise_validation_error("INVALID_FORMAT", field, f"{field} 不可為空白字串")
    if "T" not in value and " " not in value:
        _raise_validation_error(
            "INVALID_FORMAT",
            field,
            f"{field} 必須為含時間之 ISO-8601 格式",
            "YYYY-MM-DDTHH:MM:SS[Z|+HH:MM]",
        )
    try:
        dt.datetime.fromisoformat(value)
    except ValueError:
        _raise_validation_error(
            "INVALID_FORMAT",
            field,
            f"{field} 不是合法的 ISO-8601 日期時間",
            "YYYY-MM-DDTHH:MM:SS[Z|+HH:MM]",
        )
    return value


def _validate_positive_finite_float(value: Any, *, field: str) -> float | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        _raise_validation_error("INVALID_TYPE", field, f"{field} 必須為有限正數")
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        _raise_validation_error(
            "OUT_OF_RANGE", field, f"{field} 必須為有限正數 (> 0)", "finite float > 0"
        )
    return number


def _normalize_hashtag_list(value: Any, *, field: str = "extra_hashtags") -> list[str]:
    if not isinstance(value, list):
        _raise_validation_error("INVALID_TYPE", field, f"{field} 必須為字串陣列")
    normalized: list[str] = []
    for idx, item in enumerate(value):
        item_field = f"{field}.{idx}"
        if not isinstance(item, str):
            _raise_validation_error("INVALID_TYPE", item_field, "Hashtag 必須為字串")
        if not item or not item.strip():
            _raise_validation_error("INVALID_FORMAT", item_field, "Hashtag 不可為空")
        tag = item if item.startswith("#") else f"#{item}"
        if not HASHTAG_PATTERN.match(tag):
            _raise_validation_error(
                "INVALID_FORMAT",
                item_field,
                f"Hashtag 格式無效：{item!r}",
                "^#[^\\s#]{1,60}$",
            )
        normalized.append(tag)
    return normalized


class UserTag(_StrictDaruiModel):
    """Instagram photo user tag with normalized coordinates in ``[0.0, 1.0]`` (§4.1)."""

    username: str
    x: float = Field(ge=0.0, le=1.0)
    y: float = Field(ge=0.0, le=1.0)

    @field_validator("username", mode="before")
    @classmethod
    def _check_username(cls, value: Any) -> str:
        return validate_handle(value, field="username")

    @field_validator("x", "y", mode="before")
    @classmethod
    def _check_coord(cls, value: Any, info: Any) -> float:
        field_name = str(info.field_name)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            _raise_validation_error("INVALID_TYPE", field_name, f"{field_name} 必須為浮點數")
        number = float(value)
        if not math.isfinite(number):
            _raise_validation_error("OUT_OF_RANGE", field_name, f"{field_name} 必須為有限數值")
        return number


class PostPayload(_StrictDaruiModel):
    """Strict payload schema for draft, queue, stage token, and publish flows (FR-02, §4.1)."""

    _required_field_names: ClassVar[frozenset[str]] = _REQUIRED_POST_FIELDS

    template_id: str = "ig_cosplay_event_v1"
    coser_handle: str
    collaborator: str | None = "yaru_tsukumo"
    photo_tag_handles: list[str] = Field(default_factory=list)
    photo_tag_scope: Literal["first", "all"] = "first"
    year: int = Field(ge=1900, le=2100)
    month_abbr: str
    day: int = Field(ge=1, le=31)
    event_code: str
    day_num: int = Field(ge=1)
    work_name: str | None = None
    character_name: str | None = None
    extra_hashtags: list[str] = Field(default_factory=list)
    mentions: list[str] = Field(default_factory=list)
    hashtag_placement: Literal["block", "inline"] = "block"
    mention_mode: Literal["typeahead", "plain"] = "typeahead"
    media_paths: list[Path]
    aspect_ratio: Literal["original", "1:1", "4:5", "16:9"] = "original"
    user_tags: list[UserTag] = Field(default_factory=list)
    schedule_mode: Literal["local_queue", "ig_native"] = "local_queue"
    schedule_at: str | None = None
    schedule_start: str | None = None
    schedule_interval_hours: float | None = None

    @field_validator("template_id", mode="before")
    @classmethod
    def _check_template_id(cls, value: Any) -> str:
        if value is None:
            _raise_validation_error("FIELD_REQUIRED", "template_id", "template_id 不可為空")
        if not isinstance(value, str):
            _raise_validation_error("INVALID_TYPE", "template_id", "template_id 必須為字串")
        if not value.strip():
            _raise_validation_error("FIELD_REQUIRED", "template_id", "template_id 不可為空白")
        return value

    @field_validator("coser_handle", mode="before")
    @classmethod
    def _check_coser_handle(cls, value: Any) -> str:
        return validate_handle(value, field="coser_handle")

    @field_validator("collaborator", mode="before")
    @classmethod
    def _check_collaborator(cls, value: Any) -> str | None:
        if value is None or value == "":
            return None
        return validate_handle(value, field="collaborator")

    @field_validator("photo_tag_handles", mode="before")
    @classmethod
    def _check_photo_tag_handles(cls, value: Any) -> list[str]:
        if not isinstance(value, list):
            _raise_validation_error(
                "INVALID_TYPE", "photo_tag_handles", "photo_tag_handles 必須為陣列"
            )
        return [
            validate_handle(item, field=f"photo_tag_handles.{idx}")
            for idx, item in enumerate(value)
        ]

    @field_validator("mentions", mode="before")
    @classmethod
    def _check_mentions(cls, value: Any) -> list[str]:
        if not isinstance(value, list):
            _raise_validation_error("INVALID_TYPE", "mentions", "mentions 必須為陣列")
        if len(value) > 20:
            _raise_validation_error(
                "MENTION_LIMIT_EXCEEDED",
                "mentions",
                f"mentions 數量上限為 20，目前為 {len(value)}",
                "0..20 items",
            )
        return [
            validate_handle(item, field=f"mentions.{idx}")
            for idx, item in enumerate(value)
        ]

    @field_validator("month_abbr", mode="before")
    @classmethod
    def _check_month_abbr(cls, value: Any) -> str:
        if value is None:
            _raise_validation_error("FIELD_REQUIRED", "month_abbr", "month_abbr 不可為空")
        if not isinstance(value, str):
            _raise_validation_error("INVALID_TYPE", "month_abbr", "month_abbr 必須為字串")
        if not value.strip():
            _raise_validation_error("FIELD_REQUIRED", "month_abbr", "month_abbr 不可為空白")
        if value not in MONTH_ABBR_TO_NUM:
            _raise_validation_error(
                "INVALID_FORMAT",
                "month_abbr",
                f"不合法的月份縮寫：{value!r}",
                ", ".join(ALLOWED_MONTH_ABBRS),
            )
        return value

    @field_validator("event_code", mode="before")
    @classmethod
    def _check_event_code(cls, value: Any) -> str:
        if value is None:
            _raise_validation_error("FIELD_REQUIRED", "event_code", "event_code 不可為空")
        if not isinstance(value, str):
            _raise_validation_error("INVALID_TYPE", "event_code", "event_code 必須為字串")
        if not value.strip():
            _raise_validation_error("FIELD_REQUIRED", "event_code", "event_code 不可為空白")
        if not EVENT_CODE_PATTERN.match(value):
            _raise_validation_error(
                "INVALID_FORMAT",
                "event_code",
                f"場次代碼格式無效：{value!r}",
                "^[A-Za-z]{1,8}[0-9]{1,4}$",
            )
        return value

    @field_validator("work_name", "character_name", mode="before")
    @classmethod
    def _check_optional_names(cls, value: Any, info: Any) -> str | None:
        return _validate_optional_text(value, field=str(info.field_name))

    @field_validator("extra_hashtags", mode="before")
    @classmethod
    def _check_extra_hashtags(cls, value: Any) -> list[str]:
        return _normalize_hashtag_list(value, field="extra_hashtags")

    @field_validator("media_paths", mode="before")
    @classmethod
    def _check_media_paths(cls, value: Any) -> list[Path]:
        if value is None:
            _raise_validation_error("FIELD_REQUIRED", "media_paths", "media_paths 不可為空")
        if not isinstance(value, list):
            _raise_validation_error("INVALID_TYPE", "media_paths", "media_paths 必須為陣列")
        if len(value) == 0 or len(value) > 20:
            _raise_validation_error(
                "OUT_OF_RANGE",
                "media_paths",
                f"media_paths 數量必須介於 1..20，目前為 {len(value)}",
                "1..20 items",
            )
        paths: list[Path] = []
        for idx, item in enumerate(value):
            if isinstance(item, Path):
                path_obj = item
            elif isinstance(item, str):
                if not item.strip():
                    _raise_validation_error(
                        "FIELD_REQUIRED",
                        f"media_paths.{idx}",
                        "媒體路徑不可為空白",
                    )
                path_obj = Path(item)
            else:
                _raise_validation_error(
                    "INVALID_TYPE",
                    f"media_paths.{idx}",
                    "媒體路徑必須為字串或 Path",
                )
            paths.append(path_obj)
        return paths

    @field_validator("schedule_at", "schedule_start", mode="before")
    @classmethod
    def _check_schedule_times(cls, value: Any, info: Any) -> str | None:
        return _validate_iso_datetime(value, field=str(info.field_name))

    @field_validator("schedule_interval_hours", mode="before")
    @classmethod
    def _check_schedule_interval_hours(cls, value: Any) -> float | None:
        return _validate_positive_finite_float(value, field="schedule_interval_hours")

    @model_validator(mode="after")
    def _check_cross_fields(self) -> Self:
        month = MONTH_ABBR_TO_NUM[self.month_abbr]
        try:
            dt.date(self.year, month, self.day)
        except ValueError:
            _raise_validation_error(
                "INVALID_CALENDAR_DATE",
                "day",
                f"無效的實曆日期：{self.year}-{month:02d}-{self.day:02d}",
                "valid calendar date",
            )

        has_at = self.schedule_at is not None
        has_start = self.schedule_start is not None
        has_interval = self.schedule_interval_hours is not None

        if has_at and (has_start or has_interval):
            _raise_validation_error(
                "CONFLICTING_SCHEDULE_FIELDS",
                "schedule_at",
                "schedule_at 不可與 schedule_start / schedule_interval_hours 併存",
            )
        if has_start != has_interval:
            _raise_validation_error(
                "INCOMPLETE_SCHEDULE_PAIR",
                "schedule_interval_hours",
                "schedule_start 與 schedule_interval_hours 必須成對提供",
            )
        return self


class ExecutionOptions(_StrictDaruiModel):
    """Execution flags controlling draft override, dry-run, and track selection (§4.1)."""

    force_redraft: bool = False
    exif_override_reason: str | None = None
    dry_run: bool = False
    execution_mode: Literal["official_api", "cdp_fallback", "ig_native"] = "official_api"


class BatchMeta(_StrictDaruiModel):
    """Strict 16-key allowlist schema for ``batch_meta.yaml`` (§4.2)."""

    template_id: str | None = None
    coser_handle: str | None = None
    year: int | None = Field(default=None, ge=1900, le=2100)
    month_abbr: str | None = None
    day: int | None = Field(default=None, ge=1, le=31)
    event_code: str | None = None
    day_num: int | None = Field(default=None, ge=1)
    extra_hashtags: list[str] | None = None
    collaborator: str | None = None
    photo_tag_handle: str | list[str] | None = None
    photo_tag_scope: Literal["first", "all"] | None = None
    aspect_ratio: Literal["original", "1:1", "4:5", "16:9"] | None = None
    schedule_mode: Literal["local_queue", "ig_native"] | None = None
    schedule_at: str | None = None
    schedule_start: str | None = None
    schedule_interval_hours: float | None = None

    @field_validator("coser_handle", mode="before")
    @classmethod
    def _check_coser_handle(cls, value: Any) -> str | None:
        if value is None:
            return None
        return validate_handle(value, field="coser_handle")

    @field_validator("collaborator", mode="before")
    @classmethod
    def _check_collaborator(cls, value: Any) -> str | None:
        if value is None or value == "":
            return None
        return validate_handle(value, field="collaborator")

    @field_validator("photo_tag_handle", mode="before")
    @classmethod
    def _check_photo_tag_handle(cls, value: Any) -> str | list[str] | None:
        if value is None:
            return None
        if isinstance(value, str):
            return validate_handle(value, field="photo_tag_handle")
        if isinstance(value, list):
            return [
                validate_handle(item, field=f"photo_tag_handle.{idx}")
                for idx, item in enumerate(value)
            ]
        _raise_validation_error(
            "INVALID_TYPE",
            "photo_tag_handle",
            "photo_tag_handle 必須為字串、字串陣列或 null",
        )
        return None  # pragma: no cover

    @field_validator("extra_hashtags", mode="before")
    @classmethod
    def _check_extra_hashtags(cls, value: Any) -> list[str] | None:
        if value is None:
            return None
        return _normalize_hashtag_list(value, field="extra_hashtags")

    @field_validator("schedule_interval_hours", mode="before")
    @classmethod
    def _check_schedule_interval_hours(cls, value: Any) -> float | None:
        return _validate_positive_finite_float(value, field="schedule_interval_hours")

    def to_payload_fields(self) -> dict[str, Any]:
        """Convert validated ``BatchMeta`` into ``PostPayload``-compatible fields.

        Applies normalization #5: ``photo_tag_handle`` -> ``photo_tag_handles``.
        """
        data = self.model_dump(exclude_unset=True)
        if "photo_tag_handle" in data:
            raw_tag = data.pop("photo_tag_handle")
            if raw_tag is None:
                data["photo_tag_handles"] = []
            elif isinstance(raw_tag, str):
                data["photo_tag_handles"] = [raw_tag]
            else:
                data["photo_tag_handles"] = list(raw_tag)
        return data


def validate_template_id_exists(template_id: str, templates_dir: Path) -> Path:
    """Verify that ``<templates_dir>/<template_id>.yaml`` exists (EC-10)."""
    if not template_id or "/" in template_id or "\\" in template_id or ".." in template_id:
        _raise_validation_error(
            "TEMPLATE_NOT_FOUND",
            "template_id",
            f"找不到文案範本：{template_id!r}",
        )
    root = templates_dir.resolve()
    candidate = (root / f"{template_id}.yaml").resolve()
    try:
        candidate.relative_to(root)
    except ValueError:
        _raise_validation_error(
            "TEMPLATE_NOT_FOUND",
            "template_id",
            f"找不到文案範本：{template_id!r}",
        )
    if not candidate.is_file():
        _raise_validation_error(
            "TEMPLATE_NOT_FOUND",
            "template_id",
            f"找不到文案範本：{template_id!r}",
        )
    return candidate


def validate_post_payload(
    data: dict[str, Any],
    *,
    templates_dir: Path | None = None,
) -> PostPayload:
    """Validate raw dict into ``PostPayload``, optionally checking template existence."""
    payload = PostPayload.model_validate(data)
    if templates_dir is not None:
        validate_template_id_exists(payload.template_id, templates_dir)
    return payload


def validate_execution_options(data: dict[str, Any]) -> ExecutionOptions:
    """Validate raw dict into ``ExecutionOptions``."""
    return ExecutionOptions.model_validate(data)
