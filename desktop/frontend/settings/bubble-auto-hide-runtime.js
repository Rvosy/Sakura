import { settingBoolean, clampSetting, settingLimits } from "../core/setting-values.js";

const DEFAULT_LIMITS = {"autoHideDelaySeconds": [1, 120, 5]};
const clone = (value) => JSON.parse(JSON.stringify(value));
const stable = (value) => JSON.stringify(value);

export function validateBubbleAutoHideValues(values, limits) {
  const limit = limits?.autoHideDelaySeconds;
  if (
    !values
    || typeof values !== "object"
    || Array.isArray(values)
    || typeof values.autoHideEnabled !== "boolean"
    || !Array.isArray(limit)
    || limit.length !== 3
    || !limit.every(Number.isSafeInteger)
    || !Number.isSafeInteger(values.autoHideDelaySeconds)
    || values.autoHideDelaySeconds < limit[0]
    || values.autoHideDelaySeconds > limit[1]
  ) throw new Error("气泡自动隐藏设置格式无效");
  return Object.freeze({
    autoHideEnabled: values.autoHideEnabled,
    autoHideDelaySeconds: values.autoHideDelaySeconds,
  });
}

export function validateBubbleAutoHideSnapshot(snapshot) {
  if (
    snapshot?.schemaVersion !== 1
    || !Number.isSafeInteger(snapshot.windowGeneration)
    || snapshot.windowGeneration < 1
  ) throw new Error("不支持的气泡自动隐藏设置响应");
  const limits = settingLimits(DEFAULT_LIMITS, snapshot.limits);
  const values = {
    autoHideEnabled: settingBoolean(snapshot.values?.autoHideEnabled, true),
    autoHideDelaySeconds: clampSetting(snapshot.values?.autoHideDelaySeconds, limits.autoHideDelaySeconds),
  };
  return Object.freeze({
    ...snapshot, limits, values,
  });
}

export function createBubbleAutoHideSettingsController({ document, invoke, onDirty }) {
  let snapshot = null;
  let baseline = null;
  let draft = null;
  let disposed = false;
  const enabled = document.getElementById("bubbleAutoHide");
  const delay = document.getElementById("bubbleAutoHideDelay");

  function fill(values) {
    const limit = snapshot.limits.autoHideDelaySeconds;
    enabled.checked = values.autoHideEnabled;
    delay.min = String(limit[0]);
    delay.max = String(limit[1]);
    delay.value = String(values.autoHideDelaySeconds);
    delay.disabled = !values.autoHideEnabled;
  }

  function read() {
    const value = delay.value.trim();
    return {
      autoHideEnabled: enabled.checked,
      autoHideDelaySeconds: value === "" ? NaN : Number(value),
    };
  }

  function changed() {
    if (disposed) return;
    // Keep incomplete edits in the draft; only saving requires a valid delay.
    draft = read();
    delay.disabled = !draft.autoHideEnabled;
    onDirty();
  }

  return Object.freeze({
    initialize(input) {
      snapshot = validateBubbleAutoHideSnapshot(input);
      baseline = clone(snapshot.values);
      draft = clone(baseline);
      fill(draft);
      enabled.addEventListener("change", changed);
      delay.addEventListener("input", changed);
      onDirty();
    },
    isDirty: () => Boolean(baseline && stable(draft) !== stable(baseline)),
    async save() {
      if (!snapshot) throw new Error("气泡自动隐藏设置尚未加载");
      draft = read();
      const values = validateBubbleAutoHideValues(draft, snapshot.limits);
      const result = await invoke("settings_bubble_auto_hide_save", {
        windowGeneration: snapshot.windowGeneration,
        values: clone(values),
      });
      baseline = clone(validateBubbleAutoHideValues(result, snapshot.limits));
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
