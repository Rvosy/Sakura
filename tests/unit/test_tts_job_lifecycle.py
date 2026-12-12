from __future__ import annotations

import io
import threading
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from app.core_host.plugin_artifacts import MAX_ARTIFACTS_PER_PLUGIN, PluginArtifactStore
from app.core_host.tts_boundary import _PluginSynthesisHandle
from app.plugins.sakura_plugin_sdk import PluginApiError, PluginContext
from plugins.optional.sakura_genie import plugin as genie
from plugins.optional.sakura_gpt_sovits import plugin as gpt
from plugins.builtin.sakura_tts_hub.plugin import SakuraTTSHub


@pytest.fixture(params=[genie, gpt], ids=["genie", "gpt-sovits"])
def jobs(request: pytest.FixtureRequest, tmp_path: Path):
    module = request.param
    store = PluginArtifactStore(tmp_path, "generation-jobs")
    context = PluginContext(
        plugin_id=module.PROVIDER_ID,
        plugin_root=tmp_path / "plugin",
        data_dir=tmp_path / "private",
        remote_call=lambda _key, method, args: getattr(store, method)(*args),
        remote_request=lambda *_args: None,
    )
    artifacts = context.get("sakura.host.artifacts")
    provider_type = genie.GenieProvider if module is genie else gpt.GPTSoVITSProvider
    provider = provider_type.__new__(provider_type)
    provider._jobs = {}
    provider._jobs_lock = threading.RLock()

    def begin(values):
        job_id = f"job_{values['requestId']}"
        provider._jobs[job_id] = module._Job(context, artifacts, values, None)
        return job_id

    # Exercise the actual Job/Provider/Hub ownership without an external engine.
    provider.begin = begin
    provider.status = lambda: {"available": True}
    hub = SakuraTTSHub(
        SimpleNamespace(get=lambda _key: provider, bind=lambda _key: provider),
        SimpleNamespace(get=lambda: {"selections": {"fixture": {"enabled": True, "provider": module.PROVIDER_ID}}}),
    )
    hub.registerProvider({
        "providerId": module.PROVIDER_ID,
        "serviceKey": module.SERVICE_KEY,
        "label": "Fixture",
    })
    application = SimpleNamespace(
        call_service=lambda _key, method, *args, **_kwargs: getattr(hub, method)(*args)
    )

    def start(request_id="request"):
        assert hub.begin({
            "requestId": request_id,
            "characterId": "fixture",
            "text": "fixture",
            "options": {},
        })["state"] == "running"
        return provider._jobs[f"job_{request_id}"]

    try:
        yield SimpleNamespace(
            context=context, store=store, provider=provider, hub=hub,
            application=application, start=start, provider_id=module.PROVIDER_ID,
        )
    finally:
        for job in provider._jobs.values():
            if not job._writer_done.is_set():
                job.fail("TTS_SYNTHESIS_CANCELLED")
        context.close()
        store.clear()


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


def test_repeated_cancel_releases_queued_artifacts_before_terminal_poll(jobs) -> None:
    count = MAX_ARTIFACTS_PER_PLUGIN + 4
    for index in range(count):
        request_id = f"request_{index}"
        jobs.start(request_id)
        handle = _PluginSynthesisHandle(jobs.application, request_id, jobs.provider_id)
        assert handle.cancel()
        assert jobs.store.count == 0
        assert jobs.context._effects == []

    # Only the late-readable terminal records remain; they no longer consume slots.
    assert len(jobs.provider._jobs) == len(jobs.hub._jobs) == count
    for index in range(count):
        assert jobs.hub.poll(f"request_{index}")["state"] == "cancelled"
    assert jobs.provider._jobs == jobs.hub._jobs == {}


@pytest.mark.parametrize("cancel", [False, True], ids=["failed", "cancelled"])
def test_active_job_releases_artifact_only_after_writer_finishes(jobs, cancel: bool) -> None:
    job = jobs.start()
    assert job.mark_started()
    job.output_path.write_bytes(b"partial audio")
    if cancel:
        assert jobs.hub.cancel("request")["accepted"]
        assert jobs.store.count == 1
        assert job.output_path.read_bytes() == b"partial audio"
        assert jobs.hub.wait("request")["state"] == "cancelled"

    job.fail("TTS_RUNTIME_UNAVAILABLE")

    assert jobs.store.count == 0
    assert not job.output_path.exists()
    assert jobs.context._effects == []
    if not cancel:
        terminal = jobs.hub.wait("request")
        assert terminal["state"] == "failed"
        assert terminal["errorCode"] == "TTS_RUNTIME_UNAVAILABLE"


def test_cancel_racing_with_successful_writer_releases_unpublished_audio(jobs) -> None:
    job = jobs.start()
    assert job.mark_started()
    assert jobs.hub.cancel("request")["accepted"]
    job.output_path.write_bytes(b"late audio")

    job.succeed()

    assert jobs.store.count == 0
    assert not job.output_path.exists()
    assert jobs.context._effects == []
    assert jobs.hub.poll("request")["state"] == "cancelled"


def test_rejected_late_cancel_preserves_success_and_transferred_artifact(
    jobs, monkeypatch: pytest.MonkeyPatch
) -> None:
    job = jobs.start()
    assert job.mark_started()
    job.output_path.write_bytes(b"complete audio")
    job.succeed()

    assert not jobs.hub.cancel("request")["accepted"]
    assert jobs.store.count == 1
    committed = threading.Event()
    release_commit = threading.Event()
    original_commit = jobs.store.commit

    def commit(*args):
        value = original_commit(*args)
        committed.set()
        assert release_commit.wait(2)
        return value

    monkeypatch.setattr(jobs.store, "commit", commit)
    terminal = {}
    poller = threading.Thread(target=lambda: terminal.update(jobs.hub.poll("request")))
    poller.start()
    try:
        assert committed.wait(2)
        assert not jobs.hub.cancel("request")["accepted"]
        assert job.output_path.read_bytes() == b"complete audio"
    finally:
        release_commit.set()
        poller.join(2)
    assert not poller.is_alive()
    assert terminal["state"] == "succeeded"
    artifact_id = terminal["artifact"]["artifactId"]
    assert jobs.store.resolve_committed_by_id(artifact_id).path.read_bytes() == b"complete audio"
    assert jobs.context._effects == []
    job.close()
    assert jobs.store.count == 1
    assert jobs.store.release(jobs.provider_id, artifact_id)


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
