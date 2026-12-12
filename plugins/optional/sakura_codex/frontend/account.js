export function mount(context) {
  const { document, read, action, signal, isCurrent, onCatalogChanged } = context;
  const root = document.createElement("div"); root.hidden = true;
  const style = new document.defaultView.CSSStyleSheet();
  style.replaceSync(`
    .codex-account-card, .codex-feedback { display: grid; gap: 8px; min-width: 0; }
    .codex-account-card h3 { margin: 0; font-size: 14px; }
    .codex-card-heading, .codex-quota-heading { display: flex; justify-content: space-between; gap: 8px; flex-wrap: wrap; align-items: center; }
    .codex-quota-windows { display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 16px; }
    .codex-quota-window { display: grid; gap: 6px; font-size: 13px; }
    .codex-quota-heading strong { color: var(--sakura-primary); }
    .codex-quota-window progress { width: 100%; height: 6px; accent-color: var(--sakura-primary); }
    .codex-operation-message, .codex-test-reply { margin: 0; max-height: 180px; overflow: auto; white-space: pre-wrap; overflow-wrap: anywhere; }
    .codex-test-reply { padding: 12px; background: var(--tint-faint); border-radius: var(--radius-sm); }
    .codex-copy-details { justify-self: start; }
  `);
  document.adoptedStyleSheets = [...document.adoptedStyleSheets, style];
  const panels = new Map();
  let snapshot = "";
  let disposed = false;
  const current = () => !disposed && !signal.aborted && isCurrent();
  const serviceId = profileId => `sakura.model.codex:${profileId}`;
  const catalogValue = profiles => JSON.stringify(profiles.map(({ profileId, label, createdAt, account, models }) =>
    ({ profileId, label, createdAt, account, models })));

  function apply(result) {
    if (!current() || !result.values?.profiles) return;
    const profiles = result.values.profiles;
    const catalogChanged = catalogValue(profiles) !== catalogValue([...panels.values()].map(panel => panel.value()));
    for (const [id, panel] of panels) {
      if (!profiles.some(profile => profile.profileId === id)) { panel.dispose(); panels.delete(id); }
    }
    for (const profile of profiles) {
      if (panels.has(profile.profileId)) panels.get(profile.profileId).update(profile);
      else panels.set(profile.profileId, createAccountPanel(context, profile, apply));
    }
    if (catalogChanged) onCatalogChanged();
  }

  function update() {
    const profiles = read("profiles") || [];
    const next = JSON.stringify(profiles);
    if (snapshot !== next) { snapshot = next; apply({ values: { profiles } }); }
    else for (const panel of panels.values()) panel.refreshUsages();
  }
  update();
  return {
    element: root, update,
    updateContributions() { for (const panel of panels.values()) panel.refreshUsages(); },
    cancel: () => Promise.all([...panels.values()].map(panel => panel.cancel())),
    contributions: () => ({
      modelServicePresets: [{ id: "sakura.model.codex", label: "OpenAI Official", iconName: "openai",
        async add({ createdAt }) {
          const result = await action("add", { operationRequest: { createdAt } });
          if (!current()) return;
          apply(result);
          return serviceId(result.values.profiles.at(-1).profileId);
        },
      }],
      modelServices: [...panels.values()].map(panel => {
        const profile = panel.value();
        return { id: serviceId(profile.profileId), label: profile.label, iconName: "openai", createdAt: profile.createdAt,
          description: profile.account.loggedIn ? profile.account.email || "已登录 ChatGPT" : "登录 ChatGPT 账号",
          configured: Boolean(profile.account.loggedIn && profile.models.length), models: profile.models.map(model => model.modelId),
          element: panel.element, cancel: panel.cancel, select: panel.select };
      }),
      modelCatalog: [{ serviceKey: "sakura.model.codex", label: "OpenAI Official",
        profiles: [...panels.values()].map(panel => {
          const { profileId, label, models } = panel.value();
          return { profileId, label, models };
        }) }],
    }),
    dispose() {
      disposed = true;
      for (const panel of panels.values()) panel.dispose();
      document.adoptedStyleSheets = document.adoptedStyleSheets.filter(sheet => sheet !== style);
      root.remove();
    },
  };
}

// Sakura 1.3.6 和 1.4.0 只提供通用下拉框，插件可先于主程序更新。
function createModelSelector({ document, enhanceSelect, refreshSelect, closeSelects }, { test, cancel }) {
  const element = document.createElement("div");
  element.className = "detail-actions";
  const select = document.createElement("select");
  select.setAttribute("aria-label", "测试使用的模型");
  const button = document.createElement("button");
  button.type = "button";
  button.className = "secondary-button";
  element.append(select, button);
  enhanceSelect(select);
  let active = "";
  button.addEventListener("click", () => active ? cancel() : test(select.value));
  const reset = () => closeSelects(element);
  return {
    element, reset, dispose: reset, refreshUsages() {},
    update(models, { testing, blocked }) {
      active = testing;
      const previous = select.value;
      select.replaceChildren(...models.map(id => {
        const option = document.createElement("option");
        option.value = option.textContent = id;
        return option;
      }));
      select.value = models.includes(previous) ? previous : models[0] || "";
      select.disabled = blocked || !models.length || Boolean(active);
      refreshSelect(select);
      button.disabled = blocked || !models.length;
      button.textContent = active ? "取消测试" : "测试模型";
    },
  };
}

function createAccountPanel(context, initial, apply) {
  const { document, window, action, signal, isCurrent, onError, notify, createIcon,
    getModelSlots = () => [], confirmAction = message => window.confirm(message), providerModels } = context;
  const node = (tag, className = "", text = "") => {
    const element = document.createElement(tag);
    element.className = className; element.textContent = text; return element;
  };
  const panel = node("div", "provider-account");
  const heading = node("h2", providerModels ? "provider-detail-identity provider-detail-title" : "provider-account-title");
  const title = node("span"); heading.append(createIcon(document, "openai"), title);
  const nameRow = node("div", "form-row");
  const label = node("label", "", "名称");
  const name = node("input", "wide-input"); name.type = "text";
  name.id = `codex-name-${initial.profileId}`; label.htmlFor = name.id;
  name.value = initial.label;
  nameRow.append(label, name);
  const accountLabel = node("p", "provider-account-identity");

  const status = node("p", "detail-desc codex-operation-message"); status.setAttribute("role", "status");
  const reply = node("pre", "codex-test-reply");
  const feedback = node("div", "codex-feedback");
  const generalFeedback = node("div");
  const codeSection = node("div", "provider-login");
  const codeRow = node("div", "provider-login-code");
  const loginCode = node("code"); loginCode.setAttribute("aria-label", "登录代码");
  const head = node("header", "provider-detail-head");
  const actions = node("div", providerModels ? "provider-head-actions" : "detail-actions");
  head.append(heading, actions);
  const form = node("div", "provider-form");
  const accountRow = node("div", "form-row");
  const foot = node("footer", "provider-detail-foot");

  const usageCard = node("section", "codex-account-card");
  usageCard.setAttribute("aria-label", "账号额度");
  const usageHeading = node("div", "codex-card-heading");
  const usageWindows = node("div", "codex-quota-windows");
  const usageUpdated = node("p", "detail-desc codex-usage-updated");
  const testFeedback = node("div", "codex-feedback");
  let state = initial;
  let pending = null;
  let revision = 0;
  let busy = false;
  let disposed = false;
  let outcome = null;
  let usageSnapshot = "";
  const messages = { login: "正在申请登录代码…", sync_models: "正在获取全部可用模型…", usage: "正在获取账号额度…" };
  const current = () => !disposed && !signal.aborted && isCurrent();
  const report = error => { if (current()) onError(error); };
  const invoke = (id, values = {}) => action(id, { operationRequest: { profileId: state.profileId, ...values } });
  const button = (label, callback, className = "secondary-button") => {
    const element = node("button", className, label); element.type = "button";
    element.addEventListener("click", () => Promise.resolve().then(callback).catch(report));
    return element;
  };
  const login = button("登录 ChatGPT", () => pending ? cancel() : start("login"), "primary-button");
  const logout = button("退出登录", () => mutate("logout"));
  const remove = button("删除模型服务", async () => {
    if (await confirmAction(`确定删除「${state.label}」吗？`) && current()) await mutate("remove");
  }, "danger-button");
  const refreshModels = button("刷新模型", () => pending?.operation === "sync_models" ? cancel() : start("sync_models"));
  const refreshUsage = button("刷新额度", () => pending?.operation === "usage" ? cancel() : start("usage"), "secondary-button compact-button");
  const modelControls = { document, onError, cancel: () => cancel().catch(report),
    getUsages: id => getModelSlots().filter(({ selection }) => selection.serviceKey === "sakura.model.codex"
      && selection.profileId === state.profileId && selection.modelId === id).map(slot => slot.label),
    test: id => start("test_connection", { modelId: id }).catch(report),
  };
  const modelList = providerModels
    ? providerModels.createProviderModelList(modelControls)
    : createModelSelector(context, modelControls);
  const copyDetails = button("复制详情", async () => {
    const ticket = revision;
    await window.navigator.clipboard.writeText([status.textContent, reply.textContent].filter(Boolean).join("\n\n"));
    if (current() && ticket === revision) copyDetails.textContent = "已复制";
  }, "secondary-button compact-button codex-copy-details");
  const open = button("打开登录页面", () => invoke("openLogin"));
  const copy = button("复制代码", async () => {
    const code = loginCode.textContent;
    await window.navigator.clipboard.writeText(code);
    if (current() && loginCode.textContent === code) copy.textContent = "已复制";
  }, "secondary-button compact-button");
  copy.setAttribute("aria-label", "复制代码");
  name.addEventListener("change", async () => {
    const value = name.value;
    const ticket = revision;
    try {
      const result = await invoke("rename", { label: value });
      if (current() && ticket === revision && name.value === value) apply(result);
    } catch (error) { report(error); }
  });
  codeRow.append(loginCode, copy);
  codeSection.append(node("p", "detail-desc", "复制代码，在浏览器中完成登录。"), codeRow, open);
  actions.append(login, refreshModels, logout);
  foot.append(remove);
  accountRow.append(node("span", "setting-title", "账号"), accountLabel);
  form.append(nameRow, accountRow);
  usageHeading.append(node("h3", "", "账号额度"), refreshUsage);
  usageCard.append(usageHeading, usageWindows, usageUpdated);
  feedback.append(status, reply, copyDetails);
  generalFeedback.append(feedback);
  panel.append(head, form, generalFeedback, codeSection, usageCard, modelList.element, testFeedback, foot);

  const dateText = timestamp => new Date(timestamp * 1000).toLocaleString("zh-CN", {
    month: "numeric", day: "numeric", hour: "2-digit", minute: "2-digit",
  });
  function windowLabel(seconds, index) {
    if (!seconds) return `额度窗口 ${index + 1}`;
    if (seconds % 86400 === 0) return `${seconds / 86400} 天`;
    if (seconds % 3600 === 0) return `${seconds / 3600} 小时`;
    return `${Math.round(seconds / 60)} 分钟`;
  }

  function renderUsage() {
    const usage = state.usage;
    const next = JSON.stringify(usage);
    if (usageSnapshot === next) return;
    usageSnapshot = next;
    usageWindows.replaceChildren();
    if (!usage?.windows.length) {
      usageWindows.append(node("p", "detail-desc", usage ? "服务未返回额度窗口。" : "尚未获取额度。"));
    }
    for (const [index, item] of (usage?.windows || []).entries()) {
      const row = node("div", "codex-quota-window");
      const heading = node("div", "codex-quota-heading");
      const label = [item.label, windowLabel(item.windowSeconds, index)].filter(Boolean).join(" · ");
      const remaining = item.usedPercent == null ? null : Math.max(0, Math.min(100, 100 - item.usedPercent));
      heading.append(node("span", "", label), node("strong", "", remaining == null ? "未提供用量" : `剩余 ${Number(remaining.toFixed(1))}%`));
      row.append(heading);
      if (remaining != null) {
        const meter = node("progress"); meter.max = 100; meter.value = remaining;
        meter.setAttribute("aria-label", label + "剩余额度"); row.append(meter);
      }
      row.append(node("span", "detail-desc", item.resetsAt ? `${dateText(item.resetsAt)} 重置` : "未提供重置时间"));
      usageWindows.append(row);
    }
    usageUpdated.textContent = usage ? `最近更新：${dateText(usage.updatedAt)}` : "";
    usageUpdated.hidden = !usage;
  }

  function render() {
    const loggedIn = state.account.loggedIn;
    const result = state.operationResult || {};
    const blockingOperation = pending?.operation === "usage" ? null : pending?.operation;
    panel.setAttribute("aria-busy", String(Boolean(pending) || busy));
    title.textContent = state.label;
    accountLabel.textContent = loggedIn ? [state.account.email || "已登录 ChatGPT", state.account.plan].filter(Boolean).join(" · ") : "未登录";
    codeSection.hidden = !pending || !result.userCode;
    const code = result.userCode || "";
    if (loginCode.textContent !== code) copy.textContent = "复制代码";
    loginCode.textContent = code;
    const timing = result.operation === "test_connection" && result.elapsedMs != null ? `耗时 ${(result.elapsedMs / 1000).toFixed(2)} 秒` : "";
    status.textContent = [result.modelId, result.message || (pending ? messages[pending.operation] : ""), timing].filter(Boolean).join(" · ");
    status.hidden = !status.textContent || Boolean(pending && result.userCode) || result.operation === "usage" && result.state === "completed";
    status.classList.toggle("error", result.state === "failed");
    reply.textContent = result.reply || "";
    reply.hidden = !reply.textContent;
    copyDetails.hidden = result.state !== "failed" && !(result.operation === "test_connection" && result.state === "completed");
    const operation = pending?.operation || result.operation;
    const target = operation === "usage" ? usageCard : operation === "test_connection" ? testFeedback : generalFeedback;
    if (feedback.parentElement !== target) target.insertBefore(feedback, target === usageCard ? usageWindows : null);
    feedback.hidden = status.hidden && reply.hidden && copyDetails.hidden;
    testFeedback.hidden = target !== testFeedback || feedback.hidden || !["completed", "failed"].includes(result.state);
    generalFeedback.hidden = target !== generalFeedback || feedback.hidden;
    login.hidden = Boolean(loggedIn) && pending?.operation !== "login";
    login.disabled = busy;
    login.textContent = pending ? (pending.operation === "login" && !loggedIn ? "取消登录" : "取消") : "登录 ChatGPT";
    logout.hidden = !loggedIn;
    logout.disabled = busy || Boolean(blockingOperation);
    remove.disabled = busy;
    refreshModels.hidden = !loggedIn;
    refreshModels.textContent = pending?.operation === "sync_models" ? "取消刷新" : "刷新模型";
    refreshUsage.textContent = pending?.operation === "usage" ? "取消刷新" : "刷新额度";
    refreshModels.disabled = busy || Boolean(blockingOperation && blockingOperation !== "sync_models");
    refreshUsage.disabled = busy || Boolean(blockingOperation);
    usageCard.hidden = modelList.element.hidden = !loggedIn;
    modelList.update(state.models.map(model => model.modelId), {
      testing: pending?.operation === "test_connection" ? pending.modelId : "",
      blocked: busy || Boolean(blockingOperation && blockingOperation !== "test_connection"),
      outcome,
    });
    renderUsage();
  }

  async function mutate(id) {
    if (pending) void cancel().catch(report);
    const ticket = ++revision;
    busy = true; render();
    try {
      const result = await invoke(id);
      if (current() && ticket === revision) apply(result);
    } finally { busy = false; if (current()) render(); }
  }

  async function cancel() {
    modelList.reset();
    outcome = null;
    const previous = pending;
    pending = null; revision++;
    state = { ...state, operationResult: {} };
    if (current()) render();
    if (previous) await invoke("cancel", previous);
  }

  async function start(operation, values = {}) {
    if (busy || pending && pending.operation !== "usage") return;
    if (pending) void cancel().catch(report);
    const request = { ...values, operation, requestId: window.crypto.randomUUID() };
    pending = request;
    if (operation === "test_connection") outcome = null;
    const ticket = ++revision;
    let opened = false;
    let terminal = false;
    let loggedIn = false;
    copyDetails.textContent = "复制详情";
    state = { ...state, operationResult: { operation, message: messages[operation] } };
    render();
    try {
      let result = await invoke("start", request);
      while (current() && ticket === revision) {
        apply(result);
        const value = state.operationResult;
        if (value?.requestId === request.requestId) {
          if (value.userCode && !opened) {
            opened = true;
            void invoke("openLogin").catch(error => { if (ticket === revision) report(error); });
          }
          terminal = ["failed", "completed", "cancelled"].includes(value.state);
          if (value.state === "failed" && (operation === "login" || operation === "sync_models")) {
            report(new Error(value.message, { cause: value }));
          }
          loggedIn = operation === "login" && value.state === "completed";
          if (terminal && operation === "test_connection" && value.state !== "cancelled") {
            outcome = { id: request.modelId, error: value.state === "failed" ? new Error(value.message, { cause: value }) : null };
          }
          if (terminal) break;
        }
        await new Promise(resolve => window.setTimeout(resolve, 250));
        if (!current() || ticket !== revision) return;
        result = await invoke("status", request);
      }
    } catch (error) {
      if (current() && ticket === revision) {
        state = { ...state, operationResult: { ...state.operationResult, operation, state: "failed", message: error.message } };
        if (operation === "test_connection") outcome = { id: request.modelId, error };
        if (operation === "login" || operation === "sync_models") report(error);
      }
    } finally {
      if (pending === request) {
        pending = null;
        if (current()) {
          render();
          if (operation === "test_connection" && outcome) providerModels?.notifyModelTestResult(notify, outcome.error);
        }
        if (!terminal) await invoke("cancel", request).catch(report);
        if (loggedIn && current() && ticket === revision) await start("usage");
      }
    }
  }

  render();
  return {
    element: panel, cancel, refreshUsages: modelList.refreshUsages, value: () => state,
    update(value) {
      if (name.value === state.label) name.value = value.label;
      state = value; render();
    },
    async select() {
      const ticket = ++revision;
      const result = await invoke("status");
      if (current() && ticket === revision) {
        apply(result);
        if (state.account.loggedIn && !state.usage) await start("usage");
      }
    },
    dispose() { disposed = true; void cancel().catch(report); modelList.dispose(); panel.remove(); },
  };
}
