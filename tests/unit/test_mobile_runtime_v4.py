from __future__ import annotations

import base64
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.core_host.real_chat import RealChatBoundary, RealChatRejection
from app.plugin_sdk.sakura_assistant_contract import ChatReply, ChatSegment
from app.storage.timeline import TimelineStore


def test_mobile_host_image_busy_does_not_poison_the_next_attachment(tmp_path: Path) -> None:
    pipeline_started = threading.Event()
    release_pipeline = threading.Event()
    calls = 0

    class Pipeline:
        def commit_result(self, commit):
            commit()

        def run_turn(self, _descriptor, **_kwargs):  # type: ignore[no-untyped-def]
            nonlocal calls
            calls += 1
            if calls == 1:
                pipeline_started.set()
                assert release_pipeline.wait(3)
            return SimpleNamespace(reply=ChatReply([ChatSegment("ok")]), actions=[])

    session = SimpleNamespace(
        character=SimpleNamespace(id="sakura", display_name="Sakura"),
        runtime=SimpleNamespace(finish_trace_operation=lambda *_args, **_kwargs: True),
        assistant=Pipeline(),
        visual_binding=None,
        descriptor=lambda: {},
        tool_actions=None,
        memory_boundary=None,
    )
    store = TimelineStore(tmp_path / "timeline.sqlite3")
    store.initialize()
    boundary = RealChatBoundary(
        "generation-mobile-busy",
        tmp_path,
        session_provider=lambda: session,
        timeline_store=store,
    )
    desktop_request = {
        "id": "desktop-chat",
        "kind": "request",
        "name": "chat.send",
        "generationId": "generation-mobile-busy",
        "generationCredential": "45" * 16,
        "payload": {"message": "desktop", "operationId": "desktop-chat"},
    }
    boundary.reserve_send(desktop_request)
    desktop = threading.Thread(target=boundary.handle_send, args=(desktop_request,))
    desktop.start()
    assert pipeline_started.wait(2)
    image = "data:image/png;base64," + base64.b64encode(b"image").decode("ascii")
    with pytest.raises(RealChatRejection) as rejected:
        boundary.run_host_message(
            "busy",
            image,
            operation_id="mobile-" + "1" * 32,
        )
    assert rejected.value.code == "CHAT_EXECUTION_LIMIT_EXCEEDED"

    release_pipeline.set()
    desktop.join(3)
    assert not desktop.is_alive()
    result = boundary.run_host_message(
        "after busy",
        image,
        operation_id="mobile-" + "2" * 32,
    )
    assert result["reply_raw"] == "ok"
    boundary.close()
