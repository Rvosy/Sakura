from __future__ import annotations

import base64
import json
import logging
import math
import re
import secrets
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from enum import StrEnum
from pathlib import Path, PurePosixPath, PureWindowsPath
from typing import Any, Iterable, Iterator, Mapping, Sequence


MAX_ID_CHARS = 128
MAX_ORIGIN_CHARS = 64
MAX_TEXT_CHARS = 64 * 1024
MAX_PAYLOAD_BYTES = 256 * 1024
MAX_TIMELINE_READ = 500
_CURSOR_VERSION = 2
_MAX_CURSOR_CHARS = 512

ALLOWED_ORIGINS = {
    "chat",
    "manual_screen",
    "scheduled_screen",
    "proactive",
    "host",
}


class TimelineDataError(ValueError):
    pass


class TimelineKind(StrEnum):
    HUMAN = "human"
    ASSISTANT = "assistant"
    OBSERVATION = "observation"
    SYSTEM = "system"


@dataclass(frozen=True)
class TimelineEntry:
    seq: int
    entry_id: str
    turn_id: str
    character_id: str
    kind: TimelineKind
    origin: str
    created_at: str
    payload: dict[str, Any]


@dataclass(frozen=True)
class NewTimelineEntry:
    entry_id: str
    turn_id: str
    character_id: str
    kind: TimelineKind
    origin: str
    created_at: str
    payload: Mapping[str, Any]


def timeline_record(entry: TimelineEntry) -> dict:
    return {
        "entry_id": entry.entry_id, "turn_id": entry.turn_id,
        "kind": entry.kind.value, "origin": entry.origin, "created_at": entry.created_at,
        "payload": {key: value for key, value in entry.payload.items() if key != "imported"},
    }


@dataclass(frozen=True)
class TimelineTurnPage:
    """Newest turns first; entries inside each turn retain their original order."""

    turns: tuple[tuple[TimelineEntry, ...], ...]
    next_cursor: str | None
    snapshot_cursor: str
    min_chat_bytes: int | None = None


class TimelineStore:
    """Small Host-owned store for committed interaction facts."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)

    def initialize(self) -> None:
        """Create a fresh Runtime v2 Timeline or validate the existing one."""

        existing = self.path.exists()
        if not existing:
            self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            with (self._connect_existing() if existing else self._connect()) as connection:
                connection.execute("BEGIN IMMEDIATE")
                if existing:
                    _assert_activated_connection(connection)
                else:
                    _create_schema(connection)
                    if int(connection.execute("PRAGMA application_id").fetchone()[0]) == 0:
                        connection.execute(
                            f"PRAGMA application_id = {secrets.randbelow(0x7FFFFFFE) + 1}"
                        )
                    connection.execute("PRAGMA user_version = 1")
                # 轮次归属检查只有 turn_id，按角色读整轮时两个字段都已知。
                connection.execute("DROP INDEX IF EXISTS timeline_character_turn_seq")
                connection.execute("CREATE INDEX IF NOT EXISTS timeline_turn_character_seq "
                                   "ON timeline_entries(turn_id, character_id, seq)")
                connection.execute("CREATE INDEX IF NOT EXISTS timeline_character_time "
                                   "ON timeline_entries(character_id, julianday(created_at), seq)")
                connection.execute(f"""CREATE INDEX IF NOT EXISTS timeline_human_size
                    ON timeline_entries(character_id, {_HUMAN_SIZE}, seq)
                    WHERE kind = 'human'""")
        except sqlite3.DatabaseError as exc:
            raise TimelineDataError("TIMELINE_DATABASE_INVALID") from exc

    def usage_summary(self, start: str | None, end: str, *, hourly: bool = False) -> dict:
        """按用户发起的轮次计数，回复分段和工具调用不增加对话轮数。"""
        if not self.path.exists():
            return {"turns": 0, "messages": 0, "characters": 0, "daily": [], **({"hourly": []} if hourly else {})}
        bucket = "strftime('%Y-%m-%dT%H:00:00', first_at, 'localtime')" if hourly else "date(first_at, 'localtime')"
        with self._connect_existing() as connection:
            rows = connection.execute(f"""
                SELECT {bucket}, character_id, COUNT(*), SUM(messages)
                FROM (
                    SELECT character_id, turn_id, MIN(julianday(created_at)) AS first_at, COUNT(*) AS messages
                    FROM timeline_entries WHERE kind='human'
                    AND julianday(created_at) >= julianday(?) AND julianday(created_at) <= julianday(?)
                    GROUP BY character_id, turn_id
                ) GROUP BY {bucket}, character_id ORDER BY first_at
            """, (start or "1970-01-01", end)).fetchall()
        daily = {}
        hours = {}
        for time, _, turns, _ in rows:
            day = time[:10]
            daily[day] = daily.get(day, 0) + turns
            if hourly:
                hours[time] = hours.get(time, 0) + turns
        return {"turns": sum(row[2] for row in rows), "messages": sum(row[3] for row in rows),
                "characters": len({row[1] for row in rows}),
                "daily": [{"day": day, "turns": count} for day, count in sorted(daily.items())],
                **({"hourly": [{"hour": hour, "turns": count} for hour, count in sorted(hours.items())]} if hourly else {})}

    def append(self, entry: NewTimelineEntry) -> TimelineEntry:
        return self.append_many([entry])[0]

    def import_records(self, character_id: str, records: list[dict], *, preview: bool) -> dict:
        from app.plugin_sdk.sakura_data_transfer import plan_merge

        entries = {}
        for record in records:
            entry = NewTimelineEntry(character_id=character_id, **{
                **record, "kind": TimelineKind(record["kind"]),
            })
            _validated_row(entry)
            entries.setdefault(entry.entry_id, entry)
        with self._connect_existing() as connection:
            connection.execute("BEGIN" if preview else "BEGIN IMMEDIATE")
            _assert_activated_connection(connection)
            # entry_id 全库唯一。只比对文件中出现的记录，不读取其他角色的正文。
            existing = []
            for row in connection.execute(
                """SELECT seq, entry_id, turn_id, character_id, kind, origin, created_at,
                          CASE WHEN character_id = ? THEN payload_json END
                   FROM timeline_entries WHERE entry_id IN (SELECT value FROM json_each(?))""",
                (character_id, json.dumps(list(entries), ensure_ascii=False)),
            ):
                entry = _entry_from_row(row, archive=True) if row[3] == character_id else None
                existing.append(timeline_record(entry) if entry is not None else {"entry_id": row[1]})
            additions, counts = plan_merge(records, existing, key="entry_id")
            pending = [entries[item["entry_id"]] for item in additions]
            _assert_turn_ownership(connection, pending)
            if not preview:
                for item in additions:
                    connection.execute(
                        "INSERT INTO timeline_entries (entry_id, turn_id, character_id, kind, origin, created_at, payload_json) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (item["entry_id"], item["turn_id"], character_id, item["kind"], item["origin"],
                         item["created_at"], json.dumps({**item["payload"], "imported": True}, ensure_ascii=False)),
                    )
            return counts

    def append_many(self, entries: Sequence[NewTimelineEntry]) -> list[TimelineEntry]:
        if not entries:
            return []
        encoded = [_validated_row(entry) for entry in entries]
        if not self.path.is_file():
            raise TimelineDataError("TIMELINE_NOT_ACTIVATED")
        try:
            with self._connect_existing() as connection:
                # 先取得写事务，防止另一角色在归属检查与插入之间占用同一轮次。
                connection.execute("BEGIN IMMEDIATE")
                _assert_activated_connection(connection)
                _assert_turn_ownership(connection, entries)
                rows: list[TimelineEntry] = []
                for entry, payload_json in encoded:
                    cursor = connection.execute(
                        """
                        INSERT INTO timeline_entries (
                            entry_id, turn_id, character_id, kind, origin,
                            created_at, payload_json
                        ) VALUES (?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            entry.entry_id,
                            entry.turn_id,
                            entry.character_id,
                            entry.kind.value,
                            entry.origin,
                            entry.created_at,
                            payload_json,
                        ),
                    )
                    rows.append(
                        TimelineEntry(
                            seq=int(cursor.lastrowid),
                            entry_id=entry.entry_id,
                            turn_id=entry.turn_id,
                            character_id=entry.character_id,
                            kind=entry.kind,
                            origin=entry.origin,
                            created_at=entry.created_at,
                            payload=dict(entry.payload),
                        )
                    )
                return rows
        except sqlite3.IntegrityError as exc:
            raise TimelineDataError("TIMELINE_ENTRY_CONFLICT") from exc
        except sqlite3.DatabaseError as exc:
            raise TimelineDataError("TIMELINE_DATABASE_INVALID") from exc

    def get_entry(self, character_id: str, entry_id: str) -> TimelineEntry | None:
        """Read one committed entry within its character boundary."""
        _bounded_text("character_id", character_id, MAX_ID_CHARS)
        _bounded_text("entry_id", entry_id, MAX_ID_CHARS)
        if not self.path.is_file():
            raise TimelineDataError("TIMELINE_NOT_ACTIVATED")
        try:
            with self._connect_existing() as connection:
                _assert_activated_connection(connection)
                row = connection.execute(
                    """SELECT seq, entry_id, turn_id, character_id, kind, origin,
                              created_at, payload_json
                       FROM timeline_entries WHERE character_id = ? AND entry_id = ?""",
                    (character_id, entry_id),
                ).fetchone()
        except sqlite3.DatabaseError as exc:
            raise TimelineDataError("TIMELINE_DATABASE_INVALID") from exc
        return _entry_from_row(row) if row is not None else None

    def date_range(self, character_id: str) -> tuple[str | None, str | None]:
        """按导出使用的记录日期，读取当前角色的起止范围。"""
        _bounded_text("character_id", character_id, MAX_ID_CHARS)
        if not self.path.is_file():
            raise TimelineDataError("TIMELINE_NOT_ACTIVATED")
        try:
            with self._connect_existing() as connection:
                _assert_activated_connection(connection)
                row = connection.execute(
                    """SELECT MIN(substr(created_at, 1, 10)), MAX(substr(created_at, 1, 10))
                       FROM timeline_entries WHERE character_id = ?""",
                    (character_id,),
                ).fetchone()
        except sqlite3.DatabaseError as exc:
            raise TimelineDataError("TIMELINE_DATABASE_INVALID") from exc
        return row[0], row[1]

    def record_dates(self, character_id: str, start_date: str, end_date: str) -> list[str]:
        """读取日历范围内有记录的本地日期，不加载记录正文。"""
        if not self.path.is_file():
            raise TimelineDataError("TIMELINE_NOT_ACTIVATED")
        try:
            with self._connect_existing() as connection:
                _assert_activated_connection(connection)
                # 时间索引是 UTC，两端各覆盖相邻一天，再按本机日期精确筛选，兼容夏令时切换。
                rows = connection.execute(
                    """SELECT DISTINCT date(created_at, 'localtime') AS day
                       FROM timeline_entries
                       WHERE character_id = :character
                         AND julianday(created_at) >= julianday(:start) - 1
                         AND julianday(created_at) < julianday(:end) + 2
                         AND day BETWEEN :start AND :end
                       ORDER BY day""",
                    {"character": character_id, "start": start_date, "end": end_date},
                ).fetchall()
        except sqlite3.DatabaseError as exc:
            raise TimelineDataError("TIMELINE_DATABASE_INVALID") from exc
        return [row[0] for row in rows]

    def read_all(
        self, character_id: str, *, start_date: str | None = None, end_date: str | None = None,
    ) -> list[TimelineEntry]:
        """按写入顺序读取记录。导出范围沿用记录原始时区的日期。"""
        _bounded_text("character_id", character_id, MAX_ID_CHARS)
        if not self.path.is_file():
            raise TimelineDataError("TIMELINE_NOT_ACTIVATED")
        try:
            with self._connect_existing() as connection:
                _assert_activated_connection(connection)
                rows = connection.execute(
                    """
                    SELECT seq, entry_id, turn_id, character_id, kind, origin,
                           created_at, payload_json
                    FROM timeline_entries
                    WHERE character_id = :character
                      AND (:start IS NULL OR substr(created_at, 1, 10) >= :start)
                      AND (:end IS NULL OR substr(created_at, 1, 10) <= :end)
                    ORDER BY seq
                    """,
                    {"character": character_id, "start": start_date or None, "end": end_date or None},
                ).fetchall()
        except sqlite3.DatabaseError as exc:
            raise TimelineDataError("TIMELINE_DATABASE_INVALID") from exc
        return [entry for row in rows if (entry := _entry_from_row(row)) is not None]

    def read_turn_page(
        self,
        character_id: str,
        *,
        category: str,
        observation_since: datetime,
        proactive_since: datetime,
        limit: int = 16,
        before_cursor: str | None = None,
        snapshot_cursor: str | None = None,
        max_bytes: int | None = None,
        chat_byte_budget: int | None = None,
    ) -> TimelineTurnPage:
        """Read complete context candidate turns without decoding older payloads.

        All categories in one model request share ``snapshot_cursor``. A turn is
        ordered by its first entry, including when concurrent turns interleave.
        The snapshot also excludes later additions to an existing turn.
        """

        _bounded_text("character_id", character_id, MAX_ID_CHARS)
        _validated_limit(limit)
        if max_bytes is not None and (type(max_bytes) is not int or max_bytes <= 0):
            raise TimelineDataError("TIMELINE_LIMIT_INVALID")
        if chat_byte_budget is not None and (type(chat_byte_budget) is not int or chat_byte_budget < 0):
            raise TimelineDataError("TIMELINE_LIMIT_INVALID")
        if category not in {"conversation", "observation", "proactive"}:
            raise TimelineDataError("TIMELINE_CATEGORY_INVALID")
        observation_text = _aware_iso_datetime("observation_since", observation_since)
        proactive_text = _aware_iso_datetime("proactive_since", proactive_since)
        if before_cursor is not None and snapshot_cursor is None:
            raise TimelineDataError("TIMELINE_CURSOR_INVALID")
        if not self.path.is_file():
            raise TimelineDataError("TIMELINE_NOT_ACTIVATED")
        try:
            with self._connect_existing() as connection:
                # Keep cursor validation, candidate selection and payload reading
                # in one SQLite read snapshot, including concurrent appends.
                connection.execute("BEGIN")
                lineage = _assert_activated_connection(connection)

                if snapshot_cursor is None:
                    latest = connection.execute(
                        "SELECT seq, entry_id FROM timeline_entries "
                        "WHERE character_id = ? ORDER BY seq DESC LIMIT 1",
                        (character_id,),
                    ).fetchone()
                    high_water = int(latest[0]) if latest else 0
                    snapshot_cursor = _encode_cursor(
                        character_id, lineage, high_water, str(latest[1]) if latest else "",
                    )
                else:
                    high_water, _ = _cursor_position(connection, snapshot_cursor, character_id, lineage)
                before = None
                if before_cursor is not None:
                    before = _cursor_position(connection, before_cursor, character_id, lineage)
                    if not 0 < before[0] <= high_water:
                        raise TimelineDataError("TIMELINE_CURSOR_INVALID")
                candidates = _turn_heads(
                    connection, character_id, high_water, before, category,
                    observation_text if category == "observation" else proactive_text,
                )
                turns: list[tuple[TimelineEntry, ...]] = []
                used_bytes = 0
                next_cursor = None
                last_head = None
                for turn_id, seq, entry_id in candidates:
                    if len(turns) == limit:
                        next_cursor = _encode_cursor(character_id, lineage, *last_head)
                        break
                    turn = []
                    turn_bytes = 0
                    for row in connection.execute(
                        """SELECT seq, entry_id, turn_id, character_id, kind, origin,
                                  created_at, payload_json
                           FROM timeline_entries
                           WHERE character_id = ? AND turn_id = ? AND seq <= ?
                           ORDER BY julianday(created_at), seq""",
                        (character_id, turn_id, high_water),
                    ):
                        entry = _entry_from_row(row)
                        if entry is not None:
                            turn.append(entry)
                            if max_bytes is not None:
                                turn_bytes += _timeline_transfer_bytes(row[-1])
                    if not turn:
                        continue
                    if turns and max_bytes is not None and used_bytes + turn_bytes > max_bytes:
                        next_cursor = _encode_cursor(character_id, lineage, *last_head)
                        break
                    last_head = (seq, entry_id)
                    turns.append(tuple(turn))
                    used_bytes += turn_bytes
                minimum = None
                if category == "conversation" and next_cursor and (before is None or chat_byte_budget is not None):
                    minimum = _chat_byte_floor(connection, character_id, high_water, chat_byte_budget)
                return TimelineTurnPage(tuple(turns), next_cursor, snapshot_cursor, minimum)
        except sqlite3.DatabaseError as exc:
            raise TimelineDataError("TIMELINE_DATABASE_INVALID") from exc

    def read_context_candidates(
        self,
        character_id: str,
        *,
        observation_since: datetime,
        proactive_since: datetime,
    ) -> list[TimelineEntry]:
        """Read only turns that can participate in the next chat context.

        Human and system turns remain unbounded so the context policy can use large
        provider windows. Scheduled observations and assistant-only proactive
        turns are limited at the database boundary, which avoids decoding every
        expired screenshot observation on each request.
        """

        _bounded_text("character_id", character_id, MAX_ID_CHARS)
        observation_since_text = _aware_iso_datetime(
            "observation_since", observation_since
        )
        proactive_since_text = _aware_iso_datetime(
            "proactive_since",
            proactive_since,
        )
        if not self.path.is_file():
            raise TimelineDataError("TIMELINE_NOT_ACTIVATED")
        try:
            with self._connect_existing() as connection:
                _assert_activated_connection(connection)
                rows = connection.execute(
                    f"""
                    WITH eligible_turns(turn_id) AS (
                        SELECT turn_id
                        FROM timeline_entries
                        WHERE character_id = ? AND kind IN ('human', 'system')
                        UNION
                        SELECT turn_id
                        FROM timeline_entries
                        WHERE character_id = ?
                          AND {_OBSERVATION_FILTER}
                          AND julianday(created_at) >= julianday(?)
                        UNION
                        SELECT turn_id
                        FROM timeline_entries
                        WHERE character_id = ?
                          AND kind = 'assistant'
                          AND origin = 'proactive'
                          AND julianday(created_at) >= julianday(?)
                    )
                    SELECT entry.seq, entry.entry_id, entry.turn_id,
                           entry.character_id, entry.kind, entry.origin,
                           entry.created_at, entry.payload_json
                    FROM timeline_entries AS entry
                    JOIN eligible_turns USING (turn_id)
                    WHERE entry.character_id = ?
                    ORDER BY julianday(entry.created_at), entry.seq
                    """,
                    (
                        character_id,
                        character_id,
                        observation_since_text,
                        character_id,
                        proactive_since_text,
                        character_id,
                    ),
                ).fetchall()
        except sqlite3.DatabaseError as exc:
            raise TimelineDataError("TIMELINE_DATABASE_INVALID") from exc
        return [entry for row in rows if (entry := _entry_from_row(row)) is not None]

    def latest_cursor(self, character_id: str) -> str:
        _bounded_text("character_id", character_id, MAX_ID_CHARS)
        if not self.path.is_file():
            raise TimelineDataError("TIMELINE_NOT_ACTIVATED")
        try:
            with self._connect_existing() as connection:
                lineage = _assert_activated_connection(connection)
                row = connection.execute(
                    """
                    SELECT seq, entry_id
                    FROM timeline_entries
                    WHERE character_id = ?
                    ORDER BY seq DESC
                    LIMIT 1
                    """,
                    (character_id,),
                ).fetchone()
        except sqlite3.DatabaseError as exc:
            raise TimelineDataError("TIMELINE_DATABASE_INVALID") from exc
        if row is None:
            return _encode_cursor(character_id, lineage, 0, "")
        return _encode_cursor(character_id, lineage, int(row[0]), str(row[1]))

    def read_recent(
        self,
        character_id: str,
        limit: int,
        *,
        max_bytes: int | None = None,
    ) -> tuple[list[TimelineEntry], str]:
        _bounded_text("character_id", character_id, MAX_ID_CHARS)
        _validated_limit(limit)
        if not self.path.is_file():
            raise TimelineDataError("TIMELINE_NOT_ACTIVATED")
        try:
            with self._connect_existing() as connection:
                lineage = _assert_activated_connection(connection)
                rows = connection.execute(
                    """
                    SELECT seq, entry_id, turn_id, character_id, kind, origin,
                           created_at, payload_json
                    FROM timeline_entries
                    WHERE character_id = ?
                    ORDER BY seq DESC
                    """,
                    (character_id,),
                )
                entries_desc, _, _ = _bounded_entries(rows, limit, max_bytes=max_bytes)
        except sqlite3.DatabaseError as exc:
            raise TimelineDataError("TIMELINE_DATABASE_INVALID") from exc
        entries = list(reversed(entries_desc))
        if not entries:
            return [], _encode_cursor(character_id, lineage, 0, "")
        latest = entries[-1]
        return entries, _encode_cursor(character_id, lineage, latest.seq, latest.entry_id)

    def read_history_page(
        self,
        character_id: str,
        limit: int,
        *,
        before_cursor: str | None = None,
        after_cursor: str | None = None,
        from_date: str | None = None,
        from_entry_id: str | None = None,
        query: str | None = None,
        max_bytes: int | None = None,
    ) -> tuple[list[TimelineEntry], str | None, str | None, int]:
        """按原始时间读取一页；前后游标只在对应方向还有记录时返回。"""

        _bounded_text("character_id", character_id, MAX_ID_CHARS)
        _validated_limit(limit)
        if not self.path.is_file():
            raise TimelineDataError("TIMELINE_NOT_ACTIVATED")
        forward = after_cursor is not None or from_date is not None or from_entry_id is not None
        cursor = after_cursor if forward else before_cursor
        try:
            with self._connect_existing() as connection:
                connection.execute("BEGIN")
                lineage = _assert_activated_connection(connection)
                anchor = None
                if cursor is not None:
                    anchor = _cursor_position(connection, cursor, character_id, lineage)
                    if not anchor[0]:
                        raise TimelineDataError("TIMELINE_CURSOR_INVALID")
                if from_entry_id is not None:
                    anchor = connection.execute(
                        "SELECT seq, created_at FROM timeline_entries WHERE character_id = ? AND entry_id = ?",
                        (character_id, from_entry_id),
                    ).fetchone()
                    if anchor is None:
                        raise TimelineDataError("TIMELINE_ENTRY_NOT_FOUND")

                scope = "character_id = :character"
                params = {"character": character_id}
                if query:
                    # 只搜索可阅读的正文与译文，标识、表情参数和插件元数据不参与匹配。
                    scope += """ AND json_valid(payload_json) AND (kind != 'system' OR json_extract(payload_json, '$.eventType') IS NOT 'app.reconnected')
                        AND NOT (kind = 'observation' AND origin = 'manual_screen')
                        AND (
                            instr(lower(json_extract(payload_json, '$.text')), lower(:query)) > 0
                            OR instr(lower(json_extract(payload_json, '$.activity.details')), lower(:query)) > 0
                            OR EXISTS(SELECT 1 FROM json_each(payload_json, '$.segments')
                                WHERE type = 'object' AND (instr(lower(json_extract(value, '$.text')), lower(:query)) > 0
                                   OR instr(lower(json_extract(value, '$.translation')), lower(:query)) > 0))
                        )"""
                    params["query"] = query
                total = int(
                    connection.execute(
                        "SELECT COUNT(*) FROM timeline_entries WHERE " + scope,
                        params,
                    ).fetchone()[0]
                )
                where = scope
                if anchor is not None:
                    operator = ">=" if from_entry_id is not None else ">" if forward else "<"
                    where += " AND " + _time_bound(operator)
                    params["anchor_seq"], params["anchor_time"] = anchor
                if from_date is not None:
                    # 本地零点只确定起点，后续记录可以跨天读取。
                    where += " AND julianday(created_at) >= julianday(:from_date, 'utc')"
                    params["from_date"] = from_date
                order = "ASC" if forward else "DESC"
                rows = connection.execute(
                    "SELECT seq, entry_id, turn_id, character_id, kind, origin, created_at, payload_json "
                    "FROM timeline_entries WHERE " + where +
                    f" ORDER BY julianday(created_at) {order}, seq {order}",
                    params,
                )
                entries, has_more, _ = _bounded_entries(
                    rows,
                    limit,
                    max_bytes=max_bytes,
                )
                if not forward:
                    entries.reverse()
                if not entries:
                    return [], None, None, total
                opposite = entries[0] if forward else entries[-1]
                operator = "<" if forward else ">"
                has_opposite = connection.execute(
                    f"SELECT EXISTS(SELECT 1 FROM timeline_entries WHERE {scope} AND {_time_bound(operator)})",
                    {**params, "anchor_time": opposite.created_at, "anchor_seq": opposite.seq},
                ).fetchone()[0]
        except sqlite3.DatabaseError as exc:
            raise TimelineDataError("TIMELINE_DATABASE_INVALID") from exc

        has_before, has_after = (has_opposite, has_more) if forward else (has_more, has_opposite)
        before = (
            _encode_cursor(character_id, lineage, entries[0].seq, entries[0].entry_id)
            if has_before
            else None
        )
        after = (
            _encode_cursor(character_id, lineage, entries[-1].seq, entries[-1].entry_id)
            if has_after
            else None
        )
        return entries, before, after, total

    def read_since(
        self,
        character_id: str,
        cursor: str,
        limit: int,
        *,
        max_bytes: int | None = None,
    ) -> tuple[list[TimelineEntry], str, bool]:
        _bounded_text("character_id", character_id, MAX_ID_CHARS)
        _validated_limit(limit)
        if not self.path.is_file():
            raise TimelineDataError("TIMELINE_NOT_ACTIVATED")
        try:
            with self._connect_existing() as connection:
                connection.execute("BEGIN")
                lineage = _assert_activated_connection(connection)
                seq, _ = _cursor_position(connection, cursor, character_id, lineage)
                rows = connection.execute(
                    """
                    SELECT seq, entry_id, turn_id, character_id, kind, origin,
                           created_at, payload_json
                    FROM timeline_entries
                    WHERE character_id = ? AND seq > ?
                    ORDER BY seq
                    """,
                    (character_id, seq),
                )
                entries, has_more, last_read = _bounded_entries(rows, limit, max_bytes=max_bytes)
        except sqlite3.DatabaseError as exc:
            raise TimelineDataError("TIMELINE_DATABASE_INVALID") from exc
        if last_read is None:
            return [], cursor, False
        next_cursor = _encode_cursor(character_id, lineage, *last_read)
        return entries, next_cursor, has_more

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path)
        try:
            with connection:
                yield connection
        finally:
            connection.close()

    @contextmanager
    def _connect_existing(self) -> Iterator[sqlite3.Connection]:
        resolved = str(self.path.resolve())
        if resolved.startswith("\\\\?\\UNC\\"):
            resolved = "\\\\" + resolved[8:]
        elif resolved.startswith("\\\\?\\"):
            resolved = resolved[4:]
        connection = sqlite3.connect(f"{Path(resolved).as_uri()}?mode=rw", uri=True)
        try:
            with connection:
                yield connection
        finally:
            connection.close()


# 只计入能还原的时间，旧记录缺少有效时间时仍允许选取正文。
_TIME_SIZE = """CASE WHEN created_at >= '0001' AND julianday(created_at) IS NOT NULL
         AND strftime('%Y-%m-%dT%H:%M:%S', substr(created_at, 1, 19), '+0 seconds') = substr(created_at, 1, 19)
         AND (substr(created_at, 20) = 'Z' OR substr(created_at, 20) GLOB '[+-]??:??')
    THEN length(created_at) ELSE 0 END"""
_HUMAN_SIZE = f"""CASE
    WHEN NOT json_valid(payload_json) THEN 0
    WHEN json_type(payload_json, '$.text') = 'text' AND ({_TIME_SIZE}) > 0
    THEN length(CAST(json_extract(payload_json, '$.text') AS BLOB)) + length(created_at)
    ELSE 0 END"""


def _chat_byte_floor(
    connection: sqlite3.Connection, character_id: str, snapshot: int, budget: int | None,
) -> int:
    """只返回快照内问答正文和时间的字节下限，不截断轮次或改变分页位置。"""
    params = {"character": character_id, "snapshot": snapshot, "budget": budget}
    humans = f"""SELECT turn_id AS id, {_HUMAN_SIZE} AS size FROM timeline_entries
                 WHERE character_id = :character AND kind = 'human' AND likely(seq <= :snapshot)"""
    shortest = connection.execute(f"{humans} ORDER BY size LIMIT 1", params).fetchone()
    if not shortest or not shortest[1]:
        return 0
    if budget is None or shortest[1] > budget:
        return shortest[1]

    # 预算紧张时，仅检查短问题对应的回复。多段、旧版或损坏的回复按未知处理。
    possible = connection.execute(f"""
        SELECT 1 FROM ({humans}) AS human
        WHERE human.size <= :budget AND NOT EXISTS (
            SELECT 1 FROM timeline_entries
            WHERE character_id = :character AND turn_id = human.id AND seq <= :snapshot
              AND kind = 'assistant' AND json_valid(payload_json)
              AND json_array_length(payload_json, '$.segments') = 1
              AND json_type(payload_json, '$.segments[0].text') = 'text'
              AND human.size + ({_TIME_SIZE})
                  + length(CAST(json_extract(payload_json, '$.segments[0].text') AS BLOB)) > :budget
        ) LIMIT 1""", params).fetchone()
    return shortest[1] if possible else budget + 1


_OBSERVATION_FILTER = """kind = 'observation' AND (origin = 'scheduled_screen' OR (
    origin = 'host' AND json_valid(payload_json)
    AND json_type(payload_json, '$.sourcePluginId') = 'text'
    AND length(json_extract(payload_json, '$.sourcePluginId')) > 0
    AND json_type(payload_json, '$.visual.imageCount') = 'integer'
    AND json_extract(payload_json, '$.visual.imageCount') > 0
    AND json_extract(payload_json, '$.visual.analysisStatus') = 'succeeded'
))"""


def _time_bound(operator: str) -> str:
    # SQLite 的行值比较不能直接定位表达式索引。先由时间定位，再用序号区分同一时刻的记录。
    return f"""julianday(created_at) {operator[0]}= julianday(:anchor_time)
               AND (julianday(created_at) != julianday(:anchor_time) OR seq {operator} :anchor_seq)"""


def _turn_heads(
    connection: sqlite3.Connection,
    character_id: str,
    high_water: int,
    before: tuple[int, str | None] | None,
    category: str,
    cutoff: str,
) -> sqlite3.Cursor:
    human_exists = """EXISTS (
        SELECT 1 FROM timeline_entries AS human
        WHERE human.character_id = :character AND human.turn_id = head.turn_id
          AND human.seq <= :snapshot AND human.kind = 'human'
    )"""
    params = {"character": character_id, "snapshot": high_water}
    scope = ""
    if category == "conversation":
        eligibility = f"(head.kind IN ('human', 'system') OR {human_exists})"
    else:
        # 限时的是分析或回复，首条记录可能早于截止时间。先找符合条件的轮次，再取轮首。
        match = _OBSERVATION_FILTER if category == "observation" else "kind = 'assistant' AND origin = 'proactive'"
        scope = f"""JOIN (
            SELECT DISTINCT turn_id FROM timeline_entries
            WHERE character_id = :character AND likely(seq <= :snapshot)
              AND julianday(created_at) >= julianday(:cutoff) AND {match}
        ) AS recent ON recent.turn_id = head.turn_id"""
        params["cutoff"] = cutoff
        eligibility = f"NOT {human_exists}"
    boundary = ""
    if before is not None:
        params["anchor_seq"], params["anchor_time"] = before
        boundary = "AND " + _time_bound("<")

    # 快照通常包含几乎全部旧记录。提示 SQLite 按时间索引逐行读取，避免每页按序号扫描再排序。
    return connection.execute(f"""
        SELECT head.turn_id, head.seq, head.entry_id
        FROM timeline_entries AS head {scope}
        WHERE head.character_id = :character AND likely(head.seq <= :snapshot)
          {boundary}
          AND NOT EXISTS (
              SELECT 1 FROM timeline_entries AS earlier
              WHERE earlier.character_id = :character AND earlier.turn_id = head.turn_id
                AND earlier.seq <= :snapshot
                AND (julianday(earlier.created_at), earlier.seq) < (julianday(head.created_at), head.seq)
          )
          AND {eligibility}
        ORDER BY julianday(head.created_at) DESC, head.seq DESC
    """, params)


def _create_schema(connection: sqlite3.Connection) -> None:
    connection.execute(
        """
        CREATE TABLE IF NOT EXISTS timeline_entries (
            seq          INTEGER PRIMARY KEY AUTOINCREMENT,
            entry_id     TEXT NOT NULL UNIQUE,
            turn_id      TEXT NOT NULL,
            character_id TEXT NOT NULL,
            kind         TEXT NOT NULL CHECK (kind IN ('human', 'assistant', 'observation', 'system')),
            origin       TEXT NOT NULL,
            created_at   TEXT NOT NULL,
            payload_json TEXT NOT NULL
        );
        """
    )
    connection.execute("CREATE INDEX IF NOT EXISTS timeline_character_seq ON timeline_entries(character_id, seq)")


def _database_lineage(connection: sqlite3.Connection) -> int:
    lineage = int(connection.execute("PRAGMA application_id").fetchone()[0])
    if lineage <= 0:
        raise TimelineDataError("TIMELINE_NOT_ACTIVATED")
    return lineage


def _assert_activated_connection(connection: sqlite3.Connection) -> int:
    if connection.execute("PRAGMA user_version").fetchone()[0] != 1:
        raise TimelineDataError("TIMELINE_NOT_ACTIVATED")
    lineage = _database_lineage(connection)
    connection.execute("SELECT 1 FROM timeline_entries LIMIT 1").fetchone()
    return lineage


def _validated_limit(value: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= MAX_TIMELINE_READ:
        raise TimelineDataError("TIMELINE_LIMIT_INVALID")
    return value


def _aware_iso_datetime(name: str, value: datetime) -> str:
    if (
        not isinstance(value, datetime)
        or value.tzinfo is None
        or value.utcoffset() is None
    ):
        raise TimelineDataError(f"TIMELINE_{name.upper()}_INVALID")
    return value.isoformat(timespec="seconds")


def _bounded_entries(
    rows: Iterable[Sequence[Any]],
    limit: int,
    *,
    max_bytes: int | None,
) -> tuple[list[TimelineEntry], bool, tuple[int, str] | None]:
    entries: list[TimelineEntry] = []
    last_read = None
    used = 0
    for row in rows:
        entry = _entry_from_row(row)
        if entry is None:
            last_read = (row[0], row[1])
            continue
        if len(entries) >= limit:
            return entries, True, last_read
        size = _timeline_transfer_bytes(row[-1]) if max_bytes is not None else 0
        if entries and max_bytes is not None and used + size > max_bytes:
            return entries, True, last_read
        last_read = (entry.seq, entry.entry_id)
        entries.append(entry)
        used += size
    return entries, False, last_read


def _timeline_transfer_bytes(payload_json: str | bytes) -> int:
    return len(payload_json.encode("utf-8") if isinstance(payload_json, str) else payload_json) + 128


def _encode_cursor(character_id: str, lineage: int, seq: int, entry_id: str) -> str:
    payload = json.dumps(
        [_CURSOR_VERSION, character_id, lineage, seq, entry_id],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")


def _decode_cursor(cursor: str, character_id: str, lineage: int) -> tuple[int, str]:
    if not isinstance(cursor, str) or not cursor or len(cursor) > _MAX_CURSOR_CHARS:
        raise TimelineDataError("TIMELINE_CURSOR_INVALID")
    try:
        padding = "=" * (-len(cursor) % 4)
        encoded = base64.b64decode(cursor + padding, altchars=b"-_", validate=True)
        decoded = json.loads(encoded.decode("utf-8"))
    except (UnicodeError, ValueError, json.JSONDecodeError) as exc:
        raise TimelineDataError("TIMELINE_CURSOR_INVALID") from exc
    if (
        not isinstance(decoded, list)
        or len(decoded) != 5
        or type(decoded[0]) is not int
        or decoded[0] != _CURSOR_VERSION
        or decoded[1] != character_id
        or type(decoded[2]) is not int
        or decoded[2] != lineage
        or isinstance(decoded[3], bool)
        or not isinstance(decoded[3], int)
        or not 0 <= decoded[3] <= 0x7FFFFFFFFFFFFFFF
        or not isinstance(decoded[4], str)
        or len(decoded[4]) > MAX_ID_CHARS
        or (decoded[3] > 0 and not decoded[4].strip())
        or (decoded[3] == 0) != (decoded[4] == "")
    ):
        raise TimelineDataError("TIMELINE_CURSOR_INVALID")
    return decoded[3], decoded[4]


def _cursor_position(
    connection: sqlite3.Connection, cursor: str, character_id: str, lineage: int,
) -> tuple[int, str | None]:
    seq, entry_id = _decode_cursor(cursor, character_id, lineage)
    if not seq:
        return 0, None
    row = connection.execute(
        "SELECT created_at FROM timeline_entries WHERE seq = ? AND entry_id = ? AND character_id = ?",
        (seq, entry_id, character_id),
    ).fetchone()
    if row is None:
        raise TimelineDataError("TIMELINE_CURSOR_INVALID")
    return seq, row[0]


def _validated_row(entry: NewTimelineEntry) -> tuple[NewTimelineEntry, str]:
    _bounded_text("entry_id", entry.entry_id, MAX_ID_CHARS)
    _bounded_text("turn_id", entry.turn_id, MAX_ID_CHARS)
    _bounded_text("character_id", entry.character_id, MAX_ID_CHARS)
    _bounded_text("origin", entry.origin, MAX_ORIGIN_CHARS)
    if entry.origin not in ALLOWED_ORIGINS:
        raise TimelineDataError("TIMELINE_ORIGIN_INVALID")
    created_at = _bounded_text("created_at", entry.created_at, MAX_ORIGIN_CHARS)
    try:
        created = datetime.fromisoformat(created_at.replace("Z", "+00:00"))
    except ValueError as exc:
        raise TimelineDataError("TIMELINE_CREATED_AT_INVALID") from exc
    if created.tzinfo is None or created.utcoffset() is None:
        raise TimelineDataError("TIMELINE_CREATED_AT_INVALID")
    payload = dict(entry.payload)
    _validate_payload(entry.kind, payload)
    try:
        payload_json = json.dumps(
            payload,
            ensure_ascii=False,
            separators=(",", ":"),
            allow_nan=False,
        )
    except (TypeError, ValueError) as exc:
        raise TimelineDataError("TIMELINE_PAYLOAD_INVALID") from exc
    if len(payload_json.encode("utf-8")) > MAX_PAYLOAD_BYTES:
        raise TimelineDataError("TIMELINE_PAYLOAD_TOO_LARGE")
    return entry, payload_json


def _validate_payload(kind: TimelineKind, payload: dict[str, Any]) -> None:
    if kind is TimelineKind.HUMAN:
        _bounded_text("text", payload.get("text"), MAX_TEXT_CHARS, allow_empty=True)
        return
    if kind is TimelineKind.ASSISTANT:
        segments = payload.get("segments")
        if not isinstance(segments, list) or not segments:
            raise TimelineDataError("TIMELINE_SEGMENTS_INVALID")
        for segment in segments:
            if not isinstance(segment, dict):
                raise TimelineDataError("TIMELINE_SEGMENT_INVALID")
            required = {"text", "translation", "tone", "portrait", "suppressTts"}
            if not required <= segment.keys():
                raise TimelineDataError("TIMELINE_SEGMENT_INVALID")
            if "control" in segment:
                from app.plugin_sdk.sakura_visual_control import validate_visual_control
                try:
                    validate_visual_control(segment["control"])
                except ValueError as error:
                    raise TimelineDataError("TIMELINE_SEGMENT_INVALID") from error
            for key in ("text", "translation", "tone", "portrait"):
                _bounded_text(key, segment.get(key), MAX_TEXT_CHARS, allow_empty=True)
            portrait = segment["portrait"]
            if _is_unsafe_resource_string(portrait):
                raise TimelineDataError("TIMELINE_SEGMENT_UNSAFE")
            if not isinstance(segment.get("suppressTts"), bool):
                raise TimelineDataError("TIMELINE_SEGMENT_INVALID")
        return
    if kind is TimelineKind.OBSERVATION:
        _bounded_text("text", payload.get("text"), MAX_TEXT_CHARS, allow_empty=True)
        if "sourcePluginName" in payload:
            _bounded_text("sourcePluginName", payload["sourcePluginName"], MAX_TEXT_CHARS)
        if "notificationKind" in payload and not isinstance(payload["notificationKind"], str):
            raise TimelineDataError("TIMELINE_PAYLOAD_SHAPE_INVALID")
        if "sourcePluginId" in payload:
            _bounded_text("sourcePluginId", payload["sourcePluginId"], 64)
        visual = payload.get("visual")
        if visual is not None:
            _validate_visual_metadata(visual)
        return
    if kind is TimelineKind.SYSTEM:
        _bounded_text("text", payload.get("text"), MAX_TEXT_CHARS, allow_empty=True)
        if "eventType" in payload:
            _bounded_text("eventType", payload["eventType"], MAX_ORIGIN_CHARS)
        if "activity" in payload:
            activity = payload["activity"]
            if not isinstance(activity, dict):
                raise TimelineDataError("TIMELINE_PAYLOAD_SHAPE_INVALID")
            for key in ("sourcePluginId", "recordId", "details", "actionLabel"):
                value = activity.get(key)
                if not isinstance(value, str) or (key != "details" and not value.strip()):
                    raise TimelineDataError(f"TIMELINE_{key.upper()}_INVALID")
        return
    raise TimelineDataError("TIMELINE_KIND_INVALID")


def _validate_visual_metadata(value: Any) -> None:
    if not isinstance(value, dict):
        raise TimelineDataError("TIMELINE_VISUAL_INVALID")
    if "images" in value:
        if not isinstance(value["images"], list):
            raise TimelineDataError("TIMELINE_IMAGE_INVALID")
        for image in value["images"]:
            if (not isinstance(image, dict) or not {"id", "mediaType", "width", "height"} <= image.keys()
                    or not isinstance(image["id"], str) or re.fullmatch(r"[0-9a-f]{32}", image["id"]) is None
                    or not isinstance(image["mediaType"], str)
                    or re.fullmatch(r"image/[a-z0-9.+-]+", image["mediaType"]) is None
                    or any(type(image[key]) is not int or image[key] < 0 for key in ("width", "height"))):
                raise TimelineDataError("TIMELINE_IMAGE_INVALID")
    if "visualId" in value:
        visual_id = _bounded_text("visualId", value["visualId"], MAX_ID_CHARS)
        if _is_unsafe_resource_string(visual_id) or "/" in visual_id or "\\" in visual_id:
            raise TimelineDataError("TIMELINE_VISUAL_INVALID")
    if "imageCount" in value:
        count = value["imageCount"]
        if isinstance(count, bool) or not isinstance(count, int) or count < 1:
            raise TimelineDataError("TIMELINE_VISUAL_INVALID")
    if "capturedAt" in value:
        captured_at = _bounded_text("capturedAt", value["capturedAt"], MAX_ORIGIN_CHARS)
        try:
            parsed = datetime.fromisoformat(captured_at.replace("Z", "+00:00"))
        except ValueError as exc:
            raise TimelineDataError("TIMELINE_VISUAL_INVALID") from exc
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            raise TimelineDataError("TIMELINE_VISUAL_INVALID")
    if "analysisStatus" in value and not isinstance(value["analysisStatus"], str):
        raise TimelineDataError("TIMELINE_VISUAL_INVALID")
    if "confidence" in value:
        confidence = value["confidence"]
        if (
            isinstance(confidence, bool)
            or not isinstance(confidence, (int, float))
            or not 0 <= float(confidence) <= 1
        ):
            raise TimelineDataError("TIMELINE_VISUAL_INVALID")
    if "sensitiveRedacted" in value and not isinstance(value["sensitiveRedacted"], bool):
        raise TimelineDataError("TIMELINE_VISUAL_INVALID")


def _is_unsafe_resource_string(value: str) -> bool:
    cleaned = value.strip()
    windows_path = PureWindowsPath(cleaned)
    return (
        cleaned.lower().startswith("data:")
        or PurePosixPath(cleaned).is_absolute()
        or bool(windows_path.drive)
        or bool(windows_path.root)
    )


def _assert_turn_ownership(
    connection: sqlite3.Connection,
    entries: Sequence[NewTimelineEntry],
) -> None:
    owners: dict[str, str] = {}
    for entry in entries:
        previous = owners.setdefault(entry.turn_id, entry.character_id)
        if previous != entry.character_id:
            raise TimelineDataError("TIMELINE_TURN_CHARACTER_MISMATCH")
    for turn_id, character_id in owners.items():
        if connection.execute(
            "SELECT 1 FROM timeline_entries WHERE turn_id = ? AND character_id != ? LIMIT 1",
            (turn_id, character_id),
        ).fetchone():
            raise TimelineDataError("TIMELINE_TURN_CHARACTER_MISMATCH")


def _entry_from_row(row: Sequence[Any], *, archive: bool = False) -> TimelineEntry | None:
    seq, entry_id, turn_id, character_id, kind, origin, created_at, raw = row
    try:
        kind = TimelineKind(kind)
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError(f"expected object, got {type(data).__name__}")
    except (TypeError, ValueError, RecursionError):
        logging.getLogger(__name__).warning("跳过损坏的时间线记录 entry_id=%s seq=%s", entry_id, seq, exc_info=True)
        return None

    payload = data if archive else _read_payload(kind, data)
    return TimelineEntry(seq, entry_id, turn_id, character_id, kind, origin, created_at, payload)


def _read_payload(kind: TimelineKind, data: dict[str, Any]) -> dict[str, Any]:
    payload = {"text": str(data.get("text") or "")}
    if kind is TimelineKind.ASSISTANT:
        segments = data.get("segments")
        if not isinstance(segments, list):
            segments = [payload]
        payload = {"segments": [_read_segment(item) for item in segments if isinstance(item, dict)]}
    elif kind is TimelineKind.OBSERVATION:
        for key in ("sourcePluginId", "sourcePluginName"):
            if isinstance(data.get(key), str):
                payload[key] = data[key]
        if data.get("notificationKind") == "update":
            payload["notificationKind"] = "update"
        visual = data.get("visual")
        if isinstance(visual, dict):
            metadata = {key: visual[key] for key in ("visualId", "capturedAt") if isinstance(visual.get(key), str)}
            confidence = visual.get("confidence")
            if type(confidence) is int or (type(confidence) is float and math.isfinite(confidence)):
                metadata["confidence"] = max(0, min(confidence, 1))
            if isinstance(visual.get("sensitiveRedacted"), bool):
                metadata["sensitiveRedacted"] = visual["sensitiveRedacted"]
            if type(visual.get("imageCount")) is int:
                metadata["imageCount"] = max(0, visual["imageCount"])
            if visual.get("analysisStatus") == "succeeded":
                metadata["analysisStatus"] = "succeeded"
            if isinstance(visual.get("images"), list):
                metadata["images"] = []
                for image in visual["images"]:
                    image_id = image.get("id") if isinstance(image, dict) else None
                    if not isinstance(image_id, str) or not re.fullmatch(r"[0-9a-f]{32}", image_id):
                        continue
                    reference = {"id": image_id}
                    if isinstance(image.get("mediaType"), str):
                        reference["mediaType"] = image["mediaType"]
                    for key in ("width", "height"):
                        if type(image.get(key)) is int:
                            reference[key] = max(0, image[key])
                    metadata["images"].append(reference)
            payload["visual"] = metadata
    elif kind is TimelineKind.SYSTEM:
        if isinstance(data.get("eventType"), str):
            payload["eventType"] = data["eventType"]
        activity = data.get("activity")
        if isinstance(activity, dict) and activity.get("sourcePluginId") and activity.get("recordId"):
            payload["activity"] = {key: str(activity.get(key) or "") for key in
                                   ("sourcePluginId", "recordId", "details", "actionLabel")}
    if data.get("imported") is True:
        payload["imported"] = True
    return payload


def _read_segment(segment: dict) -> dict:
    item = {key: str(segment.get(key) or "") for key in ("text", "translation", "tone", "portrait")}
    item["suppressTts"] = segment.get("suppressTts") is True
    if "control" in segment:
        from app.plugin_sdk.sakura_visual_control import validate_visual_control
        try:
            item["control"] = validate_visual_control(segment["control"])
        except ValueError:
            pass
    return item


def _bounded_text(
    name: str,
    value: Any,
    maximum: int,
    *,
    allow_empty: bool = False,
) -> str:
    if not isinstance(value, str):
        raise TimelineDataError(f"TIMELINE_{name.upper()}_INVALID")
    if (not allow_empty and not value.strip()) or len(value) > maximum:
        raise TimelineDataError(f"TIMELINE_{name.upper()}_INVALID")
    return value
