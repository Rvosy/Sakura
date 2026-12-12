from __future__ import annotations

import json
import os
import shutil
import threading
import time
from pathlib import Path
from types import SimpleNamespace

from app.plugin_sdk.sakura_tools import ToolRegistry
from app.core_host.plugin_runtime_application import PluginRuntimeApplication
from app.core_host.tts_boundary import TTSBoundary
from app.plugins.inventory import PluginDesiredStateStore, PluginInventory
from app.storage.runtime_roots import RuntimeRoots


_CREDENTIAL = "0123456789abcdef0123456789abcdef"


_PROVIDER = """
import wave


class Plugin:
    def setup(self, context):
        self.jobs = {}
        self.artifacts = context.get("sakura.host.artifacts")
        key = "sakura.tts.provider." + NAME
        context.provide(key, self, exports=("status", "begin", "poll", "wait", "cancel"))
        hub = context.get("sakura.tts")
        hub.registerProvider({"providerId": "fixture." + NAME, "serviceKey": key, "label": NAME})
        context.effect(lambda: hub.unregisterProvider("fixture." + NAME, key))

    def status(self):
        return {"available": True}

    def begin(self, request):
        job = "job_" + request["requestId"]
        self.jobs[job] = self.artifacts.allocate({"mediaType": "audio/wav", "suffix": ".wav"})
        return job

    def wait(self, job):
        allocation = self.jobs.pop(job, None)
        if allocation is None:
            return {"state": "cancelled"}
        with wave.open(allocation["path"], "wb") as audio:
            audio.setparams((1, 2, 16000, 320, "NONE", ""))
            audio.writeframes(bytes(640))
        return {"state": "succeeded", "artifact": self.artifacts.commit(allocation["artifactId"])}

    poll = wait

    def cancel(self, job):
        return self.artifacts.release(self.jobs.pop(job)["artifactId"])
"""


def _runtime_root(tmp_path: Path) -> RuntimeRoots:
    repository = Path(__file__).parents[2]
    distribution = tmp_path / "distribution"
    bundled = distribution / "plugins/builtin"
    bundled.mkdir(parents=True)
    shutil.copy2(repository / "VERSION", distribution / "VERSION")
    shutil.copytree(repository / "plugins/builtin/sakura_tts_hub", bundled / "sakura_tts_hub")
    user = tmp_path / "user"
    selections = {}
    for name in ("first", "second"):
        plugin_id = f"fixture.{name}"
        installed = user / "plugins/user" / plugin_id
        installed.mkdir(parents=True)
        (installed / "plugin.yaml").write_text(
            f"api: 4\nid: {plugin_id}\nname: {name}\nversion: 1.0.0\nentry: plugin:Plugin\n"
            f"provides: [sakura.tts.provider.{name}]\nrequires: [sakura.tts, sakura.host.artifacts]\n",
            encoding="utf-8",
        )
        (installed / "plugin.py").write_text(f"NAME = {name!r}\n" + _PROVIDER, encoding="utf-8")
        PluginDesiredStateStore(user).set(plugin_id, True)
        selections[f"{name}-character"] = {"enabled": True, "provider": plugin_id}
    selection_dir = user / "data/plugins/sakura.tts"
    selection_dir.mkdir(parents=True)
    (selection_dir / "config.json").write_text(json.dumps({"selections": selections}), encoding="utf-8")
    return RuntimeRoots(distribution, user)


def _request(name: str, payload: dict[str, object]) -> dict[str, object]:
    return {
        "protocolMajor": 2,
        "protocolMinor": 2,
        "kind": "request",
        "generationId": "generation-third-party-hub",
        "generationCredential": _CREDENTIAL,
        "id": f"request-{time.monotonic_ns()}",
        "name": name,
        "payload": payload,
    }


def test_in_process_hub_waits_for_both_external_tts_providers(
    tmp_path: Path,
) -> None:
    roots = _runtime_root(tmp_path)
    application = PluginRuntimeApplication(
        roots,
        "generation-tts-v4",
        ToolRegistry(),
        PluginInventory(roots).scan().runtime_specs,
    )
    try:
        application.start()
        snapshot = application.public_snapshot()
        records = {item["pluginId"]: item for item in snapshot["plugins"]}
        assert set(records) == {
            "sakura.tts",
            "fixture.first",
            "fixture.second",
        }
        assert all(item["state"] == "active" for item in records.values())
        pids = {item["pid"] for item in records.values()}
        assert len(pids) == 3
        assert records["sakura.tts"]["pid"] == os.getpid()

        providers = application.call_service("sakura.tts", "listProviders")
        assert providers == [
            {
                "providerId": "fixture.first",
                "label": "first",
                "available": True,
            },
            {
                "providerId": "fixture.second",
                "label": "second",
                "available": True,
            },
        ]

        for request_id, character_id in (
            ("through-first", "first-character"),
            ("through-second", "second-character"),
        ):
            started = application.call_service("sakura.tts", "begin", {
                "requestId": request_id,
                "characterId": character_id,
                "text": "hello",
                "options": {"tone": "中性"},
            })
            assert started == {
                "state": "running",
                "requestId": request_id,
                "providerId": (
                    "fixture.first"
                    if character_id == "first-character"
                    else "fixture.second"
                ),
            }
            terminal = application.call_service("sakura.tts", "wait", request_id)
            assert terminal["state"] == "succeeded"
            application.release_committed_artifact(terminal["artifact"]["artifactId"])

        provider_job_id = application.call_service(
            "sakura.tts.provider.first",
            "begin",
            {
                "requestId": "provider-job-id",
                "characterId": "first-character",
                "text": "hello",
                "options": {},
            },
        )
        assert isinstance(provider_job_id, str) and provider_job_id.startswith("job_")
        application.call_service("sakura.tts.provider.first", "cancel", provider_job_id)
        terminal = application.call_service("sakura.tts.provider.first", "wait", provider_job_id)
        assert terminal == {"state": "cancelled"}
    finally:
        application.close()


def test_tts_provider_crash_leaves_hub_and_unrelated_provider_running(
    tmp_path: Path, monkeypatch,
) -> None:
    roots = _runtime_root(tmp_path)
    application = PluginRuntimeApplication(
        roots,
        "generation-tts-v4-crash",
        ToolRegistry(),
        PluginInventory(roots).scan().runtime_specs,
    )
    cleanup_started, finish_cleanup = threading.Event(), threading.Event()
    try:
        application.start()
        before = {
            item["pluginId"]: item
            for item in application.public_snapshot()["plugins"]
        }
        second_pid = before["fixture.second"]["pid"]
        job_id = application.call_service(
            "sakura.tts.provider.second",
            "begin",
            {
                "requestId": "crash-with-artifact",
                "characterId": "second-character",
                "text": "cancel me",
                "options": {},
            },
        )
        assert isinstance(job_id, str) and job_id.startswith("job_")
        deadline = time.monotonic() + 1
        while application._host_services.artifact_count != 1:  # noqa: SLF001
            assert time.monotonic() < deadline
            time.sleep(0.01)
        process = application._manager._records["fixture.second"].process
        terminate = process.terminate_after_transport_failure

        def held_cleanup():
            cleanup_started.set()
            assert finish_cleanup.wait(3)
            return terminate()

        monkeypatch.setattr(process, "terminate_after_transport_failure", held_cleanup)
        os.kill(second_pid, 9)
        assert cleanup_started.wait(3)
        exiting = next(item for item in application.public_snapshot()["plugins"]
                       if item["pluginId"] == "fixture.second")
        assert exiting["reasonCode"] == "PLUGIN_PROCESS_EXITING"
        # Files remain owned until the process tree has finished cleanup.
        assert application._host_services.artifact_count == 1
        finish_cleanup.set()
        deadline = time.monotonic() + 3
        while time.monotonic() < deadline:
            after = {
                item["pluginId"]: item
                for item in application.public_snapshot()["plugins"]
            }
            if after["fixture.second"]["reasonCode"] == "PLUGIN_PROCESS_EXITED":
                break
            time.sleep(0.02)
        else:
            raise AssertionError(application.public_snapshot())
        assert after["sakura.tts"]["state"] == "active"
        assert after["sakura.tts"]["pid"] == before["sakura.tts"]["pid"]
        assert after["fixture.first"]["state"] == "active"
        assert after["fixture.first"]["pid"] == before["fixture.first"]["pid"]
        assert application._host_services.artifact_count == 0  # noqa: SLF001
        assert application.call_service("sakura.tts", "status", "second-character")[
            "available"
        ] is False
        assert application.call_service("sakura.tts", "status", "first-character")[
            "available"
        ] is True
    finally:
        finish_cleanup.set()
        application.close()


def test_third_party_hub_replaces_official_hub_without_core_changes(
    tmp_path: Path,
) -> None:
    roots = _runtime_root(tmp_path)
    replacement = roots.user_root / "plugins" / "user" / "third_party_hub"
    replacement.mkdir(parents=True)
    (replacement / "plugin.yaml").write_text(
        """
api: 4
id: com.example.tts-hub
name: Third Party TTS Hub
version: 1.0.0
entry: plugin:Plugin
provides: [sakura.tts]
requires: []
""".strip(),
        encoding="utf-8",
    )
    (replacement / "plugin.py").write_text(
        """
class Hub:
    def __init__(self, context):
        self.context = context
        self.providers = {}
        self.jobs = {}

    def registerProvider(self, descriptor):
        self.providers[descriptor["providerId"]] = dict(descriptor)
        return {"registered": True}

    def unregisterProvider(self, provider_id, service_key):
        descriptor = self.providers.get(provider_id)
        removed = descriptor is not None and descriptor["serviceKey"] == service_key
        if removed:
            self.providers.pop(provider_id, None)
        return {"removed": removed}

    def status(self, _character_id):
        descriptor = self.providers.get("fixture.first")
        available = False
        if descriptor is not None:
            try:
                available = bool(self.context.get(descriptor["serviceKey"]).status()["available"])
            except Exception:
                available = False
        return {
            "configured": True,
            "enabled": True,
            "providerId": "fixture.first",
            "available": available,
            "providers": [{
                "providerId": "fixture.first",
                "label": "first",
                "available": available,
            }],
        }

    def begin(self, request):
        descriptor = self.providers["fixture.first"]
        job_id = self.context.get(descriptor["serviceKey"]).begin(request)
        self.jobs[request["requestId"]] = (descriptor["serviceKey"], job_id)
        return {
            "state": "running",
            "requestId": request["requestId"],
            "providerId": "fixture.first",
        }

    def poll(self, request_id):
        return self.result(request_id, "poll")

    def wait(self, request_id):
        return self.result(request_id, "wait")

    def result(self, request_id, method):
        service_key, job_id = self.jobs[request_id]
        result = getattr(self.context.get(service_key), method)(job_id)
        value = {
            **result,
            "requestId": request_id,
            "providerId": "fixture.first",
        }
        if result["state"] != "running":
            self.jobs.pop(request_id, None)
        return value

    def cancel(self, request_id):
        binding = self.jobs.get(request_id)
        accepted = False if binding is None else bool(
            self.context.get(binding[0]).cancel(binding[1])
        )
        return {"accepted": accepted, "requestId": request_id}

class Plugin:
    def setup(self, context):
        context.provide(
            "sakura.tts",
            Hub(context),
            exports=(
                "registerProvider",
                "unregisterProvider",
                "status",
                "begin",
                "poll",
                "wait",
                "cancel",
            ),
        )
""".strip(),
        encoding="utf-8",
    )
    PluginDesiredStateStore(roots.user_root).write({
        "sakura.tts": False,
        "fixture.first": True,
        "fixture.second": False,
        "com.example.tts-hub": True,
    })
    inventory = PluginInventory(roots).scan()
    replacement_record = next(
        item for item in inventory.records if item.plugin_id == "com.example.tts-hub"
    )
    assert replacement_record.source == "user"
    application = PluginRuntimeApplication(
        roots,
        "generation-third-party-hub",
        ToolRegistry(),
        inventory.runtime_specs,
    )
    session = SimpleNamespace(
        character=SimpleNamespace(id="first-character"),
    )
    boundary = TTSBoundary(
        "generation-third-party-hub",
        roots.user_root,
        session_provider=lambda: session,
        plugin_application_provider=lambda: application,
    )
    try:
        application.start()
        records = {
            item["pluginId"]: item
            for item in application.public_snapshot()["plugins"]
        }
        assert records["sakura.tts"]["state"] == "disabled"
        assert records["com.example.tts-hub"]["state"] == "active"
        assert records["fixture.first"]["state"] == "active"
        assert boundary.authorize_segment(
            operation_id="replacement-hub",
            segment_index=0,
            text="hello",
            tone="中性",
            portrait="default",
            character_id="first-character",
            history_entry_id="entry-replacement-hub",
        ) is True
        result = boundary.handle(
            _request(
                "tts.synthesis.start",
                {"operationId": "replacement-hub", "segmentIndex": 0},
            )
        )
        assert result["ok"] is True
    finally:
        boundary.close()
        application.close()
