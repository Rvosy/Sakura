from __future__ import annotations

import json
import shutil
from pathlib import Path

from tests.integration import test_core_host_real_chat_integration as real_chat_fixture
from tests.integration.test_core_host_real_chat_integration import (
    CAPABILITIES,
    GENERATION_ID,
    REPO_ROOT,
    _configure_app_root,
    _exchange,
    _request,
    _start_provider,
    _stop,
    _stop_provider,
)


def test_user_plugin_model_slot_saves_in_one_phase_without_restarting_plugin(
    tmp_path: Path,
    monkeypatch,
    assistant_dependencies,
) -> None:
    from app.plugin_sdk.sakura_tools import ToolRegistry
    from app.core_host.plugin_application import PluginApplicationHost
    from app.core_host.provider_settings import ProviderSettingsBoundary
    from app.plugins.dependencies import PluginDependencyRoots
    from app.plugins.inventory import PluginDesiredStateStore
    from app.storage.runtime_roots import RuntimeRoots

    app_root = _configure_app_root(tmp_path, 9)
    distribution_root = tmp_path / "distribution"
    distribution_root.mkdir()
    shutil.copy2(REPO_ROOT / "VERSION", distribution_root / "VERSION")
    plugin = app_root / "plugins/user/fixture.memory"
    plugin.mkdir(parents=True)
    (plugin / "plugin.yaml").write_text(
        "api: 4\nid: fixture.memory\nname: Memory\nversion: 1.0.0\nentry: plugin:Plugin\n"
        "provides: []\nrequires: [sakura.host.model_slots.v2]\n",
        encoding="utf-8",
    )
    (plugin / "plugin.py").write_text("""
class Plugin:
    def setup(self, context):
        def save(selection):
            context.config.update({"curationModelRef": selection})
            return {"applicationState": "applied"}

        context.get("sakura.host.model_slots.v2").register(
            {"slotId": "curation", "label": "Memory", "description": "",
             "modelKind": "chat_completion", "required": False, "order": 30},
            load=lambda: context.config.get().get("curationModelRef", {}),
            save=save,
        )
""", encoding="utf-8")
    PluginDesiredStateStore(app_root).set("fixture.memory", True)
    service_key = "sakura.model.openai_compatible"
    shutil.copytree(
        REPO_ROOT / "plugins" / "builtin" / "sakura_model_openai_compatible",
        distribution_root / "plugins" / "builtin" / "sakura_model_openai_compatible",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
    )
    verified_root = PluginDependencyRoots.verified_root
    monkeypatch.setattr(
        PluginDependencyRoots,
        "verified_root",
        lambda self, plugin_id, *args, **kwargs: (
            assistant_dependencies if plugin_id == service_key
            else verified_root(self, plugin_id, *args, **kwargs)
        ),
    )
    api_path = app_root / "config" / "api.yaml"
    api_before = api_path.read_bytes()
    first_application = PluginApplicationHost(
        RuntimeRoots(distribution_root, app_root),
        "generation-before-provider-save",
        ToolRegistry(),
    )
    first_application.start()
    first_boundary = ProviderSettingsBoundary(
        GENERATION_ID,
        app_root,
        plugin_application_provider=lambda: first_application,
    )
    first_boundary.enable()
    try:
        current = first_boundary.handle(
            _request("model-slots-before", "settings.provider_model.get", {})
        )["payload"]
        identities = [slot["identity"] for slot in current["model_slots"]]
        assert "plugin:fixture.memory:curation" in identities
        assert current["schema_version"] == 2
        assert current["providers"][0]["serviceKey"] == service_key
        assert "LOCAL_TEST_KEY" not in json.dumps(current)
        draft = {
            "model_slots": {
                slot["identity"]: dict(slot["selection"])
                for slot in current["model_slots"]
            },
        }
        selection = {
            "serviceKey": service_key,
            "profileId": "fixture",
            "modelId": "fixture-model",
        }
        draft["model_slots"]["plugin:fixture.memory:curation"] = selection
        before = first_application._manager.snapshot()
        plugin_pid = next(
            item["pid"]
            for item in before["plugins"]
            if item["pluginId"] == "fixture.memory"
        )
        assert plugin_pid is not None
        saved = first_boundary.handle(
            _request(
                "model-slots-single-phase",
                "settings.provider_model.save",
                {"draft": draft},
            )
        )
        assert saved["ok"] is True
        assert saved["payload"]["change_plan"] == "applied"
        assert saved["payload"]["save_state"] == "complete"
        assert saved["payload"]["saved_slots"] == [
            "core:chat",
            "core:vision_chat",
            "plugin:fixture.memory:curation"
        ]
        after = first_application._manager.snapshot()
        assert next(
            item["pid"]
            for item in after["plugins"]
            if item["pluginId"] == "fixture.memory"
        ) == plugin_pid
        config = app_root / "data/plugins/fixture.memory/config.json"
        assert json.loads(config.read_text(encoding="utf-8"))["curationModelRef"] == selection
        refreshed = first_boundary.handle(
            _request("model-slots-after", "settings.provider_model.get", {})
        )["payload"]
        assert next(
            slot["selection"] for slot in refreshed["model_slots"]
            if slot["identity"] == "plugin:fixture.memory:curation"
        ) == selection
        assert api_path.read_bytes() == api_before
    finally:
        first_boundary.close()
        first_application.close()


def test_plugin_settings_without_negotiation_fails_closed_without_opening_memory_storage(
    tmp_path: Path,
) -> None:
    provider, provider_thread = _start_provider("complete")
    app_root = _configure_app_root(tmp_path, provider.server_address[1])
    distribution_root = tmp_path / "distribution"
    (distribution_root / "app").mkdir(parents=True)
    shutil.copy2(REPO_ROOT / "VERSION", distribution_root / "VERSION")
    process = real_chat_fixture._start_host(app_root, distribution_root=distribution_root)
    try:
        hello = _request(
            "plain-hello",
            "system.hello",
            {
                "protocol": {"major": 2, "minMinor": 2, "maxMinor": 2},
                "requiredCapabilities": CAPABILITIES,
                "optionalCapabilities": ["transport.concurrent-router"],
            },
        )
        _exchange(process, hello)
        _exchange(process, _request("plain-initialize", "core.initialize", {}))
        response = _exchange(
            process,
            _request("denied-memory", "plugins.settings.get", {}),
        )
        assert response["ok"] is False
        assert response["error"]["code"] == "CAPABILITY_NEGOTIATION_FAILED"
        _exchange(process, _request("plain-shutdown", "system.shutdown", {}))
        process.wait(timeout=5)
        assert process.returncode == 0
        assert not (app_root / "data" / "memory" / "qdrant").exists()
        plugin_data = app_root / "data" / "plugins" / "sakura.memory.mem0"
        assert not plugin_data.exists() or not any(plugin_data.iterdir())
    finally:
        _stop(process)
        _stop_provider(provider, provider_thread)
