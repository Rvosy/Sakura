from __future__ import annotations

import json
import os
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock

import pytest

from sakura_assistant.agent.trace import (
    AgentTraceRecorder,
    MessageProvenance,
    traced_message, message_provenance, strip_message_provenance, TRACE_PROVENANCE_KEY,
)
from sakura_assistant.llm.api_client import AssistantModelClient, DialogueSettings



FIXED_NOW = datetime(2026, 8, 12, 15, 56, 45, tzinfo=timezone(timedelta(hours=8)))


def _documents(recorder):
    return [json.loads(line) for line in recorder.path.read_text().split("\n") if line]


def test_provenance_is_outside_mapping_and_reads_legacy_messages():
    original = {"role": "user", "content": "hello"}
    legacy = {**original, TRACE_PROVENANCE_KEY: MessageProvenance("history")}
    message = traced_message(legacy, "user_input")
    assert isinstance(message, dict) and message.keys() == original.keys()
    assert json.loads(json.dumps(message)) == original
    assert message_provenance(message).kind == "user_input"
    assert message_provenance(dict(message)) == message_provenance(message)
    assert message_provenance(strip_message_provenance(message)) is None
    assert message_provenance(legacy).kind == "history"
    assert strip_message_provenance(legacy) == original
    assert type(strip_message_provenance(message)) is dict


def _record_pair(
    recorder: AgentTraceRecorder,
    operation_id: str,
    *,
    content: str = '{"segments":[{"ja":"こんばんは。","zh":"晚上好。"}]}',
) -> None:
    with recorder.operation(operation_id, finalize_external=True):
        call = recorder.start_model_call(
            model="example-model",
            payload={"messages": [
                {"role": "system", "content": "固定人格和回复协议"},
                {"role": "user", "content": "上一轮用户输入"},
                {"role": "user", "content": "当前用户输入"},
            ]},
            prompt_provenance=(
                MessageProvenance("system_prompt"),
                MessageProvenance("history"),
                MessageProvenance("user_input"),
            ),
        )
        recorder.record_model_reply(call, raw_message={"role": "assistant", "content": content})


def test_trace_preserves_conversation_order_and_actual_system_prompt(tmp_path: Path) -> None:
    recorder = AgentTraceRecorder(tmp_path, now=lambda: FIXED_NOW)
    _record_pair(recorder, "op-order")
    text = recorder.path.read_text(encoding="utf-8")
    assert text.index("上一轮用户输入") < text.index("当前用户输入") < text.index("晚上好。")
    assert "固定人格和回复协议" in text


def test_credentials_and_binary_bodies_never_reach_trace(tmp_path: Path) -> None:
    recorder = AgentTraceRecorder(tmp_path, now=lambda: FIXED_NOW)
    recorder.add_secret("sk-private-known-value")
    payload = {
        "model": "m",
        "messages": [
            {
                "role": "user",
                "content": "Authorization: Bearer abc Cookie=session Password=hunter2 "
                "token=visible https://alice:secret@example.com/path sk-private-known-value",
            },
            {
                "role": "user",
                "content": [
                    {"type": "text", "text": "图片"},
                    {"type": "image_url", "image_url": {"url": "data:image/png;base64,aGVsbG8="}},
                ],
            },
        ],
        "tools": [{"authorization": "private", "password": "private"}],
        "binary_input": b"private-binary-body",
    }
    with recorder.operation("op-private", finalize_external=True):
        call = recorder.start_model_call(
            model="m",
            payload=payload,
            prompt_provenance=(MessageProvenance("history"), MessageProvenance("user_input")),
        )
        recorder.record_model_reply(
            call,
            raw_message={"content": '{"token":"private","ok":"普通正文"}'},
        )
    text = recorder.path.read_text(encoding="utf-8")
    for secret in (
        '"private"',
        "abc",
        "session",
        "hunter2",
        "visible",
        "alice:secret",
        "sk-private-known-value",
        "aGVsbG8=",
        "private-binary-body",
    ):
        assert secret not in text
    assert "普通正文" in text
    request = _documents(recorder)[0]
    binary = request["payload"]["messages"][1]["content"][1]["image_url"]["url"]
    assert binary["type"] == "binary"
    assert binary == {"type": "binary", "mime": "image/png", "bytes": 5}
    assert request["payload"]["binary_input"] == {"type": "binary", "bytes": 19}


def test_known_credentials_are_removed_from_dynamic_context(tmp_path: Path) -> None:
    recorder = AgentTraceRecorder(tmp_path, now=lambda: FIXED_NOW)
    recorder.add_secret("sk-private-memory-value")
    runtime_items = (
        {
            "memory": {
                "id": "m-private",
                "content": ["记忆里的 sk-private-memory-value 不得落盘"],
                "estimated_tokens": 12,
            }
        },
    )
    with recorder.operation("op-private-context", finalize_external=True):
        call = recorder.start_model_call(
            model="m",
            payload={
                "model": "m",
                "messages": [{"role": "system", "content": "system\n动态上下文"}],
            },
            prompt_provenance=(
                MessageProvenance("system_prompt", runtime_items=runtime_items),
            ),
        )
        recorder.record_model_reply(call, raw_message={"content": "ok"})

    text = recorder.path.read_text(encoding="utf-8")
    assert "sk-private-memory-value" not in text
    assert "[REDACTED]" in text


def test_large_trace_value_preserves_both_ends_without_filling_the_log(tmp_path: Path) -> None:
    recorder = AgentTraceRecorder(tmp_path, now=lambda: FIXED_NOW)
    long_value = "消息开头" + "甲" * 600_000 + "中间原文应省略" + "甲" * 600_000 + "消息末尾"
    with recorder.operation("op-long", finalize_external=True):
        call = recorder.start_model_call(
            model="m",
            payload={
                "model": "m",
                "messages": [
                    {"role": "user", "content": long_value},
                ],
            },
            prompt_provenance=(MessageProvenance("user_input"),),
        )
        recorder.record_model_reply(call, raw_message={"content": "ok"})
    text = recorder.path.read_text(encoding="utf-8")
    assert "消息开头" in text and "消息末尾" in text
    assert "中间原文应省略" not in text
    assert recorder.path.stat().st_size < len(long_value.encode("utf-8"))


@pytest.mark.parametrize("content", [
    "[" * 1100 + "0" + "]" * 1100,
    "[" * 40 + '{"password":"trace-only-password","text":"token=trace-only-token"}' + "]" * 40,
    "[" * 1100 + '{"password":"trace-only-password"}' + "]" * 1100,
])
def test_deep_json_in_model_request_and_reply_is_isolated_and_redacted(tmp_path, content):
    recorder = AgentTraceRecorder(tmp_path)
    provider = Mock()
    provider.complete.return_value = {"message": {"content": content}, "finishReason": "stop"}
    client = AssistantModelClient(DialogueSettings("m"), provider, agent_trace_recorder=recorder)
    assert client.complete_raw("system", [{"role": "user", "content": content}]) == content
    provider.complete.assert_called_once()
    assert provider.complete.call_args.args[0]["messages"][-1]["content"] == content
    request, reply, finished = _documents(recorder)
    assert [event["type"] for event in (request, reply, finished)] == ["request", "reply", "operation_finished"]
    for value in (request["payload"]["messages"][-1]["content"], reply["message"]["content"]):
        if "trace-only" in content:
            assert "[REDACTED]" in value
        assert "trace-only" not in value


def test_trace_serialization_failure_preserves_business_exception_and_releases_operation(tmp_path, monkeypatch):
    recorder = AgentTraceRecorder(tmp_path)
    error = ValueError("model request failed")
    def fail_serialization(*_args):
        raise RuntimeError("trace serialization failed")

    with pytest.raises(ValueError) as caught:
        with recorder.operation("failed", finalize_external=True):
            call = recorder.start_model_call(model="m", payload={}, prompt_provenance=())
            recorder.record_model_reply(call, raw_message={"content": "ok"})
            monkeypatch.setattr("sakura_assistant.agent.trace._sanitize_trace_value", fail_serialization)
            recorder.record_model_reply(call, raw_message={"content": "second"})
            recorder.mark_repair_requested(call, "invalid JSON")
            recorder.record_effective_reply(call, {"content": "fixed"}, ["repair"])
            assert recorder.start_model_call(model="m", payload={}, prompt_provenance=()) is None
            raise error
    assert caught.value is error
    assert not recorder._operations


def test_write_failures_do_not_affect_model_boundary(tmp_path: Path) -> None:
    blocked = tmp_path / "blocked"
    blocked.write_text("not a directory", encoding="utf-8")
    recorder = AgentTraceRecorder(blocked)
    assert recorder.start_model_call(
        model="m",
        payload={"messages": []},
        prompt_provenance=(),
    ) is None
    assert recorder.finish_operation("missing") is True


def test_legacy_disabled_setting_does_not_disable_trace(tmp_path: Path) -> None:
    config = tmp_path / "data" / "config" / "system_config.yaml"
    config.parent.mkdir(parents=True)
    config.write_text("agent_trace:\n  enabled: false\n", encoding="utf-8")

    recorder = AgentTraceRecorder(tmp_path)
    call = recorder.start_model_call(
        model="m",
        payload={"messages": []},
        prompt_provenance=(),
    )

    assert call is not None
    assert recorder.finish_operation(call.operation_id) is True
    assert recorder.path.exists()


def test_events_are_visible_before_completion_and_never_rewritten(tmp_path):
    recorder = AgentTraceRecorder(tmp_path)
    with recorder.operation("repair", finalize_external=True):
        call = recorder.start_model_call(model="m", payload={"messages": []}, prompt_provenance=())
        request = recorder.path.read_bytes()
        recorder.record_model_reply(call, raw_message={"content": "bad"})
        recorder.mark_repair_requested(call, "invalid JSON")
        recorder.record_effective_reply(call, {"content": "ok"}, ["repaired"])
    assert recorder.path.read_bytes().startswith(request)
    events = _documents(recorder)
    assert [e["type"] for e in events] == ["request", "reply", "repair_requested", "effective_reply", "operation_finished"]
    assert {e["operation_id"] for e in events} == {"repair"}
    assert all(e["ts"] for e in events)
    assert events[-1]["status"] == "completed"


def test_concurrent_operations_keep_event_order_per_operation(tmp_path):
    recorder = AgentTraceRecorder(tmp_path)
    threads = [threading.Thread(target=_record_pair, args=(recorder, f"op-{i}")) for i in range(6)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    events = _documents(recorder)
    assert len(events) == 18
    for index in range(6):
        group = [e for e in events if e["operation_id"] == f"op-{index}"]
        assert [e["type"] for e in group] == ["request", "reply", "operation_finished"]
        assert len({e["trace_id"] for e in group}) == 1


def test_rotation_preserves_legacy_file_and_expires_archives(tmp_path):
    recorder = AgentTraceRecorder(tmp_path, now=lambda: FIXED_NOW)
    recorder.path.write_text("旧版日志")
    old = tmp_path / "sakura-agent-trace.2020-01-01.1.log"
    old.write_text("expired")
    old_time = (FIXED_NOW - timedelta(days=31)).timestamp()
    os.utime(old, (old_time, old_time))
    _record_pair(recorder, "op")
    assert not old.exists()
    archive, = tmp_path.glob("sakura-agent-trace.*.log")
    assert archive.read_text() == "旧版日志"
    recorder.max_file_bytes = 1
    recorder.max_total_bytes = 1
    _record_pair(recorder, "next")
    assert not list(tmp_path.glob("sakura-agent-trace.*.log"))
    assert [e["type"] for e in _documents(recorder)] == ["operation_finished"]
