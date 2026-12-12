"""Bounded Runtime v2 logging bridge owned by the Python Core process."""

from __future__ import annotations

import json
import logging
import os
import re
import sys
import threading
import traceback
from collections import Counter, deque
from collections.abc import Mapping
from dataclasses import dataclass
from time import monotonic
from typing import Any, BinaryIO
from app.core.diagnostics import current_diagnostic_secrets, exception_diagnostics, safe_diagnostic_text

from app.plugins.sakura_plugin_sdk import redact_log_payload
from app.core.runtime_log import (
    LogEvent,
    normalize_severity,
    register_external_sink,
    submit_external_log_event,
    unregister_external_sink,
)


CORE_BRIDGE_PREFIX = b"SAKURA_RUNTIME_LOG_V1\t"
TELEMETRY_BRIDGE_PREFIX = b"SAKURA_TELEMETRY_V1\t"
CORE_BRIDGE_QUEUE_CAPACITY = 256
CORE_BRIDGE_MAX_LINE_BYTES = 32 * 1024
TELEMETRY_BRIDGE_MAX_LINE_BYTES = 128 * 1024 + len(TELEMETRY_BRIDGE_PREFIX) + 1
CORE_BRIDGE_CLOSE_TIMEOUT_SECONDS = 0.5

_ACTIVE_BRIDGE_LOCK = threading.Lock()
_ACTIVE_BRIDGE: RuntimeLoggingBridge | None = None

_PRIORITY_SEVERITIES = frozenset({"warning", "error"})
_TOKEN_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]*$")
_CODE_RE = re.compile(r"^[A-Z][A-Z0-9_]{0,63}$")
_IDS = ("request_id", "operation_id", "action_id", "trace_id")


@dataclass(frozen=True)
class _QueuedLine:
    line: bytes
    severity: str
    source: str


class _AppLoggingHandler(logging.Handler):
    def __init__(self, bridge: RuntimeLoggingBridge) -> None:
        super().__init__(level=logging.NOTSET)
        self._bridge = bridge

    def emit(self, record: logging.LogRecord) -> None:
        if record.name != "app" and not record.name.startswith("app."):
            return
        severity = _severity_from_logging_level(record.levelno)
        event = f"python.logging.{severity}"
        attributes: dict[str, object] = {
            "category": record.name,
        }
        if record.exc_info and isinstance(record.exc_info[0], type):
            attributes["code"] = "PYTHON_EXCEPTION"
            attributes["category"] = record.exc_info[0].__name__
            if isinstance(record.exc_info[1], BaseException):
                attributes.update(exception_diagnostics(record.exc_info[1], reason_code="PYTHON_EXCEPTION", stage=record.funcName))
        elif severity in {"warning", "error"}:
            attributes["diagnostic"] = record.getMessage()
        self._bridge.emit(
            severity=severity,
            channel="python.logging",
            event=event, message=record.getMessage(),
            attributes=attributes,
        )


class RuntimeLoggingBridge:
    """Non-blocking producer queue with one stderr writer thread."""

    def __init__(
        self,
        stream: BinaryIO,
        *,
        capacity: int = CORE_BRIDGE_QUEUE_CAPACITY,
        start_worker: bool = True,
    ) -> None:
        self._stream = stream
        self._capacity = max(1, int(capacity))
        self._pending: deque[_QueuedLine] = deque()
        self._dropped: Counter[str] = Counter()
        self._condition = threading.Condition()
        self._stopping = False
        self._failed = False
        self._closed = False
        self._shutdown_deadline: float | None = None
        self._handler: _AppLoggingHandler | None = None
        self._app_logger: logging.Logger | None = None
        self._previous_logger_handlers: list[logging.Handler] = []
        self._previous_logger_level = logging.NOTSET
        self._previous_logger_propagate = True
        self._sink = self._queue_event
        self._worker = threading.Thread(
            target=self._run,
            name="sakura-core-runtime-log",
            daemon=True,
        )
        if start_worker:
            try:
                self._worker.start()
            except RuntimeError:
                self._failed = True

    @property
    def failed(self) -> bool:
        with self._condition:
            return self._failed

    def install(self) -> None:
        global _ACTIVE_BRIDGE
        register_external_sink(self._sink)
        logger = logging.getLogger("app")
        handler = _AppLoggingHandler(self)
        self._previous_logger_level = logger.level
        self._previous_logger_propagate = logger.propagate
        self._previous_logger_handlers = [*logger.handlers]
        for existing in self._previous_logger_handlers:
            logger.removeHandler(existing)
        logger.setLevel(logging.DEBUG)
        logger.propagate = False
        logger.addHandler(handler)
        self._app_logger = logger
        self._handler = handler
        with _ACTIVE_BRIDGE_LOCK:
            _ACTIVE_BRIDGE = self

    def submit(self, record: LogEvent) -> bool:
        return self._queue_event(record)

    def _queue_event(self, record: LogEvent) -> bool:
        content = {"attributes": record.attributes or {}}
        if record.plugin_id:
            content["plugin_id"] = record.plugin_id
        if record.plugin_name:
            content["plugin_name"] = record.plugin_name
        message, wire = redact_log_payload(record.message, content, secrets=current_diagnostic_secrets())
        wire.update(ts=record.timestamp, channel=record.channel, event=record.event,
                    severity=normalize_severity(record.severity), message=message)
        attributes = wire.pop("attributes")
        interaction = attributes.pop("interaction_id", None)
        if interaction and not attributes.get("operation_id"):
            attributes["operation_id"] = interaction
        for key in _IDS:
            value = attributes.pop(key, None)
            if value is not None and str(value).strip():
                wire[key] = str(value)
        if attributes:
            wire["attributes"] = attributes
        return self._enqueue_wire(wire, source="event")

    def emit(self, *, severity: str, channel: str, event: str, message: str = "",
             attributes: Mapping[str, object] | None = None, **metadata: object) -> bool:
        return self.submit(LogEvent(timestamp="", severity=severity, channel=channel,
                                    event=event, message=message or event,
                                    attributes={**(attributes or {}), **metadata}))

    def emit_unhandled(self, code: str, error: BaseException) -> bool:
        declared = str(getattr(error, "code", ""))
        if not _CODE_RE.fullmatch(declared):
            prefix = safe_diagnostic_text(error).partition(":")[0].strip()
            declared = prefix if _CODE_RE.fullmatch(prefix) else ""
        evidence = exception_diagnostics(error, reason_code=code, stage="process_boundary")
        logged = self.emit(
            severity="error",
            channel="core.process",
            event="core.error.unhandled", message=str(evidence.get("diagnostic") or code),
            attributes={
                "code": code if _CODE_RE.fullmatch(code) else "CORE_UNHANDLED_ERROR",
                "category": type(error).__name__,
                **evidence,
            },
        )
        telemetry_code = code if _CODE_RE.fullmatch(code) else "CORE_UNHANDLED_ERROR"
        self._enqueue_telemetry(
            "error",
            {
                "schema": 3,
                "evidence": evidence,
                "details": {
                    "severity": "error",
                    "impact": "unavailable",
                    "stage": "process_boundary",
                    **({"reasonCode": declared} if declared else {}),
                    **(
                        {"causeType": _safe_token(type(error.__cause__).__name__, 128)}
                        if error.__cause__
                        else {}
                    ),
                },
                "component": "core",
                "event": "core.error.unhandled",
                "code": telemetry_code,
                "operationId": None,
                "exceptionType": _safe_token(type(error).__name__, 128),
                "stack": _safe_stack(error),
            },
            severity="error",
        )
        return logged

    def close(self, timeout: float = CORE_BRIDGE_CLOSE_TIMEOUT_SECONDS) -> bool:
        global _ACTIVE_BRIDGE
        timeout = min(max(0.0, float(timeout)), CORE_BRIDGE_CLOSE_TIMEOUT_SECONDS)
        if self._app_logger is not None and self._handler is not None:
            self._app_logger.removeHandler(self._handler)
            self._app_logger.setLevel(self._previous_logger_level)
            self._app_logger.propagate = self._previous_logger_propagate
            for previous in self._previous_logger_handlers:
                self._app_logger.addHandler(previous)
            self._previous_logger_handlers = []
            self._handler = None
            self._app_logger = None
        unregister_external_sink(self._sink)
        with _ACTIVE_BRIDGE_LOCK:
            if _ACTIVE_BRIDGE is self:
                _ACTIVE_BRIDGE = None
        with self._condition:
            if not self._closed:
                self._closed = True
                self._stopping = True
                self._shutdown_deadline = monotonic() + timeout
                self._condition.notify_all()
        if self._worker.ident is not None:
            self._worker.join(timeout=timeout)
            return not self._worker.is_alive()
        return True

    def _enqueue_wire(self, wire: Mapping[str, object], *, source: str) -> bool:
        return self._enqueue_line(_encode_wire_record(wire), severity=str(wire["severity"]), source=source)

    def _enqueue_telemetry(
        self,
        kind: str,
        payload: Mapping[str, object],
        *,
        severity: str = "info",
    ) -> bool:
        line = _encode_telemetry_record(kind, payload)
        if line is None:
            with self._condition:
                self._note_dropped("telemetry", severity)
            return False
        return self._enqueue_line(line, severity=severity, source="telemetry")

    def _enqueue_line(self, line: bytes, *, severity: str, source: str) -> bool:
        queued = _QueuedLine(line=line, severity=severity, source=source)
        with self._condition:
            if self._stopping or self._failed:
                return False
            if self._dropped and len(self._pending) + 2 <= self._capacity:
                self._pending.append(self._drop_summary())
            if len(self._pending) >= self._capacity:
                if severity in _PRIORITY_SEVERITIES:
                    low_priority = next(
                        (
                            index
                            for index, pending in enumerate(self._pending)
                            if pending.severity not in _PRIORITY_SEVERITIES
                        ),
                        None,
                    )
                    if low_priority is None:
                        self._note_dropped(source, severity)
                        return False
                    evicted = self._pending[low_priority]
                    del self._pending[low_priority]
                    self._note_dropped(evicted.source, evicted.severity)
                else:
                    self._note_dropped(source, severity)
                    return False
            self._pending.append(queued)
            self._condition.notify()
            return True

    def _note_dropped(self, source: str, severity: str) -> None:
        self._dropped[f"{source}.{severity}"] += 1

    def _drop_summary(self) -> _QueuedLine:
        total = sum(self._dropped.values())
        counts = dict(self._dropped)
        self._dropped.clear()
        wire = {
            "severity": "warning",
            "channel": "core.runtime",
            "event": "core.log.records_dropped",
            "message": "Core 日志队列已满，部分记录已丢弃",
            "attributes": {"dropped_count": total, "counts": counts},
        }
        line = _encode_wire_record(wire)
        return _QueuedLine(line=line, severity="warning", source="bridge")

    def _run(self) -> None:
        while True:
            with self._condition:
                while not self._pending and not self._dropped and not self._stopping:
                    self._condition.wait()
                if self._shutdown_deadline is not None and monotonic() >= self._shutdown_deadline:
                    self._pending.clear()
                    self._dropped.clear()
                    return
                if self._pending:
                    queued = self._pending.popleft()
                elif self._dropped:
                    queued = self._drop_summary()
                elif self._stopping:
                    return
                else:
                    continue
            try:
                self._stream.write(queued.line)
                self._stream.flush()
            except (BrokenPipeError, OSError, ValueError):
                with self._condition:
                    self._failed = True
                    self._pending.clear()
                    self._dropped.clear()
                    self._condition.notify_all()
                return


def install_runtime_logging(stream: BinaryIO | None = None) -> RuntimeLoggingBridge:
    bridge = RuntimeLoggingBridge(stream if stream is not None else _stderr_buffer())
    bridge.install()
    return bridge


def submit_telemetry_model_call(candidate: Mapping[str, object]) -> bool:
    """Submit one model metric to the active bridge."""

    if not isinstance(candidate, Mapping):
        return False
    with _ACTIVE_BRIDGE_LOCK:
        bridge = _ACTIVE_BRIDGE
    return bridge._enqueue_telemetry("modelCall", candidate) if bridge is not None else False


def forward_runtime_log_record(value: Mapping[str, object]) -> bool:
    if not isinstance(value, Mapping):
        return False
    fields = value.get("attributes", value.get("fields"))
    return submit_external_log_event(LogEvent(
        timestamp=str(value.get("ts") or value.get("timestamp") or ""), severity=normalize_severity(value.get("severity", value.get("level"))),
        channel=str(value.get("channel") or value.get("scope") or "core"), event=str(value.get("event") or "runtime.message"),
        message=str(value.get("message") or value.get("event") or ""),
        attributes={**(fields if isinstance(fields, Mapping) else {}),
                    **{key: value[key] for key in _IDS if key in value}},
        plugin_id=value.get("plugin_id"), plugin_name=value.get("plugin_name"),
    ))


def _stderr_buffer() -> BinaryIO:
    stderr = sys.__stderr__
    buffer = getattr(stderr, "buffer", None)
    if buffer is not None:
        try:
            return _FileDescriptorBinaryStream(buffer.fileno())
        except (AttributeError, OSError, ValueError):
            pass
    return _NullBinaryStream()


class _FileDescriptorBinaryStream:
    """Write bridge frames without holding CPython's buffered-stderr lock."""

    def __init__(self, descriptor: int) -> None:
        self._descriptor = int(descriptor)

    def write(self, data: bytes) -> int:
        view = memoryview(data)
        written = 0
        while written < len(view):
            count = os.write(self._descriptor, view[written:])
            if count <= 0:
                raise OSError("stderr descriptor accepted no bytes")
            written += count
        return written

    def flush(self) -> None:
        return None


class _NullBinaryStream:
    def write(self, data: bytes) -> int:
        return len(data)

    def flush(self) -> None:
        return None


def _encode_wire_record(wire: Mapping[str, object]) -> bytes:
    line = _json_line(wire)
    if len(line) <= CORE_BRIDGE_MAX_LINE_BYTES:
        return line
    compact = {key: str(wire.get(key, ""))[:256] for key in ("ts", "severity", "channel", "event")}
    for key in ("plugin_id", "plugin_name"):
        if wire.get(key):
            compact[key] = str(wire[key])[:256]
    compact["message"] = str(wire.get("message", ""))[:2048]
    preview = line[len(CORE_BRIDGE_PREFIX):][:2048].decode("utf-8", "ignore")
    return _json_line({**compact, "attributes": {"record_truncated": True, "preview": preview}})


def _encode_telemetry_record(kind: str, payload: Mapping[str, object]) -> bytes | None:
    key = "error" if kind == "error" else "modelCall" if kind == "modelCall" else ""
    if not key:
        return None
    try:
        encoded = json.dumps(
            {"kind": kind, key: dict(payload)},
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        ).encode("utf-8")
    except (TypeError, ValueError):
        return None
    line = TELEMETRY_BRIDGE_PREFIX + encoded + b"\n"
    return line if len(line) <= TELEMETRY_BRIDGE_MAX_LINE_BYTES else None


def _safe_stack(error: BaseException) -> list[dict[str, object]]:
    frames: list[dict[str, object]] = []
    for frame in traceback.extract_tb(error.__traceback__)[-16:]:
        module = frame.filename.replace("\\", "/")
        if "/app/" in module:
            relative = "app/" + module.rsplit("/app/", 1)[1]
        else:
            relative = ""
        function = _safe_token(frame.name, 128)
        item: dict[str, object] = {}
        if function is not None:
            item["function"] = function
        if relative and ".." not in relative and len(relative) <= 240:
            item["file"] = relative
        if relative and isinstance(frame.lineno, int) and frame.lineno > 0:
            item["line"] = frame.lineno
        if item:
            frames.append(item)
    return frames


def _json_line(wire: Mapping[str, object]) -> bytes:
    payload = json.dumps(
        wire,
        ensure_ascii=False,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8", "replace")
    return CORE_BRIDGE_PREFIX + payload + b"\n"


def _safe_token(value: object, maximum: int) -> str | None:
    if not isinstance(value, str) or not value or len(value.encode("utf-8")) > maximum:
        return None
    lower = value.lower()
    if lower.startswith(("sk-", "bearer")) or any(
        marker in lower
        for marker in ("credential", "password", "private_key", "secret=", "token=")
    ):
        return None
    return value if _TOKEN_RE.fullmatch(value) else None


def _severity_from_logging_level(level: int) -> str:
    if level >= logging.ERROR:
        return "error"
    if level >= logging.WARNING:
        return "warning"
    if level >= logging.INFO:
        return "info"
    if level >= logging.DEBUG:
        return "debug"
    return "trace"


__all__ = [
    "CORE_BRIDGE_CLOSE_TIMEOUT_SECONDS",
    "CORE_BRIDGE_MAX_LINE_BYTES",
    "CORE_BRIDGE_PREFIX",
    "TELEMETRY_BRIDGE_PREFIX",
    "TELEMETRY_BRIDGE_MAX_LINE_BYTES",
    "CORE_BRIDGE_QUEUE_CAPACITY",
    "RuntimeLoggingBridge",
    "forward_runtime_log_record",
    "install_runtime_logging",
    "submit_telemetry_model_call",
]
