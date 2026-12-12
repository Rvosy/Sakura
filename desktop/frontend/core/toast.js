import { createIcon } from "./icons.js";

const TOAST_ICONS = {
  success: "circle-check",
  warning: "triangle-alert",
  info: "info",
};

const TOAST_DURATIONS_MS = {
  success: 2800,
  warning: 4200,
  info: 2800,
};

const LEAVE_DURATION_MS = 220;
const MAX_VISIBLE_TOASTS = 3;

export function createToastNotifier({ document, window, getStack, onError }) {
  const active = [];

  function dismiss(entry) {
    if (entry.leaving) return;
    entry.leaving = true;
    window.clearTimeout(entry.timer);
    const index = active.indexOf(entry);
    if (index >= 0) active.splice(index, 1);
    entry.el.classList.add("is-leaving");
    window.setTimeout(() => entry.el.remove(), LEAVE_DURATION_MS);
  }

  function schedule(entry, delay) {
    window.clearTimeout(entry.timer);
    entry.remaining = delay;
    entry.startedAt = Date.now();
    entry.timer = window.setTimeout(() => dismiss(entry), delay);
  }

  return function notify(message, type = "info") {
    if (type === "error") {
      onError?.(message);
      return;
    }
    const text = String(message ?? "").trim();
    if (!text) return;
    const stack = getStack();
    if (!stack) return;

    const kind = Object.hasOwn(TOAST_ICONS, type) ? type : "info";
    const duration = TOAST_DURATIONS_MS[kind];

    const duplicate = active.find((item) => item.kind === kind && item.text === text);
    if (duplicate) {
      schedule(duplicate, duration);
      return;
    }

    while (active.length >= MAX_VISIBLE_TOASTS) {
      dismiss(active[0]);
    }

    const toast = document.createElement("div");
    toast.className = `toast is-${kind}`;
    toast.setAttribute("role", kind === "warning" ? "alert" : "status");

    const icon = createIcon(document, TOAST_ICONS[kind], { className: "toast-icon" });
    const label = document.createElement("span");
    label.className = "toast-text";
    label.textContent = text;
    toast.append(icon, label);

    const entry = { el: toast, kind, text, timer: 0, remaining: duration, startedAt: 0, leaving: false };
    toast.addEventListener("pointerenter", () => {
      if (entry.leaving) return;
      window.clearTimeout(entry.timer);
      entry.remaining = Math.max(400, entry.remaining - (Date.now() - entry.startedAt));
    });
    toast.addEventListener("pointerleave", () => {
      if (entry.leaving) return;
      schedule(entry, entry.remaining);
    });
    toast.addEventListener("click", () => dismiss(entry));

    active.push(entry);
    stack.append(toast);
    schedule(entry, duration);
  };
}
