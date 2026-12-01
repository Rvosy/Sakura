import assert from "node:assert/strict";
import test from "node:test";
import { createIcon } from "../core/icons.js";
import { browserFixture } from "./fixtures/plugin-settings-fixture.js";
import { createConnectionEditor } from "../settings/provider-editor.js";
import { createCharacterVisualSettings } from "../settings/character-visual-settings.js";
import { openDownloadSources } from "../settings/download-source-settings.js";

for (const [buttonText, operation] of [["获取模型列表", "list_models"], ["测试连接", "test_connection"]]) {
  test(`model ${operation} allows a connection without an API key`, async () => {
    const { document, window } = browserFixture();
    const calls = [], errors = [];
    const editor = createConnectionEditor({ document, window, createIcon,
      read: () => [{ id: "local", base_url: "http://192.168.1.20:8000/v1", models: ["local-model"] }],
      write() {}, cancel() {}, notify() {},
      probe: async (...args) => { calls.push(args); return { models: [] }; },
      onError: (error) => { if (error) errors.push(error); },
    });
    document.body.append(editor.element); editor.update();
    await editor.element.querySelectorAll("button").find(button => button.textContent === buttonText).fire("click");
    assert.equal(calls.length, 1);
    assert.equal(calls[0][0], operation);
    assert.deepEqual(calls[0][1].credential, { action: "keep", value: "" });
    assert.deepEqual(errors, []);
    editor.dispose();
  });
}

test("model probe forwards the original error and keeps its diagnostics out of the connection form", async () => {
  const { document, window } = browserFixture();
  const failure = new Error("MODEL_CONNECTION_FAILED", { cause: new Error("probe transport diagnostic") });
  const reports = [];
  const editor = createConnectionEditor({ document, window, createIcon,
    read: () => [{ id: "model-service", alias: "Fixture", base_url: "https://example.test/v1", configured: true, models: [] }],
    write() {}, cancel() {}, notify() {}, probe: async () => { throw failure; },
    onError: (error, message) => { if (error) reports.push({ error, message }); },
  });
  document.body.append(editor.element); editor.update();
  await editor.element.querySelectorAll("button").find(button => button.textContent === "获取模型列表").fire("click");
  assert.equal(reports.length, 1);
  assert.equal(reports[0].error, failure);
  assert.ok(reports[0].message);
  assert.doesNotMatch(editor.element.textContent, /MODEL_CONNECTION_FAILED|probe transport diagnostic/);
  editor.dispose();
});

for (const stage of ["read", "open"]) {
  test(`visual settings ${stage} failure keeps a brief status and forwards the original exception`, async () => {
    const { document } = browserFixture();
    for (const id of ["visualSelect", "visualStatus", "visualStatusText", "visualPluginAction", "visualConfigure"]) {
      const element = document.createElement(id === "visualSelect" ? "select" : "button"); element.id = id; document.body.append(element);
    }
    const failure = new Error("VISUAL_FIXTURE_FAILED", { cause: new Error("visual diagnostic") });
    const reports = [];
    const feature = createCharacterVisualSettings({ document, refreshSelect() {}, onDirty() {}, openPlugin() {},
      onError: (error) => reports.push(error),
      invoke: async (command) => {
        if (stage === "read" || command === "open_character_studio") throw failure;
        return { characterId: "alpha", defaultResourceId: "portrait", resources: [{ id: "portrait", name: "Portrait", reasonCode: "READY" }] };
      },
    });
    await feature.refresh("alpha");
    if (stage === "open") await document.getElementById("visualConfigure").fire("click");
    assert.deepEqual(reports, [failure]);
    assert.ok(document.getElementById("visualStatusText").textContent);
    assert.doesNotMatch(document.body.textContent, /VISUAL_FIXTURE_FAILED|visual diagnostic/);
    feature.dispose();
  });
}

test("download source save failure leaves the editor open and forwards the original error", async () => {
  const { document } = browserFixture();
  const failure = new Error("DOWNLOAD_SOURCE_FIXTURE_FAILED");
  const reports = [];
  await openDownloadSources({ document,
    invoke: async (command) => { if (command.endsWith("_get")) return []; throw failure; },
    notify: (...args) => reports.push(args),
  });
  const dialog = document.getElementById("download-sources-dialog");
  const save = dialog.querySelectorAll("button").find(button => button.textContent === "保存");
  await save.onclick();
  assert.deepEqual(reports, [[failure, "error"]]);
  assert.equal(dialog.open, true);
  assert.equal(save.disabled, false);
  assert.doesNotMatch(dialog.textContent, /DOWNLOAD_SOURCE_FIXTURE_FAILED/);
});

test("changing probe settings cancels discovery and preserves the saved-key action", async () => {
  const { document, window } = browserFixture();
  let profiles = [{ id: "local", alias: "Local", base_url: "https://example.test/v1",
    configured: true, credential_action: "keep", api_key: "", models: ["first"] }];
  let resolveProbe;
  let cancelled = 0;
  const errors = [];
  const editor = createConnectionEditor({ document, window, read: () => profiles, write: value => { profiles = value; },
    probe: () => new Promise(resolve => { resolveProbe = resolve; }), cancel: () => { cancelled++; },
    onError: error => errors.push(error), notify() {} });
  document.body.append(editor.element);
  const click = label => editor.element.querySelectorAll("button").find(button => button.textContent === label).fire("click");
  const fetching = click("获取模型列表");
  const key = editor.element.querySelector('[data-provider-field="api_key"]');
  key.value = "new-value";
  await key.fire("input");
  assert.equal(cancelled, 1);
  assert.equal(profiles[0].credential_action, "replace");
  key.value = "";
  await key.fire("input");
  assert.equal(profiles[0].credential_action, "keep");
  resolveProbe({ models: ["stale"] });
  await fetching;
  assert.equal(document.querySelector(".model-picker-dialog"), null);
  await click("清除凭据");
  assert.equal(profiles[0].credential_action, "clear");
  assert.equal(profiles[0].api_key, "");
  assert.deepEqual(errors, []);
  editor.dispose();
});

test("model test header summarizes the provider failure and opens its original diagnostic", async () => {
  const { document, window } = browserFixture();
  const cases = [
    [new Error("denied", { cause: { diagnostics: { http_status: 401 } } }), "测试失败 401"],
    [new Error("MODEL_PROBE_FAILED|API HTTP 404: model retired"), "测试失败 404"],
    [new Error("request expired", { cause: { code: "MODEL_READ_TIMEOUT" } }), "测试超时"],
    [new Error("model-429 is unavailable"), "测试失败"],
    [new Error("DNS lookup for timeout.example failed"), "测试失败"],
  ];
  let failure;
  const reports = [];
  const editor = createConnectionEditor({ document, window,
    read: () => [{ id: "local", alias: "Local", base_url: "https://example.test/v1", models: ["one"] }],
    write() {}, cancel() {}, notify() {}, probe: async () => { throw failure; },
    onError: error => reports.push(error),
  });
  document.body.append(editor.element);
  const header = editor.element.querySelector(".provider-detail-head");
  const run = header.querySelectorAll("button").find(button => button.textContent === "测试连接");
  for (const [error, label] of cases) {
    failure = error;
    await run.fire("click");
    const details = header.querySelector(".provider-test-status button");
    assert.equal(details.textContent, label);
    await details.fire("click");
    assert.equal(reports.at(-1), error);
  }
  const url = editor.element.querySelector('[data-provider-field="base_url"]');
  url.value = "https://new.test/v1";
  await url.fire("input");
  assert.equal(header.querySelector(".provider-test-status").hidden, true);
  editor.dispose();
});
