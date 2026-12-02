from __future__ import annotations

import sys
import threading
from functools import lru_cache
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from app.storage.paths import StoragePaths
from app.core.diagnostics import exception_diagnostics
from app.core.interaction import get_interaction_id


DEBUG_KEY = "SAKURA_DEBUG"
DEBUG_BODY_KEY = "SAKURA_DEBUG_BODY"
_TRUE_VALUES = {"1", "true", "yes", "on"}
_EXTERNAL_SINK_LOCK = threading.RLock()
_EXTERNAL_SINK: Callable[["LogEvent"], object] | None = None


def diagnostic_attributes(
    error: BaseException | object,
    *,
    reason_code: str,
    stage: str,
) -> dict[str, object]:
    """Build bounded original error text, exception chains and stack locations.

    ``exception_site`` retains a concise module/function/line identifier;
    ``exception_stack`` includes actual filenames for investigation.
    """

    return exception_diagnostics(error, reason_code=reason_code, stage=stage)


SEVERITY_TRACE = "trace"
SEVERITY_DEBUG = "debug"
SEVERITY_INFO = "info"
SEVERITY_WARNING = "warning"
SEVERITY_ERROR = "error"
_SEVERITIES = {"trace", "debug", "info", "warning", "error"}
_MAX_BODY_SUMMARY_CHARS = 160
_MAX_LIST_ITEMS = 8


@dataclass(frozen=True)
class LogEvent:
    timestamp: str
    severity: str
    channel: str
    event: str
    message: str
    attributes: Any | None = None
    plugin_id: str | None = None
    plugin_name: str | None = None


def register_external_sink(sink: Callable[[LogEvent], object]) -> None:
    """Route Core events to the process-owned Runtime v2 sink."""

    if not callable(sink):
        raise TypeError("runtime log sink must be callable")
    global _EXTERNAL_SINK
    with _EXTERNAL_SINK_LOCK:
        if _EXTERNAL_SINK is not None and _EXTERNAL_SINK is not sink:
            raise RuntimeError("runtime log sink is already registered")
        _EXTERNAL_SINK = sink


def unregister_external_sink(sink: Callable[[LogEvent], object]) -> None:
    """Remove a sink only when the caller still owns the registration."""

    global _EXTERNAL_SINK
    with _EXTERNAL_SINK_LOCK:
        if _EXTERNAL_SINK is sink:
            _EXTERNAL_SINK = None


def _registered_external_sink() -> Callable[[LogEvent], object] | None:
    with _EXTERNAL_SINK_LOCK:
        return _EXTERNAL_SINK


def external_runtime_sink_active() -> bool:
    """Return whether Runtime v2 currently owns Core log persistence."""

    return _registered_external_sink() is not None


def submit_external_log_event(record: LogEvent) -> bool:
    """Submit only to the installed Runtime v2 sink."""

    sink = _registered_external_sink()
    if sink is None:
        return False
    try:
        return bool(sink(record))
    except Exception:
        # Forwarded diagnostics must never fall back to direct file writes or
        # affect the caller when the owning Runtime generation is stopping.
        return False


def console_log_enabled() -> bool:
    """判断是否开启终端运行日志。"""
    return _bool_value(_load_debug_values().get("enabled"), True)


def log_body_enabled() -> bool:
    """判断终端日志是否允许输出完整请求与回复正文。"""
    return console_log_enabled() and _read_bool(DEBUG_BODY_KEY, default=False)


def log_event(
    channel: str,
    message: str,
    attributes: Any | None = None,
    *,
    event: str | None = None,
    severity: str | None = None,
    plugin_id: str | None = None,
    plugin_name: str | None = None,
    verbosity: int | None = None,
) -> None:
    """将结构化运行事件提交给宿主的统一日志服务。

    当前调用链存在交互 ID 时自动附加 interaction_id 字段，
    使一次交互的全链路日志（模型/工具/TTS/存储）可按 ID 串联。
    """
    _submit(severity or ("error" if sys.exception() is not None else "info"), channel, message, attributes,
            event, plugin_id, plugin_name)


def _submit(
    severity: str, channel: str, message: str, fields: Any, event: str | None,
    plugin_id: str | None, plugin_name: str | None,
) -> bool:
    if not external_runtime_sink_active():
        return False
    severity = normalize_severity(severity)
    fields = _attach_interaction_id(fields)
    attributes = dict(fields) if isinstance(fields, dict) else {}
    event = event or attributes.get("event") or "runtime.message"
    error = sys.exception()
    if error is not None and severity in {"warning", "error"}:
        captured = diagnostic_attributes(
            error, reason_code=str(attributes.get("reason_code") or attributes.get("code") or event),
            stage=str(attributes.get("stage") or channel),
        )
        attributes = {**captured, **attributes}
    return submit_external_log_event(LogEvent(
        timestamp=datetime.now().strftime("%Y-%m-%d %H:%M:%S"), severity=severity,
        channel=str(channel or "app").lower(), event=str(event), message=message,
        attributes=attributes, plugin_id=plugin_id, plugin_name=plugin_name,
    ))


def _attach_interaction_id(data: Any) -> Any:
    """data 为 dict 或 None 时附加当前 interaction_id；调用方已显式给出则不覆盖。"""
    interaction_id = get_interaction_id()
    if not interaction_id:
        return data
    if data is None:
        return {"interaction_id": interaction_id}
    if isinstance(data, dict) and "interaction_id" not in data:
        return {"interaction_id": interaction_id, **data}
    return data


def normalize_severity(severity: object) -> str:
    value = str(severity or SEVERITY_INFO).strip().lower()
    if value == "warn":
        value = SEVERITY_WARNING
    if value == "fatal":
        value = SEVERITY_ERROR
    return value if value in _SEVERITIES else SEVERITY_INFO


def summarize_text(
    text: str,
    max_chars: int = _MAX_BODY_SUMMARY_CHARS,
    *,
    include_preview: bool = True,
) -> dict[str, Any]:
    """生成正文摘要，避免默认日志泄露完整内容。"""
    summary: dict[str, Any] = {
        "type": "text",
        "chars": len(text),
    }
    if include_preview:
        summary["preview"] = _truncate_text(text, max_chars)
    return summary


def summarize_messages(
    messages: list[dict[str, Any]],
    *,
    include_preview: bool = True,
) -> list[dict[str, Any]]:
    """摘要化 OpenAI 兼容消息列表。"""
    summarized: list[dict[str, Any]] = []
    for index, message in enumerate(messages):
        content = message.get("content")
        item: dict[str, Any] = {
            "index": index,
            "role": message.get("role", ""),
        }
        if isinstance(content, str):
            item["content"] = summarize_text(content, include_preview=include_preview)
        elif isinstance(content, list):
            item["content"] = [
                _summarize_content_part(part, include_preview=include_preview)
                for part in content[:_MAX_LIST_ITEMS]
            ]
            if len(content) > _MAX_LIST_ITEMS:
                item["omitted_parts"] = len(content) - _MAX_LIST_ITEMS
        else:
            item["content_type"] = type(content).__name__
        summarized.append(item)
    return summarized


def _summarize_content_part(part: Any, *, include_preview: bool = True) -> Any:
    if not isinstance(part, dict):
        return {"type": type(part).__name__}
    part_type = part.get("type")
    if part_type == "text":
        return {
            "type": "text",
            "text": summarize_text(str(part.get("text", "")), include_preview=include_preview),
        }
    if part_type == "image_url":
        return {"type": "image_url", "image_url": "<image omitted>"}
    return {"type": part_type or "unknown", "keys": sorted(str(key) for key in part.keys())}


def _truncate_text(text: str, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return f"{text[:max_chars]}...<truncated {len(text) - max_chars} chars>"


def _read_bool(key: str, default: bool) -> bool:
    debug_values = _load_debug_values()
    aliases = {
        DEBUG_KEY: "enabled",
        DEBUG_BODY_KEY: "body_enabled",
    }
    alias = aliases.get(key, key)
    value = debug_values.get(alias, debug_values.get(key))
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in _TRUE_VALUES


def _bool_value(value: Any, default: bool) -> bool:
    if value is None:
        return default
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in _TRUE_VALUES


def _load_debug_values() -> dict[str, Any]:
    config_path = StoragePaths(Path(__file__).resolve().parents[2]).system_config()
    try:
        modified = config_path.stat().st_mtime_ns
    except OSError:
        return {}
    return _cached_debug_values(config_path, modified)


@lru_cache(maxsize=1)
def _cached_debug_values(config_path: Path, modified: int) -> dict[str, Any]:
    from app.config.yaml_config import load_yaml_mapping

    try:
        system_config = load_yaml_mapping(config_path)
    except (OSError, ValueError):
        return {}
    debug_config = system_config.get("debug")
    return dict(debug_config) if isinstance(debug_config, dict) else {}


def log_message(
    severity: str, message: str, *, fields: Any = None,
    component: str = "app", plugin_id: str | None = None, plugin_name: str | None = None,
) -> bool:
    return _submit(severity, component, message, fields, None, plugin_id, plugin_name)
