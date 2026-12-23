"""Plugin-scoped preparation of saved reply audio, independent of playback."""

from __future__ import annotations

import threading
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Callable
from collections.abc import Mapping

from app.plugins.host_services import caller_identity


class SpeechHostError(RuntimeError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass
class _SpeechJob:
    owner: tuple[str, str]
    boundary: object
    operation_id: str
    character_id: str
    entry_id: str
    segment_index: int
    done: threading.Event = field(default_factory=threading.Event)
    cancelled: bool = False
    result: dict[str, Any] | None = None
    error: Exception | None = None


class SpeechHostService:
    def __init__(self, *, boundary_provider: Callable, export_audio: Callable,
                 release_artifact: Callable, revoke_exports: Callable,
                 commit_scope: Callable) -> None:
        self._boundary_provider = boundary_provider
        self._export_audio = export_audio
        self._release_artifact = release_artifact
        self._revoke_exports = revoke_exports
        self._commit_scope = commit_scope
        self._lock = threading.RLock()
        self._jobs: dict[str, _SpeechJob] = {}
        self._session_epoch = 0
        self._closed = False
        self._switching_character = False

    def cache_status(self, headroom: int = 0) -> dict[str, Any]:
        caller_identity()
        if type(headroom) is not int or headroom < 0:
            raise SpeechHostError("SPEECH_REQUEST_INVALID")
        with self._lock:
            return self._boundary().cache_status(headroom)

    def cache_page(self, character_id: str, before_cursor: str | None, limit: int) -> dict[str, Any]:
        caller_identity()
        with self._lock:
            return self._boundary().cache_page(character_id, before_cursor, limit)

    def idle_cache_page(
        self, latest_cursor: str | None, before_cursor: str | None, limit: int, headroom: int = 0,
    ) -> dict[str, Any] | None:
        caller_identity()
        if type(headroom) is not int or headroom < 0:
            raise SpeechHostError("SPEECH_REQUEST_INVALID")
        with self._lock:
            boundary = self._boundary()
            epoch = self._session_epoch
        page = boundary.idle_cache_page(latest_cursor, before_cursor, limit, headroom)
        with self._lock:
            return page if epoch == self._session_epoch and self._boundary() is boundary else None

    def _boundary(self):
        boundary = self._boundary_provider()
        if self._closed or self._switching_character or boundary is None:
            raise SpeechHostError("SPEECH_UNAVAILABLE")
        return boundary

    def begin(self, character_id: str, history_entry_id: str, segment_index: int,
              options: Mapping[str, Any] | None = None) -> dict[str, str]:
        owner = caller_identity()
        if not isinstance(character_id, str):
            raise SpeechHostError("SPEECH_REQUEST_INVALID")
        options = {} if options is None else options
        if (not isinstance(options, Mapping)
                or any(type(options[k]) is not bool for k in ("background", "exportAudio") if k in options)):
            raise SpeechHostError("SPEECH_REQUEST_INVALID")
        background, export_audio = options.get("background", False), options.get("exportAudio", True)
        operation_id = "speech-" + uuid.uuid4().hex
        job_id = "speech-job-" + uuid.uuid4().hex
        with self._lock:
            boundary = self._boundary()
            segment = boundary.history_segment(operation_id, character_id, history_entry_id, segment_index, background)
            job = _SpeechJob(owner, boundary, operation_id, segment.character_id,
                             history_entry_id, segment_index)
            self._commit_scope(owner, lambda: self._jobs.__setitem__(job_id, job))

        def run() -> None:
            try:
                if job.cancelled:
                    return
                recording = boundary.prepare_speech(segment)
                with self._lock:
                    if job.cancelled or self._closed or self._jobs.get(job_id) is not job:
                        raise SpeechHostError("TTS_SYNTHESIS_CANCELLED")
                    job.result = {
                        **({"artifact": self._export_audio(owner, recording)} if export_audio else {}),
                        "recordingId": recording.recording_id,
                        "characterId": job.character_id, "historyEntryId": job.entry_id,
                        "segmentIndex": job.segment_index,
                    }
            except Exception as error:
                with self._lock:
                    job.error = error
            finally:
                job.done.set()

        worker = threading.Thread(target=run, name="sakura-speech-" + operation_id[-8:], daemon=True)
        try:
            worker.start()
        except Exception as error:
            with self._lock:
                self._jobs.pop(job_id, None)
            raise SpeechHostError("SPEECH_START_FAILED") from error
        return {"jobId": job_id}

    def wait(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._job(caller_identity(), job_id)
        job.done.wait()
        return self.poll(job_id)

    def poll(self, job_id: str) -> dict[str, Any]:
        with self._lock:
            job = self._job(caller_identity(), job_id)
            if not job.done.is_set():
                return {"status": "running"}
            self._jobs.pop(job_id, None)
            if job.cancelled:
                raise SpeechHostError("TTS_SYNTHESIS_CANCELLED")
            if job.error is not None:
                raise SpeechHostError(getattr(job.error, "code", "TTS_SYNTHESIS_FAILED")) from job.error
            return {"status": "completed", "result": dict(job.result or {})}

    def cancel(self, job_id: str) -> dict[str, bool]:
        with self._lock:
            job = self._job(caller_identity(), job_id)
            accepted = not job.cancelled
            self._cancel(job)
        if accepted:
            job.boundary.cancel_speech(job.operation_id)
        return {"accepted": accepted}

    def _job(self, owner: tuple[str, str], job_id: str) -> _SpeechJob:
        job = self._jobs.get(job_id) if isinstance(job_id, str) else None
        if job is None or job.owner != owner:
            raise SpeechHostError("SPEECH_JOB_NOT_FOUND")
        return job

    def _cancel(self, job: _SpeechJob) -> None:
        job.cancelled = True
        job.done.set()
        if job.result is not None and "artifact" in job.result:
            self._release_artifact(job.result["artifact"]["artifactId"])
            job.result = None

    def revoke_scope(self, plugin_id: str) -> None:
        with self._lock:
            jobs = [job for job in self._jobs.values() if job.owner[0] == plugin_id]
            self._jobs = {key: job for key, job in self._jobs.items() if job.owner[0] != plugin_id}
            for job in jobs:
                self._cancel(job)
            self._revoke_exports(plugin_id)
        for job in jobs:
            job.boundary.cancel_speech(job.operation_id)

    def invalidate_session(self) -> None:
        with self._lock:
            self._session_epoch += 1
            jobs = list(self._jobs.values())
            self._jobs.clear()
            for job in jobs:
                self._cancel(job)
            self._revoke_exports()
        for job in jobs:
            job.boundary.cancel_speech(job.operation_id)

    @contextmanager
    def suspend_for_character_change(self):
        with self._lock:
            self._switching_character = True
        self.invalidate_session()
        try:
            yield
        finally:
            with self._lock:
                self._switching_character = False

    def close(self) -> None:
        with self._lock:
            self._closed = True
        self.invalidate_session()
