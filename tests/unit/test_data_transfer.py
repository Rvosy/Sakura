import sqlite3
from contextlib import closing
from datetime import datetime, timezone
from pathlib import PureWindowsPath
from urllib.parse import unquote, urlsplit

import pytest

from app.core_host.history import HistoryBoundary
from app.plugin_sdk.sakura_data_transfer import read_archive, sqlite_file_uri, write_archive
from app.storage.paths import StoragePaths
from app.storage.timeline import NewTimelineEntry, TimelineDataError, TimelineKind, TimelineStore, timeline_record


def entry(identity, date, *, turn=None, kind=TimelineKind.HUMAN):
    payload = {"text": "你好\n第二行：不是另一条消息"}
    if kind == TimelineKind.ASSISTANT:
        payload = {"segments": [{"text": "こんにちは", "translation": "你好", "tone": "中性",
                                  "portrait": "neutral", "suppressTts": False}]}
    return NewTimelineEntry(identity, turn or identity, "sakura", kind, "chat", date, payload)


def history(root):
    store = TimelineStore(StoragePaths(root).timeline_database())
    store.initialize()
    boundary = HistoryBoundary("gen", root,
        character_provider=lambda: "sakura")
    return store, boundary


@pytest.mark.parametrize("base,expected", [
    (r"\\server\share", "//server/share"),
    (r"\\?\UNC\server\share", "//server/share"),
    (r"\\?\C:\Sakura", "/C:/Sakura"),
    (r"C:\Sakura", "/C:/Sakura"),
])
def test_windows_sqlite_uri_keeps_share_in_path_and_escapes_filename(base, expected):
    name = "聊天 #1%23.sqlite3"
    uri = urlsplit(sqlite_file_uri(PureWindowsPath(base) / name, mode="rw"))
    assert uri.scheme == "file" and not uri.netloc and not uri.fragment
    assert unquote(uri.path) == f"{expected}/{name}"
    assert uri.query == "mode=rw"


def test_special_characters_reach_the_same_database_in_read_only_mode(tmp_path):
    store, _ = history(tmp_path / "聊天 #1%23")
    store.append(entry("original", "2026-10-20T08:00:00+08:00"))
    with closing(sqlite3.connect(sqlite_file_uri(store.path.resolve(), mode="ro"), uri=True)) as reader:
        assert reader.execute("SELECT entry_id FROM timeline_entries").fetchall() == [("original",)]
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            reader.execute("CREATE TABLE additional (id INTEGER)")


def test_history_date_range_covers_all_records_of_current_character(tmp_path):
    store, boundary = history(tmp_path)
    request = {"action": "range", "expectedCharacterId": "sakura", "expectedGenerationId": "gen"}
    assert boundary._transfer(request) == {"startDate": None, "endDate": None}
    store.append(entry("earliest", "2024-02-29T23:00:00-05:00"))
    store.append_many([entry(f"recent-{i}", "2026-10-20T08:00:00+08:00") for i in range(55)])
    store.append(NewTimelineEntry("other", "other", "other", TimelineKind.HUMAN, "chat",
                                 "2020-01-01T00:00:00+00:00", {"text": "其他角色"}))
    assert boundary._transfer(request) == {"startDate": "2024-02-29", "endDate": "2026-10-20"}


def test_export_filters_inclusive_original_dates_across_timezones(tmp_path):
    store, exporter = history(tmp_path)
    store.append_many([
        entry("before", "2024-02-28T23:59:59-12:00"),
        entry("start", "2024-02-29T00:00:00+14:00"),
        entry("end", "2024-03-01T23:59:59-12:00"),
        entry("after", "2024-03-02T00:00:00+14:00"),
    ])
    file = tmp_path / "range.json"
    result = exporter._transfer({
        "action": "export", "format": "json", "path": str(file), "expectedCharacterId": "sakura",
        "expectedGenerationId": "gen", "startDate": "2024-02-29", "endDate": "2024-03-01",
    })
    assert result["exported"] == 2
    archive = read_archive(file, kind="history", provider="sakura.timeline", character_id="sakura")
    assert [item["entry_id"] for item in archive["records"]] == ["start", "end"]


def test_history_roundtrip_merge_and_text(tmp_path):
    source, exporter = history(tmp_path / "source")
    original = entry("old", "2024-01-02T10:00:00+08:00")
    reply = entry("reply", "2024-01-02T10:00:01+08:00", turn="old", kind=TimelineKind.ASSISTANT)
    source.append_many([original, reply])
    file = tmp_path / "chat.json"
    request = {"expectedCharacterId": "sakura", "expectedGenerationId": "gen", "path": str(file), "format": "json", "action": "export"}
    assert exporter._transfer(request)["exported"] == 2
    target, importer = history(tmp_path / "target")
    target.append(entry("recent", "2026-01-01T00:00:00+00:00"))
    before = target.latest_cursor("sakura")
    assert importer._transfer({**request, "action": "preview"})["added"] == 2
    assert len(target.read_all("sakura")) == 1
    assert importer._transfer({**request, "action": "import"})["added"] == 2
    assert importer._transfer({**request, "action": "import"})["identical"] == 2
    assert timeline_record(target.get_entry("sakura", "reply")) == timeline_record(source.get_entry("sakura", "reply"))
    page, cursor, _after, total = target.read_history_page("sakura", 1)
    assert [item.entry_id for item in page] == ["recent"]
    page, cursor, _after, total = target.read_history_page("sakura", 1, before_cursor=cursor)
    assert [item.entry_id for item in page] == ["reply"]
    page, cursor, _after, total = target.read_history_page("sakura", 1, before_cursor=cursor)
    assert [item.entry_id for item in page] == ["old"]
    assert cursor is None and total == 3
    page = target.read_turn_page("sakura", category="conversation", limit=1,
        observation_since=datetime.now(timezone.utc), proactive_since=datetime.now(timezone.utc))
    assert page.turns[0][0].entry_id == "recent"
    earlier = target.read_turn_page("sakura", category="conversation", limit=1,
        observation_since=datetime.now(timezone.utc), proactive_since=datetime.now(timezone.utc),
        before_cursor=page.next_cursor, snapshot_cursor=page.snapshot_cursor)
    assert [item.entry_id for item in earlier.turns[0]] == ["old", "reply"]
    changes, _, _ = target.read_since("sakura", before, 50)
    assert [item.entry_id for item in changes] == ["old", "reply"]
    assert all(item.payload["imported"] for item in changes)
    txt = tmp_path / "chat.txt"
    exporter._transfer({**request, "path": str(txt), "format": "txt"})
    text = txt.read_text(encoding="utf-8")
    assert original.payload["text"] in text and "こんにちは" in text and "译文：你好" in text


def test_history_text_export_includes_activity_details_once(tmp_path):
    store, exporter = history(tmp_path)
    details = "已完成资料检索\n找到三篇相关资料"
    store.append(NewTimelineEntry(
        "activity", "activity", "sakura", TimelineKind.SYSTEM, "host", "2026-10-20T08:00:00+08:00",
        {"text": "资料检索完成", "eventType": "activity", "activity": {
            "sourcePluginId": "sakura.web", "recordId": "search-1", "details": details, "actionLabel": "查看结果"}},
    ))
    file = tmp_path / "history.txt"
    exporter._transfer({"action": "export", "path": str(file), "format": "txt",
                        "expectedCharacterId": "sakura", "expectedGenerationId": "gen"})
    text = file.read_text(encoding="utf-8")
    assert "资料检索完成" in text
    assert text.count(details) == 1


def test_history_invalid_batch_keeps_existing_and_conflicts_keep_local(tmp_path):
    store, _ = history(tmp_path)
    store.append(entry("existing", "2026-01-01T00:00:00Z"))
    original = [timeline_record(item) for item in store.read_all("sakura")]
    changed = {**original[0], "payload": {"text": "修改过的外部记录"}}
    assert store.import_records("sakura", [changed], preview=False)["conflicts"] == 1
    invalid = {**changed, "entry_id": "bad", "created_at": "not a date"}
    with pytest.raises(ValueError):
        store.import_records("sakura", [timeline_record(entry("new", "2025-01-01T00:00:00Z")), invalid], preview=False)
    assert [timeline_record(item) for item in store.read_all("sakura")] == original


def test_preview_and_import_resolve_only_new_records_against_turn_owners(tmp_path):
    store, _ = history(tmp_path)
    date = "2026-01-01T00:00:00Z"
    store.append(NewTimelineEntry("other", "private", "navi", TimelineKind.HUMAN, "chat", date, {"text": "私有"}))
    first = timeline_record(entry("first", date))
    duplicate = {**first, "turn_id": "private"}
    records = [first, first, duplicate, timeline_record(entry("other", date))]
    expected = {"added": 1, "identical": 1, "conflicts": 2}
    assert store.import_records("sakura", records, preview=True) == expected
    assert store.read_all("sakura") == []
    assert store.import_records("sakura", records, preview=False) == expected
    assert [timeline_record(item) for item in store.read_all("sakura")] == [first]
    assert store.get_entry("navi", "other").payload["text"] == "私有"
    for preview in (True, False):
        with pytest.raises(TimelineDataError, match="TIMELINE_TURN_CHARACTER_MISMATCH"):
            store.import_records("sakura", [timeline_record(entry("new", date)),
                                            timeline_record(entry("another", date, turn="private"))], preview=preview)
    assert store.get_entry("sakura", "new") is None


def test_copied_chat_ids_survive_retries(tmp_path):
    ids = tmp_path / "identities.sqlite3"
    archive = tmp_path / "chat.json"
    write_archive(archive, kind="history", provider="sakura.timeline", character_id="a",
                  records=[timeline_record(entry("entry-a", "2025-01-01T00:00:00Z", turn="turn-a"))])
    copied = read_archive(archive, kind="history", provider="sakura.timeline", character_id="b", identity_path=ids)
    record = copied["records"][0]
    assert record["entry_id"] != "entry-a" and record["turn_id"] != "turn-a"
    assert copied == read_archive(archive, kind="history", provider="sakura.timeline", character_id="b", identity_path=ids)
    original = read_archive(archive, kind="history", provider="sakura.timeline", character_id="a")
    assert original["records"][0]["entry_id"] == "entry-a"


def test_cross_character_preview_does_not_persist_new_ids_or_take_a_write_lock(tmp_path):
    store, importer = history(tmp_path)
    archive = tmp_path / "other.json"
    ids = tmp_path / "data" / "import-identities.sqlite3"
    request = {"expectedCharacterId": "sakura", "expectedGenerationId": "gen", "path": str(archive)}
    question = timeline_record(entry("question", "2026-01-01T10:00:00Z", turn="pair"))
    reply = timeline_record(entry("reply", "2026-01-01T10:00:01Z", turn="pair", kind=TimelineKind.ASSISTANT))

    def save(records):
        write_archive(archive, kind="history", provider="sakura.timeline", character_id="other", records=records)

    save([question, question])
    preview = importer._transfer({**request, "action": "preview"})
    assert preview == {"sourceCharacterId": "other", "added": 1, "identical": 1, "conflicts": 0}
    assert not ids.exists() and not store.read_all("sakura")
    assert importer._transfer({**request, "action": "import"}) == preview
    previous = ids.read_bytes()
    save([question, reply])
    with sqlite3.connect(ids) as writer:
        writer.execute("BEGIN IMMEDIATE")
        assert importer._transfer({**request, "action": "preview"}) == preview
    assert ids.read_bytes() == previous
    assert len(store.read_all("sakura")) == 1
    assert importer._transfer({**request, "action": "import"}) == preview
    first, second = store.read_all("sakura")
    assert first.turn_id == second.turn_id != "pair"
    assert importer._transfer({**request, "action": "preview"})["identical"] == 2


@pytest.mark.parametrize("bad_key", ["entry_id", "turn_id"])
def test_cross_character_copy_does_not_replace_missing_ids_with_new_ones(tmp_path, bad_key):
    archive = tmp_path / "other.json"
    record = timeline_record(entry("question", "2026-01-01T10:00:00Z", turn="pair"))
    record[bad_key] = None
    write_archive(archive, kind="history", provider="sakura.timeline", character_id="other", records=[record])
    ids = tmp_path / "data/import-identities.sqlite3"
    with pytest.raises(ValueError, match="ID"):
        read_archive(archive, kind="history", provider="sakura.timeline", character_id="sakura", identity_path=ids)
    assert not ids.exists()


def test_import_missing_turn_start_preserves_old_snapshot_and_restores_turn_order(tmp_path):
    store, _ = history(tmp_path)
    store.append(entry("reply", "2026-01-01T10:00:01Z", turn="turn", kind=TimelineKind.ASSISTANT))
    store.append(entry("other", "2026-01-02T10:00:00Z"))
    cutoff = datetime.now(timezone.utc)
    snapshot = store.read_turn_page("sakura", category="conversation", limit=1,
                                   observation_since=cutoff, proactive_since=cutoff)
    store.import_records("sakura", [timeline_record(entry("question", "2026-01-01T10:00:00Z", turn="turn"))], preview=False)
    old = store.read_turn_page("sakura", category="conversation", limit=10, observation_since=cutoff,
                              proactive_since=cutoff, snapshot_cursor=snapshot.snapshot_cursor)
    assert [[item.entry_id for item in turn] for turn in old.turns] == [["other"]]
    current = store.read_turn_page("sakura", category="conversation", limit=10,
                                  observation_since=cutoff, proactive_since=cutoff)
    assert [[item.entry_id for item in turn] for turn in current.turns] == [["other"], ["question", "reply"]]
