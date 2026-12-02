import assert from "node:assert/strict";
import test from "node:test";

import {
  applyViewerSnapshot,
  collapseViewerRecords,
  filterViewerRecords,
  normalizeViewerSnapshot,
  viewerCopyText,
  viewerItemKey,
  viewerProblemCount,
  viewerScopeCounts,
  viewerPluginName,
  viewerPluginOptions,
  viewerInlineSummary,
  viewerFailureText,
} from "../runtime-log/runtime-log-presentation.js";

function record(sequence, overrides = {}) {
  return {
    source: "rust",
    sequence,
    timestamp: "2026-12-02 12:34:56",
    scopes: ["software"],
    severity: "info",
    category: "APP",
    eventCode: "shell.started",
    message: "Sakura 已启动",
    details: [],
    ...overrides,
  };
}

function snapshot(records, overrides = {}) {
  return {
    schemaVersion: 3,
    runId: "run-a",
    latestSequence: records.at(-1)?.sequence || 0,
    resetRequired: false,
    failedFiles: [],
    records,
    ...overrides,
  };
}

test("inline summaries avoid repeating tools and keep useful timing", () => {
  const tool = record(1, {eventCode: "tool.execution.finished", message: "工具执行完成：web_search",
    details: [{label: "耗时", value: "1.45 秒"}, {label: "工具", value: "web_search"}]});
  assert.equal(viewerInlineSummary(tool), "耗时 1.45 秒");
  const reply = record(2, {details: [{label: "总耗时", value: "41.14 秒"}]});
  assert.equal(viewerInlineSummary(reply), "总耗时 41.14 秒");
  const tts = record(3, {details: [{label: "状态", value: "已完成"},
    {label: "耗时", value: "1.44 秒"}, {label: "音频时长", value: "10.96 秒"}]});
  assert.equal(viewerInlineSummary(tts), "耗时 1.44 秒 · 音频时长 10.96 秒");
});

test("records without diagnostics keep their message and real causes remain intact", () => {
  const warning = record(1, {severity: "warning", message: "部分记录未保留"});
  assert.equal(viewerFailureText(warning), "");
  assert.ok(viewerCopyText({record: warning}).includes(warning.message));
  const error = {...warning, severity: "error"};
  assert.equal(viewerFailureText(error), "");
  const withCause = {...warning, details: [{label: "诊断", value: "connection reset\noriginal cause"}]};
  assert.equal(viewerFailureText(withCause), "connection reset\noriginal cause");
  assert.ok(viewerCopyText({record: withCause}).includes("connection reset\noriginal cause"));
});

test("unified snapshots filter plugins by trusted identity and preserve file failure status", () => {
  const one = record(1, { source: "plugin", pluginId: "fixture.one", pluginName: "长期记忆", scopes: ["plugins"],
    message: "<img src=x onerror=alert(1)>", eventCode: "runtime.message" });
  const two = record(2, { ...one, sequence: 2, pluginId: "fixture.two", severity: "error" });
  const debug = record(3, { ...one, sequence: 3, severity: "debug" });
  const state = applyViewerSnapshot(null, snapshot([one, two, debug], { failedFiles: ["plugins"] }));
  assert.deepEqual(state.failedFiles, ["plugins"]);
  assert.deepEqual(viewerScopeCounts(state.records), { software: 0, tts: 0, plugins: 3 });
  assert.deepEqual(filterViewerRecords(state.records, "plugins", "all", "fixture.one"), [one, debug]);
  assert.equal(viewerProblemCount(state.records, "plugins", "fixture.one"), 0);
  assert.equal(viewerProblemCount(state.records, "plugins", "fixture.two"), 1);
  assert.deepEqual(filterViewerRecords(state.records, "plugins", "problems", "fixture.one"), []);
  assert.deepEqual(filterViewerRecords(state.records, "plugins", "problems"), [two]);
  assert.equal(collapseViewerRecords([one, { ...one, sequence: 2, pluginId: "fixture.two" }], "plugins").length, 2);
  const copied = viewerCopyText({ record: one });
  assert.ok(copied.includes(one.pluginName));
  assert.match(copied, /<img src=x onerror=alert\(1\)>/);
  assert.deepEqual(applyViewerSnapshot(state, snapshot([], { latestSequence: 3 })).failedFiles, []);
});

test("incremental snapshots append once and reset snapshots replace stale state", () => {
  let state = applyViewerSnapshot(null, snapshot([record(1), record(2)]));
  state = applyViewerSnapshot(state, snapshot([record(3)], { latestSequence: 3 }));
  assert.deepEqual(state.records.map(({ sequence }) => sequence), [1, 2, 3]);

  state = applyViewerSnapshot(state, snapshot([record(9)], {
    runId: "run-b",
    latestSequence: 9,
    resetRequired: true,
  }));
  assert.equal(state.runId, "run-b");
  assert.deepEqual(state.records.map(({ sequence }) => sequence), [9]);
});

test("TTS completion details remain readable and copyable beyond 28 fields", () => {
  const fields = {
    audio_seconds: "10.5", backend: "cuda", bundle_source_commit: "release-commit",
    bundle_version: "0.1.0", bytes: "672044", elapsed_ms: "12656", engine_total_ms: "12636.18",
    event: "tts.operation.finished", frontend_ms: "14.916", gpt_ms: "606.05", gpu_driver: "610.62",
    gpu_name: "NVIDIA GeForce RTX 5070 Ti", inference_ms: "12632.11", language: "ja",
    outcome: "success", profile: "minimum-memory", provider_id: "sakura.tts.sakuratts",
    queue_ms: "0.0", redacted: "[REDACTED]", reference_cache: "memory", reference_ms: "230.839",
    request_ms: "12656.0", requested_backend: "cuda", rtf: "1.205", runtime_mode: "managed",
    sovits_ms: "6126.26", stage: "synthesis", synthesis_status: "completed", text_chars: "53",
  };
  const completion = record(1, {
    source: "plugin", pluginId: "sakura.tts.sakuratts", scopes: ["tts"], category: "TTS",
    eventCode: "runtime.message", message: "SakuraTTS 操作结束",
    details: Object.entries(fields).map(([label, value]) => ({ label, value })),
  });
  const state = applyViewerSnapshot(null, normalizeViewerSnapshot(snapshot([completion])));
  const rows = collapseViewerRecords(filterViewerRecords(state.records, "tts"), "tts");
  assert.equal(rows.length, 1);
  const copied = viewerCopyText(rows[0]);
  for (const [label, value] of Object.entries(fields)) assert.ok(copied.includes(`${label}：${value}`));
});

test("consecutive duplicate rows collapse and copied errors retain support details", () => {
  const error = {
    severity: "error",
    category: "API",
    eventCode: "api.request.failed",
    message: "模型请求失败",
    correlationId: "op:12345678",
    details: [
      { label: "诊断", value: "身份验证失败" },
      { label: "错误码", value: "MODEL_REQUEST_FAILED" },
    ],
  };
  const collapsed = collapseViewerRecords([record(1, error), record(2, error)], "software");
  assert.equal(collapsed.length, 1);
  assert.equal(collapsed[0].repeatCount, 2);
  const copied = viewerCopyText(collapsed[0]);
  for (const value of [error.message, error.eventCode, error.correlationId, ...error.details.map(detail => detail.value)]) {
    assert.ok(copied.includes(value));
  }
});

test("collapsed rows have distinct instance keys even when identical records are non-consecutive", () => {
  const repeated = {
    severity: "warning",
    eventCode: "runtime.degraded",
    message: "运行提醒",
  };
  const collapsed = collapseViewerRecords([
    record(1, repeated),
    record(2),
    record(3, repeated),
  ], "software");

  assert.equal(collapsed[0].collapseKey, collapsed[2].collapseKey);
  assert.notEqual(viewerItemKey(collapsed[0], "software"), viewerItemKey(collapsed[2], "software"));
});

test("screen captures at the same batch limit remain distinct and copy their progress", () => {
  const captures = [1, 2].map(sequence => record(sequence, {
    source: "plugin", pluginId: "sakura.screen_awareness", pluginName: "主动屏幕感知", scopes: ["plugins"],
    message: "[测试角色] 看了一眼屏幕（3/3）",
    details: [
      { label: "截图数量", value: "3" },
      { label: "截图上限", value: "3" },
      { label: "截图时间", value: `2026-10-05T00:0${sequence}:00Z` },
      { label: "说明", value: "已替换最早的一张截图" },
    ],
  }));
  const state = applyViewerSnapshot(null, snapshot(captures));
  const visible = filterViewerRecords(state.records, "plugins", "all", "sakura.screen_awareness");
  const rows = collapseViewerRecords(visible, "plugins");
  assert.equal(rows.length, 2);
  assert.match(viewerCopyText(rows[1]), /3\/3/);
  assert.match(viewerCopyText(rows[1]), /2026-10-05T00:02:00Z/);
  assert.equal(viewerProblemCount(state.records, "plugins"), 0);
});

test("plugin names drive display while TTS records stay exclusively in their own tab", () => {
  const memory = record(1, { source: "plugin", pluginId: "memory.internal", pluginName: "长期记忆", scopes: ["plugins"] });
  const voice = record(2, { source: "plugin", pluginId: "voice.internal", pluginName: "角色语音", scopes: ["tts"] });
  const state = applyViewerSnapshot(null, snapshot([memory, voice]));
  assert.deepEqual(viewerPluginOptions(state.records), [{ id: "memory.internal", name: "长期记忆" }]);
  assert.equal(viewerPluginName(memory), "长期记忆");
  assert.deepEqual(filterViewerRecords(state.records, "plugins"), [memory]);
  assert.deepEqual(filterViewerRecords(state.records, "tts"), [voice]);
  assert.deepEqual(viewerScopeCounts(state.records), { software: 0, plugins: 1, tts: 1 });
});

test("damaged rows and optional metadata survive refresh, search and problem filtering", () => {
  const input = snapshot(["原始行", null, record(7, { timestamp: "昨天", other: true, details: [
    { label: "操作编号", value: "" }, null, { label: "", value: "skip" }, { label: "次数", value: 0 },
  ] }), record(7, { category: "NET", severity: "warning", pluginName: "网络插件", correlationId: "任务 42",
    eventCode: "net.timeout", message: "连接失败", details: [{ label: "服务地址", value: { host: "example.org" } }] }),
    {sequence: -18, message: "最后一行"}], { latestSequence: 10 });
  const state = applyViewerSnapshot(null, normalizeViewerSnapshot(input));
  const rows = collapseViewerRecords(state.records, "software");
  assert.equal(rows.length, 5);
  assert.equal(new Set(rows.map(row => viewerItemKey(row, "software"))).size, 5);
  assert.deepEqual(rows[2].record.details, [{ label: "次数", value: "0" }]);
  assert.equal(rows[2].record.timestamp, "昨天");
  assert.equal(rows[0].record.message, "原始行");
  assert.equal(state.latestSequence, 10);
  for (const keyword of ["net", "网络插件", "TIMEOUT", "任务 42", "服务地址", "example.org", "连接失败"]) {
    assert.deepEqual(filterViewerRecords(state.records, "software", "problems", "", keyword), [rows[3].record]);
    assert.equal(filterViewerRecords(state.records, "plugins", "all", "", keyword).length, 0);
  }
});
