"""聊天记录使用的可读数据文件。"""

from __future__ import annotations

import json
import os
import tempfile
import sqlite3
from contextlib import closing, contextmanager
from uuid import uuid4
from datetime import datetime, timezone
from pathlib import Path, PurePath, PureWindowsPath
from urllib.parse import quote


def read_archive(path, *, kind, provider, character_id, identity_path=None, preview=False):
    data = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    if not isinstance(data, dict) or data.get("format") != "sakura-data" or data.get("version") != 1:
        raise ValueError("请选择 Sakura 数据文件（版本 1）。")
    if data["kind"] != kind or data["provider"] != provider:
        raise ValueError("文件不是当前页面支持的聊天记录数据。")
    records = data["records"]
    if not isinstance(records, list):
        raise ValueError("数据文件的 records 必须是列表。")
    if not isinstance(data.get("characterId"), str) or not data["characterId"].strip():
        raise ValueError("数据文件缺少有效的角色 ID。")
    if data["characterId"] != character_id:
        if identity_path is None:
            raise ValueError("导入到其他角色需要提供身份映射存储。")
        _map_character(records, data["characterId"], character_id, Path(identity_path), preview=preview)
    return data


def sqlite_file_uri(path: PurePath, *, mode: str) -> str:
    """把绝对路径转为 SQLite 文件 URI，保留路径中的特殊字符。"""
    if isinstance(path, PureWindowsPath):
        name = path.as_posix()
        if name[:8].upper() == "//?/UNC/":
            name = "//" + name[8:]
        else:
            name = name.removeprefix("//?/")
        if name.startswith("//"):
            # SQLite 默认只接受空主机名或 localhost。共享名必须是路径的一部分。
            return f"file://{quote(name)}?mode={mode}"
        path = PureWindowsPath(name)
    return f"{path.as_uri()}?mode={mode}"


@contextmanager
def _identity_database(path, *, preview):
    if preview:
        if not path.exists():
            yield None
            return
        database = sqlite3.connect(sqlite_file_uri(path.resolve(), mode="ro"), uri=True)
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        database = sqlite3.connect(path)
    with closing(database), database:
        database.execute("BEGIN" if preview else "BEGIN IMMEDIATE")
        if not preview:
            database.execute("CREATE TABLE IF NOT EXISTS import_ids (source TEXT, target TEXT, domain TEXT, "
                             "original TEXT, mapped TEXT, PRIMARY KEY (source, target, domain, original))")
        yield database


def _map_character(records, source, target, path, *, preview):
    """预览复用已有映射，新身份只在确认导入时写入。"""
    for item in records:
        if not isinstance(item, dict) or any(
            not isinstance(item.get(key), str) or not item[key].strip() for key in ("entry_id", "turn_id")
        ):
            raise ValueError("记录缺少有效 ID。")
    with _identity_database(path, preview=preview) as database:
        for domain in ("entry", "turn"):
            key = domain + "_id"
            originals = dict.fromkeys(item[key] for item in records)
            mapped = {}
            if database is not None:
                mapped.update(database.execute(
                    "SELECT original, mapped FROM import_ids WHERE source=? AND target=? AND domain=? "
                    "AND original IN (SELECT value FROM json_each(?))",
                    (source, target, domain, json.dumps(list(originals), ensure_ascii=False)),
                ))
            additions = {identity: str(uuid4()) for identity in originals if identity not in mapped}
            if additions and not preview:
                database.executemany(
                    "INSERT INTO import_ids (source, target, domain, original, mapped) VALUES (?, ?, ?, ?, ?)",
                    ((source, target, domain, original, new) for original, new in additions.items()),
                )
            mapped.update(additions)
            for item in records:
                item[key] = mapped[item[key]]
        for item in records:
            # 插件业务记录仍属于来源角色，复制的聊天只保留摘要和详情。
            activity = item["payload"].get("activity")
            if activity:
                item["payload"]["text"] += "\n" + activity.get("details", "")
                del item["payload"]["activity"]


def write_archive(path, *, kind, provider, character_id, records, format="json"):
    if format == "json":
        text = json.dumps({
            "format": "sakura-data", "version": 1,
            "exportedAt": datetime.now(timezone.utc).isoformat(),
            "kind": kind, "provider": provider, "characterId": character_id,
            "records": records,
        }, ensure_ascii=False, indent=2) + "\n"
    elif format == "txt":
        text = render_text(kind, character_id, records)
    else:
        raise ValueError("请选择 Sakura JSON 或 TXT 格式。")
    destination = Path(path)
    # 写完后再替换，保存失败时保留用户原来的文件。
    fd, temporary = tempfile.mkstemp(dir=destination.parent, suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(text)
        os.replace(temporary, destination)
    finally:
        Path(temporary).unlink(missing_ok=True)
    return {"exported": len(records), "path": str(destination)}


def plan_merge(records, existing, *, key="id"):
    """相同身份只导入一次；冲突保留本地内容。"""
    indexed = {item[key]: item for item in existing}
    additions = []
    counts = {"added": 0, "identical": 0, "conflicts": 0}
    for item in records:
        identity = item[key]
        if not isinstance(identity, str) or not identity:
            raise ValueError("记录缺少有效 ID。")
        old = indexed.get(identity)
        if old is None:
            additions.append(item)
            indexed[identity] = item
            counts["added"] += 1
        elif old == item:
            counts["identical"] += 1
        else:
            counts["conflicts"] += 1
    return additions, counts


def render_text(kind, character_id, records):
    lines = ["Sakura 聊天记录", f"角色：{character_id}", ""]
    labels = {"human": "用户", "assistant": "助手", "observation": "观察", "system": "系统"}
    for item in records:
        lines.append(f"[{item['created_at']}] {labels[item['kind']]}")
        payload = item["payload"]
        if item["kind"] == "assistant":
            for segment in payload["segments"]:
                lines.append(segment["text"])
                if segment.get("translation"):
                    lines.append(f"译文：{segment['translation']}")
        else:
            lines.append(payload["text"])
            if payload.get("activity", {}).get("details"):
                lines.append(payload["activity"]["details"])
        lines.append("")
    return "\n".join(lines)
