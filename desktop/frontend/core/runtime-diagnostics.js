const DIAGNOSTICS_COMMAND = "record_runtime_diagnostics";
const BATCH_LIMIT = 64;
const PENDING_LIMIT = 256;
const FLUSH_DELAY_MS = 100;
const LEVELS = new Set(["trace", "debug", "info", "warn", "warning", "error"]);
function stableCode(value) {
  return typeof value === "string" && /^[A-Z][A-Z0-9_]{0,63}$/.test(value);
}

function coreResponseError(error) {
  return error?.fromCore === true;
}

export function safeErrorText(value, maximum = 4096) {
  let text = String(value).replace(/\x1b\[[0-?]*[ -/]*[@-~]/g, "");
  text = text
    .replace(/\b(api[_-]?key|authorization|cookie|password|secret(?:[_-]?key)?|(?:access[_-]?|refresh[_-]?)?token|credential)["']?\s*[:=]\s*(?:(?:bearer|basic)\s+)?(?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s,;}&]+)/gi, "$1=[REDACTED]")
    .replace(/\bbearer\s+[^\s,;}&]+/gi, "Bearer [REDACTED]")
    .replace(/\bsk-[A-Za-z0-9._-]{6,}/gi, "[REDACTED]");
  text = text.replace(/([a-z][a-z0-9+.-]*:\/\/)[^/?#\s@]+@/gi, "$1[REDACTED]@")
    .replace(/[\x00-\x08\x0b-\x1f\x7f]/g, "");
  if (text.length <= maximum) return text;
  const marker = `\n[truncated: ${text.length} characters]\n`;
  if (maximum <= marker.length) return marker.slice(0, Math.max(0, maximum));
  const kept = maximum - marker.length, head = Math.floor(kept / 2);
  return text.slice(0, head) + marker + text.slice(-(kept - head));
}

function safeDiagnostic(error) {
  const source = typeof error === "string" ? error : typeof error?.message === "string" ? error.message : "";
  const coded = source.match(/^([A-Z][A-Z0-9_]{0,63})(?::\s*([\s\S]*))?$/);
  const code = stableCode(error?.code) ? error.code : coded?.[1] || "INVOKE_FAILED";
  const details = error?.details?.diagnostics || error?.diagnostics || error;
  const raw = details?.diagnostic || coded?.[2] || source;
  const prefix = !coded && typeof error?.name === "string" ? `${error.name}: ` : "";
  const diagnostic = safeErrorText(prefix + raw);
  const chain = [], stacks = [], seen = new Set();
  if (details?.exception_chain) chain.push(details.exception_chain);
  if (details?.exception_stack) stacks.push(details.exception_stack);
  const pending = [error];
  while (pending.length && seen.size < 16) {
    const cause = pending.pop();
    if (!cause || seen.has(cause)) continue;
    seen.add(cause);
    chain.push(safeErrorText(typeof cause === "string" ? cause : `${cause.name || "Error"}: ${cause.message || ""}`));
    if (typeof cause.stack === "string") stacks.push(cause.stack.split("\n").slice(0, 33).join("\n"));
    if (Array.isArray(cause.errors)) pending.push(...cause.errors.slice(0, 16).reverse());
    if (cause.cause) pending.push(cause.cause);
  }
  const stack = safeErrorText(stacks.join("\nCaused by:\n"), 8192);
  const exceptionChain = chain.length > 1 ? safeErrorText(chain.join("\nCaused by: "), 8192) : "";
  return {code, diagnostic, ...(stack ? {exceptionStack: stack} : {}), ...(exceptionChain ? {exceptionChain} : {})};
}

const MAX_ENTRY_BYTES = 32 * 1024;
const credentialKey = /(?:api[_-]?key|authorization|cookie|password|secret(?:[_-]?(?:access[_-]?)?key)?|token|credentials?|private[_-]?key)$/i;

function cleanValue(value, seen) {
  if (typeof value === "string") return safeErrorText(value, MAX_ENTRY_BYTES);
  if (value == null || typeof value === "number" || typeof value === "boolean") return value;
  if (typeof value !== "object") return safeErrorText(String(value));
  if (seen.has(value) || seen.size >= 32) return "[truncated]";
  seen.add(value);
  const result = Array.isArray(value) ? value.map(item => cleanValue(item, seen)) :
    Object.fromEntries(Object.entries(value).filter(([, child]) => child !== undefined).map(([key, child]) => [
      safeErrorText(key), credentialKey.test(key) ? "[REDACTED]" : cleanValue(child, seen),
    ]));
  seen.delete(value);
  return result;
}

function prepareEntry(input) {
  const entry = cleanValue(input, new Set());
  entry.level = entry.level === "warn" ? "warning" : LEVELS.has(entry.level) ? entry.level : "info";
  delete entry.verbosity;
  for (const key of ["operationId", "requestId", "actionId", "traceId"]) {
    if (entry[key] == null || String(entry[key]).trim() === "") delete entry[key];
  }
  entry.event ||= "runtime.message";
  if (!entry.message) {
    const action = { started: "开始", completed: "完成", failed: "失败", cancelled: "取消" }[entry.outcome];
    entry.message = entry.command && action ? `${entry.command} ${action}` : entry.diagnostic || entry.event;
  }
  const serialized = JSON.stringify(entry);
  if (new TextEncoder().encode(serialized).length <= MAX_ENTRY_BYTES) return entry;
  const bounded = {
    level: entry.level, event: safeErrorText(entry.event, 256), message: safeErrorText(entry.message, 1024),
    fields: { record_truncated: true, preview: safeErrorText(serialized, 2048) },
  };
  for (const key of ["code", "diagnostic", "exceptionChain", "exceptionStack"]) {
    if (entry[key]) bounded[key] = safeErrorText(entry[key], 512);
  }
  if (entry.event === "webview.error.unhandled" && entry.details &&
      new TextEncoder().encode(JSON.stringify(entry.details)).length <= 1024) bounded.details = entry.details;
  return bounded;
}

const ERROR_TYPES = new Set(["Error", "TypeError", "ReferenceError", "SyntaxError", "RangeError", "URIError", "EvalError", "AggregateError", "DOMException"]);
function applicationFile(value) {
  if (typeof value !== "string") return undefined;
  try {
    const url = new URL(value, "tauri://localhost/");
    if (!["tauri:", "http:", "https:"].includes(url.protocol) || !["localhost", "tauri.localhost"].includes(url.hostname)) return undefined;
    const path = url.pathname.replace(/^\//, "");
    if (!/^(?:(?:core|chat|settings|history|studio|onboarding|runtime-log|pet|shared|styles)\/)*[A-Za-z0-9_.-]+\.(?:js|css|html)$/.test(path) || path.includes("..")) return undefined;
    return `desktop/frontend/${path}`;
  } catch { return undefined; }
}
function exceptionDetails(event, rejection = false) {
  const error = rejection ? event?.reason : event?.error;
  const detail = { stage: rejection ? "promise" : event?.target && !event?.error && !event?.filename ? "resource" : "javascript" };
  if (ERROR_TYPES.has(error?.name)) detail.causeType = error.name;
  let file = applicationFile(event?.filename || event?.target?.src || event?.target?.href);
  let line = event?.lineno, column = event?.colno;
  if (!file && typeof error?.stack === "string") {
    for (const frame of error.stack.split("\n").slice(0, 17)) {
      const match = frame.match(/((?:https?:\/\/tauri\.localhost|tauri:\/\/localhost|https?:\/\/localhost(?::\d+)?)[^\s)]+):(\d+):(\d+)/);
      if (match && (file = applicationFile(match[1]))) { line = Number(match[2]); column = Number(match[3]); break; }
    }
  }
  if (file) {
    detail.file = file;
    if (Number.isSafeInteger(line) && line > 0 && line <= 10000000) detail.line = line;
    if (Number.isSafeInteger(column) && column > 0 && column <= 10000000) detail.column = column;
  }
  return detail;
}

function eventForCommand(command, outcome) {
  if (String(command).startsWith("settings_tools_")) return "webview.tools.request";
  if (outcome === "cancelled") return "webview.command.cancelled";
  return "webview.command.failed";
}

function isExpectedReadinessRetry(command, code) {
  return ["current_character_presentation", "current_character_appearance", "settings_character_appearance_get"].includes(command)
    && ["CHARACTER_PRESENTATION_NOT_READY", "CHARACTER_REQUIRED"].includes(code);
}

export function isRuntimeCancellation(error) {
  const code = safeDiagnostic(error).code;
  return code === "GENERATION_INVALIDATED" || code === "CANCELLED" || code.endsWith("_CANCELLED");
}

export function createRuntimeDiagnostics({
  invoke: nativeInvoke,
  now = () => performance.now(),
  setTimer = (callback, delay) => window.setTimeout(callback, delay),
  clearTimer = (timer) => window.clearTimeout(timer),
  windowObject = globalThis.window,
} = {}) {
  if (typeof nativeInvoke !== "function") throw new Error("runtime diagnostics requires invoke");
  let pending = [];
  let timer = null;
  let sending = false;
  let disposed = false;
  const reportedErrors = new WeakSet();

  function reportError(error, { command, code, stage = command, level = "warn" } = {}) {
    if (coreResponseError(error)) return false;
    if (error && typeof error === "object" && reportedErrors.has(error)) return false;
    const diagnostic = safeDiagnostic(error);
    const cancelled = isRuntimeCancellation(error);
    const accepted = record({ ...diagnostic, level: cancelled ? "debug" : level,
      event: cancelled ? "webview.command.cancelled" : "webview.command.failed", outcome: cancelled ? "cancelled" : "failed",
      command, stage, code: diagnostic.code === "INVOKE_FAILED" ? code || diagnostic.code : diagnostic.code });
    if (accepted && error && typeof error === "object") reportedErrors.add(error);
    return accepted;
  }

  function schedule() {
    if (disposed || sending || timer !== null || pending.length === 0) return;
    timer = setTimer(() => {
      timer = null;
      void flush();
    }, FLUSH_DELAY_MS);
  }

  function record(input) {
    if (disposed) return false;
    if (!input || typeof input !== "object") return false;
    const entry = prepareEntry(input);
    if (pending.length >= PENDING_LIMIT) pending.shift();
    pending.push(entry);
    if (pending.length >= BATCH_LIMIT) void flush();
    else schedule();
    return true;
  }

  async function flush() {
    if (sending || pending.length === 0) return;
    if (timer !== null) {
      clearTimer(timer);
      timer = null;
    }
    const entries = pending.splice(0, BATCH_LIMIT);
    sending = true;
    try {
      await nativeInvoke(DIAGNOSTICS_COMMAND, { entries });
    } catch {
      // Local diagnostics are best effort and never become a product failure.
    } finally {
      sending = false;
      if (pending.length > 0) {
        // dispose may enqueue the final entries while another batch is in flight.
        // Drain them without timers; failed batches have already been removed.
        if (disposed || pending.length >= BATCH_LIMIT) await flush();
        else schedule();
      }
    }
  }

  async function observedInvoke(command, args) {
    if (command === DIAGNOSTICS_COMMAND) return nativeInvoke(command, args);
    const started = now();
    const logCommand = command === "studio_request" && args?.method ? args.method : command;
    try {
      return await nativeInvoke(command, args);
    } catch (error) {
      const diagnostic = safeDiagnostic(error);
      const cancelled = isRuntimeCancellation(error);
      const expectedRetry = isExpectedReadinessRetry(command, diagnostic.code);
      record({
        ...diagnostic,
        level: expectedRetry || cancelled ? "debug" : coreResponseError(error) ? "info" : "warning",
        event: eventForCommand(command, cancelled ? "cancelled" : "failed"),
        command: logCommand, outcome: cancelled ? "cancelled" : "failed",
        elapsedMs: Math.max(0, now() - started),
      });
      if (error && typeof error === "object") reportedErrors.add(error);
      throw error;
    }
  }

  const onError = (event) => record({
    ...safeDiagnostic(event?.error || event?.message),
    details: exceptionDetails(event),
    level: "error",
    event: "webview.error.unhandled",
    outcome: "failed",
    code: "WEBVIEW_UNHANDLED_ERROR",
  });
  const onUnhandledRejection = (event) => !coreResponseError(event?.reason) && record({
    ...safeDiagnostic(event?.reason),
    details: exceptionDetails(event, true),
    level: "error",
    event: "webview.error.unhandled",
    outcome: "failed",
    code: "WEBVIEW_UNHANDLED_REJECTION",
  });
  windowObject?.addEventListener?.("error", onError, true);
  windowObject?.addEventListener?.("unhandledrejection", onUnhandledRejection);

  function dispose({ settings = false } = {}) {
    if (disposed) return;
    record({
      level: "info",
      event: settings ? "webview.settings.closed" : "webview.lifecycle.unloading",
      message: settings ? "设置窗口已关闭" : "窗口正在关闭",
      outcome: "completed",
    });
    disposed = true;
    windowObject?.removeEventListener?.("error", onError, true);
    windowObject?.removeEventListener?.("unhandledrejection", onUnhandledRejection);
    if (timer !== null) {
      clearTimer(timer);
      timer = null;
    }
    void flush();
  }

  return Object.freeze({
    invoke: observedInvoke,
    message(level, message, fields = {}) {
      return record({ level, event: "runtime.message", message, fields });
    },
    record,
    reportError,
    flush,
    markReady({ settings = false } = {}) {
      return record({
        level: "info",
        event: settings ? "webview.settings.opened" : "webview.lifecycle.ready",
        message: settings ? "设置窗口已打开" : "窗口已就绪",
        outcome: "completed",
      });
    },
    dispose,
  });
}

export const RUNTIME_DIAGNOSTICS_COMMAND = DIAGNOSTICS_COMMAND;
