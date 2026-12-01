import { createIcon } from "../core/icons.js";
import { createLinearWavyProgress } from "./wavy-progress.js";

function testFailureLabel(error) {
  const result = error.cause || error;
  const diagnostics = result.diagnostics || {};
  const message = [result.message, diagnostics.diagnostic, error.message || String(error)].join(" ");
  const httpStatus = diagnostics.http_status ?? diagnostics.httpStatus ?? message.match(/\bHTTP\s+([45]\d{2})\b/i)?.[1];
  if (httpStatus) return `测试失败 ${httpStatus}`;
  const timeoutCode = [result.code, result.name, diagnostics.cause_code, diagnostics.cause_type]
    .some(code => /(?:timeout(?:error|exception)?|etimedout)$/i.test(code || ""));
  return timeoutCode || /\btimed out\b|\b(?:request|connection|read) timeout\b|超时/i.test(message)
    ? "测试超时" : "测试失败";
}

// The account plugin and API editor own their requests. This view follows the
// reported model ID so filtering, status polling and cancellation keep the same row.
export function createProviderModelList({ document, test, cancel, remove, onError, getUsages }) {
  const node = (tag, cls, text = "") => {
    const el = document.createElement(tag);
    el.className = cls;
    el.textContent = text;
    return el;
  };
  const button = (cls, label, icon, click) => {
    const el = node("button", cls);
    el.type = "button";
    el.setAttribute("aria-label", label);
    el.append(createIcon(document, icon));
    el.addEventListener("click", click);
    return el;
  };
  const element = node("section", "provider-models-section");
  const head = node("div", "provider-models-head");
  const title = node("div", "provider-models-title");
  const count = node("span", "provider-models-count");
  title.append(node("h3", "", "模型"), count);
  const tools = node("div", "provider-models-tools");
  const filter = node("input", "provider-model-filter");
  filter.type = "search";
  filter.autocomplete = "off";
  filter.placeholder = "筛选模型";
  filter.setAttribute("aria-label", "筛选当前服务的模型");
  filter.hidden = true;
  const toggle = button("provider-filter-toggle", "筛选模型", "search", () => {
    filter.hidden = !filter.hidden;
    toggle.setAttribute("aria-expanded", String(!filter.hidden));
    if (filter.hidden) filter.value = "";
    else filter.focus();
    filterRows();
  });
  toggle.setAttribute("aria-expanded", "false");
  tools.append(filter, toggle);
  head.append(title, tools);
  const list = node("div", "provider-model-list");
  const empty = node("p", "provider-model-empty");
  list.append(empty);
  element.append(head, list);

  const testStatus = node("span", "provider-test-status");
  testStatus.setAttribute("role", "status");
  const statusText = node("span", "");
  const errorDetails = node("button", "");
  errorDetails.type = "button";
  let failure = null;
  errorDetails.addEventListener("click", () => onError(failure.error, `${failure.id} 连接失败`));
  testStatus.append(statusText, errorDetails);

  function updateStatus(testing, outcome) {
    failure = !testing && outcome?.error ? outcome : null;
    const label = testing ? "测试中…" : outcome && !failure ? "测试成功" : "";
    testStatus.hidden = !testing && !outcome;
    testStatus.dataset.state = testing ? "working" : failure ? "failed" : "passed";
    if (statusText.textContent !== label) statusText.textContent = label;
    errorDetails.hidden = !failure;
    if (failure) {
      errorDetails.textContent = testFailureLabel(failure.error);
      errorDetails.setAttribute("aria-label", `${errorDetails.textContent}，查看 ${failure.id} 的错误详情`);
    }
  }

  const rows = new Map();
  let active = "";
  function filterRows() {
    const query = filter.value.trim().toLowerCase();
    let visible = 0;
    for (const [id, view] of rows) {
      view.row.hidden = !id.toLowerCase().includes(query);
      if (!view.row.hidden) visible++;
    }
    empty.textContent = rows.size ? "没有匹配的模型" : remove ? "尚未添加模型" : "暂无可用模型";
    empty.hidden = Boolean(visible);
  }
  filter.addEventListener("input", filterRows);

  function createRow(id) {
    const row = node("div", "provider-model-row");
    const main = node("div", "provider-model-main");
    const name = node("span", "provider-model-id", id);
    name.title = id;
    const usage = node("span", "provider-model-note is-slot");
    main.append(name, usage);
    const actions = node("div", "provider-model-actions");
    const control = button("provider-icon-btn", `测试 ${id}`, "send-horizontal", () => {
      if (active === id) return cancel();
      if (view.error) {
        onError(view.error, `${id} 连接失败`);
        view.error = null;
        paint("idle");
        return;
      }
      return test(id);
    });
    actions.append(control);
    if (remove) actions.append(button("provider-icon-btn is-danger", `移除 ${id}`, "x", () => remove(id)));
    row.append(main, actions);
    const view = { row, usage, control, error: null, outcome: null, wave: null };
    let track;
    function stopWave() {
      view.wave?.dispose();
      view.wave = null;
      track?.remove();
      row.classList.remove("has-probe-track");
    }
    function paint(state) {
      row.classList.toggle("is-testing", state === "working");
      row.classList.toggle("has-probe-state", state !== "idle");
      control.classList.toggle("is-working", state === "working");
      control.classList.toggle("is-passed", state === "passed");
      control.classList.toggle("is-failed", state === "failed");
      const icons = { idle: "send-horizontal", passed: "check", failed: "triangle-alert" };
      const labels = { idle: `测试 ${id}`, working: `取消测试 ${id}`, passed: `${id} 测试通过，点击重测`, failed: `${id} 测试失败，点击查看详情` };
      control.setAttribute("aria-label", labels[state]);
      control.replaceChildren(state === "working" ? node("span", "provider-stop-icon") : createIcon(document, icons[state]));
    }
    view.reset = () => {
      stopWave();
      view.error = view.outcome = null;
      paint("idle");
    };
    view.start = () => {
      view.reset();
      paint("working");
      track = node("div", "provider-probe-track");
      row.insertBefore(track, actions);
      row.classList.add("has-probe-track");
      view.wave = createLinearWavyProgress(track);
    };
    view.finish = outcome => {
      view.outcome = outcome;
      view.error = outcome.error;
      if (!view.error && view.wave) {
        view.wave.converge({ onRevealCheck: () => paint("passed"), onComplete: stopWave });
      } else {
        stopWave();
        paint(view.error ? "failed" : "passed");
      }
    };
    return view;
  }

  function refreshUsages() {
    for (const [id, view] of rows) {
      view.usage.textContent = getUsages(id).join(" · ");
      view.usage.hidden = !view.usage.textContent;
    }
  }
  return {
    element, tools, testStatus, refreshUsages,
    update(models, { testing = "", outcome, blocked = false } = {}) {
      const previous = active;
      active = testing;
      updateStatus(testing, outcome);
      const ids = new Set(models);
      for (const [id, view] of rows) {
        if (!ids.has(id)) { view.reset(); view.row.remove(); rows.delete(id); }
      }
      models.forEach((id, index) => {
        let view = rows.get(id);
        if (!view) { view = createRow(id); rows.set(id, view); }
        if (list.children[index] !== view.row) list.insertBefore(view.row, list.children[index]);
        view.control.disabled = blocked || Boolean(active && active !== id);
        if (id === active && id !== previous) view.start();
        else if (id !== active && outcome?.id === id && outcome !== view.outcome) view.finish(outcome);
        else if (id === previous && id !== active) view.reset();
      });
      count.textContent = String(models.length);
      toggle.hidden = models.length < 6 && filter.hidden;
      refreshUsages();
      filterRows();
    },
    reset() { active = ""; updateStatus("", null); for (const view of rows.values()) view.reset(); },
    dispose() { for (const view of rows.values()) view.reset(); rows.clear(); },
  };
}
