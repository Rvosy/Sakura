from __future__ import annotations

import io
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.plugins.sakura_plugin_sdk import PluginApiError
from plugins.builtin.sakura_tts_hub.plugin import SakuraTTSHub


@pytest.fixture
def jobs():
    provider_id = "fixture.voice"
    state = {"state": "running"}

    def poll(job_id):
        return dict(state)

    provider = SimpleNamespace(
        begin=lambda values: values["requestId"],
        status=lambda: {"available": True},
        poll=poll,
        wait=poll,
        cancel=lambda job_id: True,
    )
    hub = SakuraTTSHub(
        SimpleNamespace(get=lambda _key: provider, bind=lambda _key: provider),
        SimpleNamespace(get=lambda: {"selections": {"fixture": {"enabled": True, "provider": provider_id}}}),
    )
    hub.registerProvider({
        "providerId": provider_id,
        "serviceKey": "sakura.tts.provider.fixture",
        "label": "Fixture",
    })

    def start(request_id="request"):
        assert hub.begin({
            "requestId": request_id,
            "characterId": "fixture",
            "text": "fixture",
            "options": {},
        })["state"] == "running"
        return SimpleNamespace(
            fail=lambda code: state.update(state="failed", errorCode=code),
            cancel=lambda: state.update(state="cancelled"),
        )

    return SimpleNamespace(provider=provider, hub=hub, start=start, provider_id=provider_id)


@pytest.mark.parametrize("terminal", ["TTS_DISABLED", "completed", "cancelled", "detach"])
def test_unstarted_reply_segments_release_background_fill_at_terminal(tmp_path, monkeypatch, terminal):
    from app.core_host.router import ConcurrentHostRouter
    from app.core_host.server import ControlDispatcher, HostConfig, TTS_CAPABILITY, run_host
    from app.storage.runtime_roots import RuntimeRoots

    generation = "tts-lifecycle"
    config_dir = tmp_path / "config"
    config_dir.mkdir()
    (config_dir / "voice_cache.json").write_text('{"schemaVersion":1,"idleFill":true}')
    application = Mock()
    application.call_service.side_effect = lambda _service, _method, payload: {
        "state": "failed", "requestId": payload["requestId"], "errorCode": "TTS_DISABLED",
    }
    application.chat.presentation_changed.return_value = {"accepted": True}
    monkeypatch.setattr(ControlDispatcher, "published_plugin_application", lambda self: application)
    monkeypatch.setattr(ControlDispatcher, "published_session",
                        lambda self: SimpleNamespace(character=SimpleNamespace(id="sakura")))

    def exercise(router):
        router._dispatcher._negotiated_capabilities = (TTS_CAPABILITY,)
        boundary = router._dispatcher._tts_boundary
        def request(name, **payload):
            return router._fixture_handler({"id": "request", "kind": "request", "name": name,
                "generationId": generation, "payload": {"generationId": generation, **payload}})

        for operation in ("reply", "other"):
            for index in range(3):
                assert boundary.authorize_segment(operation_id=operation, segment_index=index, text="语音",
                    tone="", portrait="", character_id="sakura", history_entry_id=operation)
        assert boundary.cache_status(0)["busy"]
        if terminal == "TTS_DISABLED":
            result = request("tts.synthesis.start", operationId="reply", segmentIndex=0)
            assert result["error"]["code"] == "TTS_DISABLED"
        elif terminal == "detach":
            assert boundary.authorize_segment(operation_id="background", segment_index=0, text="补齐",
                tone="", portrait="", character_id="sakura", history_entry_id="saved", background=True)
            assert request("host.interaction.detach")["ok"]
            assert boundary.cache_status(0)["busy"]
            boundary.release_unstarted("background")
        else:
            assert request("host.interaction.presented", operationId="reply", status=terminal)["ok"]
        if terminal != "detach":
            assert boundary.cache_status(0)["busy"]  # The other reply still owns its segments.
            assert request("host.interaction.presented", operationId="other", status="completed")["ok"]
        assert boundary.cache_status(0)["busy"] is False
        assert boundary.speech_character("sakura", background=True) == "sakura"

    monkeypatch.setattr(ConcurrentHostRouter, "run", exercise)
    run_host(io.BytesIO(), io.BytesIO(), HostConfig(RuntimeRoots(tmp_path, tmp_path), generation))


def test_hub_logs_terminal_failure_once_without_poll_noise(jobs) -> None:
    from unittest.mock import Mock

    logger = Mock()
    jobs.hub._logger = logger
    job = jobs.start("logging-request")
    for _ in range(20):
        assert jobs.hub.poll("logging-request")["state"] == "running"
    assert logger.mock_calls == []
    job.fail("TTS_RUNTIME_UNAVAILABLE")
    assert jobs.hub.poll("logging-request")["state"] == "failed"
    assert jobs.hub.poll("logging-request")["errorCode"] == "TTS_JOB_NOT_FOUND"
    logger.error.assert_called_once()
    assert logger.error.call_args.kwargs["fields"] == {
        "request_id": "logging-request", "provider": jobs.provider_id,
        "reason_code": "TTS_RUNTIME_UNAVAILABLE",
    }

@pytest.mark.parametrize("wait_error", ["SERVICE_METHOD_NOT_EXPORTED", "PROVIDER_DISCONNECTED"])
def test_hub_uses_legacy_poll_only_for_missing_wait_export(jobs, monkeypatch, wait_error):
    job = jobs.start()
    original_poll = jobs.provider.poll
    calls = []

    def wait(job_id):
        calls.append("wait")
        raise PluginApiError(wait_error)

    def poll(job_id):
        calls.append("poll")
        if calls.count("poll") == 2:
            job.fail("TTS_RUNTIME_UNAVAILABLE")
        return original_poll(job_id)

    monkeypatch.setattr(jobs.provider, "wait", wait)
    monkeypatch.setattr(jobs.provider, "poll", poll)
    result = jobs.hub.wait("request")
    if wait_error == "SERVICE_METHOD_NOT_EXPORTED":
        assert calls == ["wait", "poll", "poll"]
        assert result["errorCode"] == "TTS_RUNTIME_UNAVAILABLE"
    else:
        assert calls == ["wait"]
        assert result["errorCode"] == "TTS_PROVIDER_UNAVAILABLE"


@pytest.mark.parametrize("action", ["cancel", "unregister"])
def test_wait_wakes_while_provider_call_is_in_flight(jobs, monkeypatch, action):
    entered = threading.Event()
    release = threading.Event()
    original = jobs.provider.wait
    def delayed(job_id):
        entered.set()
        assert release.wait(3)
        return original(job_id)
    monkeypatch.setattr(jobs.provider, "wait", delayed)
    job = jobs.start()
    result = {}
    waiter = threading.Thread(target=lambda: result.update(jobs.hub.wait("request")))
    waiter.start()
    try:
        assert entered.wait(3)
        if action == "cancel":
            assert jobs.hub.cancel("request")["accepted"]
        else:
            jobs.hub.unregisterProvider(jobs.provider_id, jobs.hub._jobs["request"].service_key)
        waiter.join(2)
        assert result["state"] == "cancelled"
    finally:
        job.cancel()
        release.set()
        waiter.join(3)
