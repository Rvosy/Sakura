"""Persistent, Qt-free Runtime v2 voice recording repository."""

from __future__ import annotations

import json
import logging
import os
import re
import shutil
import uuid
import wave
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock, RLock
from typing import Any, Callable, Iterable

from app.core.diagnostics import safe_diagnostic_text
from app.storage.atomic import atomic_write_text, rename_with_retry
from app.storage.paths import StoragePaths, sanitize_directory_component


RECORDING_SCHEMA_VERSION = 1
DEFAULT_NON_FAVORITE_LIMIT = 100
RECORDING_MEDIA_TYPE = "audio/wav"
_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]{8,128}$")


class VoiceRecordingError(RuntimeError):
    def __init__(self, code: str, message: str, *, stage: str = "unknown") -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.public_message = message
        self.stage = stage


@dataclass(frozen=True)
class VoiceRecording:
    recording_id: str
    character_id: str
    history_entry_id: str
    created_at: str
    tone: str
    portrait: str
    provider: str
    media_type: str
    byte_length: int
    favorite: bool
    directory: Path
    audio_path: Path
    segment_index: int | None = None


@dataclass(frozen=True)
class VoiceCacheSnapshot:
    has_room: bool
    recorded_segments: frozenset[tuple[str, int]]


@dataclass(frozen=True)
class _CacheLocation:
    root: Path
    max_bytes: int | None

    def for_character(self, character_id: str) -> Path:
        return self.root / sanitize_directory_component(character_id)


@dataclass(frozen=True)
class RecordingDiagnostic:
    recording_id: str
    character_id: str
    code: str
    reason: str = ""


@dataclass(frozen=True)
class PlaybackCopy:
    opaque_id: str
    recording_id: str
    media_type: str
    byte_length: int
    path: Path


class VoiceRecordingStore:
    """Own atomic recording commits, validation, lookup and retention."""

    def __init__(
        self,
        app_root: Path,
        *,
        non_favorite_limit: int = DEFAULT_NON_FAVORITE_LIMIT,
        diagnostic_sink: Callable[[RecordingDiagnostic], None] | None = None,
    ) -> None:
        if non_favorite_limit < 0:
            raise ValueError("non_favorite_limit must not be negative")
        self.paths = StoragePaths(Path(app_root))
        self.non_favorite_limit = non_favorite_limit
        self._cache = _CacheLocation(self.paths.voice_recordings_dir, None)
        self._diagnostic_sink = diagnostic_sink
        self._diagnostics: dict[tuple[str, str], RecordingDiagnostic] = {}
        self._diagnostics_lock = Lock()
        self._retention_lock = RLock()

    @property
    def diagnostics(self) -> tuple[RecordingDiagnostic, ...]:
        with self._diagnostics_lock:
            return tuple(self._diagnostics.values())

    def apply_cache_settings(self, directory: Path | None, max_bytes: int | None) -> None:
        # 同一次读取或写入固定使用一组目录与容量。切换设置无需等待磁盘操作。
        self._cache = _CacheLocation(directory or self.paths.voice_recordings_dir, max_bytes)

    @property
    def max_bytes(self) -> int | None:
        return self._cache.max_bytes

    @max_bytes.setter
    def max_bytes(self, value: int | None) -> None:
        self._cache = replace(self._cache, max_bytes=value)

    def recordings_root(self) -> Path:
        return self._cache.root

    def recordings_for(self, character_id: str) -> Path:
        return self._cache.for_character(character_id)

    def has_room(self, character_id: str, *, headroom: int = 0) -> bool:
        return self.cache_snapshot(character_id, headroom=headroom).has_room

    def cache_snapshot(self, character_id: str, *, headroom: int = 0) -> VoiceCacheSnapshot:
        """一次校验当前目录，容量与已录段落使用同一批有效文件。"""
        cache = self._cache
        used = non_favorite = 0
        recorded = set()
        for record in self._character_records(cache, character_id):
            used += record.byte_length
            if not record.favorite:
                non_favorite += 1
            recorded.add((record.history_entry_id, record.segment_index or 0))
        has_room = (non_favorite < self.non_favorite_limit
                    and (cache.max_bytes is None or used + headroom <= cache.max_bytes))
        return VoiceCacheSnapshot(has_room, frozenset(recorded))

    def scan_and_prune(self) -> tuple[VoiceRecording, ...]:
        healthy: list[VoiceRecording] = []
        cache = self._cache
        if not cache.root.is_dir():
            return ()
        for character_dir in sorted(cache.root.iterdir(), key=lambda item: item.name):
            if character_dir.is_symlink() or not character_dir.is_dir():
                continue
            # Windows 保留名和不区分大小写的文件系统都可能让多个角色共用目录。
            with self._retention_lock:
                by_character: dict[str, list[VoiceRecording]] = {}
                for record in self._scan_directory(character_dir):
                    healthy.append(record)
                    by_character.setdefault(record.character_id, []).append(record)
                for records in by_character.values():
                    self._prune_records(records, max_bytes=cache.max_bytes)
        return tuple(record for record in healthy if record.directory.is_dir())

    def commit(
        self,
        source_wav: Path,
        *,
        character_id: str,
        history_entry_id: str,
        segment_index: int | None = None,
        tone: str = "",
        portrait: str = "",
        provider: str,
        recording_id: str | None = None,
        created_at: str | None = None,
    ) -> VoiceRecording:
        cache = self._cache
        source_wav = Path(source_wav)
        stage = "validate_source"
        staging: Path | None = None
        try:
            _validate_wav(source_wav)
            recording_id = recording_id or uuid.uuid4().hex
            _require_safe_id(recording_id, "recording_id")
            if not character_id.strip() or not history_entry_id.strip() or not provider.strip():
                raise ValueError("recording associations must not be empty")
            if segment_index is not None and (type(segment_index) is not int or segment_index < 0):
                raise ValueError("recording segment index is invalid")
            created_at = created_at or datetime.now(timezone.utc).astimezone().isoformat(
                timespec="milliseconds"
            )
            _parse_timestamp(created_at)

            stage = "create_staging"
            character_dir = cache.for_character(character_id)
            character_dir.mkdir(parents=True, exist_ok=True)
            final_dir = character_dir / recording_id
            temporary = character_dir / f".staging-{recording_id}-{uuid.uuid4().hex}"
            temporary.mkdir()
            staging = temporary

            stage = "copy_audio"
            staged_audio = staging / "audio.wav"
            _copy_and_sync(source_wav, staged_audio)
            byte_length = staged_audio.stat().st_size
            metadata = {
                "schemaVersion": RECORDING_SCHEMA_VERSION,
                "recordingId": recording_id,
                "characterId": character_id,
                "historyEntryId": history_entry_id,
                "createdAt": created_at,
                "tone": tone,
                "portrait": portrait,
                "provider": provider,
                "mediaType": RECORDING_MEDIA_TYPE,
                "byteLength": byte_length,
                "favorite": False,
            }
            if segment_index is not None:
                metadata["segmentIndex"] = segment_index
            stage = "write_metadata"
            atomic_write_text(
                staging / "record.json",
                json.dumps(metadata, ensure_ascii=False, indent=2) + "\n",
                backup=False,
            )
            _sync_directory(staging)
            record = _record_from_json(metadata, final_dir, byte_length)
            # 不同段落可以同时准备音频。正式入库与清理必须使用同一份留存结果。
            with self._retention_lock:
                stage = "rename"
                if final_dir.exists():
                    raise VoiceRecordingError(
                        "AUDIO_RECORDING_INVALID", "recording identity already exists", stage=stage,
                    )
                rename_with_retry(staging, final_dir)
                staging = None
                _sync_directory(character_dir)
                stage = "prune"
                self._prune_character(cache, character_id, committed=record)
                return record
        except VoiceRecordingError as exc:
            if exc.stage == "unknown":
                raise VoiceRecordingError(exc.code, exc.public_message, stage=stage) from exc
            raise
        except (OSError, ValueError, TypeError, wave.Error) as exc:
            raise VoiceRecordingError(
                "AUDIO_RECORDING_INVALID",
                "recording retention could not be applied" if stage == "prune" else "recording could not be committed",
                stage=stage,
            ) from exc
        finally:
            if staging is not None:
                try:
                    shutil.rmtree(staging)
                except OSError:
                    logging.getLogger(__name__).warning("清理临时录音失败 recording_id=%s", recording_id, exc_info=True)

    def prune_character(self, character_id: str, *, committed: VoiceRecording | None = None) -> tuple[str, ...]:
        with self._retention_lock:
            return self._prune_character(self._cache, character_id, committed=committed)

    def _prune_character(
        self, cache: _CacheLocation, character_id: str, *, committed: VoiceRecording | None = None,
    ) -> tuple[str, ...]:
        records = self._character_records(cache, character_id, committed=committed)
        return self._prune_records(
            records, max_bytes=cache.max_bytes, protect=committed.recording_id if committed else None,
        )

    def latest_for_history(self, history_entry_id: str) -> VoiceRecording | None:
        candidates = [
            record
            for record in self.scan_and_prune()
            if record.history_entry_id == history_entry_id
        ]
        if not candidates:
            return None
        return max(candidates, key=lambda item: (_timestamp(item.created_at), item.recording_id))

    def get(self, recording_id: str) -> VoiceRecording | None:
        return self._find_recording(self._cache, recording_id)

    def _find_recording(self, cache: _CacheLocation, recording_id: str) -> VoiceRecording | None:
        _require_safe_id(recording_id, "recording_id")
        if not cache.root.is_dir():
            return None
        for character_dir in cache.root.iterdir():
            if character_dir.is_symlink() or not character_dir.is_dir():
                continue
            candidate = character_dir / recording_id
            if candidate.is_dir() and not candidate.is_symlink():
                return self._load_record(candidate)
        return None

    def for_segment(
        self, character_id: str, history_entry_id: str, segment_index: int,
    ) -> VoiceRecording | None:
        """Find an exact segment; legacy recordings without an index stay readable."""
        candidates = (
            record for record in self._character_records(self._cache, character_id)
            if record.history_entry_id == history_entry_id
            and (record.segment_index or 0) == segment_index
        )
        return max(candidates, default=None, key=lambda record: (
            record.segment_index is not None, _timestamp(record.created_at), record.recording_id,
        ))

    def set_favorite(self, recording_id: str, favorite: bool) -> VoiceRecording:
        with self._retention_lock:
            cache = self._cache
            record = self._find_recording(cache, recording_id)
            if record is None:
                raise VoiceRecordingError("AUDIO_RECORDING_INVALID", "recording is unavailable")
            metadata_path = record.directory / "record.json"
            data = json.loads(metadata_path.read_text(encoding="utf-8"))
            data.pop("sha256", None)  # Legacy metadata remains readable without a scan.
            data["favorite"] = bool(favorite)
            atomic_write_text(
                metadata_path,
                json.dumps(data, ensure_ascii=False, indent=2) + "\n",
                backup=False,
            )
            updated = replace(record, favorite=bool(favorite))
            self._prune_character(cache, record.character_id)
            return updated

    def create_playback_copy(
        self,
        recording_id: str | VoiceRecording,
        *,
        generation_id: str,
        expires_at: str | None = None,
    ) -> PlaybackCopy:
        record = recording_id if isinstance(recording_id, VoiceRecording) else self.get(recording_id)
        if record is None:
            raise VoiceRecordingError("AUDIO_RECORDING_INVALID", "recording is unavailable")
        generation_dir = self.paths.runtime_v2_tts_generation_dir(generation_id)
        generation_dir.mkdir(parents=True, exist_ok=True)
        opaque_id = uuid.uuid4().hex
        target = generation_dir / f"{opaque_id}.wav"
        try:
            os.link(record.audio_path, target)
        except OSError:
            _copy_and_sync(record.audio_path, target)
        return PlaybackCopy(
            opaque_id=opaque_id,
            recording_id=record.recording_id,
            media_type=record.media_type,
            byte_length=record.byte_length,
            path=target,
        )

    def cleanup_generation(self, generation_id: str) -> None:
        generation_dir = self.paths.runtime_v2_tts_generation_dir(generation_id)
        if generation_dir.is_symlink():
            generation_dir.unlink(missing_ok=True)
        elif generation_dir.is_dir():
            shutil.rmtree(generation_dir)

    def _character_records(
        self, cache: _CacheLocation, character_id: str, *, committed: VoiceRecording | None = None,
    ) -> Iterable[VoiceRecording]:
        return self._scan_directory(
            cache.for_character(character_id), expected_character_id=character_id, committed=committed,
        )

    def _scan_directory(
        self, character_dir: Path, *, expected_character_id: str | None = None,
        committed: VoiceRecording | None = None,
    ) -> Iterable[VoiceRecording]:
        if not character_dir.is_dir() or character_dir.is_symlink():
            return
        for candidate in sorted(character_dir.iterdir(), key=lambda item: item.name):
            if candidate.name.startswith(".staging-"):
                continue
            if candidate.is_symlink() or not candidate.is_dir():
                self._report(candidate.name, character_dir.name, "录音目录无效或指向符号链接")
                continue
            if committed and candidate == committed.directory:
                if committed.character_id == expected_character_id:
                    yield committed
                continue
            record = self._load_record(candidate, expected_character_id=expected_character_id)
            if record is not None:
                yield record

    def _load_record(
        self, directory: Path, *, expected_character_id: str | None = None
    ) -> VoiceRecording | None:
        recording_id = directory.name
        character_hint = expected_character_id or directory.parent.name
        try:
            if directory.is_symlink() or not directory.is_dir() or not _SAFE_ID.fullmatch(recording_id):
                raise ValueError("unsafe recording directory")
            metadata_path = directory / "record.json"
            audio_path = directory / "audio.wav"
            if metadata_path.is_symlink() or audio_path.is_symlink():
                raise ValueError("recording files must not be links")
            data = json.loads(metadata_path.read_text(encoding="utf-8"))
            record = _record_from_json(data, directory, audio_path.stat().st_size)
            if record.recording_id != recording_id:
                raise ValueError("recording identity mismatch")
            if expected_character_id is not None and record.character_id != expected_character_id:
                return None
            character_hint = record.character_id
            _validate_wav(audio_path)
            return record
        except (OSError, ValueError, TypeError, RecursionError, wave.Error, VoiceRecordingError) as error:
            cause = error.__cause__ or error
            self._report(recording_id, character_hint, safe_diagnostic_text(cause) or type(cause).__name__)
            return None

    def _prune_records(
        self,
        records: Iterable[VoiceRecording],
        *,
        max_bytes: int | None,
        protect: str | None = None,
    ) -> tuple[str, ...]:
        all_records = list(records)
        candidates = sorted(
            (record for record in all_records if not record.favorite),
            key=lambda item: (_timestamp(item.created_at), item.recording_id),
        )
        removed: list[str] = []
        excess = max(0, len(candidates) - self.non_favorite_limit)
        for record in candidates:
            if excess <= 0:
                break
            if record.recording_id == protect:
                continue
            shutil.rmtree(record.directory)
            removed.append(record.recording_id)
            excess -= 1
        if max_bytes is None:
            return tuple(removed)
        removed_ids = set(removed)
        remaining = [record for record in all_records if record.recording_id not in removed_ids]
        total = sum(record.byte_length for record in remaining)
        for record in candidates:
            if total <= max_bytes:
                break
            if record.recording_id in removed_ids or record.recording_id == protect or record.favorite:
                continue
            shutil.rmtree(record.directory)
            removed.append(record.recording_id)
            removed_ids.add(record.recording_id)
            total -= record.byte_length
        return tuple(removed)

    def _report(self, recording_id: str, character_id: str, reason: str) -> None:
        item = RecordingDiagnostic(recording_id, character_id, "AUDIO_RECORDING_INVALID", reason)
        key = character_id, recording_id
        # 空闲补齐反复扫描同一目录，每条录音只保留最近一次异常。
        with self._diagnostics_lock:
            if self._diagnostics.get(key) == item:
                return
            self._diagnostics[key] = item
        if self._diagnostic_sink is not None:
            try:
                self._diagnostic_sink(item)
            except Exception as error:
                logging.getLogger(__name__).warning(
                    "录音诊断上报失败 recording_id=%s error=%s",
                    safe_diagnostic_text(recording_id), safe_diagnostic_text(error),
                )


def _record_from_json(data: Any, directory: Path, byte_length: int) -> VoiceRecording:
    if not isinstance(data, dict) or data.get("schemaVersion") != RECORDING_SCHEMA_VERSION:
        raise ValueError("unsupported recording schema")
    required_strings = (
        "recordingId",
        "characterId",
        "historyEntryId",
        "createdAt",
        "tone",
        "portrait",
        "provider",
        "mediaType",
    )
    if any(not isinstance(data.get(key), str) for key in required_strings):
        raise ValueError("invalid recording metadata")
    if data["mediaType"] != RECORDING_MEDIA_TYPE:
        raise ValueError("invalid recording media type")
    if not isinstance(data.get("favorite"), bool):
        raise ValueError("invalid favorite flag")
    segment_index = data.get("segmentIndex")
    if segment_index is not None and (type(segment_index) is not int or segment_index < 0):
        raise ValueError("invalid recording segment index")
    _parse_timestamp(data["createdAt"])
    return VoiceRecording(
        recording_id=data["recordingId"],
        character_id=data["characterId"],
        history_entry_id=data["historyEntryId"],
        created_at=data["createdAt"],
        tone=data["tone"],
        portrait=data["portrait"],
        provider=data["provider"],
        media_type=data["mediaType"],
        byte_length=byte_length,
        favorite=data["favorite"],
        directory=directory,
        audio_path=directory / "audio.wav",
        segment_index=segment_index,
    )


def _validate_wav(path: Path) -> None:
    if path.is_symlink() or not path.is_file():
        raise VoiceRecordingError("AUDIO_RECORDING_INVALID", "audio file is unavailable")
    try:
        with wave.open(str(path), "rb") as handle:
            if handle.getnchannels() not in {1, 2}:
                raise ValueError("unsupported channel count")
            if handle.getsampwidth() not in {1, 2, 3, 4}:
                raise ValueError("unsupported sample width")
            if handle.getframerate() <= 0 or handle.getnframes() <= 0:
                raise ValueError("empty WAV")
            frame_size = handle.getnchannels() * handle.getsampwidth()
            handle.setpos(handle.getnframes() - 1)
            if len(handle.readframes(1)) != frame_size:
                raise ValueError("truncated WAV")
    except (OSError, ValueError, EOFError, wave.Error) as exc:
        raise VoiceRecordingError("AUDIO_RECORDING_INVALID", "audio WAV is invalid") from exc


def _copy_and_sync(source: Path, target: Path) -> None:
    with source.open("rb") as reader, target.open("xb") as writer:
        shutil.copyfileobj(reader, writer)
        writer.flush()
        os.fsync(writer.fileno())


def _parse_timestamp(value: str) -> datetime:
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp must include a timezone")
    return parsed


def _timestamp(value: str) -> float:
    return _parse_timestamp(value).timestamp()


def _require_safe_id(value: str, field: str) -> None:
    if not isinstance(value, str) or not _SAFE_ID.fullmatch(value):
        raise ValueError(f"{field} is invalid")


def _sync_directory(path: Path) -> None:
    if os.name == "nt":
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


__all__ = [
    "DEFAULT_NON_FAVORITE_LIMIT",
    "PlaybackCopy",
    "RECORDING_SCHEMA_VERSION",
    "RecordingDiagnostic",
    "VoiceRecording",
    "VoiceRecordingError",
    "VoiceRecordingStore",
]
