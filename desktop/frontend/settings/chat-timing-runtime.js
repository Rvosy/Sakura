import { clampSetting, settingLimits } from "../core/setting-values.js";

const DEFAULT_LIMITS = {"subtitleTypingIntervalMs": [5, 200, 28], "replySegmentPauseMs": [0, 3000, 160], "silentSegmentPauseMs": [0, 10000, 2000]};
const FIELDS = Object.freeze({
  subtitleTypingIntervalMs: "subtitleTypingInterval",
  replySegmentPauseMs: "replySegmentPause",
  silentSegmentPauseMs: "silentSegmentPause",
});

const clone = (value) => JSON.parse(JSON.stringify(value));
const stable = (value) => JSON.stringify(value);

export function validateChatTimingValues(values, limits) {
  if (!values || typeof values !== "object" || Array.isArray(values)) {
    throw new Error("聊天表现时间设置格式无效");
  }
  const normalized = {};
  for (const field of Object.keys(FIELDS)) {
    const limit = limits?.[field];
    const value = values[field];
    if (
      !Array.isArray(limit)
      || limit.length !== 3
      || !limit.every(Number.isSafeInteger)
      || !Number.isSafeInteger(value)
      || value < limit[0]
      || value > limit[1]
    ) throw new Error(`聊天表现时间字段超出允许范围：${field}`);
    normalized[field] = value;
  }
  return Object.freeze(normalized);
}

export function validateChatTimingSnapshot(snapshot) {
  if (
    snapshot?.schemaVersion !== 1
    || !Number.isSafeInteger(snapshot.windowGeneration)
    || snapshot.windowGeneration < 1
  ) throw new Error("不支持的聊天表现时间设置响应");
  const limits = settingLimits(DEFAULT_LIMITS, snapshot.limits);
  const values = Object.fromEntries(Object.entries(limits).map(([field, range]) =>
    [field, clampSetting(snapshot.values?.[field], range)]));
  return Object.freeze({
    ...snapshot, limits, values,
  });
}

export function createChatTimingController({ document, invoke, onDirty }) {
  let snapshot = null;
  let baseline = null;
  let draft = null;
  let disposed = false;

  function fill(values) {
    for (const [field, id] of Object.entries(FIELDS)) {
      const input = document.getElementById(id);
      const limit = snapshot.limits[field];
      input.min = String(limit[0]);
      input.max = String(limit[1]);
      input.value = String(values[field]);
    }
  }

  function read() {
    return Object.fromEntries(Object.entries(FIELDS).map(([field, id]) => {
      const value = document.getElementById(id).value.trim();
      return [field, value === "" ? NaN : Number(value)];
    }));
  }

  function changed() {
    if (disposed) return;
    // An in-progress number edit may be empty or out of range. Keep it dirty and
    // validate at save time, without turning an input event into a global error.
    draft = read();
    onDirty();
  }

  return Object.freeze({
    initialize(input) {
      snapshot = validateChatTimingSnapshot(input);
      baseline = clone(snapshot.values);
      draft = clone(baseline);
      fill(draft);
      for (const id of Object.values(FIELDS)) {
        document.getElementById(id).addEventListener("input", changed);
      }
      onDirty();
    },
    isDirty: () => Boolean(baseline && stable(draft) !== stable(baseline)),
    async save() {
      if (!snapshot) throw new Error("聊天表现时间设置尚未加载");
      draft = read();
      const values = validateChatTimingValues(draft, snapshot.limits);
      const result = await invoke("settings_chat_presentation_timing_save", {
        windowGeneration: snapshot.windowGeneration,
        values: clone(values),
      });
      baseline = clone(validateChatTimingValues(result, snapshot.limits));
      draft = clone(baseline);
      fill(draft);
      onDirty();
      return result;
    },
    discard() {
      if (!baseline) return;
      draft = clone(baseline);
      fill(draft);
      onDirty();
    },
    dispose() {
      disposed = true;
    },
  });
}
