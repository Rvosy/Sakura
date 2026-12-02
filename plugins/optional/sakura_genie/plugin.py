from __future__ import annotations
from sakura_provider_errors import provider_failure

import json
import os
import queue
import re
import shutil
import subprocess
import threading
import time
import urllib.request
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping
from urllib.parse import urlparse

try:
    from . import _support
except ImportError:
    import _support  # type: ignore[no-redef]

DEFAULT_GENIE_TTS_API_URL = _support.DEFAULT_GENIE_TTS_API_URL
DEFAULT_TONE = _support.DEFAULT_TONE
GENIE_TTS = _support.GENIE_TTS
OperationCancelled = _support.OperationCancelled
TTSBundleResource = _support.TTSBundleResource
ToneReference = _support.ToneReference
_TTSRequest = _support._TTSRequest
_build_genie_endpoint_url = _support._build_genie_endpoint_url
_build_genie_start_command = _support._build_genie_start_command
_encode_genie_character_name = _support._encode_genie_character_name
_local_tts_subprocess_env = _support._local_tts_subprocess_env
_probe_genie_api_url = _support._probe_genie_api_url
_probe_tcp_port = _support._probe_tcp_port
_resolve_genie_converter_script = _support._resolve_genie_converter_script
_subprocess_path = _support._subprocess_path
_write_genie_audio = _support._write_genie_audio
find_usable_runtime_python = _support.find_usable_runtime_python
installed_bundle_work_dir = _support.installed_bundle_work_dir
is_bundle_supported = _support.is_bundle_supported
read_url_cancellable = _support.read_url_cancellable
terminate_process_tree = _support.terminate_process_tree
urlopen_direct_for_loopback = _support.urlopen_direct_for_loopback
user_facing_path = _support.user_facing_path


PROVIDER_ID = "sakura.tts.genie"
SERVICE_KEY = "sakura.tts.provider.genie"
_ERROR_CODE = re.compile(r"^[A-Z][A-Z0-9_]{0,79}$")
_STOP = object()
_CONVERSION_FORMAT = 1
_CONVERSION_LOG_INTERVAL_SECONDS = 5.0


@dataclass(frozen=True)
class _ProviderConfig:
    enabled: bool
    endpoint_mode: str
    api_url: str
    timeout_seconds: int
    work_dir: Path | None


@dataclass(frozen=True)
class _CharacterVoice:
    character_id: str
    remote_character_name: str
    ref_lang: str
    tone_references: dict[str, list[ToneReference]]
    onnx_model_dir: Path | None
    gpt_model_path: Path | None
    sovits_model_path: Path | None

    def reference(self, tone: object) -> ToneReference:
        tone_key = str(tone or DEFAULT_TONE).strip() or DEFAULT_TONE
        references = self.tone_references.get(tone_key)
        if not references:
            references = self.tone_references.get(DEFAULT_TONE)
        if not references:
            references = [item for values in self.tone_references.values() for item in values]
        if not references:
            raise ValueError("TTS_CHARACTER_CONFIG_INVALID")
        return references[0]


class _Job:
    def __init__(
        self,
        context: object,
        artifacts: object,
        request: Mapping[str, Any],
        voice: _CharacterVoice,
    ) -> None:
        self.request = dict(request)
        self.voice = voice
        self._context = context
        self._artifacts = artifacts
        self._allocation = artifacts.allocate({"mediaType": "audio/wav", "suffix": ".wav"})
        self.output_path = Path(self._allocation["path"])
        self._lock = threading.RLock()
        self._done = threading.Event()
        self._writer_done = threading.Event()
        self._cancelled = threading.Event()
        self._started = False
        self._request: _TTSRequest | None = None
        self._state = "running"
        self._error_code = "TTS_SYNTHESIS_FAILED"
        self._diagnostics = {}
        self._disposer = context.effect(self.close)

    @property
    def cancelled(self) -> bool:
        return self._cancelled.is_set()

    def mark_started(self) -> bool:
        with self._lock:
            if self._state != "running" or self._cancelled.is_set():
                self._state = "cancelled"
                self._writer_done.set()
                self._done.set()
                return False
            self._started = True
            return True

    def attach_request(self, request: _TTSRequest) -> None:
        with self._lock:
            self._request = request
            if self._cancelled.is_set():
                request.cancelled = True

    def succeed(self) -> None:
        with self._lock:
            self._state = "cancelled" if self._cancelled.is_set() else "succeeded"
            self._writer_done.set()
            self._done.set()
            cancelled = self._state == "cancelled"
        if cancelled:
            self._disposer()

    def fail(self, error_code: object) -> None:
        with self._lock:
            self._error_code = _stable_error_code(error_code)
            self._diagnostics = provider_failure(self._error_code, error_code)["diagnostics"]
            self._state = "cancelled" if self._cancelled.is_set() else "failed"
            self._writer_done.set()
            self._done.set()
        self._disposer()

    def cancel(self) -> bool:
        with self._lock:
            accepted = self._state == "running" and not self._cancelled.is_set()
            self._cancelled.set()
            if self._request is not None:
                self._request.cancelled = True
            finished = accepted and not self._started
            if accepted:
                self._done.set()
            if finished:
                self._state = "cancelled"
                self._writer_done.set()
        if finished:
            self._disposer()
        return accepted

    def check_cancelled(self) -> None:
        if self._cancelled.is_set():
            raise OperationCancelled("Genie TTS job cancelled")

    def wait_or_cancel(self, seconds: float) -> None:
        if self._cancelled.wait(max(0.0, seconds)):
            self.check_cancelled()

    def wait(self) -> dict[str, Any]:
        self._done.wait()
        with self._lock:
            if self._state == "running" and self.cancelled:
                return {"state": "cancelled"}
        return self.poll()

    def poll(self) -> dict[str, Any]:
        with self._lock:
            state = self._state
            error_code = self._error_code
        if state == "running":
            return {"state": "running"}
        try:
            if state == "cancelled":
                return {"state": state}
            if state == "succeeded":
                try:
                    artifact = self._artifacts.commit(self._allocation["artifactId"])
                except Exception as error:
                    self._context.get("sakura.host.logging").error("语音产物提交失败", fields={"reason_code": "TTS_ARTIFACT_INVALID"})
                    return {"state": "failed", **provider_failure("TTS_ARTIFACT_INVALID", error)}
                return {"state": "succeeded", "artifact": artifact}
            return {"state": "failed", "errorCode": error_code, "diagnostics": self._diagnostics}
        finally:
            self._disposer()

    def close(self) -> None:
        self.cancel()
        self._writer_done.wait()
        self._artifacts.release(self._allocation["artifactId"])


class _Warmup:
    def __init__(self, voice: _CharacterVoice) -> None:
        self.voice = voice
        self._cancelled = threading.Event()

    def cancel(self) -> None:
        self._cancelled.set()

    def check_cancelled(self) -> None:
        if self._cancelled.is_set():
            raise OperationCancelled("Genie TTS warmup cancelled")

    def wait_or_cancel(self, seconds: float) -> None:
        if self._cancelled.wait(max(0.0, seconds)):
            self.check_cancelled()


class _Coordinator:
    def __init__(
        self,
        config: _ProviderConfig,
        cache_root: Path,
        log_path: Path,
        diagnostic: Callable[[Mapping[str, Any]], None] | None = None,
    ) -> None:
        self._config = config
        self._cache_root = cache_root
        self._log_path = log_path
        self._log_start_offset = 0
        self._diagnostic = diagnostic
        self._queue: queue.Queue[_Job | _Warmup | object] = queue.Queue(maxsize=16)
        self._closed = threading.Event()
        self._lock = threading.RLock()
        self._active: _Job | _Warmup | None = None
        self._server_process: subprocess.Popen[object] | None = None
        self._conversion_process: subprocess.Popen[object] | None = None
        self._log_handle: Any = None
        self._endpoint_ready = False
        self._loaded_model_key: tuple[str, str, str] | None = None
        self._reference_key: tuple[str, str, str, str] | None = None
        self._pending_config: _ProviderConfig | None = None
        self._thread = threading.Thread(
            target=self._run,
            name="sakura-genie-coordinator",
            daemon=True,
        )
        self._thread.start()

    def submit(self, job: _Job) -> None:
        with self._lock:
            if self._closed.is_set():
                raise RuntimeError("TTS_PROVIDER_CLOSED")
            try:
                self._queue.put_nowait(job)
            except queue.Full as error:
                raise RuntimeError("TTS_PROVIDER_BUSY") from error

    def warmup(self, voice: _CharacterVoice) -> None:
        with self._lock:
            if self._closed.is_set():
                raise RuntimeError("TTS_PROVIDER_CLOSED")
            try:
                self._queue.put_nowait(_Warmup(voice))
            except queue.Full as error:
                raise RuntimeError("TTS_PROVIDER_BUSY") from error

    def _run(self) -> None:
        while not self._closed.is_set():
            item = self._queue.get()
            try:
                if item is _STOP:
                    return
                assert isinstance(item, (_Job, _Warmup))
                if isinstance(item, _Job) and not item.mark_started():
                    continue
                with self._lock:
                    self._active = item
                if isinstance(item, _Warmup):
                    self._execute_warmup(item)
                else:
                    self._execute(item)
            finally:
                with self._lock:
                    if self._active is item:
                        self._active = None
                    pending_config = self._pending_config
                    self._pending_config = None
                if pending_config is not None:
                    self._apply_config(pending_config)
                self._queue.task_done()

    def reconfigure(self, config: _ProviderConfig) -> None:
        with self._lock:
            if self._closed.is_set():
                raise RuntimeError("TTS_PROVIDER_CLOSED")
            if self._active is not None:
                self._pending_config = config
                return
        self._apply_config(config)

    def _apply_config(self, config: _ProviderConfig) -> None:
        with self._lock:
            previous = self._config
            reset_runtime = (
                previous.endpoint_mode != config.endpoint_mode
                or previous.api_url != config.api_url
                or (
                    previous.endpoint_mode == "managed"
                    and config.endpoint_mode == "managed"
                    and previous.work_dir != config.work_dir
                )
            )
            self._config = config
            if not reset_runtime:
                return
        # Only _server_process is owned by Sakura; custom endpoints never
        # enter _reset_managed_runtime and are never terminated.
        self._reset_managed_runtime()

    def _execute(self, job: _Job) -> None:
        source: Path | None = None
        try:
            job.check_cancelled()
            character_name = self._prepare_voice(
                job.voice,
                job.request.get("options", {}).get("tone"),
                job,
            )

            request = _TTSRequest(
                text=str(job.request["text"]),
                tone=str(job.request.get("options", {}).get("tone", DEFAULT_TONE)),
                request_id=str(job.request["requestId"]),
            )
            job.attach_request(request)
            audio_data = self._post_json(
                "tts",
                {
                    "character_name": _encode_genie_character_name(character_name),
                    "text": request.text,
                    "split_sentence": False,
                },
                timeout=self._config.timeout_seconds if self._config.endpoint_mode == "custom" else None,
                cancel_checker=job.check_cancelled,
            )
            job.check_cancelled()
            source = job.output_path.with_name(f"source-{uuid.uuid4().hex}.wav")
            if not _write_genie_audio(audio_data, source):
                raise RuntimeError("TTS_AUDIO_INVALID")
            os.replace(source, job.output_path)
            source = None
            job.succeed()
        except OperationCancelled:
            if self._config.endpoint_mode == "managed":
                self._reset_managed_runtime()
            job.cancel()
            job.fail("TTS_SYNTHESIS_CANCELLED")
        except Exception as error:
            self._report("tts.synthesis.failed", "error", {"reason_code": _stable_error_code(error), "error_type": type(error).__name__})
            job.fail(error)
        finally:
            if source is not None:
                source.unlink(missing_ok=True)

    def _execute_warmup(self, warmup: _Warmup) -> None:
        if self._config.endpoint_mode != "managed":
            return
        try:
            self._prepare_voice(warmup.voice, DEFAULT_TONE, warmup)
        except OperationCancelled:
            self._reset_managed_runtime()
            return
        except Exception as error:
            # Warmup is best effort. The first synthesis retries the same
            # preparation path and publishes the user-visible terminal state.
            if self._diagnostic is not None:
                try:
                    self._diagnostic(
                        {
                            "event": "tts.service.warmup_failed",
                            "severity": "warning",
                            "attributes": {
                                "provider": PROVIDER_ID,
                                "reason_code": _stable_error_code(error),
                                "stage": "voice_preparation",
                                "error_type": type(error).__name__,
                            },
                        }
                    )
                except Exception:
                    pass
            return

    def _report(self, event: str, severity: str, attributes: Mapping[str, str]) -> None:
        if self._diagnostic is None:
            return
        try:
            self._diagnostic({
                "event": event,
                "severity": severity,
                "attributes": {"provider": PROVIDER_ID, **attributes},
            })
        except Exception:
            # Logging must not interrupt conversion or process cleanup.
            pass

    def _prepare_voice(
        self,
        voice: _CharacterVoice,
        tone: object,
        operation: _Job | _Warmup,
    ) -> str:
        if self._config.endpoint_mode != "managed":
            self._ensure_custom_endpoint(operation)
            return voice.remote_character_name
        onnx_dir = self._ensure_onnx_model(voice, operation)
        self._ensure_managed_endpoint(operation)
        reference = voice.reference(tone)
        model_key = (
            voice.character_id,
            str(onnx_dir.resolve(strict=True)),
            reference.ref_lang,
        )
        if self._loaded_model_key != model_key:
            self._post_state(
                "load_character",
                {
                    "character_name": _encode_genie_character_name(voice.character_id),
                    "onnx_model_dir": _subprocess_path(onnx_dir),
                    "language": reference.ref_lang,
                },
                operation,
            )
            self._loaded_model_key = model_key
            self._report("tts.weights.ready", "info", {})
            self._reference_key = None
        reference_key = (
            voice.character_id,
            str(reference.ref_audio_path.resolve(strict=True)),
            reference.ref_text,
            reference.ref_lang,
        )
        if self._reference_key != reference_key:
            self._post_state(
                "set_reference_audio",
                {
                    "character_name": _encode_genie_character_name(voice.character_id),
                    "audio_path": _subprocess_path(reference.ref_audio_path),
                    "audio_text": reference.ref_text,
                    "language": reference.ref_lang,
                },
                operation,
            )
            self._reference_key = reference_key
        return voice.character_id

    def _post_state(
        self,
        endpoint: str,
        payload: dict[str, object],
        job: _Job | _Warmup,
    ) -> None:
        job.check_cancelled()
        self._post_json(
            endpoint,
            payload,
            timeout=self._config.timeout_seconds if self._config.endpoint_mode == "custom" else None,
            cancel_checker=job.check_cancelled if self._server_process is not None else None,
        )
        # Cancellation stops an owned service before advancing to another
        # character. Calls to other services finish before changing shared state.
        job.check_cancelled()

    def _post_json(
        self,
        endpoint: str,
        payload: dict[str, object],
        *,
        timeout: int | None,
        cancel_checker: Callable[[], None] | None,
    ) -> bytes:
        request = urllib.request.Request(
            url=_build_genie_endpoint_url(self._config.api_url, endpoint),
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            method="POST",
            headers={"Content-Type": "application/json"},
        )
        body, _status = read_url_cancellable(
            urlopen_direct_for_loopback,
            request,
            timeout=timeout,
            cancel_checker=cancel_checker,
        )
        return body

    def _ensure_custom_endpoint(self, job: _Job | _Warmup) -> None:
        if self._endpoint_ready:
            return
        job.check_cancelled()
        if not _probe_genie_api_url(
            self._config.api_url,
            self._config.timeout_seconds,
        ):
            raise RuntimeError("TTS_RUNTIME_UNAVAILABLE")
        job.check_cancelled()
        self._endpoint_ready = True
        self._report("tts.service.ready", "info", {})

    def _ensure_managed_endpoint(self, job: _Job | _Warmup) -> None:
        process = self._server_process
        if self._endpoint_ready and process is not None and process.poll() is None:
            return
        if process is not None and process.poll() is not None:
            self._reset_managed_runtime()
            process = None
        host, port = _endpoint_host_port(self._config.api_url)
        if process is None:
            if _probe_tcp_port(host, port, min(self._config.timeout_seconds, 3)):
                # Managed mode never adopts a process it did not create.
                raise RuntimeError("TTS_PORT_OCCUPIED")
            self._start_managed_runtime(host, port)
            process = self._server_process
        assert process is not None
        while True:
            job.check_cancelled()
            exit_code = process.poll()
            if exit_code is not None:
                raise self._process_failure("TTS_RUNTIME_EXITED", self._log_path, self._log_start_offset)
            if _probe_genie_api_url(self._config.api_url, 1):
                self._endpoint_ready = True
                self._report("tts.service.ready", "info", {})
                return
            job.wait_or_cancel(0.05)

    @staticmethod
    def _process_failure(code: str, path: Path, start_offset: int = 0) -> RuntimeError:
        from sakura_process import process_failure_diagnostics

        error = RuntimeError(code)
        error.code = code
        error.diagnostics = process_failure_diagnostics(path, start_offset)
        return error

    def _start_managed_runtime(self, host: str, port: int) -> None:
        work_dir = self._config.work_dir
        if work_dir is None or not work_dir.is_dir():
            raise RuntimeError("TTS_RUNTIME_INVALID")
        python_exe = find_usable_runtime_python(work_dir / "runtime")
        if python_exe is None:
            raise RuntimeError("TTS_RUNTIME_INVALID")
        self._log_path.parent.mkdir(parents=True, exist_ok=True)
        log_handle = self._log_path.open("a", encoding="utf-8")
        self._log_start_offset = log_handle.tell()
        kwargs: dict[str, object] = {
            "cwd": _subprocess_path(work_dir),
            "env": _local_tts_subprocess_env(python_exe),
            "stdin": subprocess.DEVNULL,
            "stdout": log_handle,
            "stderr": subprocess.STDOUT,
            "text": True,
            "encoding": "utf-8",
            "errors": "replace",
        }
        if hasattr(subprocess, "CREATE_NO_WINDOW"):
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW") | getattr(
                subprocess,
                "CREATE_NEW_PROCESS_GROUP",
                0,
            )
        try:
            process = subprocess.Popen(
                _build_genie_start_command(python_exe, host, port),
                **kwargs,
            )
        except Exception:
            log_handle.close()
            raise
        with self._lock:
            self._server_process = process
            self._log_handle = log_handle
        self._report("tts.service.started", "info", {})

    def _ensure_onnx_model(self, voice: _CharacterVoice, job: _Job | _Warmup) -> Path:
        started = time.monotonic()
        self._report("tts.conversion.checking", "debug", {})
        try:
            return self._resolve_onnx_model(voice, job)
        except OperationCancelled:
            self._report("tts.conversion.cancelled", "info", {
                "elapsed_ms": f"{(time.monotonic() - started) * 1000:.1f}",
            })
            raise
        except Exception as error:
            self._report("tts.conversion.failed", "warning", {
                "reason_code": _stable_error_code(error),
                "error_type": type(error).__name__,
                "elapsed_ms": f"{(time.monotonic() - started) * 1000:.1f}",
            })
            raise

    def _resolve_onnx_model(self, voice: _CharacterVoice, job: _Job | _Warmup) -> Path:
        job.check_cancelled()
        if voice.onnx_model_dir is not None and _onnx_files(voice.onnx_model_dir):
            self._report("tts.conversion.reused", "debug", {})
            return voice.onnx_model_dir
        if voice.gpt_model_path is None or voice.sovits_model_path is None:
            raise RuntimeError("TTS_ONNX_UNAVAILABLE")
        source = {
            "format": _CONVERSION_FORMAT,
            "characterId": voice.character_id,
            "gptSource": _model_source(voice.gpt_model_path),
            "sovitsSource": _model_source(voice.sovits_model_path),
        }
        # Directory names are opaque IDs, including legacy hash-named caches.
        # Legacy caches without source metadata remain available through an
        # explicit ONNX directory; their source identity cannot be inferred.
        self._cache_root.mkdir(parents=True, exist_ok=True)
        for candidate in self._cache_root.iterdir():
            job.check_cancelled()
            if candidate.is_dir() and not candidate.is_symlink() and ".staging-" not in candidate.name:
                if _valid_conversion(candidate, source):
                    self._report("tts.conversion.cache_hit", "debug", {})
                    return candidate
        cache_id = uuid.uuid4().hex
        final_dir = self._cache_root / cache_id
        staging = self._cache_root / f"{cache_id}.staging-{uuid.uuid4().hex}"
        staging.mkdir(parents=True, exist_ok=False)
        promoted = False
        started = time.monotonic()
        try:
            self._run_converter(
                voice.gpt_model_path,
                voice.sovits_model_path,
                staging,
                job,
            )
            job.check_cancelled()
            models = sorted(path.name for path in _onnx_files(staging))
            if not models:
                raise RuntimeError("TTS_ONNX_CONVERSION_FAILED")
            if (
                _model_source(voice.gpt_model_path) != source["gptSource"]
                or _model_source(voice.sovits_model_path) != source["sovitsSource"]
            ):
                raise RuntimeError("TTS_SOURCE_MODEL_CHANGED")
            marker = {**source, "models": models}
            (staging / ".sakura-complete.json").write_text(
                json.dumps(marker, ensure_ascii=False, sort_keys=True),
                encoding="utf-8",
            )
            job.check_cancelled()
            os.replace(staging, final_dir)
            promoted = True
            self._report("tts.conversion.finished", "info", {
                "elapsed_ms": f"{(time.monotonic() - started) * 1000:.1f}",
            })
            return final_dir
        finally:
            if not promoted:
                for _attempt in range(5):
                    shutil.rmtree(staging, ignore_errors=True)
                    if not staging.exists():
                        break
                    time.sleep(0.05)

    def _run_converter(
        self,
        gpt_model: Path,
        sovits_model: Path,
        staging: Path,
        job: _Job | _Warmup,
    ) -> None:
        work_dir = self._config.work_dir
        if work_dir is None:
            raise RuntimeError("TTS_ONNX_CONVERSION_UNAVAILABLE")
        converter = _resolve_genie_converter_script(work_dir)
        if converter is None:
            raise RuntimeError("TTS_ONNX_CONVERSION_UNAVAILABLE")
        python_exe = find_usable_runtime_python(converter.parent / "runtime")
        if python_exe is None:
            raise RuntimeError("TTS_ONNX_CONVERSION_UNAVAILABLE")
        command = [
            _subprocess_path(python_exe),
            "-u",
            _subprocess_path(converter),
            "--pth",
            _subprocess_path(sovits_model),
            "--ckpt",
            _subprocess_path(gpt_model),
            "--out",
            _subprocess_path(staging),
        ]
        kwargs: dict[str, object] = {
            "cwd": _subprocess_path(converter.parent),
            "env": _local_tts_subprocess_env(python_exe),
            "stdin": subprocess.DEVNULL,
            "stderr": subprocess.STDOUT,
        }
        if hasattr(subprocess, "CREATE_NO_WINDOW"):
            kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW") | getattr(
                subprocess,
                "CREATE_NEW_PROCESS_GROUP",
                0,
            )
        self._log_path.parent.mkdir(parents=True, exist_ok=True)
        with self._log_path.with_name("genie-converter.log").open("wb") as output:
            process = subprocess.Popen(command, stdout=output, **kwargs)
            with self._lock:
                self._conversion_process = process
            started = time.monotonic()
            next_report = started + _CONVERSION_LOG_INTERVAL_SECONDS
            try:
                self._report("tts.conversion.started", "info", {})
                while process.poll() is None:
                    try:
                        job.wait_or_cancel(0.05)
                    except OperationCancelled:
                        terminate_process_tree(process, timeout=0.35)
                        raise
                    now = time.monotonic()
                    if now >= next_report:
                        self._report("tts.conversion.running", "debug", {
                            "elapsed_ms": f"{(now - started) * 1000:.1f}",
                        })
                        next_report = now + _CONVERSION_LOG_INTERVAL_SECONDS
                if process.returncode != 0:
                    raise self._process_failure("TTS_ONNX_CONVERSION_FAILED", self._log_path.with_name("genie-converter.log"))
            finally:
                with self._lock:
                    if self._conversion_process is process:
                        self._conversion_process = None

    def _reset_managed_runtime(self) -> None:
        with self._lock:
            process = self._server_process
            log_handle = self._log_handle
            self._server_process = None
            self._log_handle = None
            self._endpoint_ready = False
            self._loaded_model_key = None
            self._reference_key = None
        if process is not None and process.poll() is None:
            terminate_process_tree(process, timeout=0.35)
        if log_handle is not None:
            log_handle.close()

    def close(self) -> None:
        with self._lock:
            if self._closed.is_set():
                return
            self._closed.set()
            active = self._active
        if active is not None:
            active.cancel()
        while True:
            try:
                pending = self._queue.get_nowait()
            except queue.Empty:
                break
            if isinstance(pending, (_Job, _Warmup)):
                pending.cancel()
            self._queue.task_done()
        try:
            self._queue.put_nowait(_STOP)
        except queue.Full:
            pass
        self._thread.join(0.35)
        with self._lock:
            converter = self._conversion_process
        if converter is not None and converter.poll() is None:
            terminate_process_tree(converter, timeout=0.2)
        self._reset_managed_runtime()
        self._thread.join()


_CONVERSION_MESSAGES = {
    "tts.conversion.checking": "正在准备 Genie ONNX 模型",
    "tts.conversion.reused": "已使用角色包中的 Genie ONNX 模型",
    "tts.conversion.cache_hit": "已使用 Genie ONNX 转换缓存",
    "tts.conversion.started": "已启动 Genie ONNX 转换",
    "tts.conversion.running": "正在转换 Genie ONNX 模型",
    "tts.conversion.finished": "Genie ONNX 模型转换完成",
    "tts.conversion.failed": "Genie ONNX 模型转换失败",
    "tts.conversion.cancelled": "Genie ONNX 模型转换已取消",
}


class GenieProvider:
    def __init__(
        self,
        context: object,
        character: object,
        artifacts: object,
        diagnostics: object | None = None,
        logger: Any = None,
    ) -> None:
        self._logger = logger
        self._context = context
        self._character = character
        self._artifacts = artifacts
        def report(descriptor):
            event = descriptor["event"]
            if event in _CONVERSION_MESSAGES:
                getattr(logger, descriptor["severity"])(_CONVERSION_MESSAGES[event],
                    fields={"event": event, **descriptor.get("attributes", {})})
            elif diagnostics is not None:
                diagnostics.emit(descriptor)
        self._diagnostic = report if logger is not None else (diagnostics.emit if diagnostics is not None else None)
        self._jobs: dict[str, _Job] = {}
        self._jobs_lock = threading.RLock()
        self._coordinator: _Coordinator | None = None
        self._cache_root = context.data_path("onnx")
        self._log_path = context.data_path("logs/genie.log")
        self._configuration_diagnostics = {}
        try:
            self._config = _parse_config(context.config.get())
        except (TypeError, ValueError) as error:
            self._config = None
            self._configuration_diagnostics = provider_failure("TTS_PROVIDER_UNAVAILABLE", error)["diagnostics"]

    def start(self) -> None:
        if self._config is None or not self._config.enabled:
            return
        self._cache_root.mkdir(parents=True, exist_ok=True)
        self._coordinator = _Coordinator(
            self._config,
            self._cache_root,
            self._log_path,
            self._diagnostic,
        )

    def status(self) -> dict[str, Any]:
        return {
            "label": "Genie TTS",
            "available": self._config is not None
            and self._config.enabled
            and self._coordinator is not None,
            **({"diagnostics": self._configuration_diagnostics} if self._configuration_diagnostics else {}),
        }

    def begin(self, request: Mapping[str, Any]) -> str | dict[str, str]:
        if self._config is None or self._coordinator is None:
            return {"errorCode": "TTS_PROVIDER_UNAVAILABLE", "diagnostics": self._configuration_diagnostics}
        character_id = request.get("characterId")
        if not isinstance(character_id, str) or not character_id:
            raise ValueError("TTS_REQUEST_INVALID")
        try:
            voice = self._voice(character_id)
        except Exception as error:
            self._context.get("sakura.host.logging").error("语音声音配置读取失败", fields={"reason_code": _stable_error_code(error)})
            return provider_failure(_stable_error_code(error), error)
        job = _Job(self._context, self._artifacts, request, voice)
        try:
            self._coordinator.submit(job)
        except Exception as error:
            self._context.get("sakura.host.logging").error("语音任务提交失败", fields={"reason_code": _stable_error_code(error)})
            job._disposer()
            return provider_failure(_stable_error_code(error), error)
        job_id = f"job_{uuid.uuid4().hex}"
        with self._jobs_lock:
            self._jobs[job_id] = job
        return job_id

    def wait(self, job_id: str) -> dict[str, Any]:
        return self._result(job_id, wait=True)

    def poll(self, job_id: str) -> dict[str, Any]:
        return self._result(job_id, wait=False)

    def _result(self, job_id: str, *, wait: bool) -> dict[str, Any]:
        with self._jobs_lock:
            job = self._jobs.get(job_id)
        if job is None:
            return {"state": "failed", "errorCode": "TTS_JOB_NOT_FOUND"}
        result = job.wait() if wait else job.poll()
        if result.get("state") != "running":
            with self._jobs_lock:
                if self._jobs.get(job_id) is job:
                    del self._jobs[job_id]
        return result

    def cancel(self, job_id: str) -> bool:
        with self._jobs_lock:
            job = self._jobs.get(job_id)
        return job.cancel() if job is not None else False

    def warmup(self, character_id: str) -> bool | dict[str, Any]:
        config = self._config
        coordinator = self._coordinator
        if config is None and self._configuration_diagnostics:
            return {"accepted": False, "reasonCode": "TTS_PROVIDER_UNAVAILABLE", "stage": "configuration",
                    "diagnostics": self._configuration_diagnostics}
        if (
            config is None
            or not config.enabled
            or config.endpoint_mode != "managed"
            or coordinator is None
        ):
            return False
        stage = "character_configuration"
        try:
            voice = self._voice(character_id)
            stage = "queue"
            coordinator.warmup(voice)
        except Exception as error:
            return {
                "accepted": False,
                "reasonCode": _stable_error_code(error),
                "stage": stage,
                "errorType": type(error).__name__,
                "diagnostics": provider_failure(_stable_error_code(error), error)["diagnostics"],
            }
        return True

    def _voice(self, character_id: str) -> _CharacterVoice:
        assert self._config is not None
        extension = self._character.get(character_id)
        if self._config.endpoint_mode == "managed":
            # Read the package through the host's resource boundary, so logical
            # character IDs need not match physical directory names.
            manifest_path = self._character.resolve_resource(character_id, "character.json")
            manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
            extension = _effective_voice_extension(manifest, extension)
        return _parse_character_voice(
            self._character,
            character_id,
            extension,
            endpoint_mode=self._config.endpoint_mode,
        )

    def reconfigure(self, values: Mapping[str, Any]) -> str:
        config = _parse_config(values)
        coordinator = self._coordinator
        if coordinator is None:
            assert self._cache_root is not None and self._log_path is not None
            coordinator = _Coordinator(
                config, self._cache_root, self._log_path, self._diagnostic
            )
            self._coordinator = coordinator
        else:
            coordinator.reconfigure(config)
        changed = self._config != config
        self._config = config
        self._configuration_diagnostics = {}
        if changed and self._logger is not None:
            self._logger.info("语音提供方配置已更新", fields={"provider": PROVIDER_ID, "enabled": config.enabled})
        return "applied"

    def close(self) -> None:
        with self._jobs_lock:
            jobs = list(self._jobs.values())
            self._jobs.clear()
        for job in jobs:
            job.cancel()
        coordinator = self._coordinator
        self._coordinator = None
        if coordinator is not None:
            coordinator.close()
        for job in jobs:
            job.close()


class GeniePlugin:
    def setup(self, context: object) -> None:
        hub = context.get("sakura.tts")
        character = context.get("sakura.host.character")
        artifacts = context.get("sakura.host.artifacts")
        diagnostics = context.get("sakura.host.diagnostics")
        settings = context.get("sakura.host.settings")
        surface = context.get("sakura.host.settings.surface-v0")
        user_root = Path(context.data_path(".")).parents[2]
        config_patch = _startup_config_patch(context.config.get(), user_root)
        if config_patch:
            context.config.update(config_patch)

        def save_runtime_settings(values: Mapping[str, Any]) -> object:
            patch = _settings_values(values)
            merged = {**context.config.get(), **patch}
            patch.update(_startup_config_patch(merged, user_root))
            return context.config.update(patch)

        provider = GenieProvider(context, character, artifacts, diagnostics, context.get("sakura.host.logging"))
        context.effect(provider.close)
        provider.start()
        context.provide(
            SERVICE_KEY,
            provider,
            exports=("status", "warmup", "begin", "poll", "wait", "cancel"),
        )
        hub.registerProvider(
            {
                "providerId": PROVIDER_ID,
                "serviceKey": SERVICE_KEY,
                "label": "Genie TTS",
            }
        )
        context.effect(lambda: hub.unregisterProvider(PROVIDER_ID, SERVICE_KEY))
        context.config.on_change(provider.reconfigure)
        settings.register(
            {
                "sectionId": "runtime",
                "title": "Genie TTS 语音服务",
                "order": 110,
                "fields": [
                    {
                        "key": "endpointMode",
                        "label": "服务来源",
                        "type": "select",
                        "default": "managed",
                        "options": [
                            {"label": "插件管理的本地服务", "value": "managed"},
                            {"label": "连接已有服务", "value": "custom"},
                        ],
                    },
                    {"key": "apiUrl", "label": "已有服务地址", "type": "string", "default": "http://127.0.0.1:9881/", "enabledWhen": {"field": "endpointMode", "equals": "custom"}},
                    {"key": "timeoutSeconds", "label": "请求超时（秒）", "type": "integer", "default": 60, "minimum": 1, "step": 1, "placement": "advanced", "enabledWhen": {"field": "endpointMode", "equals": "custom"}},
                ],
            },
            load=lambda: _settings_values(context.config.get()),
            save=save_runtime_settings,
        )
        surface.register("runtime", "voice")
        bundle = TTSBundleResource(
            user_root=user_root,
            config_get=context.config.get,
            config_update=context.config.update,
            entry=lambda: GENIE_TTS if is_bundle_supported(GENIE_TTS) else None,
            custom_endpoint=lambda values: str(values.get("endpointMode") or "managed").strip().lower() == "custom",
        )
        context.effect(bundle.close)
        settings.register(
            bundle.descriptor("aboutBundle", "Genie TTS", "Genie TTS 本地运行组件"),
            load=bundle.load,
            actions={
                "installBundle": bundle.start,
                "retryBundle": bundle.start,
                "cancelBundle": bundle.cancel,
            },
        )
        surface.register("aboutBundle", "plugin")


def _parse_config(value: Mapping[str, Any]) -> _ProviderConfig:
    mode = str(value.get("endpointMode") or "managed").strip().lower()
    if mode not in {"managed", "custom"}:
        raise ValueError("TTS_CONFIG_INVALID")
    api_url = (
        DEFAULT_GENIE_TTS_API_URL
        if mode == "managed"
        else str(value.get("apiUrl") or DEFAULT_GENIE_TTS_API_URL).strip()
    ).rstrip("/") + "/"
    _endpoint_host_port(api_url)
    timeout = value.get("timeoutSeconds", 60)
    if isinstance(timeout, bool) or not isinstance(timeout, int) or timeout < 1:
        raise ValueError("TTS_CONFIG_INVALID")
    # Custom endpoints are operator-owned; stale managed paths are ignored.
    work_dir = _absolute_path(value.get("workDir")) if mode == "managed" else None
    if mode == "managed" and work_dir is None:
        raise ValueError("TTS_CONFIG_INVALID")
    return _ProviderConfig(
        enabled=True,
        endpoint_mode=mode,
        api_url=api_url,
        timeout_seconds=timeout,
        work_dir=work_dir,
    )


def _settings_values(value: Mapping[str, Any]) -> dict[str, Any]:
    values = dict(value)
    if "workDir" in values:
        values["workDir"] = user_facing_path(str(values.get("workDir") or ""))
    return values


def _startup_config_patch(
    value: Mapping[str, Any],
    user_root: Path,
) -> dict[str, object]:
    """Normalize stored paths and bind an already installed managed bundle."""

    patch: dict[str, object] = {}
    mode = str(value.get("endpointMode") or "managed").strip().lower()
    raw_work_dir = str(value.get("workDir") or "").strip()
    if mode == "managed":
        installed = installed_bundle_work_dir(user_root)
        if installed is not None:
            normalized = user_facing_path(installed)
            if normalized != raw_work_dir:
                patch["workDir"] = normalized
            return patch
    if raw_work_dir:
        normalized = user_facing_path(raw_work_dir)
        if normalized != raw_work_dir:
            patch["workDir"] = normalized
    return patch


def _effective_voice_extension(
    manifest: Mapping[str, Any],
    extension: Mapping[str, Any],
) -> dict[str, Any]:
    """Explicit Genie fields > GPT-SoVITS fields > legacy voice, without writes."""
    legacy = manifest.get("voice")
    extensions = manifest.get("extensions")
    shared = extensions.get("sakura.tts.gpt-sovits") if isinstance(extensions, Mapping) else None
    result: dict[str, Any] = {}
    for legacy_key, key in (
        ("tone_refs", "toneRefs"),
        ("ref_lang", "refLang"),
        ("gpt_model", "gptModel"),
        ("sovits_model", "sovitsModel"),
    ):
        if isinstance(legacy, Mapping) and legacy_key in legacy:
            result[key] = legacy[legacy_key]
        if isinstance(shared, Mapping) and key in shared:
            result[key] = shared[key]
    result.update(extension)
    return result


def _parse_character_voice(
    character: object,
    character_id: str,
    extension: Mapping[str, Any],
    *,
    endpoint_mode: str,
) -> _CharacterVoice:
    if endpoint_mode == "custom":
        remote_name = extension.get("remoteCharacterName")
        if not isinstance(remote_name, str) or not remote_name.strip():
            raise ValueError("TTS_CHARACTER_CONFIG_INVALID")
        return _CharacterVoice(
            character_id=character_id,
            remote_character_name=remote_name.strip(),
            ref_lang="",
            tone_references={},
            onnx_model_dir=None,
            gpt_model_path=None,
            sovits_model_path=None,
        )

    tone_refs_relative = extension.get("toneRefs", "voice/refs/ref.txt")
    if not isinstance(tone_refs_relative, str) or not tone_refs_relative.strip():
        raise ValueError("TTS_CHARACTER_CONFIG_INVALID")
    tone_refs_path = _required_resource(
        character, character_id, tone_refs_relative.strip(), "TTS_REFERENCE_UNAVAILABLE"
    )
    references: dict[str, list[ToneReference]] = {}
    resource_paths = [tone_refs_path]
    for raw_line in tone_refs_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = [part.strip() for part in line.split("|")]
        if len(parts) != 4 or not all(parts):
            raise ValueError("TTS_CHARACTER_CONFIG_INVALID")
        audio_relative, language, text, tone = parts
        audio_path = _required_resource(
            character, character_id, audio_relative, "TTS_REFERENCE_UNAVAILABLE"
        )
        resource_paths.append(audio_path)
        references.setdefault(tone, []).append(
            ToneReference(tone, audio_path, text, language.lower())
        )
    if not any(references.values()):
        raise ValueError("TTS_CHARACTER_CONFIG_INVALID")
    onnx_value = extension.get("onnxModelDir", "voice/onnx")
    onnx = _optional_onnx_resource(character, character_id, onnx_value)
    onnx_ready = onnx is not None and bool(_onnx_files(onnx))
    gpt = sovits = None
    if not onnx_ready:
        if not extension.get("gptModel") or not extension.get("sovitsModel"):
            raise ValueError("TTS_ONNX_UNAVAILABLE")
        gpt = _required_resource(
            character, character_id, extension["gptModel"], "TTS_SOURCE_MODEL_UNAVAILABLE"
        )
        sovits = _required_resource(
            character, character_id, extension["sovitsModel"], "TTS_SOURCE_MODEL_UNAVAILABLE"
        )
    if onnx_ready:
        resource_paths.append(onnx)
    resource_paths.extend(path for path in (gpt, sovits) if path is not None)
    package_dir = Path(character.resolve_resource(character_id, "character.json")).parent
    resource_type = "genie.onnx@1" if onnx_ready else "gpt-sovits.models@1"
    character.declare_resources(character_id, {"kind": "tts",
        "paths": [path.relative_to(package_dir).as_posix() for path in resource_paths],
        "pluginRequirements": [{"kind": "tts", "type": resource_type,
            "plugins": [{"id": PROVIDER_ID, "name": "Genie"}]}]})
    return _CharacterVoice(
        character_id=character_id,
        remote_character_name="",
        ref_lang=str(extension.get("refLang") or "ja").strip().lower(),
        tone_references=references,
        onnx_model_dir=onnx,
        gpt_model_path=gpt,
        sovits_model_path=sovits,
    )


def _optional_onnx_resource(
    character: object,
    character_id: str,
    value: object,
) -> Path | None:
    if value in (None, ""):
        return None
    if not isinstance(value, str):
        raise ValueError("TTS_CHARACTER_CONFIG_INVALID")
    lexical = Path(value)
    if lexical.is_absolute() or lexical.drive or ".." in lexical.parts or value.startswith("\\"):
        raise ValueError("TTS_CHARACTER_CONFIG_INVALID")
    try:
        return Path(character.resolve_resource(character_id, value))
    except Exception as error:
        if isinstance(error, OSError) or getattr(error, "code", None) == "CHARACTER_RESOURCE_INVALID":
            return None
        raise


def _required_resource(character: object, character_id: str, value: object, code: str) -> Path:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("TTS_CHARACTER_CONFIG_INVALID")
    try:
        path = Path(character.resolve_resource(character_id, value))
        if not path.is_file():
            raise OSError("not a file")
        return path
    except Exception as error:
        if isinstance(error, OSError) or getattr(error, "code", None) == "CHARACTER_RESOURCE_INVALID":
            raise ValueError(code) from error
        raise


def _endpoint_host_port(api_url: str) -> tuple[str, int]:
    try:
        parsed = urlparse(api_url)
        port = parsed.port
    except ValueError as error:
        raise ValueError("TTS_CONFIG_INVALID") from error
    if (
        parsed.scheme not in {"http", "https"}
        or not parsed.hostname
        or parsed.username is not None
        or parsed.password is not None
        or parsed.fragment
    ):
        raise ValueError("TTS_CONFIG_INVALID")
    return parsed.hostname, port or (443 if parsed.scheme == "https" else 80)


def _absolute_path(value: object) -> Path | None:
    text = str(value or "").strip()
    if not text:
        return None
    path = Path(text)
    if not path.is_absolute():
        raise ValueError("TTS_CONFIG_INVALID")
    return path


def _model_source(path: Path) -> dict[str, object]:
    resolved = path.resolve(strict=True)
    info = resolved.stat()
    if not resolved.is_file() or info.st_size <= 0:
        raise RuntimeError("TTS_SOURCE_MODEL_UNAVAILABLE")
    return {"path": str(resolved), "size": info.st_size, "mtimeNs": info.st_mtime_ns}


def _onnx_files(directory: Path) -> list[Path]:
    try:
        return sorted(
            path
            for path in directory.iterdir()
            if path.is_file()
            and not path.is_symlink()
            and path.suffix.lower() == ".onnx"
            and path.stat().st_size > 0
        )
    except OSError:
        return []


def _valid_conversion(directory: Path, source: Mapping[str, Any]) -> bool:
    try:
        marker = json.loads(
            (directory / ".sakura-complete.json").read_text(encoding="utf-8")
        )
    except (OSError, json.JSONDecodeError):
        return False
    if not isinstance(marker, Mapping):
        return False
    models = marker.get("models")
    return (
        marker.get("format") == source["format"]
        and marker.get("characterId") == source["characterId"]
        and all(marker.get(key) == source[key] for key in ("gptSource", "sovitsSource"))
        and isinstance(models, list)
        and bool(models)
        and all(
            isinstance(name, str)
            and name == Path(name).name
            and (directory / name).is_file()
            and not (directory / name).is_symlink()
            and (directory / name).stat().st_size > 0
            for name in models
        )
    )


def _stable_error_code(value: object) -> str:
    direct = str(getattr(value, "code", value) or "").strip()
    prefix = direct.split(":", 1)[0].strip()
    if _ERROR_CODE.fullmatch(prefix):
        return prefix
    return "TTS_SYNTHESIS_FAILED"
