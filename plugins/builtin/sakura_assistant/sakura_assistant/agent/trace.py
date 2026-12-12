from __future__ import annotations

import base64
import json
import math
import os
import re
import threading
import uuid
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import asdict, dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterator, Mapping, Sequence, TYPE_CHECKING

from sakura_assistant.diagnostics import get_interaction_id
from sakura_assistant.llm.prompts.runtime import estimate_prompt_tokens
from sakura_assistant.llm.token_estimation import estimate_message_tokens

if TYPE_CHECKING:
    from sakura_context import ContextSnapshot, PromptInspection


TRACE_PROVENANCE_KEY = "_sakura_trace_provenance"
TRACE_FILE_NAME = "sakura-agent-trace.log"
TRACE_MAX_FILE_BYTES = 32 * 1024 * 1024
TRACE_MAX_TOTAL_BYTES = 512 * 1024 * 1024
TRACE_RETENTION_DAYS = 30
TRACE_TEXT_VALUE_MAX_BYTES = 1024 * 1024
_MAX_TRACE_DEPTH = 32

_SENSITIVE_KEY_RE = re.compile(
    r"(?i)(api[_-]?key|authorization|cookie|password|passwd|secret|credential|"
    r"access[_-]?token|refresh[_-]?token|session[_-]?token|(^|[_-])token($|[_-]))"
)
_INLINE_CREDENTIAL_RE = re.compile(
    r"(?i)\b(api[_-]?key|authorization|cookie|password|passwd|secret|credential|"
    r"access[_-]?token|refresh[_-]?token|token)\s*[:=]\s*([^\s,;]+)"
)
_AUTHORIZATION_BEARER_RE = re.compile(
    r"(?i)\bauthorization\s*[:=]\s*bearer\s+[^\s,;]+"
)
_URL_USERINFO_RE = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/@\s]+@")
_DATA_URL_RE = re.compile(
    r"^data:(?P<mime>[a-z0-9.+-]+/[a-z0-9.+-]+)?(?:;[^,]*)?;base64,(?P<body>.*)$",
    re.IGNORECASE | re.DOTALL,
)


@dataclass(frozen=True)
class MessageProvenance:
    kind: str
    runtime_items: tuple[dict[str, Any], ...] = ()
    operation_id: str = ""
    turn_id: str = ""
    entry_ids: tuple[str, ...] = ()
    human_entry_id: str = ""
    observation_entry_ids: tuple[str, ...] = ()
    history_drops: tuple[tuple[str, str, str], ...] = ()
    history_category: str = ""


@dataclass(frozen=True)
class PromptTraceMetadata:
    purpose: str = "agent_step"
    inspection: PromptInspection | None = None
    snapshot: ContextSnapshot | None = None
    curation_turn_ids: tuple[str, ...] = ()
    curation_evidence_kinds: tuple[str, ...] = ()


@dataclass
class TraceCall:
    operation_id: str
    trace: int
    model_call: int
    purpose: str
    model: str
    auto_operation: bool = False
    reply_index: int | None = None


@dataclass
class _TraceOperation:
    trace: int
    calls: int = 0
    events: int = 0


class _MessageKey(str):
    """A dict(message) shallow copy retains the key object, including its provenance."""

    __slots__ = ("_sakura_provenance",)


class _TracedMessage(dict):
    __slots__ = ("_sakura_provenance",)


_BOUND_OPERATION: ContextVar[str] = ContextVar("sakura_agent_trace_operation", default="")


def traced_message(message: Mapping[str, Any], kind: str, **details: Any) -> dict[str, Any]:
    output = _TracedMessage()
    output._sakura_provenance = MessageProvenance(kind=kind, **details)
    for key, value in strip_message_provenance(message).items():
        if not output:
            key = _MessageKey(key)
            key._sakura_provenance = output._sakura_provenance
        output[key] = value
    return output


def message_provenance(message: Mapping[str, Any]) -> MessageProvenance | None:
    value = getattr(message, "_sakura_provenance", None) or message.get(TRACE_PROVENANCE_KEY)
    if isinstance(value, MessageProvenance):
        return value
    return next((key._sakura_provenance for key in message if isinstance(key, _MessageKey)), None)


def strip_message_provenance(message: Mapping[str, Any]) -> dict[str, Any]:
    return {str(key): value for key, value in message.items() if key != TRACE_PROVENANCE_KEY}


def summarize_prompt_payload(
    payload: Mapping[str, Any],
    prompt_provenance: Sequence[MessageProvenance | None] = (),
) -> dict[str, int]:
    """Return body-free metrics for the human-readable runtime log."""

    messages = payload.get("messages") if isinstance(payload.get("messages"), list) else []
    last_user = next((i for i in reversed(range(len(messages)))
                      if isinstance(messages[i], Mapping) and messages[i].get("role") == "user"), None)
    history_messages = 0
    history_tokens = 0
    dynamic_context_tokens = 0
    memory_tokens = 0
    memories = 0
    message_tokens = 0
    for index, raw_message in enumerate(messages):
        if not isinstance(raw_message, Mapping):
            continue
        provenance = prompt_provenance[index] if index < len(prompt_provenance) else None
        items = provenance.runtime_items if provenance else ()
        images = [item for item in items if item.get("kind") == "image_input"]
        tokens = estimate_message_tokens(raw_message, image_metadata=images, model=str(payload.get("model") or ""))
        message_tokens += tokens
        # Without provenance, all but the final user turn and leading system prompt are history.
        role = raw_message.get("role")
        is_history = role in {"assistant", "user"} and not raw_message.get("tool_calls")
        if role == "user" and index == last_user:
            is_history = False
        if provenance:
            is_history = provenance.kind == "history"
        if is_history:
            history_messages += 1
            history_tokens += tokens
        if provenance is not None:
            for item in provenance.runtime_items:
                if not isinstance(item, Mapping) or not item:
                    continue
                item_kind, value = next(iter(item.items()))
                if not isinstance(value, Mapping):
                    continue
                estimated = value.get("estimated_tokens")
                if not isinstance(estimated, int) or isinstance(estimated, bool) or estimated < 0:
                    continue
                dynamic_context_tokens += estimated
                if item_kind == "memory":
                    memory_tokens += estimated
                    memories += 1
    tools = payload.get("tools") if isinstance(payload.get("tools"), list) else []
    schema_text = json.dumps(tools, ensure_ascii=False, separators=(",", ":"), default=str)
    tool_tokens = estimate_prompt_tokens(schema_text)
    return {
        "history_messages": history_messages,
        "history_estimated_tokens": history_tokens,
        "memory_estimated_tokens": memory_tokens,
        "memories": memories,
        "dynamic_context_estimated_tokens": dynamic_context_tokens,
        "tool_schema_estimated_tokens": tool_tokens,
        "tool_count": len(tools),
        "estimated_tokens": message_tokens + tool_tokens,
        "request_estimated_tokens": message_tokens + tool_tokens,
    }


class AgentTraceRecorder:
    """Append local model events in the order they occur."""

    def __init__(
        self,
        log_dir: Path,
        *,
        max_file_bytes: int = TRACE_MAX_FILE_BYTES,
        max_total_bytes: int = TRACE_MAX_TOTAL_BYTES,
        retention_days: int = TRACE_RETENTION_DAYS,
        now: Any | None = None,
    ) -> None:
        self.log_dir = Path(log_dir)
        self.path = self.log_dir / TRACE_FILE_NAME
        self.max_file_bytes = max(1, int(max_file_bytes))
        self.max_total_bytes = max(1, int(max_total_bytes))
        self.retention_days = max(1, int(retention_days))
        self._now = now or (lambda: datetime.now().astimezone())
        self._lock = threading.RLock()
        self._operations: dict[str, _TraceOperation] = {}
        self._next_trace = 1
        self._known_secrets: list[str] = []
        self._check_legacy_file = True

    def add_secret(self, secret: str) -> None:
        value = str(secret or "")
        if not value:
            return
        with self._lock:
            if value not in self._known_secrets:
                self._known_secrets.append(value)
                self._known_secrets.sort(key=len, reverse=True)

    @contextmanager
    def operation(self, operation_id: str = "", *, finalize_external: bool = False) -> Iterator[str]:
        external = (operation_id or get_interaction_id() or _BOUND_OPERATION.get()).strip()
        owns = not external
        resolved = external or f"local-{uuid.uuid4().hex}"
        with self._lock:
            self._ensure_operation(resolved)
        token = _BOUND_OPERATION.set(resolved)
        status = "failed"
        try:
            yield resolved
            status = "completed"
        finally:
            try:
                if owns or finalize_external:
                    self.finish_operation(resolved, status=status)
            finally:
                _BOUND_OPERATION.reset(token)

    def start_model_call(
        self,
        *,
        model: str,
        payload: Mapping[str, Any],
        prompt_provenance: Sequence[MessageProvenance | None],
        metadata: PromptTraceMetadata | None = None,
    ) -> TraceCall | None:
        operation_id = (_BOUND_OPERATION.get() or get_interaction_id()).strip()
        auto_operation = not operation_id
        operation_id = operation_id or f"api-{uuid.uuid4().hex}"
        with self._lock:
            with suppress(Exception):
                operation = self._ensure_operation(operation_id)
                operation.calls += 1
                call = TraceCall(
                    operation_id, operation.trace, operation.calls, metadata.purpose if metadata else "agent_step",
                    str(model or payload.get("model") or ""), auto_operation,
                )
                summary = summarize_prompt_payload(payload, prompt_provenance)
                if metadata and metadata.snapshot:
                    snapshot = metadata.snapshot
                    summary.update(
                        context_window_tokens=snapshot.context_window_tokens, input_target=snapshot.input_target,
                        output_reserve=snapshot.output_reserve, selected_turns=len(snapshot.selected_turns),
                        dropped_turns=len(snapshot.dropped_turns),
                    )
                if self._call_event(
                    call, "request", payload=payload, summary=summary,
                    provenance=[asdict(item) if item else None for item in prompt_provenance],
                    curation_turn_ids=metadata.curation_turn_ids if metadata else (),
                    curation_evidence_kinds=metadata.curation_evidence_kinds if metadata else (),
                ):
                    return call
            if auto_operation:
                self._operations.pop(operation_id, None)
            return None

    def record_model_reply(
        self,
        call: TraceCall | None,
        *,
        raw_message: Mapping[str, Any],
        usage: Mapping[str, Any] | None = None,
        parsed_tool_calls: Sequence[Any] = (),
        pseudo_tool_calls: bool = False,
    ) -> None:
        if call is None:
            return
        with self._lock:
            with suppress(Exception):
                operation = self._operations.get(call.operation_id)
                if operation and self._call_event(
                    call, "reply", message=raw_message, usage=usage or {},
                    tool_calls=[_tool_call_value(item) for item in parsed_tool_calls],
                    pseudo_tool_calls=pseudo_tool_calls,
                    summary={"tool_count": len(parsed_tool_calls), "content_chars": len(str(raw_message.get("content") or ""))},
                ):
                    call.reply_index = operation.events - 1
            if call.auto_operation:
                self.finish_operation(call.operation_id)

    def record_effective_reply(
        self,
        call: TraceCall | None,
        effective_reply: Mapping[str, Any],
        changes: Sequence[str],
    ) -> None:
        with suppress(Exception), self._lock:
            if call is not None and call.reply_index is not None and changes:
                self._call_event(call, "effective_reply", effective_reply=effective_reply, changes=changes)

    def mark_repair_requested(self, call: TraceCall | None, reason: str) -> None:
        with suppress(Exception), self._lock:
            if call is not None and call.reply_index is not None:
                self._call_event(call, "repair_requested", reason=reason)

    def _call_event(self, call: TraceCall, kind: str, **fields: Any) -> bool:
        return self._append(call.operation_id, kind, model_call=call.model_call,
                            model=call.model, purpose=call.purpose, **fields)

    def finish_operation(self, operation_id: str = "", *, status: str = "completed") -> bool:
        with suppress(Exception), self._lock:
            resolved = (operation_id or _BOUND_OPERATION.get() or get_interaction_id()).strip()
            if resolved not in self._operations:
                return True
            try:
                return self._append(resolved, "operation_finished", status=status)
            finally:
                del self._operations[resolved]
        return False

    def _ensure_operation(self, operation_id: str) -> _TraceOperation:
        if operation_id not in self._operations:
            self._operations[operation_id] = _TraceOperation(self._next_trace)
            self._next_trace += 1
        return self._operations[operation_id]

    def _append(self, operation_id: str, kind: str, **fields: Any) -> bool:
        operation = self._operations.get(operation_id)
        if operation is None:
            return False
        try:
            now = self._now()
            event = dict(type=kind, ts=now.isoformat(), trace_id=operation.trace,
                         operation_id=operation_id, **fields)
            safe = _sanitize_trace_value(event, self._known_secrets)
            line = (json.dumps(safe, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8", "backslashreplace")
            self.log_dir.mkdir(parents=True, exist_ok=True)
            size = self.path.stat().st_size if self.path.exists() else 0
            rotate = size and size + len(line) > self.max_file_bytes
            if size and self._check_legacy_file:
                with self.path.open("rb") as existing:
                    rotate = rotate or existing.read(1) != b"{"
                    existing.seek(-1, os.SEEK_END)
                    rotate = rotate or existing.read(1) != b"\n"
            if rotate:
                self._rotate(now)
            with open(self.path, "ab", opener=lambda path, flags: os.open(path, flags, 0o600)) as handle:
                handle.write(line)
            operation.events += 1
        except Exception:
            return False
        if rotate or self._check_legacy_file:
            with suppress(Exception):
                self._apply_retention(now)
        self._check_legacy_file = False
        return True

    def _rotate(self, now: datetime) -> None:
        sequence = 1
        archive_date = now.date().isoformat()
        while True:
            target = self.log_dir / f"sakura-agent-trace.{archive_date}.{sequence}.log"
            if not target.exists():
                self.path.replace(target)
                break
            sequence += 1

    def _apply_retention(self, now: datetime) -> None:
        cutoff = (now - timedelta(days=self.retention_days)).timestamp()
        archives = sorted(self.log_dir.glob("sakura-agent-trace.*.log"), key=lambda file: file.stat().st_mtime)
        total = self.path.stat().st_size + sum(file.stat().st_size for file in archives)
        for file in archives:
            stat = file.stat()
            if stat.st_mtime >= cutoff and total <= self.max_total_bytes:
                break
            file.unlink()
            total -= stat.st_size


def prompt_metadata_with_context(metadata: PromptTraceMetadata | None) -> tuple[dict[str, Any], ...]:
    snapshot = metadata.snapshot if metadata else None
    if snapshot is None:
        return ()
    items: list[dict[str, Any]] = []
    for decision in snapshot.selected:
        fragment = decision.fragment
        source = fragment.source
        kind = source if source in {"session", "memory"} else "runtime"
        if source.startswith("plugin:"):
            kind = "plugin"
        value: dict[str, Any] = {
            "id": fragment.fragment_id,
            "provider_id": fragment.provider_id,
            "required": fragment.required,
            "cache_scope": fragment.cache_scope,
            "content": fragment.content.splitlines(),
            "estimated_tokens": decision.estimated_tokens,
        }
        items.append({kind: value})
    return tuple(items)


def _tool_call_value(item: Any) -> dict[str, Any]:
    if isinstance(item, Mapping):
        return dict(item)
    return {
        "id": str(getattr(item, "id", "")),
        "type": "function",
        "name": str(getattr(item, "name", "")),
        "arguments": getattr(item, "arguments", {}),
        **(
            {"arguments_error": str(getattr(item, "arguments_error"))}
            if getattr(item, "arguments_error", "")
            else {}
        ),
    }


def _sanitize_trace_value(value: Any, secrets: Sequence[str], depth: int = 0) -> Any:
    if isinstance(value, float) and not math.isfinite(value):
        return None
    if value is None or isinstance(value, (bool, int, float)):
        return value
    if isinstance(value, bytes):
        return {"type": "binary", "bytes": len(value)}
    if depth >= _MAX_TRACE_DEPTH and isinstance(value, (Mapping, list, tuple, set, frozenset)):
        # A container's raw repr could expose values under sensitive keys.
        value = "[REDACTED]"
    if isinstance(value, str):
        data_url = _DATA_URL_RE.match(value)
        if data_url:
            encoded_body = data_url.group("body").encode("ascii", errors="ignore")
            try:
                body = base64.b64decode(encoded_body, validate=True)
            except (ValueError, TypeError):
                body = encoded_body
            return {
                "type": "binary",
                "mime": data_url.group("mime") or "application/octet-stream",
                "bytes": len(body),
            }
        if depth < _MAX_TRACE_DEPTH and value.lstrip().startswith(("{", "[")):
            try:
                parsed = json.loads(value)
            except RecursionError:
                value = "[REDACTED]"
            except ValueError:
                pass
            else:
                cleaned = _sanitize_trace_value(parsed, secrets, depth + 1)
                if cleaned != parsed:
                    value = json.dumps(cleaned, ensure_ascii=False)
        elif depth >= _MAX_TRACE_DEPTH and value.lstrip().startswith(("{", "[")):
            value = "[REDACTED]"
        return _bounded_trace_text(value, secrets)
    if isinstance(value, Mapping):
        output: dict[str, Any] = {}
        for raw_key, child in value.items():
            key = _sanitize_text(str(raw_key), secrets)
            if _SENSITIVE_KEY_RE.search(key):
                output[key] = "[REDACTED]"
            else:
                output[key] = _sanitize_trace_value(child, secrets, depth + 1)
        return output
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_sanitize_trace_value(item, secrets, depth + 1) for item in value]
    return _bounded_trace_text(str(value), secrets)


def _bounded_trace_text(value: str, secrets: Sequence[str]) -> str | dict[str, Any]:
    sanitized = _sanitize_text(value, secrets)
    if len(sanitized.encode("utf-8", "surrogatepass")) > TRACE_TEXT_VALUE_MAX_BYTES:
        return {"head": sanitized[:131072], "tail": sanitized[-131072:], "chars": len(sanitized), "truncated": True}
    return sanitized


def _sanitize_text(text: str, secrets: Sequence[str]) -> str:
    output = str(text)
    for secret in secrets:
        if secret:
            output = output.replace(secret, "[REDACTED]")
    output = _URL_USERINFO_RE.sub(r"\1[REDACTED]@", output)
    output = _AUTHORIZATION_BEARER_RE.sub("Authorization=[REDACTED]", output)
    output = _INLINE_CREDENTIAL_RE.sub(lambda match: f"{match.group(1)}=[REDACTED]", output)
    return output


__all__ = [
    "AgentTraceRecorder",
    "MessageProvenance",
    "PromptTraceMetadata",
    "TRACE_PROVENANCE_KEY",
    "TraceCall",
    "message_provenance",
    "prompt_metadata_with_context",
    "strip_message_provenance",
    "summarize_prompt_payload",
    "traced_message",
]
