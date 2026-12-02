from __future__ import annotations
from unittest.mock import MagicMock

import json
from pathlib import Path
from typing import Any

from sakura_assistant.agent.trace import (
    AgentTraceRecorder,
    PromptTraceMetadata,
    TRACE_PROVENANCE_KEY,
    traced_message,
)
from sakura_assistant.llm.api_client import ApiRequestError, DialogueSettings, AssistantModelClient
from sakura_assistant.llm.reply_schema import reply_response_format
from app.plugin_sdk.sakura_context import (
    ContextFragment,
    ContextFragmentDecision,
    ContextRequest,
    ContextSnapshot,
    PromptInspection,
    PromptSectionInspection,
)


def _documents(recorder):
    return [json.loads(line) for line in recorder.path.read_text().splitlines()]


class CapturingClient(AssistantModelClient):
    def __init__(self, recorder: AgentTraceRecorder, *, provider_compatibility_fallback: bool = False) -> None:
        super().__init__(
            DialogueSettings(model="trace-model"),
            agent_trace_recorder=recorder,
            model_client=MagicMock(),
        )
        self.payloads: list[dict[str, Any]] = []
        self.provider_compatibility_fallback = provider_compatibility_fallback

    def _post_chat_completions(
        self,
        payload: dict[str, Any],
        *,
        cancel_checker=None,
    ) -> dict[str, Any]:
        del cancel_checker
        captured = json.loads(json.dumps(payload, ensure_ascii=False))
        self.payloads.append(captured)
        assert TRACE_PROVENANCE_KEY not in json.dumps(captured, ensure_ascii=False)
        if self.provider_compatibility_fallback:
            self._trace_local.request_diagnostic.update(attemptCount=2, compatibilityFallbacks=["response_format"])
        return {
            "choices": [
                {
                    "message": {
                        "role": "assistant",
                        "content": json.dumps(
                            {
                                "segments": [
                                    {
                                        "ja": "こんばんは。",
                                        "zh": "晚上好。",
                                        "tone": "中性",
                                        "portrait": "站立待机",
                                    }
                                ],
                                "visual_observation": {"summary": "画面摘要"},
                            },
                            ensure_ascii=False,
                        ),
                    }
                }
            ],
            "usage": {"prompt_tokens": 51, "completion_tokens": 19, "total_tokens": 70},
        }


def _metadata(purpose: str = "agent_step") -> PromptTraceMetadata:
    snapshot = ContextSnapshot(
        request=ContextRequest(current_input="当前问题"),
        selected=(
            ContextFragmentDecision(
                ContextFragment("runtime.time", "runtime", "当前本地时间：15:56"),
                12,
                True,
            ),
            ContextFragmentDecision(
                ContextFragment(
                    "m-42",
                    "memory",
                    "用户偏好简洁回复。",
                    metadata={"score": 0.91, "source": "semantic"},
                ),
                14,
                True,
            ),
        ),
        estimated_tokens=26,
        token_budget=4096,
    )
    inspection = PromptInspection(
        recipe_name="agent",
        sections=(
            PromptSectionInspection(
                "persona.character",
                "character",
                "trusted",
                "private",
                "static",
                4,
                4,
                True,
            ),
            PromptSectionInspection(
                "reply.protocol",
                "host",
                "trusted",
                "public",
                "static",
                4,
                4,
                True,
            ),
        ),
        total_chars=8,
        estimated_tokens=8,
    )
    return PromptTraceMetadata(purpose=purpose, inspection=inspection, snapshot=snapshot)


def _base_messages() -> list[dict[str, Any]]:
    return [
        traced_message({"role": "user", "content": "历史问题"}, "history"),
        traced_message({"role": "assistant", "content": "历史回答"}, "history"),
        traced_message({"role": "user", "content": "当前问题"}, "user_input"),
    ]


def test_final_provider_payload_and_trace_prompt_are_parallel_and_provenance_free(
    tmp_path: Path,
) -> None:
    recorder = AgentTraceRecorder(tmp_path)
    client = CapturingClient(recorder)
    with recorder.operation("operation-tail-system", finalize_external=True):
        client.complete_with_tools(
            "固定人格\n\n回复协议",
            _base_messages(),
            tools=[
                {
                    "type": "function",
                    "function": {
                        "name": "search",
                        "parameters": {"type": "object", "properties": {}},
                    },
                }
            ],
            response_format=reply_response_format(),
            runtime_context="当前本地时间：15:56\n用户偏好简洁回复。",
            trace_metadata=_metadata(),
        )

    payload = client.payloads[0]
    request, reply, finished = _documents(recorder)
    assert finished["type"] == "operation_finished"
    assert [message["role"] for message in payload["messages"]] == [
        "system",
        "user",
        "assistant",
        "user",
        "system",
    ]
    assert request["payload"] == payload
    assert [item["kind"] for item in request["provenance"]] == [
        "system_prompt", "history", "history", "user_input", "runtime_context",
    ]
    assert json.loads(reply["message"]["content"])["visual_observation"]["summary"] == "画面摘要"
    assert reply["usage"] == {"prompt_tokens": 51, "completion_tokens": 19, "total_tokens": 70}


def test_runtime_context_tail_user_and_merged_system_follow_real_payload_positions(
    tmp_path: Path,
) -> None:
    recorder = AgentTraceRecorder(tmp_path)
    user_client = CapturingClient(recorder)
    user_client._runtime_context_role = "user"
    with recorder.operation("operation-tail-user", finalize_external=True):
        user_client.complete_with_tools(
            "system",
            _base_messages(),
            runtime_context="动态事实",
            trace_metadata=_metadata(),
        )
    first_request = _documents(recorder)[0]
    assert first_request["provenance"][-1]["kind"] == "runtime_context"
    assert user_client.payloads[0]["messages"][-1]["role"] == "user"

    merged_client = CapturingClient(recorder)
    tool_messages = [
        *_base_messages(),
        traced_message(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": "call-1",
                        "type": "function",
                        "function": {"name": "search", "arguments": "{}"},
                    }
                ],
            },
            "assistant_tool_call",
        ),
        traced_message(
            {"role": "tool", "tool_call_id": "call-1", "name": "search", "content": "结果"},
            "tool_result",
        ),
    ]
    with recorder.operation("operation-merged", finalize_external=True):
        merged_client.complete_with_tools(
            "system",
            tool_messages,
            runtime_context="动态事实",
            trace_metadata=_metadata(),
        )
    assert merged_client.payloads[0]["messages"][-1]["role"] == "tool"
    assert "动态事实" in merged_client.payloads[0]["messages"][0]["content"]
    merged_request = [item for item in _documents(recorder) if item["type"] == "request"][-1]
    assert [item["kind"] for item in merged_request["provenance"]][-2:] == [
        "assistant_tool_call",
        "tool_result",
    ]
    appended = merged_request["provenance"][0]
    assert appended["runtime_items"][1]["memory"]["id"] == "m-42"


def test_provider_compatibility_keeps_one_semantic_trace_call(
    tmp_path: Path,
) -> None:
    recorder = AgentTraceRecorder(tmp_path)
    client = CapturingClient(recorder, provider_compatibility_fallback=True)
    with recorder.operation("operation-compat", finalize_external=True):
        client.complete_with_tools(
            "system",
            _base_messages(),
            response_format=reply_response_format(),
            trace_metadata=_metadata("final_reply"),
        )
    documents = [d for d in _documents(recorder) if d["type"] != "operation_finished"]
    assert [(item["type"], item["model_call"]) for item in documents] == [
        ("request", 1),
        ("reply", 1),
    ]
    assert [item["purpose"] for item in documents] == ["final_reply"] * 2
    assert "response_format" in documents[0]["payload"]
