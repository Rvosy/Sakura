from __future__ import annotations

import io
import json
import logging

import pytest

from app.core.interaction import get_interaction_id, interaction_context
from app.core.runtime_log import (
    diagnostic_attributes,
    log_event,
    log_message,
)
from app.core_host.router import _request_interaction_context
from app.core_host.runtime_logging import (
    CORE_BRIDGE_MAX_LINE_BYTES,
    CORE_BRIDGE_PREFIX,
    RuntimeLoggingBridge,
    forward_runtime_log_record,
    install_runtime_logging,
)


PRIVATE_CHAT = "fixture local message body"
PRIVATE_TOOL_ARGUMENT = "fixture local tool argument"
PRIVATE_SECRET = "sk-WP4L01-PRIVATE-CREDENTIAL"


def test_custom_core_messages_share_bridge_and_are_bounded() -> None:
    stream = io.BytesIO()
    bridge = install_runtime_logging(stream)
    try:
        with interaction_context("custom-operation"):
            assert log_message("info", "资源加载完成", fields={"elapsed_ms": 320, "nested": {"count": 2}})
        assert log_message("error", "token=private-secret", fields={"password": "private-password", "path": "C:/private/model"})
        assert log_message("warning", "长消息" * 1000, fields={"deep": {"a": {"b": {"c": "too deep"}}}})
    finally:
        bridge.close()
    records = _records(stream)
    assert records[0]["message"] == "资源加载完成"
    assert records[0]["operation_id"] == "custom-operation"
    assert records[0]["attributes"]["nested"] == {"count": 2}
    assert all("custom" not in r and "verbosity" not in r for r in records)
    text = stream.getvalue().decode("utf-8")
    assert all(private not in text for private in ("private-secret", "private-password"))
    assert records[2]["attributes"]["deep"]["a"]["b"]["c"] == "too deep"
    assert all(len(line) + 1 <= CORE_BRIDGE_MAX_LINE_BYTES for line in stream.getvalue().splitlines())


def test_missing_host_sink_never_opens_a_fallback_file(monkeypatch) -> None:
    from pathlib import Path
    monkeypatch.setattr(Path, "open", lambda *_args, **_kwargs: (_ for _ in ()).throw(AssertionError("file write")))
    assert log_message("info", "没有宿主时丢弃") is False
    log_event("APP", "Sakura startup", event="core.process.started")


def test_plugin_events_keep_identity_level_and_operation_across_bridge() -> None:
    stream = io.BytesIO()
    bridge = install_runtime_logging(stream)
    try:
        for severity, event in [("info", "memory.recall.finished"), ("debug", "screen.awareness.captured")]:
            assert log_message(severity, "处理完成", plugin_id="fixture.plugin", fields={
                "event": event, "operation_id": "fixture-operation", "elapsed_ms": 1250,
            })
        assert log_message("info", "普通记录", fields={"event": "invalid event"})
    finally:
        bridge.close()
    first, debug, fallback = _records(stream)
    assert first["event"] == "memory.recall.finished"
    assert first["operation_id"] == "fixture-operation"
    assert first["plugin_id"] == "fixture.plugin"
    assert first["attributes"]["elapsed_ms"] == 1250
    assert debug["event"] == "screen.awareness.captured"
    assert debug["severity"] == "debug"
    assert fallback["event"] == "invalid event"


@pytest.mark.parametrize("value", [12, "字段" * 100])
def test_custom_field_budget_is_stable_across_sdk_and_core_cleaning(value) -> None:
    from app.plugins.sakura_plugin_sdk import prepare_log_payload

    message, fields = prepare_log_payload(
        "诊断元数据", {"api_key": "private-budget-secret", **{f"metric_{i}": value for i in range(40)}},
    )
    assert fields["api_key"] == "[REDACTED]"
    assert fields["metric_39"] == value
    assert prepare_log_payload(message, fields) == (message, fields)
    stream = io.BytesIO()
    bridge = install_runtime_logging(stream)
    try:
        assert log_message("warning", message, fields=fields)
    finally:
        bridge.close()
    assert _records(stream)[0]["attributes"] == fields


def _records(stream: io.BytesIO) -> list[dict[str, object]]:
    records = []
    for line in stream.getvalue().splitlines():
        if line.startswith(CORE_BRIDGE_PREFIX):
            records.append(json.loads(line.removeprefix(CORE_BRIDGE_PREFIX)))
    return records


def test_retired_plugin_recovery_is_logged_at_startup_without_refresh_spam(tmp_path):
    from app.core_host.plugin_application import PluginApplicationHost
    from app.plugin_sdk.sakura_tools import ToolRegistry

    retired = tmp_path / "plugins/builtin/sakura_mem0"
    retired.mkdir(parents=True)
    (retired / "plugin.yaml").write_text("id: [")
    stream = io.BytesIO()
    bridge = install_runtime_logging(stream)
    try:
        application = PluginApplicationHost(tmp_path, "upgrade-logging", ToolRegistry())
        try:
            for _ in range(3):
                application.refresh_inventory()
        finally:
            application.close()
    finally:
        bridge.close()
    recovery = [r for r in _records(stream) if r["event"] == "plugin.upgrade.retired_bundled_ignored"]
    assert len(recovery) == 1
    assert recovery[0]["severity"] == "info"
    assert recovery[0]["attributes"]["plugin_id"] == "sakura.memory.mem0"
    assert recovery[0]["attributes"]["action"] == "install_or_repair_user_plugin"


def test_startup_failure_keeps_its_event_and_original_migration_cause() -> None:
    from app.core_host.assistant_adapter import report_assistant_failure

    stream = io.BytesIO()
    bridge = install_runtime_logging(stream)
    try:
        try:
            try:
                raise OSError("dependency installation was interrupted")
            except OSError as cause:
                raise RuntimeError("插件恢复失败（sakura.memory.mem0）") from cause
        except RuntimeError as error:
            report_assistant_failure(error, stage="plugin_application", code="ASSISTANT_INITIALIZATION_FAILED")
    finally:
        bridge.close()
    record = _records(stream)[0]
    assert record["event"] == "assistant.initialization.failed"
    assert record["attributes"]["stage"] == "plugin_application"
    assert record["attributes"]["reason_code"] == "ASSISTANT_INITIALIZATION_FAILED"
    assert "sakura.memory.mem0" in record["attributes"]["exception_chain"]
    assert "dependency installation was interrupted" in record["attributes"]["diagnostic"]


def test_core_bridge_forwards_log_events_with_operation_context(monkeypatch) -> None:  # type: ignore[no-untyped-def]
    stream = io.BytesIO()
    bridge = install_runtime_logging(stream)
    monkeypatch.setattr(
        "app.core.runtime_log.console_log_enabled",
        lambda: (_ for _ in ()).throw(AssertionError("Legacy debug settings were read")),
    )
    try:
        with interaction_context("operation-wp-4l-01"):
            log_event(
                "AgentRuntime",
                "开始处理用户消息",
                {
                    "content": PRIVATE_CHAT,
                    "arguments": {"query": PRIVATE_TOOL_ARGUMENT},
                    "api_key": PRIVATE_SECRET,
                    "tool_name": "memory.search",
                    "elapsed_ms": 12,
                },
            )
    finally:
        bridge.close()

    records = _records(stream)
    event = records[0]
    assert event["message"] == "开始处理用户消息"
    assert event["operation_id"] == "operation-wp-4l-01"
    assert event["attributes"]["tool_name"] == "memory.search"
    assert event["attributes"]["api_key"] == "[REDACTED]"
    serialized = stream.getvalue().decode("utf-8")
    assert PRIVATE_CHAT in serialized
    assert PRIVATE_TOOL_ARGUMENT in serialized
    assert PRIVATE_SECRET not in serialized


def test_context_budget_failure_keeps_the_numeric_breakdown() -> None:
    stream = io.BytesIO()
    bridge = install_runtime_logging(stream)
    try:
        with interaction_context("chat-context-budget-1"):
            log_event(
                "Chat",
                "对话请求失败",
                {
                    "code": "CONTEXT_WINDOW_EXCEEDED",
                    "reason_code": "CONTEXT_WINDOW_EXCEEDED",
                    "detail_stage": "window_capacity",
                    "context_window_tokens": 131_072,
                    "context_window_source": "user",
                    "input_target": 0,
                    "required_tokens": 4_000,
                    "static_prompt_tokens": 2_000,
                    "tool_schema_tokens": 500,
                    "current_required_tokens": 1_500,
                    "required_context_tokens": 0,
                    "output_reserve": 131_072,
                    "safety_margin": 6_554,
                    "diagnostic": "本地上下文预算不足。",
                    "content": PRIVATE_CHAT,
                },
                event="chat.request.failed",
                severity="error",
                verbosity=0,
            )
    finally:
        bridge.close()

    event = _records(stream)[0]
    assert event["event"] == "chat.request.failed"
    assert event["operation_id"] == "chat-context-budget-1"
    assert event["attributes"] == {
        "code": "CONTEXT_WINDOW_EXCEEDED",
        "reason_code": "CONTEXT_WINDOW_EXCEEDED",
        "detail_stage": "window_capacity",
        "context_window_tokens": 131_072,
        "context_window_source": "user",
        "input_target": 0,
        "required_tokens": 4_000,
        "static_prompt_tokens": 2_000,
        "tool_schema_tokens": 500,
        "current_required_tokens": 1_500,
        "required_context_tokens": 0,
        "output_reserve": 131_072,
        "safety_margin": 6_554,
        "diagnostic": "本地上下文预算不足。",
        "content": PRIVATE_CHAT,
    }
    assert PRIVATE_CHAT in stream.getvalue().decode("utf-8")


def test_router_chat_operation_context_is_scoped_and_the_original_message_survives() -> None:
    stream = io.BytesIO()
    bridge = install_runtime_logging(stream)
    try:
        assert get_interaction_id() == ""
        with _request_interaction_context({"name": "chat.send", "id": "operation-router-1"}):
            assert get_interaction_id() == "operation-router-1"
            log_event("PrivateChannel", PRIVATE_CHAT, {"status": "completed"})
        assert get_interaction_id() == ""
    finally:
        bridge.close()

    serialized = stream.getvalue().decode("utf-8")
    assert PRIVATE_CHAT in serialized
    record = _records(stream)[0]
    assert record["channel"] == "privatechannel"
    assert record["message"] == PRIVATE_CHAT
    assert record["operation_id"] == "operation-router-1"


def test_app_logging_handler_preserves_error_and_redacts_credentials() -> None:
    stream = io.BytesIO()
    bridge = install_runtime_logging(stream)
    logger = logging.getLogger("app.core.private_boundary")
    try:
        try:
            raise RuntimeError("original filesystem error")
        except RuntimeError:
            logger.exception("%s %s", "original filesystem error", PRIVATE_SECRET)
    finally:
        bridge.close()

    serialized = stream.getvalue().decode("utf-8")
    assert "original filesystem error" in serialized
    assert PRIVATE_SECRET not in serialized
    event = next(record for record in _records(stream) if record["event"] == "python.logging.error")
    assert event["attributes"]["category"] == "RuntimeError"
    assert event["attributes"]["code"] == "PYTHON_EXCEPTION"
    assert "exception_stack" in event["attributes"]


def test_exception_diagnostics_add_safe_root_cause_location() -> None:
    try:
        try:
            raise OSError("original filesystem error")
        except OSError as cause:
            raise RuntimeError(PRIVATE_SECRET) from cause
    except RuntimeError as error:
        attributes = diagnostic_attributes(
            error,
            reason_code="FIXTURE_FAILED",
            stage="fixture",
        )

    assert attributes["error_type"] == "RuntimeError"
    assert attributes["cause_type"] == "OSError"
    assert ":test_exception_diagnostics_add_safe_root_cause_location:" in attributes["exception_site"]
    assert "failure_id" not in attributes
    assert "original filesystem error" not in str(attributes["exception_site"])

    stream = io.BytesIO()
    bridge = install_runtime_logging(stream)
    try:
        log_event(
            "Chat",
            "对话请求失败",
            attributes,
            event="chat.request.failed",
            severity="error",
        )
    finally:
        bridge.close()
    forwarded = _records(stream)[0]["attributes"]
    assert forwarded["cause_type"] == "OSError"
    assert forwarded["exception_site"] == attributes["exception_site"]
    assert "failure_id" not in forwarded
    assert "original filesystem error" in stream.getvalue().decode("utf-8")
    assert PRIVATE_SECRET not in stream.getvalue().decode("utf-8")


def test_unhandled_transport_error_uses_only_stable_safe_diagnostic() -> None:
    from app.core_host.server import WriterError

    stream = io.BytesIO()
    bridge = install_runtime_logging(stream)
    try:
        bridge.emit_unhandled(
            "CORE_HOST_TRANSPORT_ERROR",
            WriterError("TRANSPORT_WRITE_FAILED", "original filesystem error"),
        )
    finally:
        bridge.close()

    event = _records(stream)[0]
    assert event["attributes"]["code"] == "CORE_HOST_TRANSPORT_ERROR"
    assert event["attributes"]["cause_type"] == "WriterError"
    assert "original filesystem error" in event["attributes"]["diagnostic"]
    assert "original filesystem error" in stream.getvalue().decode("utf-8")


def test_unhandled_transport_error_can_recover_only_a_stable_code_prefix() -> None:
    stream = io.BytesIO()
    bridge = install_runtime_logging(stream)
    try:
        bridge.emit_unhandled(
            "CORE_HOST_TRANSPORT_ERROR",
            RuntimeError("SHUTDOWN_DURING_INITIALIZE: original filesystem error"),
        )
    finally:
        bridge.close()

    event = _records(stream)[0]
    assert event["attributes"]["error_type"] == "RuntimeError"
    assert "SHUTDOWN_DURING_INITIALIZE: original filesystem error" in event["attributes"]["diagnostic"]
    assert "original filesystem error" in stream.getvalue().decode("utf-8")


def test_bridge_queue_evicts_low_priority_and_aggregates_drops() -> None:
    stream = io.BytesIO()
    bridge = RuntimeLoggingBridge(stream, capacity=2, start_worker=False)
    assert bridge.emit(severity="info", channel="test", event="test.info.1")
    assert bridge.emit(severity="debug", channel="test", event="test.info.2")
    assert bridge.emit(severity="error", channel="test", event="test.error")
    assert len(bridge._pending) == 2  # noqa: SLF001 - deterministic queue contract test
    assert any(item.severity == "error" for item in bridge._pending)  # noqa: SLF001
    assert sum(bridge._dropped.values()) == 1  # noqa: SLF001
    summary = json.loads(  # noqa: SLF001
        bridge._drop_summary().line.strip().removeprefix(CORE_BRIDGE_PREFIX)
    )
    assert summary["attributes"] == {
        "dropped_count": 1,
        "counts": {"event.info": 1},
    }
    assert bridge.close()


def test_bridge_keeps_fields_that_fit_in_a_frame() -> None:
    stream = io.BytesIO()
    bridge = install_runtime_logging(stream)
    try:
        bridge.emit(
            severity="warning",
            channel="core.test",
            event="core.test.bounded",
            attributes={
                "status": "x" * 10_000,
                "arbitrary": PRIVATE_CHAT,
                "body": PRIVATE_TOOL_ARGUMENT,
                "record_bytes": 10_000,
            },
            operation_id="operation-1",
        )
    finally:
        bridge.close()
    lines = stream.getvalue().splitlines(keepends=True)
    assert lines
    assert all(len(line) <= CORE_BRIDGE_MAX_LINE_BYTES for line in lines)
    serialized = stream.getvalue().decode("utf-8")
    assert PRIVATE_CHAT in serialized
    assert PRIVATE_TOOL_ARGUMENT in serialized
    record = _records(stream)[0]
    assert record["attributes"]["record_bytes"] == 10_000
    assert record["attributes"]["status"] == "x" * 10_000


def test_sdk_free_fields_redact_credentials_and_stringify_objects(monkeypatch, tmp_path):
    from app.plugins.sakura_plugin_sdk import prepare_log_payload
    monkeypatch.setenv("MODEL_SECRET_KEY", "env-private-value")
    fields = {"模型 文件": tmp_path, "secret_key": "private-key", "reason": "env-private-value",
              "prompt_tokens": 100, "url": "https://u:pass@host/path", "recursive": []}
    fields["recursive"].append(fields["recursive"])
    message, fields = prepare_log_payload("加载模型", fields)
    assert message == "加载模型"
    assert fields == {"模型 文件": str(tmp_path), "secret_key": "[REDACTED]", "reason": "[REDACTED]",
                      "prompt_tokens": 100, "url": "https://[REDACTED]@host/path", "recursive": ["[truncated]"]}


class _BrokenStream:
    def write(self, _data: bytes) -> int:
        raise BrokenPipeError

    def flush(self) -> None:
        return None


def test_broken_stderr_is_isolated_from_producers() -> None:
    bridge = RuntimeLoggingBridge(_BrokenStream())
    assert bridge.emit(severity="error", channel="core.test", event="core.test.failure")
    bridge.close()
    assert bridge.failed


def test_business_event_keeps_correlation_and_prompt_metrics() -> None:
    stream = io.BytesIO()
    bridge = install_runtime_logging(stream)
    try:
        with interaction_context("chat-1234567890"):
            log_event(
                "Context",
                "模型上下文已构建",
                {
                    "trace_id": "17",
                    "model_call": 2,
                    "purpose": "agent_step",
                    "model": "example-model",
                    "history_messages": 8,
                    "memories": 3,
                    "tool_count": 18,
                    "estimated_tokens": 11684,
                    "content": PRIVATE_CHAT,
                },
                event="context.prompt.prepared",
                verbosity=1,
            )
    finally:
        bridge.close()

    event = _records(stream)[0]
    assert event["severity"] == "info"
    assert event["channel"] == "context"
    assert event["event"] == "context.prompt.prepared"
    assert event["operation_id"] == "chat-1234567890"
    assert event["trace_id"] == "17"
    assert event["attributes"] == {
        "model_call": 2,
        "purpose": "agent_step",
        "model": "example-model",
        "history_messages": 8,
        "memories": 3,
        "tool_count": 18,
        "estimated_tokens": 11684,
        "content": PRIVATE_CHAT,
    }
    assert PRIVATE_CHAT in stream.getvalue().decode("utf-8")


def test_prompt_dependency_degradation_keeps_safe_root_cause() -> None:
    stream = io.BytesIO()
    bridge = RuntimeLoggingBridge(stream, start_worker=False)
    bridge.install()
    try:
        with interaction_context("chat-dependency-1"):
            log_event(
                "Context",
                "Prompt 依赖未就绪，继续降级对话",
                {
                    "dependency": "memory",
                    "status": "degraded",
                    "reason_code": "PROCESS_EXITED",
                    "stage": "process_exit",
                    "category": "process_exited",
                    "error_type": "ChildProcessExit",
                    "elapsed_ms": 5021,
                    "message": PRIVATE_CHAT,
                },
            )
    finally:
        bridge.close()
        while bridge._pending:  # noqa: SLF001 - deterministic bridge projection
            stream.write(bridge._pending.popleft().line)  # noqa: SLF001

    event = _records(stream)[0]
    assert event["message"] == "Prompt 依赖未就绪，继续降级对话"
    assert event["operation_id"] == "chat-dependency-1"
    assert event["attributes"] == {
        "dependency": "memory",
        "status": "degraded",
        "reason_code": "PROCESS_EXITED",
        "stage": "process_exit",
        "category": "process_exited",
        "error_type": "ChildProcessExit",
        "elapsed_ms": 5021,
        "message": PRIVATE_CHAT,
    }
    assert PRIVATE_CHAT in stream.getvalue().decode("utf-8")


def test_unknown_info_event_keeps_level_and_message() -> None:
    stream = io.BytesIO()
    bridge = install_runtime_logging(stream)
    try:
        log_event("Plugin", "内部握手细节", event="plugin.internal.handshake")
    finally:
        bridge.close()

    event = _records(stream)[0]
    assert event["event"] == "plugin.internal.handshake"
    assert event["message"] == "内部握手细节"
    assert event["severity"] == "info"


def test_tts_message_keeps_caller_fields() -> None:
    stream = io.BytesIO()
    bridge = install_runtime_logging(stream)
    try:
        with interaction_context("chat-tts-1"):
            log_event(
                "TTS",
                "发送 GPT-SoVITS 请求",
                {"text": PRIVATE_CHAT, "provider": "gpt_sovits"},
            )
    finally:
        bridge.close()

    event = _records(stream)[0]
    assert event["message"] == "发送 GPT-SoVITS 请求"
    assert event["operation_id"] == "chat-tts-1"
    assert event["attributes"] == {
        "provider": "gpt_sovits",
        "text": PRIVATE_CHAT,
    }
    assert PRIVATE_CHAT in stream.getvalue().decode("utf-8")


def test_forwarded_worker_record_keeps_identity_fields_and_unusual_optional_ids():
    forwarded = {"severity": "info", "verbosity": 4, "channel": "新增模块", "event": "future.worker.ready",
                 "message": "打开模型时出错", "extra": True, "plugin_id": "my.plugin", "plugin_name": "测试插件",
                 "attributes": {"path": r"C:\Users\alice\voice.pth", "api_url": "http://127.0.0.1/tts",
                                "error": "权限不足", "authorization": PRIVATE_SECRET}}
    assert not forward_runtime_log_record(forwarded)
    stream = io.BytesIO()
    bridge = install_runtime_logging(stream)
    try:
        for extra in [{}, {"operation_id": " "}, {"operation_id": "操作 / 七"}]:
            assert forward_runtime_log_record({**forwarded, **extra})
        assert forward_runtime_log_record({**forwarded, "message": "长" * 50000})
    finally:
        bridge.close()
    rows = _records(stream)
    assert all("operation_id" not in row for row in rows[:2])
    assert rows[2]["operation_id"] == "操作 / 七"
    for row in rows[:3]:
        for key in ("severity", "event", "message", "plugin_id", "plugin_name", "channel"):
            assert row[key] == forwarded[key]
        assert row["attributes"] == {**forwarded["attributes"], "authorization": "[REDACTED]"}
    assert len(rows) == 4 and all(len(line) <= CORE_BRIDGE_MAX_LINE_BYTES for line in stream.getvalue().splitlines(True))
    assert PRIVATE_SECRET.encode() not in stream.getvalue()


def test_api_failure_keeps_bounded_diagnostic_but_redacts_credentials() -> None:
    stream = io.BytesIO()
    bridge = install_runtime_logging(stream)
    try:
        log_event(
            "API",
            "HTTP 请求失败",
            {
                "status": 401,
                "provider_error_type": "authentication_error",
                "provider_error_code": "invalid_api_key",
                "diagnostic": (
                    "Invalid authentication credentials; Authorization: Bearer "
                    f"{PRIVATE_SECRET}; token=visible"
                ),
                "content": PRIVATE_CHAT,
            },
            event="api.request.failed",
            severity="warning",
            verbosity=0,
        )
    finally:
        bridge.close()

    serialized = stream.getvalue().decode("utf-8")
    event = _records(stream)[0]
    assert event["attributes"]["provider_error_type"] == "authentication_error"
    assert event["attributes"]["provider_error_code"] == "invalid_api_key"
    assert "Invalid authentication credentials" in event["attributes"]["diagnostic"]
    assert "[REDACTED]" in event["attributes"]["diagnostic"]
    assert PRIVATE_SECRET not in serialized
    assert "token=visible" not in serialized
    assert PRIVATE_CHAT in serialized


def test_chat_terminals_keep_their_event_identity_and_duration_on_the_core_bridge() -> None:
    stream = io.BytesIO()
    bridge = install_runtime_logging(stream)
    try:
        for outcome in ("success", "failed", "cancelled"):
            log_event("Chat", "对话已结束", {
                "operation_id": "chat-1", "outcome": outcome, "elapsed_ms": 123,
            }, event="chat.finished", severity="info")
    finally:
        bridge.close()
    records = _records(stream)
    assert len(records) == 3
    assert [r["attributes"]["outcome"] for r in records] == ["success", "failed", "cancelled"]
    assert all(r["event"] == "chat.finished" and r["severity"] == "info" for r in records)
    assert all(r["operation_id"] == "chat-1" and r["attributes"]["elapsed_ms"] == 123 for r in records)


def test_plugin_startup_phases_and_timeout_context_reach_the_core_bridge() -> None:
    stream = io.BytesIO()
    bridge = install_runtime_logging(stream)
    try:
        log_event("Plugin", "插件启动阶段完成", {
            "stage": "import", "duration_ms": 120, "elapsed_ms": 150,
        }, event="plugin.start.phase.completed", severity="info", verbosity=1,
            plugin_id="sakura.model.openai_compatible")
        log_event("Plugin", "插件启动失败", {
            "stage": "initialize", "detail_stage": "setup", "service_key": "sakura.host.logging",
            "startup_snapshot": "available", "timeout_ms": 8000, "elapsed_ms": 8001,
            "duration_ms": 7851, "child_pid": 42, "process_alive": True,
            "command": "emit", "diagnostic": "PLUGIN_CALL_TIMEOUT",
        }, event="plugin.start.failed", severity="error", verbosity=0)
    finally:
        bridge.close()
    phase, failure = _records(stream)
    assert phase["event"] == "plugin.start.phase.completed"
    assert phase["severity"] == "info"
    assert phase["plugin_id"] == "sakura.model.openai_compatible"
    assert phase["attributes"]["duration_ms"] == 120
    assert failure["attributes"]["service_key"] == "sakura.host.logging"
    assert failure["attributes"]["startup_snapshot"] == "available"
    assert failure["attributes"]["detail_stage"] == "setup"
    assert failure["attributes"]["timeout_ms"] == 8000


def test_implicit_severity_uses_exception_context_instead_of_message_words():
    stream = io.BytesIO()
    bridge = install_runtime_logging(stream)
    try:
        log_event("test", "超时和失败次数均为零", {"error": "示例"})
        try:
            raise LookupError("missing record")
        except LookupError:
            log_event("test", "正在回收资源")
    finally:
        bridge.close()
    records = [json.loads(line.removeprefix(CORE_BRIDGE_PREFIX)) for line in stream.getvalue().splitlines()]
    assert [row["severity"] for row in records] == ["info", "error"]
    assert "LookupError" in records[1]["attributes"]["exception_stack"]

def test_debug_yaml_is_parsed_once_per_file_revision(tmp_path, monkeypatch):
    import os
    from app.core import runtime_log
    from app.config import yaml_config

    path = tmp_path / "system_config.yaml"
    monkeypatch.setattr(runtime_log.StoragePaths, "system_config", lambda self: path)
    reads = []
    load = yaml_config.load_yaml_mapping
    def track(config):
        reads.append(config)
        return load(config)
    monkeypatch.setattr(yaml_config, "load_yaml_mapping", track)
    assert runtime_log.console_log_enabled()
    assert reads == []
    path.write_text("debug: {enabled: false}")
    assert not runtime_log.console_log_enabled()
    assert not runtime_log.console_log_enabled()
    previous = path.stat().st_mtime_ns
    path.write_text("debug: {enabled: true}")
    os.utime(path, ns=(previous, previous + 1_000_000_000))
    assert runtime_log.console_log_enabled()
    assert reads == [path, path]
    path.unlink()
    assert runtime_log.console_log_enabled()
