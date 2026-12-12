from __future__ import annotations

import json
import shutil
import threading
import wave
from pathlib import Path
from types import SimpleNamespace

import pytest

from app.plugin_sdk.sakura_tools import ToolRegistry
from app.core_host.plugin_runtime_application import PluginRuntimeApplication
from app.plugins.inventory import PluginInventory
from app.storage.runtime_roots import RuntimeRoots
from plugins.builtin.sakura_asr_hub.plugin import SakuraASRHub


def wav(path):
    with wave.open(str(path), "wb") as audio:
        audio.setparams((1, 2, 16000, 320, "NONE", "not compressed"))
        audio.writeframes(b"\x00\x00" * 320)


def test_hub_keeps_preparation_selection_and_rejects_restarted_scope():
    config = {"selectedProviderId": "engine.a", "language": "auto"}
    scopes = {"engine.a": "scope-a", "engine.b": "scope-b"}
    calls = []
    engines = {name: SimpleNamespace(status=lambda: {"available": True, "state": "ready", "configVersion": "v1"}, warmup=lambda: None, begin=lambda request: (calls.append(request) or "job"), poll=lambda _: {"state": "succeeded", "text": "result", "language": None}, cancel=lambda _: True) for name in scopes}
    audio = SimpleNamespace(verifyProvider=lambda provider, _: {"scopeId": scopes[provider]}, authorize=lambda audio, _: audio, revoke=lambda _: True)

    class BoundEngine:
        def __init__(self, key):
            self.key, self.scope = key, scopes[key]

        def __getattr__(self, method):
            def call(*args):
                if scopes[self.key] != self.scope:
                    raise RuntimeError("SERVICE_BINDING_EXPIRED")
                return getattr(engines[self.key], method)(*args)
            return call

    context = SimpleNamespace(config=SimpleNamespace(get=lambda: dict(config), update=config.update),
        get=lambda key: audio if key == "sakura.host.audio_input" else engines[key], bind=BoundEngine)
    hub = SakuraASRHub(context)
    for name in engines:
        context.caller_id = name
        hub.registerProvider({"providerId": name, "serviceKey": name, "label": name, "processingLocation": "local"})
    context.caller_id = None
    prepared = hub.status()
    hub.configure({"selectedProviderId": "engine.b"})
    assert hub.warmup("engine.a")["providerId"] == "engine.a"
    request = {"requestId": "request", "providerId": prepared["providerId"], "configVersion": prepared["configVersion"], "audio": {"resourceId": "audio"}, "language": "auto"}
    assert hub.begin(request)["providerId"] == "engine.a"
    assert hub.begin({**request, "requestId": "other"})["errorCode"] == "ASR_BUSY"
    scopes["engine.a"] = "restarted"
    assert hub.poll("request")["errorCode"] == "ASR_PROVIDER_UNAVAILABLE"
    assert hub.poll("request")["errorCode"] == "ASR_PROVIDER_UNAVAILABLE"
    assert len(calls) == 1


@pytest.mark.parametrize("raises", [False, True], ids=["returned-failure", "raised-failure"])
def test_hub_begin_keeps_failure_without_rebuilding_traceback_and_revokes_audio(raises):
    from sakura_provider_errors import provider_failure

    try:
        raise OSError("fixture model failed api_key=fixture-private-key")
    except OSError as error:
        source_error = error
        failure = provider_failure("ASR_MODEL_INVALID", error)

    def begin(_request):
        if raises:
            raise source_error
        return failure

    revoked = []
    engine = SimpleNamespace(status=lambda: {"available": True, "configVersion": "v1"}, begin=begin)
    audio = SimpleNamespace(verifyProvider=lambda *_: {"scopeId": "scope"},
        authorize=lambda audio, _: audio, revoke=revoked.append)
    hub = SakuraASRHub(SimpleNamespace(caller_id="engine", config=SimpleNamespace(get=lambda: {}),
        get=lambda key: audio if key == "sakura.host.audio_input" else None, bind=lambda _key: engine))
    hub.registerProvider({"providerId": "engine", "serviceKey": "engine", "label": "fixture", "processingLocation": "local"})
    result = hub.begin({"requestId": "request", "providerId": "engine", "configVersion": "v1", "audio": {"resourceId": "audio"}})
    assert result["state"] == "failed"
    assert result["errorCode"] == ("ASR_PROVIDER_FAILED" if raises else "ASR_MODEL_INVALID")
    assert result["diagnostics"]["cause_code"] == result["errorCode"]
    assert "fixture model failed" in result["diagnostics"]["diagnostic"]
    assert "fixture-private-key" not in str(result)
    if not raises:
        assert result["diagnostics"] == failure["diagnostics"]
    assert revoked == ["audio"]
    assert hub.poll("request") == result


def test_cancelled_jobs_do_not_require_a_later_consumer_poll_to_reclaim_capacity():
    config = {"selectedProviderId": "engine", "language": "auto"}
    engine = SimpleNamespace(status=lambda: {"available": True, "configVersion": "v1"}, begin=lambda _: "job", cancel=lambda _: True)
    audio = SimpleNamespace(verifyProvider=lambda *_: {"scopeId": "scope"}, authorize=lambda audio, _: audio, revoke=lambda _: True)
    hub = SakuraASRHub(SimpleNamespace(caller_id="engine", config=SimpleNamespace(get=lambda: config),
        get=lambda key: audio if key == "sakura.host.audio_input" else engine, bind=lambda _key: engine))
    hub.registerProvider({"providerId": "engine", "serviceKey": "engine", "label": "Fixture", "processingLocation": "local"})
    for i in range(80):
        request = {"requestId": f"request-{i}", "providerId": "engine", "configVersion": "v1", "audio": {"resourceId": f"audio-{i}"}}
        assert hub.begin(request)["state"] == "running"
        assert hub.cancel(request["requestId"])["accepted"]
    assert len(hub.jobs) <= 64


@pytest.mark.parametrize("caller", [None, "other.plugin"])
def test_registration_and_unregister_require_the_authenticated_provider_caller(caller):
    audio = SimpleNamespace(verifyProvider=lambda *_: {"scopeId": "scope"})
    context = SimpleNamespace(caller_id="engine", get=lambda _: audio)
    hub = SakuraASRHub(context)
    descriptor = {"providerId": "engine", "serviceKey": "engine.service", "label": "Original", "processingLocation": "local"}
    hub.registerProvider(descriptor)
    context.caller_id = caller
    with pytest.raises(ValueError, match="ASR_PROVIDER_IDENTITY_INVALID"):
        hub.registerProvider({**descriptor, "label": "Forged", "processingLocation": "remote"})
    with pytest.raises(ValueError, match="ASR_PROVIDER_IDENTITY_INVALID"):
        hub.unregisterProvider("engine", "engine.service")
    assert hub.providers["engine"]["label"] == "Original"


def test_official_hub_and_third_party_provider_cross_process_audio_contract(tmp_path, monkeypatch):
    from app.core_host import plugin_host_services

    logs = []
    monkeypatch.setattr(plugin_host_services, "log_message", lambda severity, message, **values: logs.append({"severity": severity, "message": message, **values}))
    root = Path(__file__).parents[2]
    distribution = tmp_path / "distribution"
    bundled = distribution / "plugins/builtin"
    bundled.mkdir(parents=True)
    (bundled.parent.parent / "VERSION").write_text("1.3.2", encoding="utf-8")
    shutil.copytree(root / "plugins/builtin/sakura_asr_hub", bundled / "sakura_asr_hub", ignore=shutil.ignore_patterns("native", "__pycache__"))
    for name in ("a", "b"):
        plugin = bundled / name
        plugin.mkdir()
        (plugin / "plugin.yaml").write_text(f"api: 4\nid: fixture.asr.{name}\nname: Fixture {name}\nversion: 1.0.0\nentry: plugin:Plugin\nenabled: true\nprovides: [fixture.asr.provider.{name}]\nrequires: [sakura.asr, sakura.host.audio_input]\n")
        (plugin / "plugin.py").write_text('''import wave
class Plugin:
    def setup(self, context):
        self.audio = context.get("sakura.host.audio_input")
        self.jobs = {}
        self.name = context.plugin_id
        self.key = self.name.replace("fixture.asr.", "fixture.asr.provider.")
        context.provide(self.key, self, exports=("status", "warmup", "begin", "poll", "cancel"))
        context.get("sakura.asr").registerProvider({"providerId":self.name,"serviceKey":self.key,"label":self.name,"processingLocation":"local"})
    def status(self):
        return {"available":True,"state":"ready","configVersion":"fixture-v1"}
    def warmup(self):
        return self.status()
    def begin(self, request):
        lease = self.audio.acquire(request["audio"]["resourceId"])
        try:
            with wave.open(lease["path"], "rb") as wav:
                assert wav.getframerate() == 16000
            self.jobs[request["requestId"]] = {"state":"succeeded","text":self.name,"language":None}
        finally:
            self.audio.release(lease["leaseId"])
        return request["requestId"]
    def poll(self, job):
        return self.jobs[job]
    def cancel(self, job):
        return False
''', encoding="utf-8")
    user = tmp_path / "user"
    user.mkdir()
    roots = RuntimeRoots(distribution, user)
    application = PluginRuntimeApplication(roots, "asr-process-test", ToolRegistry(), PluginInventory(roots).scan().runtime_specs)
    try:
        application.start()
        records = application.public_snapshot()["plugins"]
        assert all(item["state"] == "active" for item in records), records
        assert len({item["pid"] for item in records}) == 3
        application.call_service("sakura.asr", "configure", {"selectedProviderId": "fixture.asr.a"})
        status = application.call_service("sakura.asr", "status")
        identity = application.service_identity(status["serviceKey"])
        allocation = application.audio_input.allocate("recording", status["providerId"], status["serviceKey"], identity["scopeId"])
        wav(Path(allocation["path"]))
        audio = application.audio_input.commit(allocation["resourceId"])
        application.call_service("sakura.asr", "configure", {"selectedProviderId": "fixture.asr.b"})
        result = application.call_service("sakura.asr", "begin", {"requestId": "first", "providerId": status["providerId"], "configVersion": status["configVersion"], "audio": audio, "language": "auto"})
        assert result["state"] == "running", result
        result = application.call_service("sakura.asr", "poll", "first")
        assert result["text"] == "fixture.asr.a"
        assert application.call_service("sakura.asr", "poll", "first") == result
        for _ in range(20):
            application.call_service("sakura.asr", "status")
            application.call_service("sakura.asr", "poll", "first")
        assert application.audio_input.count == 0
        assert not Path(allocation["path"]).exists()
    finally:
        application.close()
    hub_logs = [item for item in logs if item.get("plugin_id") == "sakura.asr"]
    events = [item["fields"]["event"] for item in hub_logs]
    assert events.count("asr.hub.started") == 1
    assert events.count("asr.provider.registered") == 2
    assert events.count("asr.selection.changed") == 2
    assert events.count("asr.request.started") == events.count("asr.request.succeeded") == 1
    assert events.count("asr.hub.stopped") == 1
    assert len(hub_logs) == 8
    request_log = next(item for item in hub_logs if item["fields"]["event"] == "asr.request.succeeded")
    assert request_log["fields"]["request_id"] == "first"
    assert request_log["fields"]["provider_id"] == "fixture.asr.a"
    assert "text" not in json.dumps(hub_logs)
    assert str(allocation["path"]) not in json.dumps(hub_logs)


def test_hub_permission_wait_does_not_reduce_recording_budget(monkeypatch):
    from plugins.builtin.sakura_asr_hub import input_controller

    clock = [100.0]
    monkeypatch.setattr(input_controller, "monotonic", lambda: clock[0])
    cycle = threading.Event()
    class ObservedWake(threading.Event):
        def wait(self, timeout=None):
            cycle.set()
            return super().wait(timeout)
    audio = SimpleNamespace(
        verifyProvider=lambda *args: {"providerId": "test.asr", "scopeId": "scope"},
        create=lambda *args: {"resourceId": "resource", "path": "unused.wav"},
        revoke=lambda *args: None, producerDone=lambda *args: None,
    )
    hub = SimpleNamespace(audio=audio, load_settings=lambda: {"inputDeviceId": ""},
        status=lambda *args: {"providerId": "test.asr", "serviceKey": "test.service", "configVersion": "one", "state": "ready", "available": True},
        warmup=lambda *args: None, cancel=lambda *args: None, _log=lambda *args, **kwargs: None)
    controller = input_controller.InputController(hub)
    def dispatch(name):
        return controller.dispatch(name, {"recordingId": "permission"})
    try:
        dispatch("prepare")
        task = controller._tasks["permission"]
        task.changed = ObservedWake()
        assert cycle.wait(2)
        assert dispatch("poll")["state"] == "ready"
        dispatch("capture_target")
        clock[0] += 80
        assert dispatch("capture_ready")["state"] == "recording"
        clock[0] += 40
        cycle.clear()
        task.changed.set()
        assert cycle.wait(2)
        assert dispatch("poll")["state"] == "recording"
        dispatch("capture_discarded")
    finally:
        controller.close()
