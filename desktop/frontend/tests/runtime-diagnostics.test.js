import assert from "node:assert/strict";
import test from "node:test";

import {
  createRuntimeDiagnostics,
  RUNTIME_DIAGNOSTICS_COMMAND,
  safeErrorText,
} from "../core/runtime-diagnostics.js";

test("diagnostic bounding retains both operation and root cause and removes Basic credentials", () => {
  const text = safeErrorText("model load\nAuthorization: Basic private-credential\n" + "frame\n".repeat(2000) + "ROOT CAUSE: disk full", 1024);
  assert.ok(text.length <= 1024);
  assert.ok(text.startsWith("model load"));
  assert.ok(text.endsWith("ROOT CAUSE: disk full"));
  assert.ok(text.includes("[truncated"));
  assert.ok(!text.includes("private-credential"));
});

test("status diagnostics and AggregateError members survive frontend reporting", async () => {
  const env = harness();
  const group = new AggregateError([new Error("first provider failed"), new Error("second provider failed")], "providers failed");
  env.listeners.get("unhandledrejection")({ reason: group });
  env.diagnostics.reportError({ code: "PLUGIN_CALL_FAILED", diagnostics: { diagnostic: "worker root cause", exception_stack: "worker.py:42" } });
  await env.diagnostics.flush();
  const entries = env.calls.find(([command]) => command === RUNTIME_DIAGNOSTICS_COMMAND)[1].entries;
  assert.ok(entries[0].exceptionChain.includes("first provider failed"));
  assert.ok(entries[0].exceptionChain.includes("second provider failed"));
  assert.ok(entries[1].diagnostic.includes("worker root cause"));
  assert.ok(entries[1].exceptionStack.includes("worker.py:42"));
});

function harness(handler = async () => ({ ok: true })) {
  const calls = [];
  const listeners = new Map();
  let timer = null;
  const nativeInvoke = async (command, args) => {
    calls.push([command, args]);
    if (command === RUNTIME_DIAGNOSTICS_COMMAND) return undefined;
    return handler(command, args);
  };
  const diagnostics = createRuntimeDiagnostics({
    invoke: nativeInvoke,
    now: (() => { let clock = 10; return () => ++clock; })(),
    setTimer(callback) { timer = callback; return 7; },
    clearTimer() { timer = null; },
    windowObject: {
      addEventListener(name, callback) { listeners.set(name, callback); },
      removeEventListener(name) { listeners.delete(name); },
    },
  });
  return {
    calls,
    diagnostics,
    listeners,
    timer: () => timer,
  };
}

test("a request interrupted by Core restart is cancelled while real transport failures stay visible", async () => {
  let failure = "GENERATION_INVALIDATED: Core generation is stopping";
  const env = harness(async () => { throw failure; });
  await assert.rejects(env.diagnostics.invoke("settings_asr_get"), error => error === failure);
  failure = "SETTINGS_TRANSPORT_UNAVAILABLE: Core exited with status 5";
  await assert.rejects(env.diagnostics.invoke("settings_asr_get"), error => error === failure);
  await env.diagnostics.flush();
  const entries = env.calls.find(([command]) => command === RUNTIME_DIAGNOSTICS_COMMAND)[1].entries;
  assert.ok(entries.some(entry => entry.outcome === "cancelled" && entry.level === "debug" && entry.diagnostic === "Core generation is stopping"));
  assert.ok(entries.some(entry => entry.outcome === "failed" && entry.level === "warning" && entry.diagnostic === "Core exited with status 5"));
});

test("coded invoke failures preserve only a bounded redacted diagnostic", async () => {
  const failure = "REQUEST_DEADLINE_EXCEEDED: Provider token=visible did not respond";
  const env = harness(async () => { throw failure; });
  await assert.rejects(env.diagnostics.invoke("chat_send", {}), (error) => error === failure);
  await env.diagnostics.flush();

  const [, payload] = env.calls.find(([command]) => command === RUNTIME_DIAGNOSTICS_COMMAND);
  assert.deepEqual(payload.entries.filter((entry) => entry.outcome === "failed"), [{
    level: "warning",
    event: "webview.command.failed",
    command: "chat_send",
    message: "chat_send 失败",
    outcome: "failed",
    code: "REQUEST_DEADLINE_EXCEEDED",
    diagnostic: "Provider token=[REDACTED] did not respond",
    elapsedMs: 1,
  }]);
});

test("new events keep free fields and optional operation IDs", async () => {
  const env = harness();
  for (const operationId of [undefined, "", "操作 / 7"]) {
    assert.ok(env.diagnostics.record({ event: "future.ready", message: "准备就绪", operationId,
      fields: { "业务字段": 42, prompt_tokens: 40, token: "private-secret" } }));
  }
  await env.diagnostics.flush();
  const [, {entries}] = env.calls.find(([command]) => command === RUNTIME_DIAGNOSTICS_COMMAND);
  assert.equal(entries.length, 3);
  assert.equal(entries[2].operationId, "操作 / 7");
  for (const entry of entries) {
    assert.equal(entry.level, "info");
    assert.equal(entry.message, "准备就绪");
    assert.deepEqual(entry.fields, { "业务字段": 42, prompt_tokens: 40, token: "[REDACTED]" });
  }
});

test("diagnostic transport failure never changes a successful product command", async () => {
  const result = { value: 9 };
  const calls = [];
  const diagnostics = createRuntimeDiagnostics({
    invoke: async (command, args) => {
      calls.push([command, args]);
      if (command === RUNTIME_DIAGNOSTICS_COMMAND) throw new Error("diagnostics unavailable");
      return result;
    },
    now: () => 1,
    setTimer: () => 1,
    clearTimer() {},
    windowObject: null,
  });

  assert.equal(await diagnostics.invoke("settings_tools_get"), result);
  await diagnostics.flush();
  assert.deepEqual(calls.map(([command]) => command), ["settings_tools_get"]);
});

for (const transportFails of [false, true]) {
  test(`dispose drains queued diagnostics after an in-flight ${transportFails ? "failed" : "successful"} send`, async () => {
    const batches = [];
    let finishFirst;
    let timer = null;
    const diagnostics = createRuntimeDiagnostics({
      invoke: (command, args) => {
        assert.equal(command, RUNTIME_DIAGNOSTICS_COMMAND);
        batches.push(args.entries);
        if (batches.length === 1) return new Promise((resolve, reject) => {
          finishFirst = () => transportFails ? reject(new Error("TRANSPORT_FAILED")) : resolve();
        });
        if (transportFails) return Promise.reject(new Error("TRANSPORT_FAILED"));
        return Promise.resolve();
      },
      setTimer: (callback) => { timer = callback; return 1; },
      clearTimer: () => { timer = null; },
      windowObject: null,
    });
    diagnostics.message("info", "first batch");
    const inFlight = diagnostics.flush();
    for (let count = 1; count <= 70; count += 1) {
      diagnostics.message("warning", "probe summary", { count });
    }
    diagnostics.dispose();
    assert.equal(batches.length, 1, "diagnostic sends remain serialized");
    finishFirst();
    await inFlight;
    assert.deepEqual(batches.map((batch) => batch.length), [1, 64, 7]);
    assert.deepEqual(batches.flat().filter((entry) => entry.fields?.count).map((entry) => entry.fields.count),
      Array.from({ length: 70 }, (_, index) => index + 1));
    assert.equal(batches.at(-1).at(-1).event, "webview.lifecycle.unloading");
    assert.equal(timer, null);
    await diagnostics.flush();
    assert.equal(batches.length, 3, "failed transport batches are dropped, not retried indefinitely");
    assert.equal(diagnostics.message("info", "after dispose"), false);
  });
}

test("custom messages are bounded and cleaned before IPC without changing plain HTML text", async () => {
  const env = harness();
  assert.equal(env.diagnostics.message("info", "中文".repeat(800), {
    nested: { password: "private-password", count: 2 },
    credential: "token=private-token", html: "<b>纯文本</b>",
  }), true);
  await env.diagnostics.flush();
  const [, payload] = env.calls.find(([command]) => command === RUNTIME_DIAGNOSTICS_COMMAND);
  const entry = payload.entries[0];
  assert.equal(entry.message, "中文".repeat(800));
  assert.equal(entry.fields.nested.count, 2);
  assert.equal(entry.fields.html, "<b>纯文本</b>");
  assert.ok(!JSON.stringify(payload).includes("private-"));
});

test("real errors retain original messages and frames with credentials redacted", async () => {
  const env=harness();
  const error=new TypeError("Cannot read properties of undefined");
  env.listeners.get("error")({error,filename:"http://tauri.localhost/settings/index.js",lineno:42,colno:7});
  const rejection=new Error("Connection refused token=PRIVATE_KEY_VALUE");
  rejection.cause = new Error("Cannot open C:/插件/runtime/python.exe at https://example.test/runtime?version=2");
  rejection.stack="Error: Connection refused token=PRIVATE_KEY_VALUE\n at send (tauri://localhost/chat/main.js:19:5)";
  env.listeners.get("unhandledrejection")({reason:rejection});
  env.listeners.get("error")({target:{src:"https://private.example/PRIVATE_PATH.js"}});
  await env.diagnostics.flush();
  const entries=env.calls.find(([c])=>c===RUNTIME_DIAGNOSTICS_COMMAND)[1].entries;
  assert.equal(entries[0].details.file,"desktop/frontend/settings/index.js");
  assert.match(entries[0].diagnostic,/Cannot read properties of undefined/);
  assert.match(entries[1].exceptionStack,/Connection refused/);
  assert.match(entries[1].exceptionChain,/C:\/插件\/runtime\/python.exe/);
  assert.match(entries[1].exceptionChain,/version=2/);
  assert.equal(entries[0].details.line,42);
  assert.equal(entries[0].details.causeType,"TypeError");
  assert.equal(entries[1].details.line,19);
  assert.equal(entries[2].details.stage,"resource");
  assert.equal(entries[2].details.file,undefined);
  assert.equal(JSON.stringify(entries).includes("PRIVATE"),false);
});

test("caught plugin exceptions retain causes and stages through the shared diagnostic transport", async () => {
  const env = harness();
  const cause = new TypeError("model shader failed token=private-value at C:\\Users\\private\\model.bin");
  const failure = new Error("renderer mount failed", { cause });
  assert.equal(env.diagnostics.reportError(failure, { command: "visual_renderer", stage: "visual.renderer.ready", code: "VISUAL_RENDERER_FAILED" }), true);
  assert.equal(env.diagnostics.reportError(failure, { command: "visual_renderer" }), false);
  await env.diagnostics.flush();
  const entries = env.calls.find(([command]) => command === RUNTIME_DIAGNOSTICS_COMMAND)[1].entries;
  assert.equal(entries.length, 1);
  assert.equal(entries[0].stage, "visual.renderer.ready");
  assert.equal(entries[0].code, "VISUAL_RENDERER_FAILED");
  assert.match(entries[0].diagnostic, /renderer mount failed/);
  assert.match(entries[0].exceptionChain, /model shader failed/);
  assert.ok(entries[0].exceptionChain.includes("C:\\Users\\private\\model.bin"));
  assert.match(entries[0].exceptionStack, /Caused by:/);
  assert.doesNotMatch(JSON.stringify(entries), /private-value/);
});

test("Studio polling remains debug and failed calls keep the method without request contents", async () => {
  let failed = false;
  const env = harness(async () => { if (failed) throw new Error("worker went away"); return {}; });
  await env.diagnostics.invoke("studio_request", { method: "studio.visual.catalog", params: { private: "private-body" } });
  failed = true;
  await assert.rejects(env.diagnostics.invoke("studio_request", { method: "studio.visual.open", params: { private: "private-body" } }));
  await env.diagnostics.flush();
  const entries = env.calls.find(([command]) => command === RUNTIME_DIAGNOSTICS_COMMAND)[1].entries;
  assert.ok(entries.filter(entry => entry.command === "studio.visual.catalog").every(entry => entry.level === "debug"));
  assert.match(entries.find(entry => entry.outcome === "failed").diagnostic, /worker went away/);
  assert.doesNotMatch(JSON.stringify(entries), /private-body/);
});

test("Core rejections keep a propagation breadcrumb without reporting the same failure again", async () => {
  const failure = {code: "VISUAL_RESOURCE_INVALID", message: "invalid expression label token=fixture-secret", fromCore: true};
  const env = harness(async () => { throw failure; });
  for (let attempt = 0; attempt < 2; attempt++) {
    await assert.rejects(env.diagnostics.invoke("studio_request", { method: "studio.character.publish" }),
      error => error === failure);
    assert.equal(env.diagnostics.reportError(failure, { command: "studio_action" }), false);
  }
  await env.diagnostics.flush();
  const entries = env.calls.find(([command]) => command === RUNTIME_DIAGNOSTICS_COMMAND)[1].entries;
  const failures = entries.filter(entry => entry.outcome === "failed");
  assert.equal(failures.length, 2, "separate actions each retain their propagation record");
  assert.ok(failures.every(entry => entry.level === "info" && entry.command === "studio.character.publish"));
  assert.ok(failures.every(entry => entry.code === "VISUAL_RESOURCE_INVALID"));
  assert.doesNotMatch(JSON.stringify(entries), /fixture-secret/);
});

test("native failures without a Core response envelope remain reportable", async () => {
  for (const failure of ["SETTINGS_CORE_UNAVAILABLE", "INVOKE_FAILED: connection lost", new TypeError("Cannot read label")]) {
    const env = harness(async () => { throw failure; });
    await assert.rejects(env.diagnostics.invoke("settings_voice_get"), error => error === failure);
    await env.diagnostics.flush();
    const entries = env.calls.find(([command]) => command === RUNTIME_DIAGNOSTICS_COMMAND)[1].entries;
    assert.equal(entries.find(entry => entry.outcome === "failed").level, "warning");
  }
});

test("oversized diagnostics keep a bounded frame and the structured exception location", async () => {
  const env = harness();
  const details = { stage: "javascript", file: "desktop/frontend/settings/index.js", line: 42 };
  env.diagnostics.record({
    event: "webview.error.unhandled", level: "error", code: "WEBVIEW_UNHANDLED_ERROR", details,
    message: "读取配置失败", diagnostic: "权限不足", fields: { payload: "很长的字段".repeat(20000) },
  });
  await env.diagnostics.flush();
  const [, {entries: [entry]}] = env.calls.find(([command]) => command === RUNTIME_DIAGNOSTICS_COMMAND);
  assert.ok(new TextEncoder().encode(JSON.stringify(entry)).length <= 32 * 1024);
  assert.equal(entry.message, "读取配置失败");
  assert.equal(entry.diagnostic, "权限不足");
  assert.deepEqual(entry.details, details);
});
