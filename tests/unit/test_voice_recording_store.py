from __future__ import annotations

import json
import os
import shutil
import wave
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Barrier

import pytest

from app.voice.recording_store import VoiceRecordingError, VoiceRecordingStore


def _wav(path: Path, marker: int = 1) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as handle:
        handle.setnchannels(1)
        handle.setsampwidth(2)
        handle.setframerate(16_000)
        handle.writeframes(bytes([marker % 255, 0]) * 160)
    return path


def _stamp(index: int) -> str:
    return (datetime(2026, 1, 1, tzinfo=timezone.utc) + timedelta(seconds=index)).isoformat()


def test_commit_is_atomic_and_lookup_and_playback_copy_are_controlled(tmp_path: Path) -> None:
    store = VoiceRecordingStore(tmp_path)
    record = store.commit(
        _wav(tmp_path / "source.wav"),
        character_id="sakura",
        history_entry_id="entry-0001",
        provider="gpt-sovits",
        recording_id="record-0001",
        created_at=_stamp(1),
        tone="happy",
        portrait="smile",
    )

    assert record.audio_path.read_bytes()[:4] == b"RIFF"
    metadata = json.loads((record.directory / "record.json").read_text(encoding="utf-8"))
    assert metadata["schemaVersion"] == 1
    assert metadata["historyEntryId"] == "entry-0001"
    assert metadata["favorite"] is False
    assert not list(record.directory.parent.glob(".staging-*"))
    assert store.latest_for_history("entry-0001") == record

    playback = store.create_playback_copy(
        record.recording_id,
        generation_id="generation-1",
        expires_at=_stamp(100),
    )
    assert playback.opaque_id not in str(record.audio_path)
    assert playback.path.parent.name == "generation-1"
    assert playback.path.read_bytes() == record.audio_path.read_bytes()
    store.cleanup_generation("generation-1")
    assert not playback.path.exists()
    assert record.audio_path.exists()


def test_pruning_is_per_character_and_favorites_are_exempt(tmp_path: Path) -> None:
    store = VoiceRecordingStore(tmp_path, non_favorite_limit=2)
    first = store.commit(
        _wav(tmp_path / "one.wav", 1),
        character_id="sakura",
        history_entry_id="entry-0001",
        provider="gpt-sovits",
        recording_id="record-0001",
        created_at=_stamp(1),
    )
    store.set_favorite(first.recording_id, True)
    for index in range(2, 5):
        store.commit(
            _wav(tmp_path / f"{index}.wav", index),
            character_id="sakura",
            history_entry_id=f"entry-{index:04d}",
            provider="gpt-sovits",
            recording_id=f"record-{index:04d}",
            created_at=_stamp(index),
        )
    other = store.commit(
        _wav(tmp_path / "other.wav", 9),
        character_id="other",
        history_entry_id="entry-other",
        provider="gpt-sovits",
        recording_id="record-other",
        created_at=_stamp(1),
    )

    assert store.get("record-0001").favorite is True  # type: ignore[union-attr]
    assert store.get("record-0002") is None
    assert store.get("record-0003") is not None
    assert store.get("record-0004") is not None
    assert store.get(other.recording_id) is not None


def test_parallel_commits_to_a_full_cache_retain_both_new_segments(tmp_path: Path) -> None:
    store = VoiceRecordingStore(tmp_path, non_favorite_limit=2)
    source = _wav(tmp_path / "parallel.wav")
    start = Barrier(2)

    def save(index):
        return store.commit(source, character_id="sakura", history_entry_id="reply", provider="test",
                            segment_index=index, created_at=_stamp(index))

    def simultaneous(index):
        start.wait()
        return save(index)

    save(0)
    save(1)
    with ThreadPoolExecutor(max_workers=2) as workers:
        for first in (2, 4, 6):
            latest = set(workers.map(simultaneous, (first, first + 1)))
            assert set(store.scan_and_prune()) == latest
            assert all(record.audio_path.is_file() for record in latest)
    assert not store.diagnostics


def test_duplicate_recording_never_replaces_existing_audio_or_leaves_staging(tmp_path: Path) -> None:
    store = VoiceRecordingStore(tmp_path)
    params = dict(character_id="sakura", provider="test", recording_id="record-0001")
    original = store.commit(_wav(tmp_path / "one.wav", 1), history_entry_id="one", **params)
    with pytest.raises(VoiceRecordingError, match="already exists"):
        store.commit(_wav(tmp_path / "two.wav", 2), history_entry_id="two", **params)
    assert store.get(original.recording_id) == original
    assert original.audio_path.read_bytes() == (tmp_path / "one.wav").read_bytes()
    assert not list(original.directory.parent.glob(".staging-*"))


def test_changing_cache_during_copy_never_prunes_the_new_directory(tmp_path, monkeypatch):
    store = VoiceRecordingStore(tmp_path)
    source = _wav(tmp_path / "source.wav")
    first, second = tmp_path / "first", tmp_path / "second"

    def save(index):
        return store.commit(source, character_id="sakura", history_entry_id=str(index), provider="test",
                            created_at=_stamp(index))

    store.apply_cache_settings(second, None)
    untouched = [save(0), save(1)]
    store.apply_cache_settings(first, 2 * source.stat().st_size)
    old, recent = save(2), save(3)
    copy = shutil.copyfileobj

    def switch_during_copy(reader, writer):
        copy(reader, writer)
        store.apply_cache_settings(second, source.stat().st_size)

    monkeypatch.setattr("shutil.copyfileobj", switch_during_copy)
    new = save(4)
    assert new.directory.parent == first / "sakura"
    assert new.audio_path.exists() and recent.audio_path.exists() and not old.directory.exists()
    assert all(record.audio_path.exists() for record in untouched)
    assert store.for_segment("sakura", "0", 0) == untouched[0]


def test_characters_sharing_a_directory_have_independent_cache_and_retention(tmp_path: Path) -> None:
    store = VoiceRecordingStore(tmp_path, non_favorite_limit=1)
    first, second = "CON", "_CON"
    assert store.recordings_for(first) == store.recordings_for(second)
    audio = _wav(tmp_path / "shared.wav")
    one = store.commit(audio, character_id=first, history_entry_id="one", provider="test", created_at=_stamp(1))
    assert not store.has_room(first)
    assert store.has_room(second)
    two = store.commit(audio, character_id=second, history_entry_id="two", provider="test", created_at=_stamp(2))
    assert store.for_segment(first, "one", 0) == one
    assert store.for_segment(second, "one", 0) is None
    assert store.cache_snapshot(second).recorded_segments == {("two", 0)}
    three = store.commit(audio, character_id=first, history_entry_id="three", provider="test", created_at=_stamp(3))
    assert not one.directory.exists()
    assert two.audio_path.exists() and three.audio_path.exists()
    assert not store.diagnostics


def test_rescan_applies_byte_budget_per_logical_character_in_existing_directory(tmp_path: Path) -> None:
    store = VoiceRecordingStore(tmp_path)
    audio = _wav(tmp_path / "shared.wav")
    records = [
        store.commit(audio, character_id=owner, history_entry_id=str(index), provider="test", created_at=_stamp(index))
        for index, owner in enumerate(("CON", "_CON", "CON", "_CON"))
    ]
    reopened = VoiceRecordingStore(tmp_path)
    size = records[0].byte_length
    reopened.apply_cache_settings(None, 2 * size)
    assert reopened.has_room("CON") and reopened.has_room("_CON")
    reopened.apply_cache_settings(None, size)
    assert reopened.prune_character("CON") == (records[0].recording_id,)
    assert records[1].audio_path.exists()
    assert set(reopened.scan_and_prune()) == set(records[2:])
    assert not records[1].directory.exists()
    assert not reopened.diagnostics


def test_corrupt_and_future_records_are_isolated_and_not_counted(tmp_path: Path) -> None:
    store = VoiceRecordingStore(tmp_path, non_favorite_limit=1)
    healthy = store.commit(
        _wav(tmp_path / "healthy.wav"),
        character_id="sakura",
        history_entry_id="entry-good",
        provider="gpt-sovits",
        recording_id="record-good",
        created_at=_stamp(1),
    )
    corrupt_dir = healthy.directory.parent / "record-bad0"
    corrupt_dir.mkdir()
    _wav(corrupt_dir / "audio.wav")
    (corrupt_dir / "record.json").write_text('{"schemaVersion":99}', encoding="utf-8")
    staging = healthy.directory.parent / ".staging-active-record"
    staging.mkdir()

    scanned = store.scan_and_prune()

    assert [record.recording_id for record in scanned] == ["record-good"]
    assert corrupt_dir.exists()
    assert staging.exists()
    assert any(item.recording_id == "record-bad0" for item in store.diagnostics)


def test_repeated_scans_report_damage_once_and_sink_failure_does_not_break_commit(tmp_path, caplog):
    reports = []

    def unavailable(item):
        reports.append(item)
        raise OSError("diagnostic sink offline token=private-token")

    store = VoiceRecordingStore(tmp_path, diagnostic_sink=unavailable)
    audio = _wav(tmp_path / "source.wav")
    bad = store.commit(audio, character_id="sakura", history_entry_id="bad", provider="test")
    bad.audio_path.write_bytes(b"invalid audio")
    healthy = store.commit(audio, character_id="sakura", history_entry_id="good", provider="test")
    with ThreadPoolExecutor(max_workers=2) as workers:
        assert all(workers.map(store.has_room, ["sakura"] * 20))
    assert store.for_segment("sakura", "good", 0) == healthy
    assert len(store.diagnostics) == len(reports) == 1
    assert reports[0].recording_id == bad.recording_id and reports[0].reason
    assert "diagnostic sink offline" in caplog.text and "private-token" not in caplog.text

    (bad.directory / "record.json").write_text('{"schemaVersion": 99}', encoding="utf-8")
    assert store.scan_and_prune() == (healthy,)
    assert len(reports) == 2 and store.diagnostics == (reports[1],)
    assert reports[0].reason != reports[1].reason


def test_invalid_wav_is_rejected_without_recording(tmp_path: Path) -> None:
    source = tmp_path / "bad.wav"
    source.write_bytes(b"not-wave")
    store = VoiceRecordingStore(tmp_path)

    try:
        store.commit(
            source,
            character_id="sakura",
            history_entry_id="entry-bad0",
            provider="gpt-sovits",
        )
    except Exception as error:
        assert getattr(error, "code", None) == "AUDIO_RECORDING_INVALID"
    else:
        raise AssertionError("invalid WAV was accepted")
    assert not store.paths.voice_recordings_for("sakura").exists()


def test_trailing_dot_character_commits_through_windows_verbatim_root(tmp_path: Path) -> None:
    app_root = tmp_path
    if os.name == "nt":
        app_root = Path("\\\\?\\" + str(tmp_path.resolve()))
    store = VoiceRecordingStore(app_root)

    record = store.commit(
        _wav(tmp_path / "navi.wav"),
        character_id="N.A.V.I.",
        history_entry_id="entry-navi-0001",
        provider="genie-tts",
        recording_id="record-navi-0001",
        created_at=_stamp(1),
    )

    assert not record.directory.parent.name.endswith((".", " "))
    assert record.character_id == "N.A.V.I."
    assert store.latest_for_history("entry-navi-0001") == record
    playback = store.create_playback_copy(
        record.recording_id,
        generation_id="generation-navi",
        expires_at=_stamp(100),
    )
    assert playback.path.read_bytes() == record.audio_path.read_bytes()


def test_legacy_digest_is_ignored_and_invalid_audio_is_isolated(tmp_path: Path) -> None:
    store = VoiceRecordingStore(tmp_path)
    record = store.commit(
        _wav(tmp_path / "legacy.wav"), character_id="sakura",
        history_entry_id="entry-legacy", provider="genie-tts",
    )
    metadata_path = record.directory / "record.json"
    metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
    metadata["sha256"] = "obsolete-and-not-recomputed"
    metadata_path.write_text(json.dumps(metadata), encoding="utf-8")
    assert store.get(record.recording_id) == record
    assert store.scan_and_prune() == (record,)
    assert store.set_favorite(record.recording_id, True).favorite
    # Equal byte length cannot make an invalid WAV healthy.
    record.audio_path.write_bytes(b"x" * record.byte_length)
    assert store.get(record.recording_id) is None
    assert store.scan_and_prune() == ()
    assert record.directory.exists()


def test_size_cap_drops_the_oldest_non_favorite_and_keeps_the_new_line(tmp_path: Path) -> None:
    custom = tmp_path / "custom-cache"
    store = VoiceRecordingStore(tmp_path, non_favorite_limit=100)
    store.apply_cache_settings(custom, 1024 * 1024 * 1024)
    favorite = store.commit(
        _wav(tmp_path / "fav.wav", 1),
        character_id="sakura",
        history_entry_id="entry-line",
        segment_index=0,
        provider="gpt-sovits",
        recording_id="record-0001",
        created_at=_stamp(1),
    )
    store.set_favorite(favorite.recording_id, True)
    older = store.commit(
        _wav(tmp_path / "old.wav", 2),
        character_id="sakura",
        history_entry_id="entry-line",
        segment_index=1,
        provider="gpt-sovits",
        recording_id="record-0002",
        created_at=_stamp(2),
    )
    store.apply_cache_settings(custom, favorite.byte_length + older.byte_length)
    newest = store.commit(
        _wav(tmp_path / "new.wav", 3),
        character_id="sakura",
        history_entry_id="entry-line",
        segment_index=2,
        provider="gpt-sovits",
        recording_id="record-0003",
        created_at=_stamp(3),
    )

    assert favorite.audio_path.exists()
    assert not older.directory.exists()
    assert newest.audio_path.exists()
    assert newest.directory.parent == custom / "sakura"
    found = store.for_segment("sakura", "entry-line", 2)
    assert found is not None and found.recording_id == "record-0003"
    assert store.for_segment("sakura", "entry-line", 1) is None
    assert store.has_room("sakura", headroom=0)
    assert not store.has_room("sakura", headroom=1)


def test_truncated_wav_is_rejected_at_commit(tmp_path: Path) -> None:
    source = _wav(tmp_path / "truncated.wav")
    source.write_bytes(source.read_bytes()[:-2])
    store = VoiceRecordingStore(tmp_path)
    try:
        store.commit(source, character_id="sakura", history_entry_id="truncated", provider="genie-tts")
    except Exception as error:
        assert getattr(error, "code", None) == "AUDIO_RECORDING_INVALID"
    else:
        raise AssertionError("truncated WAV was accepted")
