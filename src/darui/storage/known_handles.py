"""Local known handles & work/character history store (FR-05, §4.6, EC-26..EC-28, NFR-02)."""

from __future__ import annotations

import datetime as dt
import fcntl
import os
import stat
import tempfile
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from darui.core.schemas import DaruiError
from darui.providers.base import (
    SearchItem,
    SearchScope,
    format_search_label,
    wratio_score,
)
from darui.storage.db import format_utc

DEFAULT_KNOWN_HANDLES_PATH = Path("config/known_handles.local.yaml")
DEFAULT_L1_MIN_SCORE = 0.70
MEMORY_FILE_MODE = 0o600


@dataclass
class HandleRecord:
    """Single known Instagram handle entry from ``known_handles.local.yaml`` (§4.6)."""

    handle: str
    aliases: list[str] = field(default_factory=list)
    default_hashtags: list[str] = field(default_factory=list)
    updated_at_utc: str = ""


@dataclass
class KnownHandlesData:
    """In-memory representation of ``config/known_handles.local.yaml`` (§4.6)."""

    handles: list[HandleRecord] = field(default_factory=list)
    works: list[str] = field(default_factory=list)
    characters: list[str] = field(default_factory=list)


def _dedupe_strings(values: Sequence[Any]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in values:
        if not isinstance(raw, str):
            continue
        cleaned = raw.strip()
        if not cleaned:
            continue
        key = cleaned.lower()
        if key not in seen:
            seen.add(key)
            result.append(cleaned)
    return result


def _permission_error(path: Path, action: str, exc: BaseException | None = None) -> DaruiError:
    detail = f" ({exc})" if exc is not None else ""
    return DaruiError(
        code="MEMORY_PERMISSION_DENIED",
        field="known_handles_path",
        message=f"記憶庫檔案無{action}權限：{path}{detail}",
    )


def _parse_store_yaml(raw: Any) -> KnownHandlesData:
    if raw is None:
        return KnownHandlesData()
    if not isinstance(raw, dict):
        return KnownHandlesData()

    handles: list[HandleRecord] = []
    raw_handles = raw.get("handles")
    if isinstance(raw_handles, list):
        for entry in raw_handles:
            if not isinstance(entry, dict):
                continue
            raw_handle = entry.get("handle")
            if not isinstance(raw_handle, str) or not raw_handle.strip():
                continue
            aliases = (
                _dedupe_strings(entry.get("aliases") or [])
                if isinstance(entry.get("aliases"), list)
                else []
            )
            default_hashtags = (
                _dedupe_strings(entry.get("default_hashtags") or [])
                if isinstance(entry.get("default_hashtags"), list)
                else []
            )
            updated_at = str(entry.get("updated_at_utc") or "").strip()
            handles.append(
                HandleRecord(
                    handle=raw_handle.strip().removeprefix("@"),
                    aliases=aliases,
                    default_hashtags=default_hashtags,
                    updated_at_utc=updated_at,
                )
            )

    wc = raw.get("work_character_history")
    works: list[str] = []
    characters: list[str] = []
    if isinstance(wc, dict):
        if isinstance(wc.get("works"), list):
            works = _dedupe_strings(wc["works"])
        if isinstance(wc.get("characters"), list):
            characters = _dedupe_strings(wc["characters"])

    return KnownHandlesData(handles=handles, works=works, characters=characters)


def _dump_store_yaml(data: KnownHandlesData) -> str:
    payload = {
        "handles": [
            {
                "handle": rec.handle,
                "aliases": list(rec.aliases),
                "default_hashtags": list(rec.default_hashtags),
                "updated_at_utc": rec.updated_at_utc or format_utc(),
            }
            for rec in data.handles
        ],
        "work_character_history": {
            "works": list(data.works),
            "characters": list(data.characters),
        },
    }
    return yaml.safe_dump(payload, allow_unicode=True, sort_keys=False)


class KnownHandlesStore:
    """Atomic, ``0o600``-protected local memory store for IG handles and work/character history."""

    def __init__(
        self,
        path: Path | str = DEFAULT_KNOWN_HANDLES_PATH,
        *,
        min_score: float = DEFAULT_L1_MIN_SCORE,
    ) -> None:
        self.path = Path(path)
        self.min_score = float(min_score)

    @property
    def _lock_path(self) -> Path:
        return Path(f"{self.path}.lock")

    @contextmanager
    def _file_lock(self) -> Iterator[None]:
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            lock_fd = os.open(
                str(self._lock_path),
                os.O_CREAT | os.O_RDWR,
                MEMORY_FILE_MODE,
            )
        except OSError as exc:
            raise _permission_error(self.path, "寫入", exc) from exc
        try:
            try:
                os.fchmod(lock_fd, MEMORY_FILE_MODE)
            except OSError:
                pass
            fcntl.flock(lock_fd, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(lock_fd)

    def _load_unlocked(self) -> KnownHandlesData:
        if not self.path.exists():
            return KnownHandlesData()
        try:
            content = self.path.read_text(encoding="utf-8")
        except PermissionError as exc:
            raise _permission_error(self.path, "讀取", exc) from exc
        except OSError as exc:
            raise _permission_error(self.path, "讀取", exc) from exc
        try:
            raw = yaml.safe_load(content)
        except yaml.YAMLError:
            return KnownHandlesData()
        return _parse_store_yaml(raw)

    def _save_unlocked(self, data: KnownHandlesData) -> Path:
        yaml_text = _dump_store_yaml(data)
        tmp_path: str | None = None
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            fd, tmp_path = tempfile.mkstemp(
                prefix=f".{self.path.name}.",
                suffix=".tmp",
                dir=str(self.path.parent),
            )
            try:
                os.fchmod(fd, MEMORY_FILE_MODE)
                with os.fdopen(fd, "w", encoding="utf-8") as handle:
                    handle.write(yaml_text)
                    handle.flush()
                    os.fsync(handle.fileno())
            except BaseException:
                raise
            os.replace(tmp_path, self.path)
            tmp_path = None
            os.chmod(self.path, MEMORY_FILE_MODE)
            mode = stat.S_IMODE(self.path.stat().st_mode)
            if mode != MEMORY_FILE_MODE:
                raise _permission_error(
                    self.path,
                    "設定 0600 ",
                )
        except DaruiError:
            raise
        except OSError as exc:
            raise _permission_error(self.path, "寫入", exc) from exc
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
        return self.path

    def load(self) -> KnownHandlesData:
        """Load local memory store; returns empty data when file is missing (EC-26)."""
        return self._load_unlocked()

    def save(self, data: KnownHandlesData) -> Path:
        """Atomically persist memory store with ``flock`` + ``tempfile`` + ``os.replace`` (EC-27)."""
        with self._file_lock():
            return self._save_unlocked(data)

    def upsert_handle(
        self,
        handle: str,
        *,
        aliases: Sequence[str] = (),
        default_hashtags: Sequence[str] = (),
        now: dt.datetime | None = None,
    ) -> HandleRecord:
        """Atomically insert or update a handle entry in ``known_handles.local.yaml``."""
        normalized = handle.strip().removeprefix("@")
        if not normalized:
            raise DaruiError(
                code="INVALID_HANDLE",
                field="handle",
                message="Handle 不可為空",
            )
        timestamp = format_utc(now)
        with self._file_lock():
            data = self._load_unlocked()
            target: HandleRecord | None = None
            for rec in data.handles:
                if rec.handle.lower() == normalized.lower():
                    target = rec
                    break
            if target is None:
                target = HandleRecord(
                    handle=normalized,
                    aliases=_dedupe_strings(aliases),
                    default_hashtags=_dedupe_strings(default_hashtags),
                    updated_at_utc=timestamp,
                )
                data.handles.append(target)
            else:
                target.aliases = _dedupe_strings([*target.aliases, *aliases])
                target.default_hashtags = _dedupe_strings(
                    [*target.default_hashtags, *default_hashtags]
                )
                target.updated_at_utc = timestamp
            self._save_unlocked(data)
            return target

    def record_work_character(
        self,
        *,
        work: str | None = None,
        character: str | None = None,
    ) -> KnownHandlesData:
        """Atomically append work and/or character names to local history."""
        with self._file_lock():
            data = self._load_unlocked()
            if work and work.strip():
                data.works = _dedupe_strings([*data.works, work])
            if character and character.strip():
                data.characters = _dedupe_strings([*data.characters, character])
            self._save_unlocked(data)
            return data

    def search_handles(
        self,
        query: str,
        *,
        min_score: float | None = None,
    ) -> list[SearchItem]:
        """Search known IG handles using ``rapidfuzz.fuzz.WRatio / 100.0`` (threshold >= 0.70)."""
        cleaned = query.strip()
        if not cleaned:
            return []
        threshold = self.min_score if min_score is None else float(min_score)
        data = self._load_unlocked()
        items: list[SearchItem] = []
        for rec in data.handles:
            best_score = wratio_score(cleaned, rec.handle)
            matched_alias: str | None = None
            for alias in rec.aliases:
                alias_score = wratio_score(cleaned, alias)
                if alias_score > best_score:
                    best_score = alias_score
                    matched_alias = alias
            if best_score < threshold:
                continue
            display = f"@{rec.handle}" if not matched_alias else f"@{rec.handle} ({matched_alias})"
            items.append(
                SearchItem(
                    value=rec.handle,
                    label=format_search_label("local_memory", display),
                    source="local_memory",
                    score=best_score,
                    needs_confirm=True,
                    meta={
                        "aliases": list(rec.aliases),
                        "default_hashtags": list(rec.default_hashtags),
                        "updated_at_utc": rec.updated_at_utc,
                    },
                )
            )
        items.sort(key=lambda item: (-item.score, item.value.lower()))
        return items

    def search_works(
        self,
        query: str,
        *,
        min_score: float | None = None,
    ) -> list[SearchItem]:
        """Search ``work_character_history.works`` using ``WRatio / 100.0``."""
        return self._search_text_list(query, self._load_unlocked().works, "work", min_score)

    def search_characters(
        self,
        query: str,
        *,
        min_score: float | None = None,
    ) -> list[SearchItem]:
        """Search ``work_character_history.characters`` using ``WRatio / 100.0``."""
        return self._search_text_list(
            query, self._load_unlocked().characters, "character", min_score
        )

    def _search_text_list(
        self,
        query: str,
        entries: Sequence[str],
        kind: str,
        min_score: float | None,
    ) -> list[SearchItem]:
        cleaned = query.strip()
        if not cleaned:
            return []
        threshold = self.min_score if min_score is None else float(min_score)
        items: list[SearchItem] = []
        for entry in entries:
            score = wratio_score(cleaned, entry)
            if score < threshold:
                continue
            items.append(
                SearchItem(
                    value=entry,
                    label=format_search_label("local_memory", entry),
                    source="local_memory",
                    score=score,
                    needs_confirm=True,
                    meta={"kind": kind},
                )
            )
        items.sort(key=lambda item: (-item.score, item.value.lower()))
        return items

    def search(
        self,
        query: str,
        scope: SearchScope,
        *,
        min_score: float | None = None,
    ) -> list[SearchItem]:
        """Dispatch L1 local memory search by scope."""
        if scope == "ig_handle":
            return self.search_handles(query, min_score=min_score)
        if scope == "work":
            return self.search_works(query, min_score=min_score)
        return self.search_characters(query, min_score=min_score)
