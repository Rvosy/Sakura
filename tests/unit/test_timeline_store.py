from __future__ import annotations

import json
import os
import shutil
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier

import pytest

from app.core_host.plugin_host_services import HostServiceError, _TimelineHostService
from app.storage.timeline import (
    MAX_ID_CHARS,
    NewTimelineEntry,
    TimelineDataError,
    TimelineKind,
    TimelineStore,
)


NOW = "2026-08-26T12:00:00+08:00"


@pytest.mark.parametrize("cursor", ["x" * 4096, "not base64!", "W10", "bnVsbA"])
def test_cursor_rejects_oversized_or_malformed_format(tmp_path: Path, cursor: str) -> None:
    store = TimelineStore(tmp_path / "timeline.sqlite3")
    store.initialize()
    with pytest.raises(TimelineDataError, match="TIMELINE_CURSOR_INVALID"):
        store.read_since("sakura", cursor, 1)


def _entry(kind: TimelineKind, payload: dict[str, object], *, character_id: str = "sakura") -> NewTimelineEntry:
    return NewTimelineEntry(
        entry_id=f"entry-{kind.value}",
        turn_id="turn-1",
        character_id=character_id,
        kind=kind,
        origin="chat",
        created_at=NOW,
        payload=payload,
    )


def _segment(text: str) -> dict[str, object]:
    return {
        "text": text,
        "translation": "",
        "tone": "中性",
        "portrait": "neutral",
        "suppressTts": False,
    }


def test_typed_entries_round_trip_and_are_character_scoped(tmp_path: Path) -> None:
    store = TimelineStore(tmp_path / "timeline.sqlite3")
    store.initialize()
    entries = [
        _entry(TimelineKind.HUMAN, {"text": "hello"}),
        NewTimelineEntry(
            entry_id="entry-assistant",
            turn_id="turn-1",
            character_id="sakura",
            kind=TimelineKind.ASSISTANT,
            origin="chat",
            created_at=NOW,
            payload={
                "segments": [
                    {
                        "text": "ただいま",
                        "translation": "我回来了",
                        "tone": "中性",
                        "portrait": "neutral",
                        "suppressTts": False,
                    },
                    {
                        "text": "うん",
                        "translation": "嗯",
                        "tone": "开心",
                        "portrait": "smile",
                        "suppressTts": True,
                    },
                ]
            },
        ),
        NewTimelineEntry(
            entry_id="entry-observation",
            turn_id="turn-2",
            character_id="sakura",
            kind=TimelineKind.OBSERVATION,
            origin="manual_screen",
            created_at=NOW,
            payload={
                "text": "screen description",
                "visual": {
                    "imageCount": 1,
                    "visualId": "vis-1",
                    "capturedAt": NOW,
                },
            },
        ),
        NewTimelineEntry(
            entry_id="entry-system",
            turn_id="turn-3",
            character_id="other",
            kind=TimelineKind.SYSTEM,
            origin="host",
            created_at=NOW,
            payload={"text": "confirmed", "eventType": "relationship"},
        ),
    ]

    store.append_many(entries)

    sakura = store.read_all("sakura")
    assert [entry.kind for entry in sakura] == [
        TimelineKind.HUMAN,
        TimelineKind.ASSISTANT,
        TimelineKind.OBSERVATION,
    ]
    assert len(sakura[1].payload["segments"]) == 2
    assert store.read_all("other")[0].kind is TimelineKind.SYSTEM


@pytest.mark.parametrize(
    ("entry", "code"),
    [
        (_entry(TimelineKind.HUMAN, {"text": []}), "TIMELINE_TEXT_INVALID"),
        (_entry(TimelineKind.ASSISTANT, {"segments": []}), "TIMELINE_SEGMENTS_INVALID"),
        (
            NewTimelineEntry(
                entry_id="unsafe",
                turn_id="turn",
                character_id="sakura",
                kind=TimelineKind.OBSERVATION,
                origin="manual_screen",
                created_at=NOW,
                payload={"text": "safe", "visual": {"images": "invalid"}},
            ),
            "TIMELINE_IMAGE_INVALID",
        ),
        (
            _entry(
                TimelineKind.ASSISTANT,
                {
                    "segments": [
                        {
                            "text": "reply",
                            "translation": "",
                            "tone": "",
                            "portrait": "C:\\temp\\portrait.png",
                            "suppressTts": False,
                        }
                    ]
                },
            ),
            "TIMELINE_SEGMENT_UNSAFE",
        ),
        (
            NewTimelineEntry(
                entry_id="nan",
                turn_id="turn",
                character_id="sakura",
                kind=TimelineKind.OBSERVATION,
                origin="manual_screen",
                created_at=NOW,
                payload={"text": "safe", "visual": {"imageCount": float("nan")}},
            ),
            "TIMELINE_VISUAL_INVALID",
        ),
    ],
)
def test_invalid_or_unsafe_payload_is_rejected(
    tmp_path: Path,
    entry: NewTimelineEntry,
    code: str,
) -> None:
    with pytest.raises(TimelineDataError, match=code):
        TimelineStore(tmp_path / "timeline.sqlite3").append(entry)


@pytest.mark.parametrize(
    "unsafe_path",
    [
        "C:\\temp\\portrait.png",
        "C:portrait.png",
        "\\temp\\portrait.png",
        "/tmp/portrait.png",
        "data:image/png;base64,AA",
    ],
)
def test_portrait_rejects_portable_paths_and_data_urls(tmp_path: Path, unsafe_path: str) -> None:
    entry = _entry(
        TimelineKind.ASSISTANT,
        {
            "segments": [
                {
                    "text": "reply",
                    "translation": "",
                    "tone": "",
                    "portrait": unsafe_path,
                    "suppressTts": False,
                }
            ]
        },
    )
    with pytest.raises(TimelineDataError, match="TIMELINE_SEGMENT_UNSAFE"):
        TimelineStore(tmp_path / "timeline.sqlite3").append(entry)


@pytest.mark.parametrize(
    "unsafe_id",
    [
        "C:\\Users\\me\\shot.png",
        "C:shot.png",
        "\\temp\\shot.png",
        "/tmp/shot.png",
        "data:token",
        " data:token",
    ],
)
def test_visual_id_rejects_portable_paths_and_data_urls(tmp_path: Path, unsafe_id: str) -> None:
    entry = NewTimelineEntry(
        entry_id="unsafe-visual",
        turn_id="turn",
        character_id="sakura",
        kind=TimelineKind.OBSERVATION,
        origin="manual_screen",
        created_at=NOW,
        payload={"text": "screen", "visual": {"visualId": unsafe_id}},
    )
    with pytest.raises(TimelineDataError, match="TIMELINE_VISUAL_INVALID"):
        TimelineStore(tmp_path / "timeline.sqlite3").append(entry)


def test_turn_id_cannot_cross_characters_in_batch_or_existing_rows(tmp_path: Path) -> None:
    store = TimelineStore(tmp_path / "timeline.sqlite3")
    store.initialize()
    first = _entry(TimelineKind.HUMAN, {"text": "one"})
    other = NewTimelineEntry(
        entry_id="entry-other",
        turn_id=first.turn_id,
        character_id="other",
        kind=TimelineKind.HUMAN,
        origin="chat",
        created_at=NOW,
        payload={"text": "two"},
    )

    with pytest.raises(TimelineDataError, match="TIMELINE_TURN_CHARACTER_MISMATCH"):
        store.append_many([first, other])
    assert store.read_all("sakura") == []

    store.append(first)
    with pytest.raises(TimelineDataError, match="TIMELINE_TURN_CHARACTER_MISMATCH"):
        store.append(other)
    assert store.read_all("other") == []


def test_concurrent_writers_cannot_assign_one_turn_to_two_characters(tmp_path):
    store = TimelineStore(tmp_path / "timeline.sqlite3")
    store.initialize()
    start = Barrier(2)

    def write(character_id):
        entry = _entry(TimelineKind.HUMAN, {"text": character_id}, character_id=character_id)
        start.wait()
        try:
            store.append(replace(entry, entry_id=character_id))
        except TimelineDataError as error:
            assert str(error) == "TIMELINE_TURN_CHARACTER_MISMATCH"
            return False
        return True

    characters = ("sakura", "other")
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(write, characters))
    assert sum(results) == 1
    assert [bool(store.read_all(character)) for character in characters] == results


def test_upgrading_v1_copy_preserves_records_and_existing_cursors(tmp_path: Path) -> None:
    original = TimelineStore(tmp_path / "original.sqlite3")
    with sqlite3.connect(original.path) as connection:
        connection.executescript("""
            PRAGMA application_id = 321;
            PRAGMA user_version = 1;
            CREATE TABLE timeline_entries (
                seq INTEGER PRIMARY KEY AUTOINCREMENT, entry_id TEXT NOT NULL UNIQUE,
                turn_id TEXT NOT NULL, character_id TEXT NOT NULL, kind TEXT NOT NULL,
                origin TEXT NOT NULL, created_at TEXT NOT NULL, payload_json TEXT NOT NULL
            );
            CREATE INDEX timeline_character_seq ON timeline_entries(character_id, seq);
            CREATE INDEX timeline_character_turn_seq ON timeline_entries(character_id, turn_id, seq);
            CREATE INDEX timeline_character_time ON timeline_entries(character_id, julianday(created_at), seq);
        """)
        connection.executemany(
            "INSERT INTO timeline_entries VALUES (NULL, ?, ?, 'sakura', 'human', 'chat', ?, ?)",
            [(name, name, NOW, payload) for name, payload in (
                ("first", '{"text":"旧问题","extra":1}'), ("broken", "{bad"), ("last", '{"text":"你好"}'),
            )],
        )
        records = connection.execute("SELECT * FROM timeline_entries ORDER BY seq").fetchall()
    snapshot = original.latest_cursor("sakura")
    _, before, _, _ = original.read_history_page("sakura", 1)
    upgraded = TimelineStore(tmp_path / "upgraded.sqlite3")
    shutil.copyfile(original.path, upgraded.path)
    upgraded.initialize()
    upgraded.initialize()
    with sqlite3.connect(upgraded.path) as connection:
        assert connection.execute("SELECT * FROM timeline_entries ORDER BY seq").fetchall() == records
        assert connection.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    assert upgraded.latest_cursor("sakura") == snapshot
    assert [row.entry_id for row in upgraded.read_history_page("sakura", 1, before_cursor=before)[0]] == ["first"]
    new = upgraded.append(_entry(TimelineKind.HUMAN, {"text": "新问题"}))
    assert upgraded.read_since("sakura", snapshot, 10)[0] == [new]


def test_activated_store_does_not_recreate_database_deleted_during_runtime(tmp_path: Path) -> None:
    store = TimelineStore(tmp_path / "timeline.sqlite3")
    store.initialize()
    store.append(_entry(TimelineKind.HUMAN, {"text": "hello"}))
    store.path.unlink()

    with pytest.raises(TimelineDataError, match="TIMELINE_NOT_ACTIVATED"):
        store.read_all("sakura")
    with pytest.raises(TimelineDataError, match="TIMELINE_NOT_ACTIVATED"):
        store.append(_entry(TimelineKind.HUMAN, {"text": "again"}))
    with pytest.raises(TimelineDataError, match="TIMELINE_NOT_ACTIVATED"):
        store.import_records("sakura", [], preview=False)
    assert store.usage_summary(None, NOW, hourly=True) == {
        "turns": 0, "messages": 0, "characters": 0, "daily": [], "hourly": [],
    }
    assert not store.path.exists()


def test_activated_store_rejects_database_replaced_with_empty_sqlite(tmp_path: Path) -> None:
    store = TimelineStore(tmp_path / "timeline.sqlite3")
    store.initialize()
    store.append(_entry(TimelineKind.HUMAN, {"text": "hello"}))
    store.path.unlink()
    with sqlite3.connect(store.path):
        pass

    with pytest.raises(TimelineDataError, match="TIMELINE_NOT_ACTIVATED"):
        store.initialize()
    with pytest.raises(TimelineDataError, match="TIMELINE_NOT_ACTIVATED"):
        store.read_all("sakura")
    with pytest.raises(TimelineDataError, match="TIMELINE_NOT_ACTIVATED"):
        store.append(_entry(TimelineKind.HUMAN, {"text": "again"}))
    with sqlite3.connect(store.path) as connection:
        assert connection.execute(
            "SELECT name FROM sqlite_master WHERE type='table' AND name='timeline_entries'"
        ).fetchone() is None


def test_foreign_database_version_is_not_read_or_migrated(tmp_path):
    store = TimelineStore(tmp_path / "timeline.sqlite3")
    store.initialize()
    store.append(_entry(TimelineKind.HUMAN, {"text": "旧数据"}))
    with sqlite3.connect(store.path) as connection:
        connection.execute("PRAGMA user_version = 2")
    previous = store.path.read_bytes()
    with pytest.raises(TimelineDataError, match="TIMELINE_NOT_ACTIVATED"):
        store.usage_summary(None, NOW)
    with pytest.raises(TimelineDataError, match="TIMELINE_NOT_ACTIVATED"):
        store.initialize()
    assert store.path.read_bytes() == previous


def test_damaged_database_is_preserved_with_original_error(tmp_path):
    store = TimelineStore(tmp_path / "timeline.sqlite3")
    previous = b"damaged file contents"
    store.path.write_bytes(previous)
    for operation in (store.initialize, lambda: store.usage_summary(None, NOW),
                      lambda: store.import_records("sakura", [], preview=True)):
        with pytest.raises(TimelineDataError, match="TIMELINE_DATABASE_INVALID") as error:
            operation()
        assert isinstance(error.value.__cause__, sqlite3.DatabaseError)
        assert store.path.read_bytes() == previous


def test_conflict_rolls_back_all_prior_entries_in_batch(tmp_path):
    store = TimelineStore(tmp_path / "timeline.sqlite3")
    store.initialize()
    entry = _entry(TimelineKind.HUMAN, {"text": "已保存"})
    existing = store.append(entry)
    cursor = store.latest_cursor("sakura")
    with pytest.raises(TimelineDataError, match="TIMELINE_ENTRY_CONFLICT") as error:
        store.append_many([replace(entry, entry_id="pending"), entry])
    assert isinstance(error.value.__cause__, sqlite3.IntegrityError)
    assert store.read_all("sakura") == [existing]
    assert store.latest_cursor("sakura") == cursor


def test_import_preview_uses_committed_data_while_writer_is_active(tmp_path):
    from app.storage.timeline import timeline_record

    store = TimelineStore(tmp_path / "timeline.sqlite3")
    store.initialize()
    record = timeline_record(store.append(_entry(TimelineKind.HUMAN, {"text": "已提交"})))
    with sqlite3.connect(store.path) as writer:
        writer.execute("DELETE FROM timeline_entries")
        assert store.import_records("sakura", [record], preview=True)["identical"] == 1
    assert not store.read_all("sakura")


@pytest.mark.skipif(os.name != "nt", reason="Windows extended path contract")
def test_existing_connection_accepts_windows_extended_length_path(tmp_path: Path) -> None:
    ordinary = tmp_path / "timeline.sqlite3"
    extended = Path("\\\\?\\" + str(ordinary.resolve()))
    store = TimelineStore(extended)
    store.initialize()

    store.append(_entry(TimelineKind.HUMAN, {"text": "hello"}))

    assert store.read_all("sakura")[0].payload == {"text": "hello"}


def test_cursor_reads_are_character_scoped_and_paginated(tmp_path: Path) -> None:
    store = TimelineStore(tmp_path / "timeline.sqlite3")
    store.initialize()
    start = store.latest_cursor("sakura")
    store.append_many(
        [
            NewTimelineEntry(
                entry_id=f"entry-{index}",
                turn_id=f"turn-{index}",
                character_id="sakura",
                kind=TimelineKind.HUMAN,
                origin="chat",
                created_at=NOW,
                payload={"text": str(index)},
            )
            for index in range(4)
        ]
    )

    first, cursor, has_more = store.read_since("sakura", start, 2)
    second, final_cursor, has_more_after = store.read_since("sakura", cursor, 2)
    recent, recent_cursor = store.read_recent("sakura", 3)

    assert [entry.entry_id for entry in first] == ["entry-0", "entry-1"]
    assert has_more is True
    assert [entry.entry_id for entry in second] == ["entry-2", "entry-3"]
    assert has_more_after is False
    assert final_cursor == store.latest_cursor("sakura") == recent_cursor
    assert [entry.entry_id for entry in recent] == ["entry-1", "entry-2", "entry-3"]


@pytest.mark.parametrize("symbol", ["樱", "🌸", "\x01"])
def test_valid_multibyte_and_escaped_ids_round_trip_in_cursors(tmp_path, symbol):
    store = TimelineStore(tmp_path / "timeline.sqlite3")
    store.initialize()
    identity = symbol * MAX_ID_CHARS
    message = _entry(TimelineKind.HUMAN, {"text": "消息"}, character_id=identity)
    first = store.append(message)
    store.append(replace(message, entry_id=identity))
    latest = store.latest_cursor(identity)
    assert store.read_since(identity, latest, 1) == ([], latest, False)
    _, before, _, _ = store.read_history_page(identity, 1)
    assert store.read_history_page(identity, 1, before_cursor=before)[0] == [first]


def test_context_candidate_read_excludes_expired_observation_turns(
    tmp_path: Path,
) -> None:
    store = TimelineStore(tmp_path / "timeline.sqlite3")
    store.initialize()
    now = datetime.fromisoformat(NOW)
    stale_at = (now - timedelta(hours=3)).isoformat(timespec="seconds")
    recent_at = (now - timedelta(minutes=15)).astimezone(timezone.utc).isoformat(
        timespec="seconds"
    )
    entries = [
        NewTimelineEntry(
            entry_id="context-human",
            turn_id="context-chat",
            character_id="sakura",
            kind=TimelineKind.HUMAN,
            origin="chat",
            created_at=stale_at,
            payload={"text": "old but eligible chat"},
        ),
        NewTimelineEntry(
            entry_id="context-chat-reply",
            turn_id="context-chat",
            character_id="sakura",
            kind=TimelineKind.ASSISTANT,
            origin="chat",
            created_at=stale_at,
            payload={"segments": [_segment("chat reply")]},
        ),
        *[
            NewTimelineEntry(
                entry_id=f"stale-observation-{index}",
                turn_id=f"stale-turn-{index}",
                character_id="sakura",
                kind=TimelineKind.OBSERVATION,
                origin="scheduled_screen",
                created_at=stale_at,
                payload={
                    "text": f"画面摘要：stale {index}",
                    "visual": {
                        "imageCount": 1,
                        "capturedAt": stale_at,
                        "analysisStatus": "succeeded",
                    },
                },
            )
            for index in range(1_000)
        ],
        NewTimelineEntry(
            entry_id="recent-observation",
            turn_id="recent-turn",
            character_id="sakura",
            kind=TimelineKind.OBSERVATION,
            origin="scheduled_screen",
            created_at=recent_at,
            payload={
                "text": "画面摘要：recent",
                "visual": {
                    "imageCount": 1,
                    "capturedAt": recent_at,
                    "analysisStatus": "succeeded",
                },
            },
        ),
        NewTimelineEntry(
            entry_id="recent-observation-reply",
            turn_id="recent-turn",
            character_id="sakura",
            kind=TimelineKind.ASSISTANT,
            origin="proactive",
            created_at=recent_at,
            payload={"segments": [_segment("recent reply")]},
        ),
        NewTimelineEntry(
            entry_id="assistant-only-proactive",
            turn_id="assistant-only-turn",
            character_id="sakura",
            kind=TimelineKind.ASSISTANT,
            origin="proactive",
            created_at=recent_at,
            payload={"segments": [_segment("update reply")]},
        ),
    ]
    store.append_many(entries)

    candidates = store.read_context_candidates(
        "sakura",
        observation_since=now - timedelta(hours=2),
        proactive_since=now - timedelta(hours=1),
    )

    assert [entry.entry_id for entry in candidates] == [
        "context-human",
        "context-chat-reply",
        "recent-observation",
        "recent-observation-reply",
        "assistant-only-proactive",
    ]


def test_history_pages_walk_backwards_without_exposing_sequence_numbers(tmp_path: Path) -> None:
    store = TimelineStore(tmp_path / "timeline.sqlite3")
    store.initialize()
    store.append_many(
        [
            NewTimelineEntry(
                entry_id=f"entry-page-{index}",
                turn_id=f"turn-page-{index}",
                character_id="sakura",
                kind=TimelineKind.HUMAN,
                origin="chat",
                created_at=NOW,
                payload={"text": str(index)},
            )
            for index in range(7)
        ]
    )

    recent, cursor, after, total = store.read_history_page("sakura", 3)
    earlier, earlier_cursor, earlier_after, earlier_total = store.read_history_page(
        "sakura", 3, before_cursor=cursor
    )
    oldest, final_cursor, oldest_after, final_total = store.read_history_page(
        "sakura", 3, before_cursor=earlier_cursor
    )

    assert [entry.payload["text"] for entry in recent] == ["4", "5", "6"]
    assert [entry.payload["text"] for entry in earlier] == ["1", "2", "3"]
    assert [entry.payload["text"] for entry in oldest] == ["0"]
    assert cursor and not cursor.isdigit()
    assert earlier_cursor and not earlier_cursor.isdigit()
    assert after is None
    assert earlier_after is not None
    assert oldest_after is not None
    assert final_cursor is None
    assert (total, earlier_total, final_total) == (7, 7, 7)
    forward, _before, _after, _total = store.read_history_page("sakura", 3, after_cursor=oldest_after)
    assert [entry.payload["text"] for entry in forward] == ["1", "2", "3"]


@pytest.mark.parametrize("forward", [False, True])
def test_one_way_history_traversal_preserves_only_the_continuation_cursor(tmp_path, forward):
    store = TimelineStore(tmp_path / "timeline.sqlite3")
    store.initialize()
    entry = _entry(TimelineKind.HUMAN, {"text": "消息"})
    store.append_many([replace(entry, entry_id=str(index)) for index in range(5)])
    params = {"from_entry_id": "0"} if forward else {}
    seen = []
    while True:
        entries, before, after, total = store.read_history_page("sakura", 2, **params)
        assert total == 5
        assert store.read_history_page("sakura", 2, one_way=True, **params) == (
            entries, None if forward else before, after if forward else None, None,
        )
        seen.extend(entries if forward else reversed(entries))
        cursor = after if forward else before
        if not cursor:
            break
        params = {"after_cursor" if forward else "before_cursor": cursor}
    assert [entry.entry_id for entry in seen] == list("01234" if forward else "43210")


def test_unreadable_legacy_times_remain_reachable_across_pages_and_turns(tmp_path):
    store = TimelineStore(tmp_path / "timeline.sqlite3")
    store.initialize()
    question = _entry(TimelineKind.HUMAN, {"text": "问题"})
    store.append_many([
        replace(question, entry_id="oldest"),
        replace(question, entry_id="other", turn_id="turn-2"),
        _entry(TimelineKind.ASSISTANT, {"segments": [_segment("回答")]}),
        replace(question, entry_id="newest", turn_id="turn-3"),
    ])
    with sqlite3.connect(store.path) as connection:
        connection.execute("UPDATE timeline_entries SET created_at = 'bad' WHERE entry_id IN ('oldest', 'other')")

    latest, previous, _, _ = store.read_history_page("sakura", 2)
    assert [item.entry_id for item in latest] == ["entry-assistant", "newest"]
    older, previous, _, _ = store.read_history_page("sakura", 1, before_cursor=previous)
    assert [item.entry_id for item in older] == ["other"]
    first, previous, following, _ = store.read_history_page("sakura", 1, before_cursor=previous)
    assert previous is None and following is not None
    assert [item.entry_id for item in first] == ["oldest"]
    forward, _, _, _ = store.read_history_page("sakura", 2, after_cursor=following)
    assert [item.entry_id for item in forward] == ["other", "entry-assistant"]
    located, _, _, _ = store.read_history_page("sakura", 1, from_entry_id="oldest")
    assert located == first

    now = datetime.fromisoformat(NOW)
    options = dict(category="conversation", observation_since=now, proactive_since=now, limit=1)
    before = snapshot = None
    for expected in (["newest"], ["other"], ["oldest", "entry-assistant"]):
        page = store.read_turn_page("sakura", **options, before_cursor=before, snapshot_cursor=snapshot)
        assert [[item.entry_id for item in turn] for turn in page.turns] == [expected]
        before, snapshot = page.next_cursor, page.snapshot_cursor
    assert before is None


@pytest.mark.parametrize("direction", ["before_cursor", "after_cursor"])
def test_history_page_cursor_is_bound_to_character_and_database(tmp_path: Path, direction: str) -> None:
    first = TimelineStore(tmp_path / "first.sqlite3")
    second = TimelineStore(tmp_path / "second.sqlite3")
    first.initialize()
    second.initialize()
    first.append(_entry(TimelineKind.HUMAN, {"text": "hello"}))
    first.append(
        NewTimelineEntry(
            entry_id="entry-page-second",
            turn_id="turn-page-second",
            character_id="sakura",
            kind=TimelineKind.HUMAN,
            origin="chat",
            created_at=NOW,
            payload={"text": "second"},
        )
    )

    _entries, cursor, _after, _total = first.read_history_page("sakura", 1)
    assert cursor is not None
    with pytest.raises(TimelineDataError, match="TIMELINE_CURSOR_INVALID"):
        first.read_history_page("other", 1, **{direction: cursor})
    with pytest.raises(TimelineDataError, match="TIMELINE_CURSOR_INVALID"):
        second.read_history_page("sakura", 1, **{direction: cursor})


def test_cursor_is_invalid_for_another_character_or_database_lineage(tmp_path: Path) -> None:
    first = TimelineStore(tmp_path / "first.sqlite3")
    second = TimelineStore(tmp_path / "second.sqlite3")
    first.initialize()
    second.initialize()
    first.append(_entry(TimelineKind.HUMAN, {"text": "hello"}))
    cursor = first.latest_cursor("sakura")

    with pytest.raises(TimelineDataError, match="TIMELINE_CURSOR_INVALID"):
        first.read_since("other", cursor, 10)
    with pytest.raises(TimelineDataError, match="TIMELINE_CURSOR_INVALID"):
        second.read_since("sakura", cursor, 10)

    with sqlite3.connect(first.path) as connection:
        connection.execute("DELETE FROM timeline_entries")
    with pytest.raises(TimelineDataError, match="TIMELINE_CURSOR_INVALID"):
        first.read_since("sakura", cursor, 10)


def test_timeline_host_service_exposes_only_current_character_typed_entries(
    tmp_path: Path,
) -> None:
    store = TimelineStore(tmp_path / "timeline.sqlite3")
    store.initialize()
    store.append(_entry(TimelineKind.HUMAN, {"text": "hello"}))
    current = ["sakura"]
    service = _TimelineHostService(store, lambda: current[0])

    latest = service.call("latest_cursor", [])
    recent = service.call("read_recent", [{"limit": 10}])

    assert recent["cursor"] == latest["cursor"]
    assert recent["entries"] == [
        {
            "entryId": "entry-human",
            "turnId": "turn-1",
            "characterId": "sakura",
            "kind": "human",
            "origin": "chat",
            "createdAt": NOW,
            "payload": {"text": "hello"},
        }
    ]
    assert "seq" not in recent["entries"][0]
    assert service.call("get_entry", [{"entryId": "entry-human"}]) == {"entry": recent["entries"][0]}
    assert service.call("get_entry", [{"entryId": "missing"}]) == {"entry": None}

    current[0] = "other"
    assert service.call("get_entry", [{"entryId": "entry-human"}]) == {"entry": None}
    with pytest.raises(HostServiceError, match="TIMELINE_CURSOR_INVALID") as error:
        service.call("read_since", [{"cursor": latest["cursor"], "limit": 10}])
    assert error.value.code == "TIMELINE_CURSOR_INVALID"

    with pytest.raises(HostServiceError, match="TIMELINE_LIMIT_INVALID") as error:
        service.call("read_recent", [{"limit": 501}])
    assert error.value.code == "TIMELINE_LIMIT_INVALID"


@pytest.mark.parametrize("payload", [{}, {"entryId": ""}, {"entryId": 1},
    {"entryId": "x" * 129}, {"entryId": "entry-human", "characterId": "other"}])
def test_timeline_get_entry_rejects_invalid_requests(tmp_path, payload):
    service = _TimelineHostService(TimelineStore(tmp_path / "timeline.sqlite3"), lambda: "sakura")
    with pytest.raises(HostServiceError, match="TIMELINE_ARGUMENTS_INVALID"):
        service.call("get_entry", [payload])


def test_timeline_host_service_paginates_before_private_frame_limit(tmp_path: Path) -> None:
    store = TimelineStore(tmp_path / "timeline.sqlite3")
    store.initialize()
    start = store.latest_cursor("sakura")
    large_text = "x" * 60_000
    store.append_many(
        [
            NewTimelineEntry(
                entry_id=f"large-{index}",
                turn_id=f"turn-{index}",
                character_id="sakura",
                kind=TimelineKind.ASSISTANT,
                origin="chat",
                created_at=NOW,
                payload={
                    "segments": [
                        {
                            "text": large_text,
                            "translation": large_text,
                            "tone": "",
                            "portrait": "",
                            "suppressTts": False,
                        }
                    ]
                },
            )
            for index in range(9)
        ]
    )
    service = _TimelineHostService(store, lambda: "sakura")
    cursor = start
    seen: list[str] = []

    while True:
        page = service.call("read_since", [{"cursor": cursor, "limit": 500}])
        assert len(json.dumps(page, ensure_ascii=False).encode("utf-8")) < 1024 * 1024
        seen.extend(entry["entryId"] for entry in page["entries"])
        cursor = page["nextCursor"]
        if not page["hasMore"]:
            break

    assert seen == [f"large-{index}" for index in range(9)]


def test_extended_payloads_can_be_written_and_reimported_without_conflicts(tmp_path):
    from app.storage.timeline import timeline_record

    store = TimelineStore(tmp_path / "timeline.sqlite3")
    store.initialize()
    value = _entry(TimelineKind.ASSISTANT, {"future": "metadata", "segments": [
        {"text": str(i), "translation": "", "tone": "", "portrait": "", "suppressTts": False, "extra": i}
        for i in range(80)
    ]})
    record = timeline_record(store.append(value))
    assert store.import_records(value.character_id, [record], preview=True)["identical"] == 1
    segments = store.get_entry(value.character_id, value.entry_id).payload["segments"]
    assert len(segments) == 80 and "extra" not in segments[0]
