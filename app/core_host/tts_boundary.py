"""Generation-scoped Runtime v2 TTS synthesis and recording boundary."""

from __future__ import annotations

import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from typing import Any, Callable, Mapping

from app.core_host.protocol import error_payload, event, response
from app.core.runtime_log import log_event
from app.core.diagnostics import exception_diagnostics
from app.plugins.runtime_v4 import CLOSE_TIMEOUT_SECONDS
from app.storage.tts_storage import TtsStorage, TtsStorageUnavailable
from app.storage.paths import StoragePaths
from app.storage.timeline import TimelineDataError, TimelineKind, TimelineStore
from app.voice.cache_settings import VoiceCacheSettings, load_voice_cache_settings

from app.voice.recording_store import VoiceRecording, VoiceRecordingError, VoiceRecordingStore


TTS_CAPABILITY = "assistant.tts-v1"
TTS_REQUEST_NAMES = frozenset(
    {
        "tts.synthesis.start",
        "tts.history.prepare",
        "tts.synthesis.cancel",
        "tts.settings.get",
        "tts.settings.save",
        "tts.status.get",
        "tts.playback.observe",
    }
)
MAX_ACTIVE_SYNTHESIS = 2


class TTSBoundaryError(RuntimeError):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        retryable: bool = False,
        provider_error_code: str | None = None,
        diagnostics: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.retryable = retryable
        self.provider_error_code = provider_error_code
        self.diagnostics = dict(diagnostics or {})

    def public_error(self) -> dict[str, Any]:
        payload = error_payload(self.code, self.message)
        payload["retryable"] = self.retryable
        return payload


@dataclass
class _Segment:
    operation_id: str
    segment_index: int
    text: str
    tone: str
    portrait: str
    character_id: str
    history_entry_id: str
    segment_count: int | None = None
    background: bool = False
    state: str = "pending"
    request_id: str = ""
    recording: VoiceRecording | None = None


class _PluginSynthesisHandle:
    """Wait for a Hub synthesis job."""

    def __init__(self, application: object, request_id: str, provider_id: str) -> None:
        self._application = application
        self.request_id = request_id
        self.provider_id = provider_id

    def result(self) -> Mapping[str, Any]:
        try:
            result = getattr(self._application, "call_service")(
                "sakura.tts",
                "wait",
                self.request_id,
            )
        except Exception as error:
            raise TTSBoundaryError(
                "TTS_SERVICE_UNAVAILABLE",
                "TTS Hub job is unavailable",
                retryable=True,
            ) from error
        if not isinstance(result, Mapping):
            raise TTSBoundaryError("TTS_SYNTHESIS_FAILED", "TTS Hub job result is invalid")
        state = result.get("state")
        if result.get("requestId") != self.request_id:
            raise TTSBoundaryError("TTS_SYNTHESIS_FAILED", "TTS Hub job identity changed")
        if state == "failed":
            self._raise_failed(result.get("errorCode"), result.get("diagnostics"))
        if result.get("providerId") != self.provider_id:
            raise TTSBoundaryError("TTS_SYNTHESIS_FAILED", "TTS Provider identity changed")
        if state == "cancelled":
            raise TTSBoundaryError(
                "TTS_SYNTHESIS_CANCELLED",
                "TTS synthesis was cancelled",
            )
        if state == "succeeded" and isinstance(result.get("artifact"), Mapping):
            return result
        raise TTSBoundaryError("TTS_SYNTHESIS_FAILED", "TTS Hub job result is invalid")


    def cancel(self) -> bool:
        try:
            result = getattr(self._application, "call_service")(
                "sakura.tts",
                "cancel",
                self.request_id,
                timeout=CLOSE_TIMEOUT_SECONDS,
            )
        except Exception:
            return False
        return bool(isinstance(result, Mapping) and result.get("accepted"))

    @staticmethod
    def _raise_failed(error_code: object, diagnostics: object = None) -> None:
        code = error_code if isinstance(error_code, str) else "TTS_SYNTHESIS_FAILED"
        diagnostics = {"cause_code": code, **(diagnostics if isinstance(diagnostics, Mapping) else {})}
        if code == "TTS_DISABLED":
            raise TTSBoundaryError("TTS_DISABLED", "角色语音已关闭")
        if code == "TTS_BACKGROUND_DEFERRED":
            raise TTSBoundaryError(code, "当前引擎暂不执行后台语音补齐。", retryable=True)
        if code in {
            "TTS_PROVIDER_NOT_SELECTED",
            "TTS_PROVIDER_UNAVAILABLE",
            "TTS_JOB_NOT_FOUND",
        }:
            raise TTSBoundaryError(
                "TTS_SERVICE_UNAVAILABLE",
                "configured TTS Provider is unavailable",
                retryable=True,
                provider_error_code=code,
                diagnostics=diagnostics,
            )
        if code in {"TTS_ARTIFACT_INVALID", "TTS_JOB_RESULT_INVALID"}:
            raise TTSBoundaryError(
                "AUDIO_RECORDING_INVALID",
                "TTS audio artifact is invalid",
                provider_error_code=code,
                diagnostics=diagnostics,
            )
        raise TTSBoundaryError(
            "TTS_SYNTHESIS_FAILED",
            str(diagnostics.get("diagnostic") or "语音合成失败。"),
            provider_error_code=code,
            diagnostics=diagnostics,
        )


class TTSBoundary:
    def __init__(
        self,
        generation_id: str,
        user_root: Path,
        *,
        session_provider: Callable[[], object | None],
        character_presentation_provider: Callable[[], object | None] | None = None,
        plugin_application_provider: Callable[[], object | None] | None = None,
        event_publisher: Callable[[dict[str, Any]], None] | None = None,
        recording_store: VoiceRecordingStore | None = None,
    ) -> None:
        self._generation_id = generation_id
        self._user_root = Path(user_root)
        self._tts_storage = TtsStorage(self._user_root)
        self._session_provider = session_provider
        self._character_presentation_provider = character_presentation_provider
        self._plugin_application_provider = plugin_application_provider
        self._event_publisher = event_publisher
        self._recordings = recording_store or VoiceRecordingStore(self._user_root)
        self._timeline = TimelineStore(StoragePaths(self._user_root).timeline_database())
        self._lock = threading.RLock()
        self._segments: dict[tuple[str, int], _Segment] = {}
        self._cancelled_history: set[str] = set()
        self._handles: dict[str, object] = {}
        self._closed = False

    def set_event_publisher(self, publisher: Callable[[dict[str, Any]], None]) -> None:
        with self._lock:
            self._event_publisher = publisher

    def warmup_current_selection(self) -> None:
        """Queue startup of the selected managed Provider without delaying readiness."""

        with self._lock:
            if self._closed:
                return
        session = self._session_provider()
        application = self._plugin_application()
        character = getattr(session, "character", None) if session is not None else None
        character_id = str(getattr(character, "id", ""))
        if application is None or not character_id:
            return
        try:
            self._require_storage_root()
        except TTSBoundaryError as error:
            log_event(
                "TTS",
                "TTS startup warmup skipped because storage is unavailable",
                {
                    "generation": self._generation_id,
                    "code": error.code,
                },
                event="tts.service.warmup_skipped",
                severity="warning",
            )
            return
        try:
            result = getattr(application, "call_service")(
                "sakura.tts",
                "warmup",
                character_id,
            )
        except Exception:
            log_event(
                "TTS",
                "TTS startup warmup could not be queued",
                {
                    "generation": self._generation_id,
                    "code": "TTS_WARMUP_FAILED",
                },
                event="tts.service.warmup_failed",
                severity="warning",
            )
            return
        accepted = isinstance(result, Mapping) and bool(result.get("accepted"))
        reason_code = (
            result.get("reasonCode", "TTS_WARMUP_SKIPPED")
            if isinstance(result, Mapping)
            else "TTS_WARMUP_SKIPPED"
        )
        skipped = (isinstance(result, Mapping) and result.get("status") == "skipped") or reason_code in {
            "TTS_DISABLED",
            "TTS_PROVIDER_NOT_SELECTED",
            "TTS_WARMUP_SKIPPED",
        }
        attributes: dict[str, object] = {
            "generation": self._generation_id,
            "provider": result.get("providerId", "") if isinstance(result, Mapping) else "",
            "status": "queued" if accepted else "skipped" if skipped else "failed",
            "reason_code": reason_code,
        }
        if isinstance(result, Mapping):
            if isinstance(result.get("diagnostics"), Mapping):
                attributes = {**result["diagnostics"], **attributes}
            if isinstance(result.get("stage"), str):
                attributes["stage"] = result["stage"]
            if isinstance(result.get("errorType"), str):
                attributes["error_type"] = result["errorType"]
        log_event(
            "TTS",
            "TTS startup warmup queued"
            if accepted
            else "TTS startup warmup skipped"
            if skipped
            else "TTS startup warmup failed",
            attributes,
            event=(
                "tts.service.warmup_queued"
                if accepted
                else "tts.service.warmup_skipped"
                if skipped
                else "tts.service.warmup_failed"
            ),
            severity="warning" if not accepted and not skipped else "info",
        )

    def authorize_segment(
        self,
        *,
        operation_id: str,
        segment_index: int,
        text: str,
        tone: str,
        portrait: str,
        character_id: str,
        history_entry_id: str,
        segment_count: int | None = None,
        background: bool = False,
    ) -> bool:
        if not text.strip() or segment_index < 0:
            return False
        with self._lock:
            if self._closed:
                return False
            key = (operation_id, segment_index)
            self._segments[key] = _Segment(
                operation_id=operation_id,
                segment_index=segment_index,
                text=text,
                tone=tone,
                portrait=portrait,
                character_id=character_id,
                history_entry_id=history_entry_id,
                segment_count=segment_count,
                background=background,
            )
        return True

    def release_unstarted(self, operation_id: str | None = None) -> None:
        with self._lock:
            for key, item in tuple(self._segments.items()):
                if item.state == "pending" and (
                    item.operation_id == operation_id if operation_id is not None else not item.background
                ):
                    del self._segments[key]

    def handle(self, request: dict[str, Any]) -> dict[str, Any]:
        try:
            self._validate_generation(request)
            self._refresh_cache_settings()
            name = str(request.get("name", ""))
            if name == "tts.synthesis.start":
                payload = self._handle_start(request)
            elif name == "tts.history.prepare":
                payload = self._handle_history_prepare(request)
            elif name == "tts.synthesis.cancel":
                payload = self._handle_cancel(request)
            elif name == "tts.settings.get":
                payload = self._handle_settings_get(request)
            elif name == "tts.settings.save":
                payload = self._handle_settings_save(request)
            elif name == "tts.status.get":
                payload = self._handle_status_get(request)
            elif name == "tts.playback.observe":
                payload = self._handle_playback_observe(request)
            else:
                raise TTSBoundaryError("UNKNOWN_CONTROL", "unsupported TTS request")
            return response(
                request,
                generation_id=self._generation_id,
                protocol_minor=int(request.get("protocolMinor", 2)),
                payload=payload,
            )
        except TTSBoundaryError as error:
            return response(
                request,
                generation_id=self._generation_id,
                protocol_minor=int(request.get("protocolMinor", 2)),
                error=error.public_error(),
            )

    def cache_status(self, headroom: int) -> dict[str, Any]:
        settings = self._refresh_cache_settings()
        with self._lock:
            self._ensure_open_locked()
            identity = self._voice_character_identity()
            if identity is None:
                raise TTSBoundaryError("SPEECH_CHARACTER_NOT_CURRENT", "当前角色不可用")
            character_id = identity[0]
            return {"characterId": character_id, "idleFill": settings.idle_fill,
                    "busy": self._user_voice_busy_locked(""),
                    "hasRoom": self._recordings.has_room(character_id, headroom=headroom),
                    "latestCursor": self._timeline.latest_cursor(character_id) if self._timeline.path.is_file() else ""}

    def cache_page(self, character_id: str, before_cursor: str | None, limit: int) -> dict[str, Any]:
        self._refresh_cache_settings()
        with self._lock:
            self._ensure_open_locked()
            identity = self._voice_character_identity()
            if identity is None or character_id != identity[0]:
                raise TTSBoundaryError("SPEECH_CHARACTER_NOT_CURRENT", "角色已切换")
            if not self._timeline.path.is_file():
                return {"entries": [], "nextCursor": None, "hasMore": False}
            cache = self._recordings.cache_snapshot(character_id)
            return self._cache_page(character_id, before_cursor, limit, cache.recorded_segments)

    def idle_cache_page(
        self, latest_cursor: str | None, before_cursor: str | None, limit: int, headroom: int,
    ) -> dict[str, Any] | None:
        settings = self._refresh_cache_settings()
        with self._lock:
            self._ensure_open_locked()
            if not settings.idle_fill or self._user_voice_busy_locked(""):
                return None
            identity = self._voice_character_identity()
        if identity is None or not self._timeline.path.is_file():
            return None
        # 录音校验和历史读取不占用前台合成锁。最新游标包含角色和数据库身份。
        character_id = identity[0]
        cache = self._recordings.cache_snapshot(character_id, headroom=headroom)
        if not cache.has_room:
            return None
        latest = self._timeline.latest_cursor(character_id)
        if latest != latest_cursor:
            before_cursor = None
        page = self._cache_page(character_id, before_cursor, limit, cache.recorded_segments)
        with self._lock:
            if self._closed or self._user_voice_busy_locked("") or self._voice_character_identity() != identity:
                return None
        return {"characterId": character_id, "latestCursor": latest, **page}

    def _cache_page(
        self, character_id: str, before_cursor: str | None, limit: int, recorded: frozenset[tuple[str, int]],
    ) -> dict[str, Any]:
        entries, next_cursor, _, _ = self._timeline.read_history_page(
            character_id, limit, before_cursor=before_cursor, one_way=True)
        return {"entries": [{"entryId": entry.entry_id, "kind": entry.kind.value,
            "segments": [{"hasText": bool(segment.get("text", "").strip()),
                "suppressed": segment.get("suppressTts") is True,
                "recorded": (entry.entry_id, index) in recorded}
                for index, segment in enumerate(entry.payload.get("segments", []))]}
            for entry in entries], "nextCursor": next_cursor, "hasMore": next_cursor is not None}

    def _refresh_cache_settings(self) -> VoiceCacheSettings:
        settings = load_voice_cache_settings(self._user_root)
        self._recordings.apply_cache_settings(settings.directory, settings.max_bytes)
        return settings

    def _user_voice_busy_locked(self, operation_id: str) -> bool:
        return any(
            item.operation_id != operation_id
            and item.state in {"pending", "synthesizing", "committing", "cancelling"}
            for item in self._segments.values()
        )

    def _preempt_background(self) -> None:
        with self._lock:
            request_ids: list[str] = []
            for item in self._segments.values():
                if not item.background:
                    continue
                if item.state not in {"pending", "synthesizing", "committing"}:
                    continue
                if item.request_id:
                    item.state = "cancelling"
                    request_ids.append(item.request_id)
                else:
                    item.state = "cancelled"
        for request_id in request_ids:
            self._cancel_request_id(request_id)

    def close(self) -> None:
        self.cancel_all()
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._handles.clear()
            self._segments.clear()
            self._cancelled_history.clear()
        self._recordings.cleanup_generation(self._generation_id)

    def reset_character(self) -> None:
        self.cancel_all()
        with self._lock:
            for segment in self._segments.values():
                segment.state = "cancelling"
            self._segments.clear()
            self._cancelled_history.clear()

    def cancel_all(self) -> None:
        """Signal every in-flight synthesis before Router/generation teardown waits."""

        with self._lock:
            handles = tuple(self._handles.values())
            for segment in self._segments.values():
                if segment.state in {"synthesizing", "cancelling"}:
                    segment.state = "cancelling"
        for handle in handles:
            cancel = getattr(handle, "cancel", None)
            if callable(cancel):
                try:
                    cancel()
                except Exception:
                    pass

    def _handle_history_prepare(self, request: Mapping[str, Any]) -> dict[str, Any]:
        return self._handle_start(request, reuse_recording=True)

    def speech_character(
        self, character_id: str | None, *, background: bool, operation_id: str = "",
    ) -> str:
        with self._lock:
            self._ensure_open_locked()
            identity = self._voice_character_identity()
            if background and (not self._refresh_cache_settings().idle_fill or self._user_voice_busy_locked(operation_id)):
                raise TTSBoundaryError("TTS_BACKGROUND_DEFERRED", "后台语音暂不可用", retryable=True)
        if identity is None or (character_id and identity[0] != character_id):
            raise TTSBoundaryError("SPEECH_CHARACTER_NOT_CURRENT", "角色已切换")
        return identity[0]

    def _read_segment_text(self, segment: _Segment) -> None:
        try:
            entry = self._timeline.get_entry(segment.character_id, segment.history_entry_id)
        except TimelineDataError as error:
            raise TTSBoundaryError("TIMELINE_READ_FAILED", "聊天记录读取失败") from error
        segments = entry.payload.get("segments", []) if entry is not None else []
        if entry is None or entry.kind is not TimelineKind.ASSISTANT or segment.segment_index >= len(segments):
            raise TTSBoundaryError("TTS_SEGMENT_NOT_AUTHORIZED", "聊天记录中没有该语音段落")
        saved = segments[segment.segment_index]
        if not saved.get("text", "").strip() or saved.get("suppressTts") is True:
            raise TTSBoundaryError("TTS_SEGMENT_NOT_AUTHORIZED", "该段落不支持朗读")
        segment.text = saved["text"]
        segment.tone = saved.get("tone", "")
        segment.portrait = saved.get("portrait", "")
        segment.segment_count = len(segments)

    def history_segment(
        self, operation_id: str, character_id: str | None, entry_id: str,
        index: int, background: bool = False,
    ) -> _Segment:
        self._refresh_cache_settings()
        if type(index) is not int or index < 0 or not isinstance(entry_id, str) or not entry_id.strip():
            raise TTSBoundaryError("TTS_SEGMENT_NOT_AUTHORIZED", "朗读段落标识无效")
        character = self.speech_character(character_id, background=background)
        segment = _Segment(operation_id, index, "", "", "", character, entry_id, background=background)
        segment.recording = self._recordings.for_segment(character, entry_id, index)
        if segment.recording is None:
            self._read_segment_text(segment)
        return segment

    def prepare_speech(self, segment: _Segment) -> VoiceRecording:
        return self._handle_start({"payload": {
            "operationId": segment.operation_id, "segmentIndex": segment.segment_index,
        }}, prepared=segment, recording_only=True)

    def cancel_speech(self, operation_id: str) -> bool:
        return self._handle_cancel({"payload": {"operationId": operation_id}})["accepted"]

    def _handle_start(self, request: Mapping[str, Any], *, reuse_recording: bool = False,
                      recording_only: bool = False, prepared: _Segment | None = None):
        payload = request.get("payload")
        if not isinstance(payload, Mapping):
            raise TTSBoundaryError("TTS_SEGMENT_NOT_AUTHORIZED", "朗读请求无效")
        operation_id = payload.get("operationId") or request.get("id") or uuid.uuid4().hex
        segment_index = payload.get("segmentIndex", 0)
        if not isinstance(operation_id, str) or type(segment_index) is not int or segment_index < 0:
            raise TTSBoundaryError("TTS_SEGMENT_NOT_AUTHORIZED", "朗读段落标识无效")
        key = (operation_id, segment_index)
        if prepared is None or not prepared.background:
            self._preempt_background()
        with self._lock:
            self._ensure_open_locked()
            if operation_id in self._cancelled_history:
                raise TTSBoundaryError("TTS_SYNTHESIS_CANCELLED", "朗读已取消")
            segment = prepared or self._segments.get(key)
            if segment is None or reuse_recording or "text" in payload:
                text = payload.get("text")
                entry_id = payload.get("historyEntryId")
                character_id = payload.get("characterId")
                if not reuse_recording and isinstance(text, str) and text.strip():
                    character = character_id or self.speech_character(None, background=False)
                    segment = _Segment(operation_id, segment_index, text, payload.get("tone", ""),
                        payload.get("portrait", ""), character, entry_id or operation_id,
                        payload.get("segmentCount"))
                else:
                    segment = self.history_segment(operation_id, character_id, entry_id, segment_index)
            if segment.background:
                self.speech_character(segment.character_id, background=True)
            if key in self._segments and self._segments[key].state != "pending":
                raise TTSBoundaryError("TTS_SERVICE_UNAVAILABLE", "该段落正在合成")
            recording = segment.recording
            if recording is None and sum(item.state == "synthesizing" for item in self._segments.values()) >= MAX_ACTIVE_SYNTHESIS:
                raise TTSBoundaryError(
                    "TTS_SERVICE_UNAVAILABLE", "TTS synthesis capacity is full", retryable=True
                )
            request_id = f"tts-{uuid.uuid4().hex}"
            self._segments[key] = segment
            segment.state = "synthesizing"
            segment.request_id = request_id

        started_at = monotonic()
        reused = recording is not None
        try:
            if recording is not None:
                try:
                    descriptor = {} if recording_only else self._recording_descriptor(recording)
                except TTSBoundaryError as error:
                    # A concurrent commit may prune this recording after lookup.
                    # Only an actually missing/invalid record can fall back to synthesis.
                    if error.code != "AUDIO_RECORDING_INVALID" or self._recordings.get(recording.recording_id) is not None:
                        raise
                    recording = None
                    reused = False
                else:
                    provider_id = recording.provider
            if recording is None:
                with self._lock:
                    if sum(item.state == "synthesizing" for item in self._segments.values()) > MAX_ACTIVE_SYNTHESIS:
                        raise TTSBoundaryError("TTS_SERVICE_UNAVAILABLE", "TTS synthesis capacity is full", retryable=True)
                if not segment.text:
                    self._read_segment_text(segment)
                self._require_storage_root()
                descriptor, recording, provider_id = self._synthesize_with_plugin(
                    segment,
                    request_id,
                    recording_only=recording_only,
                )
            log_event(
                "TTS", "TTS audio prepared",
                {
                    "provider": provider_id,
                    "operation_id": operation_id,
                    "segment_index": segment_index,
                    "segment_count": segment.segment_count,
                    "request_id": request_id,
                    "recording_id": recording.recording_id,
                    "bytes": recording.byte_length,
                },
                event="tts.recording.reused" if reused else "tts.recording.committed",
            )
            with self._lock:
                if segment.state == "cancelling" or self._segments.get((operation_id, segment_index)) is not segment:
                    raise TTSBoundaryError("TTS_SYNTHESIS_CANCELLED", "角色语音任务已失效")
                segment.state = "ready"
            log_event(
                "TTS", "TTS synthesis ready",
                {
                    "provider": provider_id,
                    "operation_id": operation_id,
                    "segment_index": segment_index,
                    "segment_count": segment.segment_count,
                    "request_id": request_id,
                    "recording_id": recording.recording_id,
                    "bytes": recording.byte_length,
                    "elapsed_ms": round((monotonic() - started_at) * 1000),
                },
                event="tts.synthesis.ready",
            )
            with self._lock:
                if segment.state == "cancelling":
                    raise TTSBoundaryError("TTS_SYNTHESIS_CANCELLED", "角色语音任务已失效")
                if not recording_only:
                    descriptor["segmentIndex"] = segment_index
                    if segment.segment_count is not None:
                        descriptor["segmentCount"] = segment.segment_count
                    self._publish(request, "tts.synthesis.ready", {**descriptor, "operationId": operation_id, "segmentIndex": segment_index})
            return recording if recording_only else descriptor
        except TTSBoundaryError as error:
            if error.code == "TTS_DISABLED" and not reuse_recording and not recording_only:
                self.release_unstarted(operation_id)
            if error.code in {"TTS_DISABLED", "TTS_BACKGROUND_DEFERRED"}:
                self._log_synthesis_terminal(
                    segment, error.code, started_at, "skipped",
                )
            elif error.code == "TTS_SYNTHESIS_CANCELLED":
                self._log_synthesis_terminal(
                    segment,
                    error.code,
                    started_at,
                    "cancelled",
                )
                if not recording_only:
                    self._publish(
                        request,
                        "tts.synthesis.cancelled",
                        self._segment_payload(segment),
                    )
            else:
                self._log_synthesis_terminal(
                    segment,
                    error.code,
                    started_at,
                    "failed",
                    provider_error_code=error.provider_error_code,
                )
                if not recording_only:
                    self._publish_failure(request, segment, error)
            raise
        finally:
            with self._lock:
                self._handles.pop(request_id, None)
                if self._segments.get(key) is segment:
                    del self._segments[key]

    def _handle_cancel(self, request: Mapping[str, Any]) -> dict[str, Any]:
        payload = request.get("payload")
        if not isinstance(payload, Mapping):
            raise TTSBoundaryError("TTS_SYNTHESIS_CANCELLED", "invalid cancellation identity")
        if "operationId" in payload:
            operation_id = payload.get("operationId")
            if not isinstance(operation_id, str) or not operation_id.strip():
                raise TTSBoundaryError(
                    "TTS_SYNTHESIS_CANCELLED",
                    "invalid cancellation identity",
                )
            with self._lock:
                # Cancellation can arrive before preparation on the concurrent router.
                self._cancelled_history.add(operation_id)
                segments = [
                    item
                    for item in self._segments.values()
                    if item.operation_id == operation_id
                    and item.state in {"pending", "synthesizing", "cancelling"}
                ]
                request_ids = [
                    item.request_id
                    for item in segments
                    if item.request_id
                ]
                for segment in segments:
                    if segment.request_id:
                        segment.state = "cancelling"
                    else:
                        self._segments.pop((operation_id, segment.segment_index), None)
                accepted = bool(segments) or not any(item.operation_id == operation_id for item in self._segments.values())
            for request_id in request_ids:
                accepted = self._cancel_request_id(request_id) or accepted
            return {"accepted": accepted, "operationId": operation_id}
        request_id = payload.get("requestId")
        if not isinstance(request_id, str) or not request_id.strip():
            raise TTSBoundaryError("TTS_SYNTHESIS_CANCELLED", "invalid cancellation identity")
        return {"accepted": self._cancel_request_id(request_id), "requestId": request_id}

    def _cancel_request_id(self, request_id: str) -> bool:
        with self._lock:
            segment = next(
                (
                    item
                    for item in self._segments.values()
                    if item.request_id == request_id and item.state in {"synthesizing", "cancelling"}
                ),
                None,
            )
            if segment is None:
                return False
            segment.state = "cancelling"
            handle = self._handles.get(request_id)
        if handle is not None:
            handle.cancel()
        else:
            application = self._plugin_application()
            if application is not None:
                try:
                    getattr(application, "call_service")(
                        "sakura.tts",
                        "cancel",
                        request_id,
                        timeout=CLOSE_TIMEOUT_SECONDS,
                    )
                except Exception:
                    pass
        return True

    def _synthesize_with_plugin(
        self,
        segment: _Segment,
        request_id: str,
        *,
        recording_only: bool = False,
    ) -> tuple[dict[str, Any], object, str]:
        application = self._plugin_application()
        if application is None:
            raise TTSBoundaryError(
                "TTS_SERVICE_UNAVAILABLE",
                "TTS Hub is unavailable",
                retryable=True,
            )
        with self._lock:
            if segment.state == "cancelling":
                raise TTSBoundaryError(
                    "TTS_SYNTHESIS_CANCELLED",
                    "TTS synthesis was cancelled",
                )
        try:
            result = getattr(application, "call_service")(
                "sakura.tts",
                "begin",
                {
                    "requestId": request_id,
                    "characterId": segment.character_id,
                    "text": segment.text,
                    "options": {
                        "tone": segment.tone,
                        "portrait": segment.portrait,
                        **({"background": True} if segment.background else {}),
                    },
                },
            )
        except Exception as error:
            if getattr(error, "code", "") in {
                "SERVICE_MISSING",
                "GENERATION_INVALIDATED",
            }:
                raise TTSBoundaryError(
                    "TTS_SERVICE_UNAVAILABLE",
                    "TTS Hub is unavailable",
                    retryable=True,
                ) from error
            raise TTSBoundaryError(
                "TTS_SYNTHESIS_FAILED",
                "TTS Hub job could not start",
                retryable=True,
            ) from error
        if not isinstance(result, Mapping) or result.get("requestId") != request_id:
            raise TTSBoundaryError("TTS_SYNTHESIS_FAILED", "TTS Hub job result is invalid")
        if result.get("state") == "failed":
            _PluginSynthesisHandle._raise_failed(result.get("errorCode"), result.get("diagnostics"))
        provider_id = result.get("providerId")
        if (
            result.get("state") != "running"
            or not isinstance(provider_id, str)
            or not provider_id
        ):
            raise TTSBoundaryError("TTS_SYNTHESIS_FAILED", "TTS Provider identity is invalid")
        log_event("TTS", "TTS synthesis started", {
            "operation_id": segment.operation_id, "segment_index": segment.segment_index,
            "request_id": request_id, "segment_count": segment.segment_count,
        }, event="tts.synthesis.started")
        handle = _PluginSynthesisHandle(application, request_id, provider_id)
        with self._lock:
            closed = self._closed
            cancelled = segment.state == "cancelling"
            if not closed:
                self._handles[request_id] = handle
        if closed or cancelled:
            handle.cancel()
        if closed:
            raise TTSBoundaryError("TTS_SYNTHESIS_CANCELLED", "TTS generation is closed")

        artifact = handle.result()["artifact"]
        artifact_id = artifact.get("artifactId")
        try:
            with self._lock:
                if self._closed:
                    raise TTSBoundaryError("TTS_SYNTHESIS_CANCELLED", "TTS generation is closed")
                if segment.state != "synthesizing":
                    raise TTSBoundaryError("TTS_SYNTHESIS_CANCELLED", "TTS synthesis was cancelled")
                if segment.background:
                    # 等待合成期间可能关闭补齐、切换角色或开始前台朗读。
                    self.speech_character(segment.character_id, background=True, operation_id=segment.operation_id)
                segment.state = "committing"
            descriptor, recording = self._commit_plugin_audio(
                application, artifact, segment, provider=provider_id, recording_only=recording_only,
            )
            return descriptor, recording, provider_id
        finally:
            if isinstance(artifact_id, str) and artifact_id.startswith("artifact_"):
                self._release_plugin_artifact(application, artifact_id)

    def _commit_plugin_audio(
        self,
        application: object,
        descriptor: Mapping[str, Any],
        segment: _Segment,
        *,
        provider: str,
        recording_only: bool = False,
    ) -> tuple[dict[str, Any], object]:
        """Commit a plugin result without delegating recording/playback ownership."""

        artifact_id = descriptor.get("artifactId")
        media_type = descriptor.get("mediaType")
        byte_length = descriptor.get("byteLength")
        if (
            not isinstance(artifact_id, str)
            or not artifact_id.startswith("artifact_")
            or media_type != "audio/wav"
            or isinstance(byte_length, bool)
            or not isinstance(byte_length, int)
            or byte_length <= 0
        ):
            raise TTSBoundaryError("AUDIO_RECORDING_INVALID", "invalid plugin audio artifact")
        try:
            artifact = getattr(application, "resolve_committed_artifact")(artifact_id)
            if (
                getattr(artifact, "media_type", None) != media_type
                or getattr(artifact, "byte_length", None) != byte_length
            ):
                raise TTSBoundaryError(
                    "AUDIO_RECORDING_INVALID",
                    "plugin audio artifact descriptor mismatch",
                )
            recording = self._recordings.commit(
                Path(getattr(artifact, "path")),
                character_id=segment.character_id,
                history_entry_id=segment.history_entry_id,
                segment_index=segment.segment_index,
                tone=segment.tone,
                portrait=segment.portrait,
                provider=provider,
            )
            return ({} if recording_only else self._recording_descriptor(recording)), recording
        except TTSBoundaryError:
            raise
        except (OSError, ValueError, VoiceRecordingError) as error:
            raise TTSBoundaryError(
                "AUDIO_RECORDING_INVALID",
                "plugin audio artifact could not be committed",
            ) from error
        except Exception as error:
            raise TTSBoundaryError(
                "AUDIO_RECORDING_INVALID",
                "plugin audio artifact is unavailable",
            ) from error

    def _recording_descriptor(self, recording: VoiceRecording) -> dict[str, Any]:
        try:
            playback = self._recordings.create_playback_copy(
                recording, generation_id=self._generation_id,
            )
        except (OSError, ValueError, VoiceRecordingError) as error:
            raise TTSBoundaryError("AUDIO_RECORDING_INVALID", "保留语音无法播放") from error
        return {
            "opaqueId": playback.opaque_id, "recordingId": playback.recording_id,
            "mediaType": playback.media_type, "byteLength": playback.byte_length,
        }

    @staticmethod
    def _release_plugin_artifact(application: object, artifact_id: str) -> None:
        try:
            getattr(application, "release_committed_artifact")(artifact_id)
        except Exception as error:
            log_event("TTS", "临时语音释放失败", exception_diagnostics(
                error, reason_code="TTS_ARTIFACT_RELEASE_FAILED", stage="release_audio",
            ), event="tts.artifact.release.failed", severity="warning")

    def _handle_settings_get(self, request: Mapping[str, Any]) -> dict[str, Any]:
        if request.get("payload") not in ({}, None):
            raise TTSBoundaryError("INVALID_TTS_SETTINGS", "settings get payload must be empty")
        return self._voice_settings_snapshot()

    def _handle_settings_save(self, request: Mapping[str, Any]) -> dict[str, Any]:
        payload = request.get("payload")
        if not isinstance(payload, Mapping):
            raise TTSBoundaryError("INVALID_TTS_SETTINGS", "settings save payload is invalid")
        draft = payload.get("settings")
        if not isinstance(draft, Mapping) or not {"characterId", "enabled", "providerId"}.issubset(draft):
            raise TTSBoundaryError("INVALID_TTS_SETTINGS", "settings draft is invalid")
        character_id = draft.get("characterId")
        enabled = draft.get("enabled")
        provider_id = draft.get("providerId")
        if (
            (character_id is not None and (not isinstance(character_id, str) or not character_id))
            or not isinstance(enabled, bool)
            or (provider_id is not None and (not isinstance(provider_id, str) or not provider_id))
            or (character_id is None and (enabled or provider_id is not None))
        ):
            raise TTSBoundaryError("INVALID_TTS_SETTINGS", "settings draft is invalid")
        application = self._voice_application()
        if character_id is not None:
            application, current_character_id = self._voice_application_and_character()
            if character_id != current_character_id:
                raise TTSBoundaryError("INVALID_TTS_SETTINGS", "character identity changed")
        selection_saved = False
        reason_code = "CHARACTER_REQUIRED"
        if character_id is not None:
            try:
                getattr(application, "call_service")(
                    "sakura.tts",
                    "configure",
                    character_id,
                    {"enabled": enabled, "provider": provider_id},
                )
            except (OSError, RuntimeError, TypeError, ValueError) as exc:
                raise TTSBoundaryError("INVALID_TTS_SETTINGS", "TTS settings could not be saved") from exc
            selection_saved = True
            reason_code = "READY"
        log_event(
            "TTS", "TTS settings saved",
            {
                "provider": provider_id or "",
                "status": "enabled" if enabled else "disabled",
                "selection_saved": selection_saved,
            },
            event="tts.settings.saved",
        )
        return {
            "snapshot": self._voice_settings_snapshot(),
            "applicationState": "applied",
            "saveState": "complete",
            "selectionSaved": selection_saved,
            "reasonCode": reason_code,
        }

    def _handle_status_get(self, request: Mapping[str, Any]) -> dict[str, Any]:
        if request.get("payload") not in ({}, None):
            raise TTSBoundaryError("INVALID_TTS_SETTINGS", "status payload must be empty")
        return self._voice_settings_snapshot()

    def _voice_application_and_character(self) -> tuple[object, str]:
        application = self._voice_application()
        identity = self._voice_character_identity()
        if identity is None:
            raise TTSBoundaryError(
                "TTS_SERVICE_UNAVAILABLE",
                "TTS capability settings are unavailable",
                retryable=True,
            )
        return application, identity[0]

    def _voice_application(self) -> object:
        application = self._plugin_application()
        if application is None:
            raise TTSBoundaryError(
                "TTS_SERVICE_UNAVAILABLE",
                "TTS capability settings are unavailable",
                retryable=True,
            )
        return application

    def _voice_settings_snapshot(self) -> dict[str, Any]:
        application = self._voice_application()
        character = self._voice_character_identity()
        character_id = character[0] if character is not None else ""
        try:
            status = (
                getattr(application, "call_service")("sakura.tts", "status", character_id)
                if character is not None
                else None
            )
            providers = (
                status.get("providers")
                if isinstance(status, Mapping)
                else getattr(application, "call_service")("sakura.tts", "listProviders")
            )
        except Exception as exc:
            if getattr(exc, "code", "") == "SERVICE_MISSING":
                # Plugin state can change after the settings window inspected it.
                # Only a confirmed expected absence is an empty settings state;
                # an active/failed Hub with a missing service remains a failure.
                unavailable = self._unavailable_voice_settings(application, character)
                if unavailable is not None:
                    return unavailable
            raise TTSBoundaryError(
                "TTS_SERVICE_UNAVAILABLE",
                "TTS capability settings are unavailable",
                retryable=True,
            ) from exc
        if character is not None and not isinstance(status, Mapping):
            raise TTSBoundaryError("INVALID_TTS_SETTINGS", "TTS capability response is invalid")
        if not isinstance(providers, list):
            raise TTSBoundaryError("INVALID_TTS_SETTINGS", "TTS Provider list is invalid")
        return {
            "schemaVersion": 1,
            "availability": {"state": "active", "reasonCode": "READY"},
            "character": (
                {
                    "characterId": character_id,
                    "displayName": character[1][:120],
                }
                if character is not None
                else None
            ),
            "selection": (
                {
                    "configured": bool(status.get("configured")),
                    "enabled": bool(status.get("enabled")),
                    "providerId": (
                        status.get("providerId")
                        if isinstance(status.get("providerId"), str)
                        else None
                    ),
                    "available": bool(status.get("available")),
                    **{key: status[key] for key in ("reasonCode", "stage", "diagnostics") if key in status},
                }
                if isinstance(status, Mapping)
                else None
            ),
            "providers": [dict(item) for item in providers if isinstance(item, Mapping)][:64],

        }

    @staticmethod
    def _unavailable_voice_settings(
        application: object,
        character: tuple[str, str] | None,
    ) -> dict[str, Any] | None:
        runtime = getattr(application, "public_snapshot")()
        if runtime["state"] == "stopped":
            return None
        hubs = [item for item in runtime["plugins"] if "sakura.tts" in item["provides"]]
        enabled_hubs = [item for item in hubs if item["enabled"]]
        if not hubs:
            availability = {"state": "missing", "reasonCode": "TTS_HUB_NOT_INSTALLED"}
        elif not enabled_hubs:
            availability = {"state": "disabled", "reasonCode": "TTS_HUB_DISABLED"}
        elif all(item["state"] == "starting" for item in enabled_hubs):
            availability = {"state": "starting", "reasonCode": "PLUGIN_STARTING"}
        else:
            return None
        return {
            "schemaVersion": 1,
            "availability": availability,
            "character": {"characterId": character[0], "displayName": character[1][:120]}
            if character is not None else None,
            # An unavailable Hub cannot report the persisted character selection.
            "selection": None,
            "providers": [],
        }

    def _voice_character_identity(self) -> tuple[str, str] | None:
        session = self._session_provider()
        character = getattr(session, "character", None) if session is not None else None
        character_id = str(getattr(character, "id", ""))
        if character_id:
            return character_id, str(
                getattr(character, "display_name", character_id)
            )

        if self._character_presentation_provider is None:
            return None
        presentation = self._character_presentation_provider()
        if not isinstance(presentation, Mapping):
            return None
        character_id = presentation.get("characterId")
        display_name = presentation.get("displayName")
        if not isinstance(character_id, str) or not character_id:
            return None
        return (
            character_id,
            display_name if isinstance(display_name, str) and display_name else character_id,
        )

    def _handle_playback_observe(self, request: Mapping[str, Any]) -> dict[str, Any]:
        payload = request.get("payload")
        if not isinstance(payload, Mapping):
            raise TTSBoundaryError("AUDIO_PLAYBACK_FAILED", "invalid playback observation")
        playback_id = payload.get("playbackId")
        recording_id = payload.get("recordingId")
        state = payload.get("state")
        error_code = payload.get("errorCode")
        if (
            not isinstance(playback_id, str)
            or not playback_id.strip()
            or len(playback_id) > 128
            or (recording_id is not None and not isinstance(recording_id, str))
            or state not in {"started", "finished", "stopped", "failed"}
            or (
                error_code is not None
                and (
                    not isinstance(error_code, str)
                    or not error_code
                    or len(error_code) > 64
                    or not error_code.replace("_", "").isalnum()
                )
            )
        ):
            raise TTSBoundaryError("AUDIO_PLAYBACK_FAILED", "invalid playback observation")
        application = self._plugin_application()
        if application is not None:
            event_name = (
                "sakura.host.tts.started"
                if state == "started"
                else "sakura.host.tts.ended"
            )
            summary = {
                "playbackId": playback_id,
                "recordingId": recording_id,
                "outcome": state,
            }
            try:
                recording = self._recordings.get(recording_id) if recording_id else None
            except (OSError, ValueError, VoiceRecordingError):
                recording = None
            if recording is not None and recording.segment_index is not None:
                summary.update(characterId=recording.character_id,
                               historyEntryId=recording.history_entry_id,
                               segmentIndex=recording.segment_index)
            if error_code is not None:
                summary["errorCode"] = error_code
            try:
                getattr(application, "emit_event")(event_name, summary)
            except Exception:
                # Plugin publication is observational and must never affect playback.
                pass
        return {"accepted": True}

    def _plugin_application(self) -> object | None:
        if self._plugin_application_provider is not None:
            return self._plugin_application_provider()
        return None

    def _require_storage_root(self) -> Path:
        try:
            return self._tts_storage.require_root()
        except TtsStorageUnavailable as error:
            raise TTSBoundaryError(
                "TTS_STORAGE_UNAVAILABLE",
                "configured TTS storage is unavailable",
                retryable=True,
            ) from error

    def _validate_generation(self, request: Mapping[str, Any]) -> None:
        if request.get("generationId") != self._generation_id:
            raise TTSBoundaryError("STALE_GENERATION", "TTS request belongs to another generation")
        with self._lock:
            self._ensure_open_locked()

    def _ensure_open_locked(self) -> None:
        if self._closed:
            raise TTSBoundaryError("STALE_GENERATION", "TTS generation is closed")

    def _log_synthesis_terminal(
        self,
        segment: _Segment,
        code: str,
        started_at: float,
        outcome: str,
        *,
        provider_error_code: str | None = None,
    ) -> None:
        event_name = f"tts.synthesis.{outcome}"
        attributes: dict[str, object] = {
            "operation_id": segment.operation_id,
            "segment_index": segment.segment_index,
            "segment_count": segment.segment_count,
            "request_id": segment.request_id,
            "code": code,
            "elapsed_ms": round((monotonic() - started_at) * 1000),
        }
        if provider_error_code:
            attributes["provider_error_code"] = provider_error_code
        log_event(
            "TTS", "TTS synthesis did not complete",
            attributes,
            event=event_name,
            severity="warning" if outcome == "failed" else "info",
        )

    def _publish(self, request: Mapping[str, Any], name: str, payload: Mapping[str, Any]) -> None:
        publisher = self._event_publisher
        if publisher is not None:
            publisher(
                event(
                    request,
                    generation_id=self._generation_id,
                    protocol_minor=int(request.get("protocolMinor", 2)),
                    name=name,
                    payload=payload,
                )
            )

    def _publish_failure(
        self, request: Mapping[str, Any], segment: _Segment, error: TTSBoundaryError
    ) -> None:
        failure = error.public_error()
        failure["details"]["diagnostics"] = exception_diagnostics(
            error, reason_code=error.code, stage=str(request["name"]),
        )
        self._publish(
            request,
            "tts.synthesis.failed",
            {**self._segment_payload(segment), "error": failure},
        )

    @staticmethod
    def _segment_payload(segment: _Segment) -> dict[str, Any]:
        return {
            "operationId": segment.operation_id,
            "segmentIndex": segment.segment_index,
            "requestId": segment.request_id,
        }


__all__ = ["TTSBoundary", "TTSBoundaryError", "TTS_CAPABILITY", "TTS_REQUEST_NAMES"]
