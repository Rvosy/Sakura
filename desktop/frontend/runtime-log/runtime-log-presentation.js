const SCOPES = new Set(["software", "tts", "plugins"]);
const SEVERITIES = new Set(["trace", "debug", "info", "warning", "error"]);
const MAX_RECORDS = 1000;
const INLINE_DETAIL_LABELS = new Set([
  "状态", "服务", "模型", "工具", "耗时", "总耗时", "音频时长", "数量", "进度", "分辨率",
  "当前版本", "目标版本", "检测到的版本",
]);
const TTS_LIFECYCLE_EVENTS = new Set([
  "tts.service.started",
  "tts.service.waiting_ready",
  "tts.service.ready",
  "tts.service.failed",
  "tts.weights.loading",
  "tts.weights.ready",
  "tts.weights.failed",
]);

function isObject(value) {
  return Boolean(value) && typeof value === "object" && !Array.isArray(value);
}

function text(value) {
  if (value == null) return "";
  if (typeof value === "string") return value;
  try { return JSON.stringify(value) ?? String(value); }
  catch { return Object.prototype.toString.call(value); }
}

// Negative IDs only identify damaged rows in the UI. Polling uses the server cursor.
let fallbackSequence = 0;
export function normalizeViewerRecord(value) {
  const row = isObject(value) ? value : {};
  const scopes = Array.isArray(row.scopes) ? row.scopes.filter(scope => SCOPES.has(scope)) : [];
  const details = (Array.isArray(row.details) ? row.details : [])
    .map(item => ({ label: text(item?.label), value: text(item?.value) }))
    .filter(item => item.label.trim() && item.value.trim());
  const record = {
    sequence: Number.isSafeInteger(row.sequence) && row.sequence > 0 ? row.sequence : --fallbackSequence,
    timestamp: text(row.timestamp),
    scopes: scopes.length ? scopes : ["software"],
    severity: SEVERITIES.has(row.severity) ? row.severity : "info",
    source: text(row.source) || "app",
    category: text(row.category) || "APP",
    eventCode: text(row.eventCode),
    message: text(row.message) || text(value) || String(value),
    details,
  };
  for (const key of ["pluginId", "pluginName", "correlationId"]) {
    const field = text(row[key]);
    if (field.trim()) record[key] = field;
  }
  return record;
}

export function normalizeViewerSnapshot(value) {
  const seen = new Set();
  const records = (Array.isArray(value?.records) ? value.records : []).slice(-MAX_RECORDS).map(raw => {
    const row = normalizeViewerRecord(raw);
    if (seen.has(row.sequence)) row.sequence = --fallbackSequence;
    seen.add(row.sequence);
    return row;
  });
  return {
    runId: text(value?.runId),
    latestSequence: Number.isSafeInteger(value?.latestSequence) && value.latestSequence >= 0
      ? value.latestSequence : Math.max(0, ...seen),
    resetRequired: value?.resetRequired === true,
    records,
    failedFiles: Array.isArray(value?.failedFiles) ? value.failedFiles.filter(name => typeof name === "string") : [],
  };
}

export function normalizeViewerBootstrap(value) {
  return {
    themeTokens: isObject(value?.themeTokens) ? value.themeTokens : {},
    snapshot: normalizeViewerSnapshot(value?.snapshot),
  };
}

export function applyViewerSnapshot(state, snapshot) {
  const replace = !state || snapshot.resetRequired || state.runId !== snapshot.runId;
  const records = replace
    ? snapshot.records.slice()
    : [
      ...state.records,
      ...snapshot.records.filter((record) => record.sequence < 0 || record.sequence > state.latestSequence),
    ].slice(-MAX_RECORDS);
  return Object.freeze({
    runId: snapshot.runId,
    latestSequence: Math.max(snapshot.latestSequence, replace ? 0 : state.latestSequence),
    records: Object.freeze(records),
    failedFiles: Object.freeze(snapshot.failedFiles.slice()),
  });
}

function collapseKey(record) {
  return JSON.stringify([
    record.source,
    record.pluginId || "",
    record.pluginName || "",
    record.scopes,
    record.severity,
    record.category,
    record.eventCode,
    record.message,
    record.details,
    record.correlationId || "",
  ]);
}

export function collapseViewerRecords(records, scope) {
  const collapsed = [];
  for (const record of records.filter((candidate) => candidate.scopes.includes(scope))) {
    const key = collapseKey(record);
    const previous = collapsed.at(-1);
    if (previous?.collapseKey === key) {
      previous.record = record;
      previous.repeatCount += 1;
      continue;
    }
    collapsed.push({
      collapseKey: key,
      record,
      repeatCount: 1,
      firstSequence: record.sequence,
    });
  }
  return collapsed;
}

export function viewerItemKey(item, scope) {
  return `${scope}:${item.firstSequence}`;
}

export function viewerScopeCounts(records) {
  return Object.freeze({
    software: records.filter((record) => record.scopes.includes("software")).length,
    tts: records.filter((record) => record.scopes.includes("tts")).length,
    plugins: records.filter((record) => record.scopes.includes("plugins")).length,
  });
}

export function filterViewerRecords(records, scope, mode = "all", pluginId = "", query = "") {
  const needle = query.trim().toLowerCase();
  return records.filter((record) => (
    record.scopes.includes(scope)
    && (!pluginId || record.pluginId === pluginId)
    && (!needle || [record.message, record.category, record.pluginId, record.pluginName, record.eventCode,
      record.correlationId, ...record.details.flatMap(({ label, value }) => [label, value])]
      .some(value => value?.toLowerCase().includes(needle)))
    && (mode === "all" || ["warning", "error"].includes(record.severity))
  ));
}

export function viewerProblemCount(records, scope, pluginId = "", query = "") {
  return filterViewerRecords(records, scope, "problems", pluginId, query).length;
}

export function viewerInlineSummary(record, limit = 3) {
  if (TTS_LIFECYCLE_EVENTS.has(record.eventCode)) {
    const elapsed = record.details.find((detail) => detail.label === "耗时");
    return elapsed ? `${elapsed.label} ${elapsed.value}` : "";
  }
  return record.details
    .filter((detail) => (
      INLINE_DETAIL_LABELS.has(detail.label)
      && !(record.eventCode.startsWith("ipc.request.") && detail.label === "状态")
      && !(detail.label === "工具" && record.message.includes(detail.value))
      && !(detail.label === "状态" && ["已完成", "已就绪", "已取消"].includes(detail.value))
    ))
    .slice(0, Math.max(0, limit))
    .map((detail) => `${detail.label} ${detail.value}`)
    .join(" · ");
}

export function viewerCopyText(item) {
  const { record, repeatCount = 1 } = item;
  const level = { trace: "跟踪", debug: "调试", info: "信息", warning: "警告", error: "错误" }[record.severity];
  const lines = [
    `[${record.timestamp}] [${record.category}] [${level}] ${record.message}`,
  ];
  lines.push(`来源：${record.source}`);
  if (record.pluginId) lines.push(`插件：${viewerPluginName(record)}`, `插件标识：${record.pluginId}`);
  const failure = viewerFailureText(record);
  if (failure) lines.push(`原始报错：${failure}`);
  if (record.eventCode) lines.push(`事件代码：${record.eventCode}`);
  for (const detail of record.details) {
    if (failure && ["诊断", "原始报错"].includes(detail.label)) continue;
    lines.push(`${detail.label}：${detail.value}`);
  }
  if (record.correlationId) lines.push(`关联编号：${record.correlationId}`);
  if (repeatCount > 1) lines.push(`连续重复：${repeatCount} 次`);
  return lines.join("\n");
}

export function viewerFailureText(record) {
  if (!["warning", "error"].includes(record.severity)) return "";
  const diagnostic = record.details.find(detail => ["诊断", "原始报错"].includes(detail.label))?.value;
  if (!diagnostic) return "";
  const type = record.details.find(detail => detail.label === "根因类型")?.value
    || record.details.find(detail => detail.label === "类型")?.value;
  return type && !diagnostic.startsWith(`${type}:`) && diagnostic !== type ? `${type}: ${diagnostic}` : diagnostic;
}


export function viewerPluginName(record) {
  return record.pluginName || record.pluginId || "未命名插件";
}

export function viewerPluginOptions(records) {
  const names = new Map();
  for (const record of records) {
    if (record.pluginId && record.scopes.includes("plugins")) names.set(record.pluginId, viewerPluginName(record));
  }
  return [...names].map(([id, name]) => ({ id, name }))
    .sort((a, b) => a.name.localeCompare(b.name, "zh-CN") || a.id.localeCompare(b.id));
}
