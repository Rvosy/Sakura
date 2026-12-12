from __future__ import annotations

from datetime import datetime, timedelta, timezone
from dataclasses import replace

import json
import sqlite3

import pytest

from app.core_host.plugin_artifacts import PluginArtifactStore
from app.core_host.plugin_host_services import HostServiceError, PluginHostServices, _TimelineHostService
from app.plugins.host_services import HOST_CALLER, HOST_CALLER_SCOPE
from app.storage.timeline import NewTimelineEntry, TimelineKind, TimelineStore, timeline_record
from sakura_context import ContextRequest
from sakura_cancellation import OperationCancelled
from sakura_assistant.history import PagedHistory
from sakura_assistant.llm.prompts.runtime import ContextPolicy


NOW = datetime(2026, 9, 18, 12, tzinfo=timezone.utc)


def entry(index: str, turn: str, *, kind: TimelineKind = TimelineKind.HUMAN,
          origin: str = "chat", created_at: datetime = NOW, text: str = "hello",
          semantic: bool = False) -> NewTimelineEntry:
    payload = {"text": text}
    if semantic:
        payload["visual"] = {"analysisStatus": "succeeded", "capturedAt": created_at.isoformat(), "imageCount": 1}
    if origin == "host":
        payload["sourcePluginId"] = "sakura.screen_awareness"
    if kind is TimelineKind.ASSISTANT:
        payload = {"segments": [{"text": text, "translation": "", "tone": "neutral",
                                 "portrait": "", "suppressTts": False}]}
    return NewTimelineEntry(index, turn, "sakura", kind, origin, created_at.isoformat(), payload)


class TimelineProxy:
    def __init__(self, read_page):
        self.read_page = read_page
        self.requests = []
        self.responses = []

    def read_turn_page(self, request):
        response = self.read_page(request)
        self.requests.append(request)
        self.responses.append(response)
        return response


def history_for(tmp_path, entries):
    store = TimelineStore(tmp_path / "timeline.sqlite3")
    store.initialize()
    store.append_many(entries)
    artifacts = PluginArtifactStore(tmp_path, "generation-test")
    host = PluginHostServices(None, artifact_store=artifacts, timeline_store=store,
                              current_character_id=lambda: "different-current-character",
                              character_store=None, invoke_callback=None)
    cursor = store.latest_cursor("sakura")
    proxy = TimelineProxy(lambda request: host.call("sakura.host.timeline", "read_turn_page", [request]))
    history = PagedHistory(proxy, "sakura", cursor, NOW)
    return store, artifacts, proxy, history


def select(history, budget):
    return ContextPolicy(total_budget=budget).select(
        ContextRequest(), (), history_source=history.source(), projected_drops=history.projected_drops,
    )


def test_imported_turns_and_late_questions_keep_event_order_in_model_input(tmp_path):
    earlier = NOW - timedelta(minutes=30)
    store, _, proxy, frozen = history_for(tmp_path, [
        entry("today", "today", text="今天"),
        entry("answer", "pair", kind=TimelineKind.ASSISTANT, text="早上好", created_at=earlier),
        entry("seen", "screen", kind=TimelineKind.OBSERVATION, origin="host", semantic=True,
              text="正在看书", created_at=earlier + timedelta(minutes=1)),
    ])
    # 回填问题时，原始时间比已在库中的回答早，写入序号却更大。
    store.import_records("sakura", [
        timeline_record(entry("question", "pair", text="早安",
                              created_at=(earlier - timedelta(seconds=1)).astimezone(timezone(timedelta(hours=8))))),
        timeline_record(entry("yesterday", "yesterday", text="昨天", created_at=NOW - timedelta(days=1))),
        timeline_record(entry("tie", "tie", text="同一时刻", created_at=NOW)),
    ], preview=False)
    assert [item.turn_id for item in select(frozen, 10_000).selected_turns] == ["screen", "today"]
    history = PagedHistory(proxy, "sakura", store.latest_cursor("sakura"), NOW)
    snapshot = select(history, 10_000)
    assert [item.turn_id for item in snapshot.selected_turns] == ["yesterday", "pair", "screen", "today", "tie"]
    assert not snapshot.dropped_turns
    assert [item["content"] for item in history.messages(snapshot) if item["role"] != "system"] == [
        "昨天", "早安", "早上好", "今天", "同一时刻",
    ]


def test_only_bound_assistant_can_read_frozen_turns_after_character_switch(tmp_path):
    store, _, _, _ = history_for(tmp_path, [entry("private", "turn")])
    binding = {"providerId": "assistant", "scopeId": "current"}
    host = _TimelineHostService(store, lambda: "other", lambda: binding)
    request = {"characterId": "sakura", "snapshotCursor": store.latest_cursor("sakura"),
               "category": "conversation", "observationSince": NOW.isoformat(), "proactiveSince": NOW.isoformat()}
    caller, scope = HOST_CALLER.set("assistant"), HOST_CALLER_SCOPE.set("current")
    try:
        assert host.call("read_turn_page", [request])["turns"][0][0]["entryId"] == "private"
        for plugin_id, scope_id in (("another", "current"), ("assistant", "old")):
            HOST_CALLER.set(plugin_id)
            HOST_CALLER_SCOPE.set(scope_id)
            with pytest.raises(HostServiceError, match="TIMELINE_HISTORY_UNAVAILABLE"):
                host.call("read_turn_page", [request])
    finally:
        HOST_CALLER.reset(caller)
        HOST_CALLER_SCOPE.reset(scope)


def test_real_paged_history_replays_cache_and_reads_more_only_for_a_larger_budget(tmp_path):
    text = "x" * 2_048
    store, _, proxy, history = history_for(
        tmp_path, [entry(str(index), str(index), text=text) for index in range(2_000)],
    )
    cost = next(iter(history.source().conversations)).estimated_tokens
    initial = select(history, cost * 10)
    assert [turn.turn_id for turn in initial.selected_turns] == [str(index) for index in range(1_990, 2_000)]
    assert len([request for request in proxy.requests if request["category"] == "conversation"]) == 1
    store.append(entry("late", "late"))
    larger = select(history, cost * 20)
    assert [turn.turn_id for turn in larger.selected_turns] == [str(index) for index in range(1_980, 2_000)]
    assert len([request for request in proxy.requests if request["category"] == "conversation"]) == 2
    requests = len(proxy.requests)
    assert select(history, cost * 10).selected_turns == initial.selected_turns
    assert len(proxy.requests) == requests
    messages = history.messages(initial)
    assert len(messages) == 20
    assert all(message["role"] == "system" and NOW.isoformat() in message["content"] for message in messages[::2])
    assert all(message["role"] == "user" and message["content"] == text for message in messages[1::2])


def test_tiny_remainder_stops_paging_but_a_short_older_turn_can_still_fit(tmp_path):
    _, _, proxy, history = history_for(tmp_path, [
        entry("short", "short", text="好"),
        *[entry(str(index), str(index), text="长" * 100) for index in range(48)],
    ])
    cost = next(iter(history.source().conversations)).estimated_tokens
    snapshot = select(history, cost * 8 + 10)
    assert len(snapshot.selected_turns) == 8 and not snapshot.dropped_turns
    assert len(proxy.requests) == 1
    # 预算足以容纳旧短消息时，遇到较长的近期对话仍要继续向前找。
    assert [turn.turn_id for turn in select(history, 50).selected_turns] == ["short"]


def test_budget_lower_bound_uses_only_current_character_and_frozen_history(tmp_path):
    store, _, proxy, history = history_for(tmp_path, [
        replace(entry("other", "other", text="a"), character_id="navi"),
        *[entry(str(i), str(i), text="长" * 100) for i in range(64)],
    ])
    store.append(entry("late", "late", text="a"))
    snapshot = select(history, 60)
    assert not snapshot.selected_turns
    assert len(proxy.requests) == 1
    assert len(select(history, 20_000).selected_turns) == 64


@pytest.mark.parametrize("budget", [50, 96, 106, 126])
def test_short_questions_with_long_replies_do_not_force_full_history_replay(tmp_path, budget):
    entries = []
    for index in range(80):
        turn = str(index)
        entries.extend([
            entry("q" + turn, turn, text="好"),
            entry("a" + turn, turn, kind=TimelineKind.ASSISTANT, text="长" * 100),
        ])
    _, _, proxy, history = history_for(tmp_path, entries)
    assert not select(history, budget).selected_turns
    assert len(proxy.requests) <= 2
    # 本轮的工具步骤可能获得更大的预算，之前的判断不能消耗游标。
    assert len(select(history, 20_000).selected_turns) == 80


@pytest.mark.parametrize("text", ["好", "🌸", "abcd", "a🌸", "abc\0def", "你好吗hello"])
def test_paired_chat_floor_keeps_exact_fit_and_can_resume_with_more_budget(tmp_path, text):
    entries = []
    for index in range(80):
        turn = str(index)
        entries.extend([
            entry("q" + turn, turn, text=text),
            entry("a" + turn, turn, kind=TimelineKind.ASSISTANT, text=text),
        ])
    store, _, proxy, full = history_for(tmp_path, entries)
    cost = next(iter(full.source().conversations)).estimated_tokens
    proxy.requests.clear()
    fresh = PagedHistory(proxy, "sakura", store.latest_cursor("sakura"), NOW)
    assert [t.turn_id for t in select(fresh, cost).selected_turns] == ["79"]
    assert len(proxy.requests) == 1 and "chatByteBudget" not in proxy.requests[0]
    assert not select(fresh, cost - 1).selected_turns
    if text in ("好", "🌸", "abcd"):
        assert len(proxy.requests) <= 2
    assert [t.turn_id for t in select(fresh, cost).selected_turns] == ["79"]
    assert len(select(fresh, cost * 80).selected_turns) == 80


@pytest.mark.parametrize("kind,origin", [
    (TimelineKind.SYSTEM, "host"), (TimelineKind.OBSERVATION, "host"),
    (TimelineKind.OBSERVATION, "scheduled_screen"),
])
def test_small_fact_can_still_fit_after_oversized_chats(tmp_path, kind, origin):
    store, _, proxy, full = history_for(tmp_path, [
        entry("fact", "fact", kind=kind, origin=origin, text="a", semantic=kind == TimelineKind.OBSERVATION),
        *[entry(str(i), str(i), text="长" * 300) for i in range(40)],
    ])
    fact = select(full, 20_000).selected_turns[0]
    assert fact.turn_id == "fact"
    fresh = PagedHistory(proxy, "sakura", store.latest_cursor("sakura"), NOW)
    assert select(fresh, fact.estimated_tokens).selected_turns == (fact,)


@pytest.mark.parametrize("payload", [
    "{bad", '{"text":"旧回复"}', '{"segments":[{"text":"a"},{"text":"b"}]}',
])
def test_unusual_reply_keeps_an_older_short_turn_eligible(tmp_path, payload):
    store, _, proxy, full = history_for(tmp_path, [
        entry("question", "old", text="a"),
        entry("answer", "old", kind=TimelineKind.ASSISTANT, text="旧回复"),
        *[entry(str(i), str(i), text="长" * 200) for i in range(48)],
    ])
    with sqlite3.connect(store.path) as connection:
        connection.execute("UPDATE timeline_entries SET payload_json=? WHERE entry_id='answer'", (payload,))
    old = select(full, 20_000).selected_turns[0]
    assert old.turn_id == "old"
    fresh = PagedHistory(proxy, "sakura", store.latest_cursor("sakura"), NOW)
    assert select(fresh, old.estimated_tokens).selected_turns == (old,)


def test_short_question_without_reply_stays_eligible_after_later_reply(tmp_path):
    store, _, proxy, history = history_for(tmp_path, [
        entry("short", "short", text="好"),
        *[entry(str(i), str(i), text="长" * 100) for i in range(40)],
    ])
    store.append(entry("reply", "short", kind=TimelineKind.ASSISTANT, text="长" * 100))
    assert [item.turn_id for item in select(history, 50).selected_turns] == ["short"]
    updated = PagedHistory(proxy, "sakura", store.latest_cursor("sakura"), NOW)
    assert not select(updated, 50).selected_turns


@pytest.mark.parametrize("text", ["a", "🌸", "ABC中文", "a" * 13])
def test_short_older_input_still_fits_at_exact_token_cost(tmp_path, text):
    from sakura_assistant.llm.token_estimation import estimate_message_tokens

    store, _, proxy, history = history_for(tmp_path, [
        entry("short", "short", text=text),
        *[entry(str(i), str(i), text="长" * 100) for i in range(20)],
    ])
    messages = history.messages(select(history, 20_000))
    exact = sum(estimate_message_tokens(message) for message in messages[:2])
    fresh = PagedHistory(proxy, "sakura", store.latest_cursor("sakura"), NOW)
    assert [item.turn_id for item in select(fresh, exact).selected_turns] == ["short"]


def test_unusable_legacy_timestamp_does_not_inflate_the_budget_lower_bound(tmp_path):
    store, _, _, history = history_for(tmp_path, [
        entry("old", "old", text="a"),
        *[entry(str(i), str(i), text="长" * 100) for i in range(20)],
    ])
    with sqlite3.connect(store.path) as connection:
        connection.execute("UPDATE timeline_entries SET created_at='2026-02-30T00:00:00Z' WHERE entry_id='old'")
    assert [item.turn_id for item in select(history, 25).selected_turns] == ["old"]


def test_tool_steps_reuse_estimates_only_for_the_same_model_and_snapshot(tmp_path, monkeypatch):
    from sakura_assistant.llm import token_estimation

    store, _, proxy, history = history_for(tmp_path, [entry("q", "q", text="继续查一下")])
    calls = []
    estimate = token_estimation.estimate_message_tokens

    def measure(message, *, model):
        if message["content"] == "继续查一下":
            calls.append(model)
        return estimate(message, model=model)

    monkeypatch.setattr(token_estimation, "estimate_message_tokens", measure)
    for model in ("first", "first", "second", "first"):
        assert next(iter(history.source(model).conversations)).turn_id == "q"
    assert calls == ["first", "second"]
    another = PagedHistory(proxy, "sakura", store.latest_cursor("sakura"), NOW)
    assert next(iter(another.source("first").conversations)).turn_id == "q"
    assert calls == ["first", "second", "first"]


def test_large_complete_turn_returns_every_entry_inline(tmp_path):
    entries = [entry("human", "large")]
    entries.extend(entry(f"system-{index}", "large", kind=TimelineKind.SYSTEM, text="x" * 65_536) for index in range(20))
    _, artifacts, proxy, history = history_for(tmp_path, entries)
    snapshot = select(history, 1_000_000)
    assert [turn.turn_id for turn in snapshot.selected_turns] == ["large"]
    messages = history.messages(snapshot)
    assert len(messages) == 22
    assert messages[-1]["content"] == "[Host fact] " + "x" * 65_536
    assert [row["entryId"] for row in proxy.responses[0]["turns"][0]] == [item.entry_id for item in entries]
    assert artifacts.count == 0


def test_multiple_large_turns_use_bounded_pages_without_splitting_or_losing_them(tmp_path):
    _, artifacts, proxy, history = history_for(
        tmp_path, [entry(str(index), str(index), text="x" * 65_536) for index in range(20)],
    )
    snapshot = select(history, 1_000_000)
    assert [turn.turn_id for turn in snapshot.selected_turns] == [str(index) for index in range(20)]
    pages = [response for request, response in zip(proxy.requests, proxy.responses) if request["category"] == "conversation"]
    assert len(pages) >= 2
    assert all("artifact" not in page for page in pages)
    assert artifacts.count == 0


@pytest.mark.parametrize("origin", ["scheduled_screen", "host"])
def test_proactive_limit_ttl_and_observation_reply_do_not_duplicate_context(tmp_path, origin):
    entries = [entry("old", "old", kind=TimelineKind.ASSISTANT, origin="proactive", created_at=NOW - timedelta(hours=2))]
    entries.extend(entry(f"proactive-{index}", f"proactive-{index}", kind=TimelineKind.ASSISTANT, origin="proactive", text=f"proactive {index}") for index in range(5))
    entries.extend([
        entry("observation", "observation", kind=TimelineKind.OBSERVATION, origin=origin, semantic=True, text="semantic observation"),
        entry("observed-reply", "observation", kind=TimelineKind.ASSISTANT, origin="proactive", text="observed reply"),
    ])
    _, _, _, history = history_for(tmp_path, entries)
    proactive = history.proactive_messages()
    assert len(proactive) == 1
    content = proactive[0]["content"]
    assert "proactive 0" not in content and "proactive 1" not in content
    assert content.index("proactive 2") < content.index("proactive 3") < content.index("proactive 4")
    assert "observed reply" not in content
    selected = select(history, 10_000)
    assert [turn.turn_id for turn in selected.selected_turns] == ["observation"]
    assert [message["role"] for message in history.messages(selected)] == ["system", "assistant"]
    assert len(history.projected_drops) == 5


def test_plugin_visual_history_filters_invalid_and_expired_summaries_and_keeps_snapshot(tmp_path):
    def observation(name, **kwargs):
        return entry(name, name, kind=TimelineKind.OBSERVATION, origin="host", semantic=True, **kwargs)

    valid = observation("valid", text="画面摘要：正在修改角色界面。")
    no_source = replace(observation("no-source"), payload={"text": "unattributed", "visual": valid.payload["visual"]})
    # Unsuccessful analysis leaves only capture metadata; no failed semantic record is stored.
    unanalyzed = replace(observation("unanalyzed"), payload={**valid.payload, "visual": {
        "imageCount": 1, "capturedAt": NOW.isoformat(),
    }})
    store, _, _, history = history_for(tmp_path, [
        valid,
        observation("boundary", created_at=NOW - timedelta(hours=2)),
        observation("expired", created_at=NOW - timedelta(hours=2, seconds=1)),
        no_source, unanalyzed,
        entry("trigger", "trigger", kind=TimelineKind.OBSERVATION, origin="host"),
        replace(observation("other-character"), character_id="other"),
    ])
    bounds = {"observation_since": NOW - timedelta(hours=2), "proactive_since": NOW - timedelta(hours=1)}
    assert {row.turn_id for row in store.read_context_candidates("sakura", **bounds)} == {"valid", "boundary"}
    store.append(observation("late"))
    snapshot = select(history, 10_000)
    assert {turn.turn_id for turn in snapshot.selected_turns} == {"valid", "boundary"}
    messages = history.messages(snapshot)
    assert all(message["role"] == "system" for message in messages)
    assert any("正在修改角色界面" in message["content"] for message in messages)
    assert all("不是用户输入" in message["content"] for message in messages)


def test_corrupt_projected_turn_is_diagnosed_without_preventing_older_valid_turn(tmp_path):
    _, _, _, history = history_for(tmp_path, [
        entry("valid", "valid"), entry("broken-a", "broken"), entry("broken-b", "broken"),
    ])
    snapshot = select(history, 100)
    assert [turn.turn_id for turn in snapshot.selected_turns] == ["valid"]
    assert [(turn.turn_id, turn.drop_reason) for turn in snapshot.dropped_turns] == [("broken", "corrupt_or_empty")]


def test_cancellation_after_receiving_a_large_page_stops_projection(tmp_path):
    store, artifacts, proxy, _ = history_for(tmp_path, [
        entry("human", "large"),
        *[entry(f"system-{index}", "large", kind=TimelineKind.SYSTEM, text="x" * 65_536) for index in range(20)],
    ])
    def cancel_after_response():
        if proxy.responses:
            raise OperationCancelled()
    history = PagedHistory(proxy, "sakura", store.latest_cursor("sakura"), NOW,
                           cancel_checker=cancel_after_response)
    with pytest.raises(OperationCancelled):
        select(history, 1_000_000)
    assert artifacts.count == 0
    assert len(proxy.requests) == 1


def test_next_day_model_request_keeps_history_times_and_session_boundaries(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from sakura_assistant.agent.runtime import AgentRuntime
    from sakura_assistant.llm.api_client import AssistantModelClient, DialogueSettings
    from tests.model_fixture import LocalModelClient

    yesterday = NOW - timedelta(days=1)
    answered = yesterday + timedelta(minutes=1)
    closed = yesterday + timedelta(minutes=2)
    reopened = NOW - timedelta(minutes=1)
    entries = [
        entry("human", "chat", created_at=yesterday, text="我今天下午要写报告"),
        entry("assistant", "chat", kind=TimelineKind.ASSISTANT, created_at=answered, text="今日の午後ですね。"),
        replace(entry("closed", "closed", kind=TimelineKind.SYSTEM, created_at=closed),
                origin="host", payload={"text": "桌宠正在正常退出，本次运行会话结束。", "eventType": "app.closed"}),
        replace(entry("opened", "opened", kind=TimelineKind.SYSTEM, created_at=reopened),
                origin="host", payload={"text": "桌宠已启动，这是本次运行会话的开始。", "eventType": "app.started"}),
    ]
    store, _, _, history = history_for(tmp_path, entries)
    before = store.read_all("sakura")
    client = AssistantModelClient(DialogueSettings(model="model"), model_client=LocalModelClient())
    captured = []

    def post(payload, **_kwargs):
        captured.append(payload)
        if len(captured) == 1:
            return {"choices": [{"message": {"role": "assistant", "content": "invalid reply"}}]}
        return {"choices": [{"message": {"role": "assistant", "content":
            '{"segments":[{"ja":"こんにちは。","zh":"你好。","tone":"中性"}]}'}}]}

    monkeypatch.setattr(client, "_post_chat_completions", post)
    monkeypatch.setattr("sakura_assistant.agent.context_orchestrator.datetime", SimpleNamespace(now=lambda: NOW))
    runtime = AgentRuntime(client, "测试角色", reply_tones=["中性"])
    runtime.context_orchestrator.history = history
    runtime.handle_user_message([{"role": "user", "content": "我回来了"}])

    assert len(captured) == 2
    repair_messages = captured[1]["messages"]
    assert sum(message["content"] == "我今天下午要写报告" for message in repair_messages) == 1
    messages = captured[0]["messages"]
    assert [message["content"] for message in messages if message["role"] == "user"] == [
        "我今天下午要写报告", "我回来了",
    ]
    old_turn = next(index for index, message in enumerate(messages) if message["content"] == "我今天下午要写报告")
    timestamp = messages[old_turn - 1]
    assert timestamp["role"] == "system"
    assert yesterday.isoformat() in timestamp["content"] and answered.isoformat() in timestamp["content"]
    closed_index = next(index for index, message in enumerate(messages) if "本次运行会话结束" in str(message["content"]))
    reopened_index = next(index for index, message in enumerate(messages) if "本次运行会话的开始" in str(message["content"]))
    assert old_turn < closed_index < reopened_index < len(messages) - 1
    assert messages[closed_index]["role"] == messages[reopened_index]["role"] == "system"
    assert closed.isoformat() in messages[closed_index]["content"]
    assert reopened.isoformat() in messages[reopened_index]["content"]
    assert any(NOW.astimezone().isoformat(timespec="seconds") in str(message["content"]) for message in messages)
    assert store.read_all("sakura") == before
    assert {row.entry_id for row in store.read_context_candidates(
        "sakura", observation_since=NOW - timedelta(hours=2), proactive_since=NOW - timedelta(hours=1),
    )} == {item.entry_id for item in entries}

def test_sqlite_upgrade_keeps_extended_and_long_turns_across_all_history_readers(tmp_path, caplog):
    store = TimelineStore(tmp_path / "timeline.sqlite3")
    store.initialize()
    segments = [{"text": f"段{i}", "future": 1, "control": "obsolete"} for i in range(80)]
    rows = [
        ("h", "long", "human", {"text": "问题", "oldVersion": 1}),
        ("bad", "long", "assistant", "{broken"),
        ("obs", "long", "observation", {"text": "观察", "obsolete": True, "notificationKind": "future",
            "visual": {"analysisStatus": "future", "images": [None, {"id": "0" * 32, "future": 5}]}}),
        ("a", "long", "assistant", {"segments": segments, "future": True}),
        ("s", "system", "system", {"text": "系统事实", "extra": True}),
        ("h2", "old", "human", {"text": "旧问题"}),
        ("a2", "old", "assistant", {"text": "旧回复"}),
        ("bad-list", "broken", "human", []),
        ("bad-kind", "broken", "future", {}),
    ]
    with sqlite3.connect(store.path) as connection:
        connection.execute("PRAGMA ignore_check_constraints=ON")
        connection.executemany(
            "INSERT INTO timeline_entries(entry_id, turn_id, character_id, kind, origin, created_at, payload_json) "
            "VALUES (?, ?, 'sakura', ?, 'chat', ?, ?)",
            [(eid, turn, kind, NOW.isoformat(), raw if isinstance(raw, str) else json.dumps(raw))
             for eid, turn, kind, raw in rows],
        )
    entries, _, _, _ = store.read_history_page("sakura", 20)
    assert [row.entry_id for row in entries] == ["h", "obs", "a", "s", "h2", "a2"]
    assert entries[0].payload == {"text": "问题"}
    assert entries[1].payload["visual"]["images"] == [{"id": "0" * 32}]
    assert len(entries[2].payload["segments"]) == 80
    assert entries[2].payload["segments"][-1] == {
        "text": "段79", "translation": "", "portrait": "", "tone": "", "suppressTts": False,
    }
    assert entries[-1].payload["segments"][0]["text"] == "旧回复"
    assert "entry_id=bad seq=2" in caplog.text
    assert [e.entry_id for e in store.read_history_page("sakura", 5, query="段79")[0]] == ["a"]
    bounds = {"observation_since": NOW, "proactive_since": NOW}
    page = store.read_turn_page("sakura", category="conversation", **bounds)
    assert [[e.entry_id for e in turn] for turn in page.turns] == [["h2", "a2"], ["s"], ["h", "obs", "a"]]
    host = _TimelineHostService(store, lambda: "sakura")
    proxy = TimelineProxy(lambda request: host.call("read_turn_page", [request]))
    history = PagedHistory(proxy, "sakura", store.latest_cursor("sakura"), NOW)
    messages = history.recent_messages(50)
    assert [m["content"] for m in messages if m["role"] == "assistant"] == [
        "\n".join(item["text"] for item in segments), "旧回复",
    ]

def test_mixed_plugin_page_retains_healthy_rows_and_ignores_empty_turns(tmp_path):
    _, _, proxy, history = history_for(tmp_path, [entry("healthy", "turn")])
    read_page = proxy.read_turn_page
    def mixed_page(request):
        page = read_page(request)
        turn = page["turns"][0]
        page["turns"] = [[], [None, {**turn[0], "characterId": "other"}, *turn, {"sequence": "bad"}]]
        return page
    proxy.read_turn_page = mixed_page
    assert [m["content"] for m in history.recent_messages() if m["role"] == "user"] == ["hello"]
