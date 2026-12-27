import json
import sys
from types import SimpleNamespace

import pytest

from app.core_host.screen_host import migrate_legacy_screen_settings
from app.storage.paths import StoragePaths
from plugins.builtin.sakura_screen_awareness.settings import ScreenAwarenessSettings, settings_descriptor
from plugins.builtin.sakura_screen_awareness.plugin import ScreenAwarenessRuntime


def test_partial_save_keeps_disabled_screen_capture_and_other_preferences():
    values = {"enabled": False, "checkIntervalMinutes": 7, "cooldownMinutes": 3,
              "batchLimit": 4, "resolution": "720p"}
    config = SimpleNamespace(get=lambda: dict(values), update=lambda patch: values.update(patch) or "applied")
    runtime = ScreenAwarenessRuntime(None, None, config)
    assert runtime.save_settings({"cooldownMinutes": 8}) == {"applicationState": "applied"}
    expected = {**values, "cooldownMinutes": 8}
    if sys.platform == "win32":
        expected["awayMinutes"] = 5
    assert runtime.load_settings() == expected


@pytest.mark.parametrize("legacy", ["enabled: false", "screen_context_enabled: false"])
def test_legacy_disabled_configuration_is_imported_without_rewriting_yaml(tmp_path, legacy):
    config = tmp_path / "config/system_config.yaml"
    config.parent.mkdir()
    original = f"config_version: 1\nscreen_awareness:\n  {legacy}\n  check_interval_minutes: 7\n  screen_context_resolution: 720p\n"
    config.write_text(original, encoding="utf-8")
    migrate_legacy_screen_settings(tmp_path)
    target = StoragePaths(tmp_path).plugin_data_for("sakura.screen_awareness") / "config.json"
    values = json.loads(target.read_text(encoding="utf-8"))
    assert ScreenAwarenessSettings.parse(values).values() == {
        "enabled": False, "checkIntervalMinutes": 7, "cooldownMinutes": 10,
        "batchLimit": 6, "resolution": "720p", "awayMinutes": 5,
    }
    values["enabled"] = True
    target.write_text(json.dumps(values), encoding="utf-8")
    migrate_legacy_screen_settings(tmp_path)
    assert json.loads(target.read_text(encoding="utf-8"))["enabled"] is True
    assert config.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("minutes", [-1, True, 121, "5"])
def test_invalid_away_timeout(minutes):
    with pytest.raises(ValueError):
        ScreenAwarenessSettings.parse({"awayMinutes": minutes})

@pytest.mark.parametrize("platform", ["win32", "darwin", "linux"])
def test_away_setting_matches_visible_fields(monkeypatch, platform):
    monkeypatch.setattr(sys, "platform", platform)
    runtime = ScreenAwarenessRuntime(None, None, SimpleNamespace(get=lambda: {"awayMinutes": 12}))
    fields = {field["key"] for field in settings_descriptor()["fields"]}
    assert set(runtime.load_settings()) == fields
    assert runtime.load_settings().get("awayMinutes") == (12 if platform == "win32" else None)
