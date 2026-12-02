import assert from "node:assert/strict";
import test from "node:test";

import { normalizeComposerToolsSnapshot } from "../chat/composer-tool-dock.js";

function snapshot(tools = []) {
  return { schemaVersion: 1, coreGenerationId: "generation-a", tools };
}

function tool(overrides = {}) {
  return {
    id: "com.example.tools:browser",
    pluginId: "com.example.tools",
    toolId: "browser",
    label: "浏览器",
    description: "打开受控浏览器",
    icon: "globe",
    order: 20,
    ...overrides,
  };
}

test("composer keeps usable tools in extended and partially damaged lists", () => {
  const label = "长".repeat(100);
  const { tools } = normalizeComposerToolsSnapshot(snapshot([
    null, tool({ icon: "<svg>", callbackHandle: "private", label }), tool(),
    { id: "note", label: "记事", icon: "note" }, { id: "missing-label" },
  ]));
  assert.deepEqual(tools.map(item => [item.id, item.icon, item.label]),
    [["com.example.tools:browser", "sparkles", label], ["note", "sticky-note", "记事"]]);
  assert.equal(tools[0].callbackHandle, undefined);
});
