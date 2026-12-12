from __future__ import annotations

import json
from types import SimpleNamespace

from app.core_host.plugin_character import PluginCharacterStore
from plugins.builtin.sakura_sakuratts.plugin import character_voice


def test_legacy_path_spelling_is_declared_as_portable_resources(tmp_path):
    package = tmp_path / "characters/demo"
    (package / "voice/refs").mkdir(parents=True)
    (package / "voice/refs/ref.txt").write_text(" ./voice//neutral.wav |JA|hello|中性\n", encoding="utf-8")
    for name in ("gpt.ckpt", "sovits.pth", "neutral.wav"):
        (package / "voice" / name).write_bytes(b"fixture")
    extension = {
        "toneRefs": " ./voice//refs/ref.txt ",
        "gptModel": " ./voice//gpt.ckpt ",
        "sovitsModel": " ./voice//sovits.pth ",
    }
    manifest_path = package / "character.json"
    original = {"extensions": {"sakura.tts.gpt-sovits": extension}}
    manifest_path.write_text(json.dumps(original))
    owner = "sakura.tts.sakuratts"
    store = PluginCharacterStore(tmp_path)
    store._manifest_paths["demo"] = manifest_path
    character = SimpleNamespace(
        get=lambda cid: store.get(owner, cid),
        resolve_resource=store.resolve_resource,
        declare_resources=lambda cid, declaration: store.declare_resources(owner, cid, declaration),
    )

    voice = character_voice(character, "demo")
    audio_path = voice["ref_audio_path"]

    assert str(audio_path) == str(package / "voice/neutral.wav")
    saved = json.loads(manifest_path.read_text())
    declaration = saved.pop("extensionResources")[owner]
    assert saved == original
    assert set(declaration["paths"]) == {
        "voice/refs/ref.txt", "voice/gpt.ckpt", "voice/sovits.pth", "voice/neutral.wav",
    }
