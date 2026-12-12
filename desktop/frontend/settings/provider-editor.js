import { createIcon } from "../core/icons.js";
import { createProviderModelList, notifyModelTestResult } from "./provider-model-list.js";

function createEyeSvg(document, open) {
  const svgNS = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(svgNS, "svg");
  svg.setAttribute("viewBox", "0 0 24 24");
  svg.setAttribute("width", "15");
  svg.setAttribute("height", "15");
  svg.setAttribute("fill", "none");
  svg.setAttribute("stroke", "currentColor");
  svg.setAttribute("stroke-width", "1.8");
  svg.setAttribute("stroke-linecap", "round");
  svg.setAttribute("stroke-linejoin", "round");
  svg.setAttribute("aria-hidden", "true");
  const addPath = (d) => {
    const p = document.createElementNS(svgNS, "path");
    p.setAttribute("d", d);
    svg.append(p);
  };
  if (open) {
    addPath("M2.062 12.348a1 1 0 0 1 0-.696 10.75 10.75 0 0 1 19.876 0 1 1 0 0 1 0 .696 10.75 10.75 0 0 1-19.876 0");
    const circle = document.createElementNS(svgNS, "circle");
    circle.setAttribute("cx", "12");
    circle.setAttribute("cy", "12");
    circle.setAttribute("r", "3");
    svg.append(circle);
  } else {
    addPath("M10.733 5.076a10.744 10.744 0 0 1 11.205 6.575 1 1 0 0 1 0 .696 10.747 10.747 0 0 1-1.444 2.49");
    addPath("M14.084 14.158a3 3 0 0 1-4.242-4.242");
    addPath("M17.479 17.499a10.75 10.75 0 0 1-15.417-5.151 1 1 0 0 1 0-.696 10.75 10.75 0 0 1 4.446-5.143");
    addPath("m2 2 20 20");
  }
  return svg;
}

function providerHost(url) {
  const text = String(url || "").trim();
  if (!text) return "";
  try {
    return new URL(text).host;
  } catch {
    return text.replace(/^https?:\/\//, "").split("/")[0];
  }
}

export function createConnectionEditor({
  document,
  window,
  read,
  write,
  probe,
  cancel,
  onError,
  notify,
  confirmAction,
  onCatalogChanged = () => {},
  getModelSlots = () => [],
  presets = [],
  serviceKey,
  modelServices = () => [],
  modelServicePresets = () => [],
}) {
  let disposed = false;
  let lastValue = "";
  let hideSecret = () => {};
  let dialog = null;
  const state = { profiles: [], selectedId: "", search: "" };
  const manualDrafts = new Map();
  let selectedService = null;
  let modelsView = null;
  let request = null;
  let outcome = null;
  let updateModels = () => {};

  const el = (tag, className = "", text = "") => {
    const node = document.createElement(tag);
    if (className) node.className = className;
    if (text) node.textContent = text;
    return node;
  };

  const root = el("div", "connection-editor");
  const workbench = el("div", "provider-workbench");

  const listShell = el("section", "provider-list-shell");
  listShell.setAttribute("aria-label", "模型服务列表");
  const listHead = el("div", "provider-list-head");
  const searchWrap = el("div", "provider-search-wrap");
  const searchIcon = createIcon(document, "search");
  searchIcon.classList.add("provider-search-icon");
  const searchInput = el("input", "provider-search-input");
  searchInput.type = "search";
  searchInput.placeholder = "搜索服务";
  searchInput.setAttribute("aria-label", "搜索模型服务");
  searchInput.autocomplete = "off";
  searchInput.spellcheck = false;
  const searchClear = el("button", "provider-search-clear");
  searchClear.type = "button";
  searchClear.hidden = true;
  searchClear.setAttribute("aria-label", "清空搜索");
  searchClear.append(createIcon(document, "x"));
  searchWrap.append(searchIcon, searchInput, searchClear);

  const addBtn = el("button", "secondary-button provider-add-btn");
  addBtn.type = "button";
  addBtn.id = "addProviderButton";
  addBtn.setAttribute("aria-label", "添加模型服务");
  addBtn.append(createIcon(document, "plus"));
  listHead.append(searchWrap, addBtn);

  const listBody = el("div", "provider-list");
  listShell.append(listHead, listBody);

  const detailShell = el("aside", "provider-detail");
  detailShell.setAttribute("aria-label", "模型服务详情");

  workbench.append(listShell, detailShell);
  root.append(workbench);

  function loadInitial() {
    const raw = read() || [];
    state.profiles = structuredClone(raw).map(profile => ({
      ...profile, alias: profile.alias ?? profile.id, base_url: profile.base_url ?? "",
      models: profile.models || [], api_key: profile.api_key || "",
    }));
    lastValue = JSON.stringify(raw);
    if (!allProviders().some((p) => p.id === state.selectedId)) {
      state.selectedId = allProviders()[0]?.id || "";
    }
  }

  function commitWrite(catalogChanged = true) {
    const cloned = structuredClone(state.profiles);
    lastValue = JSON.stringify(cloned);
    write(cloned);
    if (catalogChanged) onCatalogChanged();
  }

  function allProviders() {
    return [
      ...state.profiles,
      ...modelServices().map((s) => ({
        id: s.id,
        alias: s.label,
        description: s.description,
        createdAt: s.createdAt || 0,
        models: s.models || [],
        service: s,
      })),
    ].sort((a, b) => (a.createdAt || 0) - (b.createdAt || 0));
  }

  function nextCreatedAt() {
    return Math.max(Date.now(), ...allProviders().map((p) => (p.createdAt || 0) + 1));
  }

  function presetForProfile(profile) {
    const host = providerHost(profile.base_url);
    const alias = String(profile.alias || "").toLowerCase();
    return presets.find((preset) => preset.host === host || preset.label.toLowerCase() === alias) || null;
  }

  function applyAvatar(avatar, { iconUrl, iconName, icon, initial } = {}) {
    avatar.setAttribute("aria-hidden", "true");
    avatar.replaceChildren();
    avatar.classList.remove("is-initial");
    if (iconName) {
      avatar.append(createIcon(document, iconName));
    } else if (iconUrl) {
      const img = document.createElement("img");
      img.className = "provider-avatar-img";
      img.src = iconUrl;
      img.alt = "";
      avatar.append(img);
    } else if (icon) {
      avatar.textContent = icon;
    } else {
      avatar.classList.add("is-initial");
      avatar.textContent = (initial || "?").trim().charAt(0).toUpperCase() || "?";
    }
  }

  function createAvatar(provider) {
    const avatar = el("span", "provider-avatar");
    const preset = provider.service || presetForProfile(provider);
    applyAvatar(avatar, {
      iconUrl: preset?.iconUrl,
      iconName: preset?.iconName,
      icon: preset?.icon,
      initial: provider.alias || "?",
    });
    return avatar;
  }

  function filteredProviders() {
    const all = allProviders();
    const q = state.search.trim().toLowerCase();
    if (!q) return all;
    return all.filter((item) =>
      [item.alias, item.description, item.base_url, ...(item.models || [])]
        .join(" ")
        .toLowerCase()
        .includes(q),
    );
  }

  function closeDialog() {
    if (!dialog) return;
    dialog.close();
    dialog.remove();
    dialog = null;
  }

  function openDialog(className, title, ...contents) {
    closeDialog();
    const panel = el("dialog", `provider-dialog ${className}`);
    panel.setAttribute("aria-label", title);
    const body = el("div", "confirm-dialog");
    body.append(el("h2", "", title), ...contents);
    panel.append(body);
    function dismissPanel() {
      if (dialog === panel) closeDialog();
      else {
        panel.close();
        panel.remove();
      }
    }
    panel.addEventListener("cancel", event => { event.preventDefault(); dismissPanel(); });
    panel.addEventListener("click", event => {
      if (event.target !== panel) return;
      const box = panel.getBoundingClientRect();
      if (event.clientX < box.left || event.clientX > box.right || event.clientY < box.top || event.clientY > box.bottom) dismissPanel();
    });
    document.body.append(panel);
    dialog = panel;
    panel.showModal();
    return panel;
  }

  function cancelRequest() {
    closeDialog();
    const previous = request;
    request = null;
    if (previous) updateModels();
    return Promise.resolve(cancel()).catch(onError);
  }

  function selectProvider(id) {
    if (id === state.selectedId) return;
    cancelRequest();
    state.selectedId = id;
    renderAll();
  }

  function renderList() {
    const focusedId = document.activeElement?.dataset?.providerId;
    listBody.replaceChildren();
    const all = allProviders();
    const filtered = filteredProviders();
    searchClear.hidden = !state.search.trim();

    if (!filtered.length) {
      const empty = el("div", "provider-list-empty");
      if (all.length) {
        empty.append(el("p", "", "没有匹配的服务"));
      } else {
        empty.append(el("p", "", "尚未添加模型服务"));
        const cta = el("button", "primary-button", "添加模型服务");
        cta.type = "button";
        cta.addEventListener("click", openAddDialog);
        empty.append(cta);
      }
      listBody.append(empty);
      return;
    }

    for (const item of filtered) {
      const card = el("button", "provider-card");
      card.type = "button";
      card.dataset.providerId = item.id;
      card.classList.toggle("is-selected", item.id === state.selectedId);
      card.setAttribute("aria-pressed", String(item.id === state.selectedId));
      card.addEventListener("click", () => selectProvider(item.id));

      const main = el("div", "provider-card-main");
      const top = el("div", "provider-card-top");
      const title = el("strong", "", item.alias || item.id);
      top.append(title);

      const hostText = item.service
        ? item.description
        : (providerHost(item.base_url) || "未设置地址");
      const meta = el("div", "provider-card-meta");
      meta.append(
        el("span", "provider-card-host", hostText),
        el("span", "provider-card-models", ` · ${(item.models || []).length} 模型`),
      );
      main.append(top, meta);

      card.append(createAvatar(item), main);
      listBody.append(card);
      if (item.id === focusedId) card.focus({ preventScroll: true });
    }
  }

  function renderDetail() {
    modelsView?.dispose();
    modelsView = null;
    updateModels = () => {};
    outcome = null;
    const provider = allProviders().find(p => p.id === state.selectedId);
    const service = provider?.service;
    if (selectedService?.element !== service?.element) {
      if (selectedService) void Promise.resolve(selectedService.cancel()).catch(onError);
      selectedService = service;
      if (service?.select) void Promise.resolve(service.select()).catch(onError);
    }
    detailShell.replaceChildren();
    detailShell.scrollTop = 0;
    if (!provider) {
      const empty = el("div", "provider-detail-empty");
      empty.append(el("p", "", allProviders().length ? "请选择模型服务" : "尚未添加模型服务"));
      if (!allProviders().length) {
        const btn = el("button", "primary-button", "添加模型服务");
        btn.type = "button";
        btn.addEventListener("click", openAddDialog);
        empty.append(btn);
      }
      detailShell.append(empty);
      return;
    }

    hideSecret = () => {};
    if (service) detailShell.append(service.element);
    else renderApiDetail(provider);
  }

  function renderApiDetail(profile) {
    const head = el("header", "provider-detail-head");
    const identity = el("div", "provider-detail-identity");
    const titleEl = el("h2", "provider-detail-title", profile.alias || profile.id);
    const avatar = createAvatar(profile);
    identity.append(avatar, titleEl);

    const headActions = el("div", "provider-head-actions");
    const testTopBtn = el("button", "secondary-button", "测试连接");
    testTopBtn.type = "button";
    testTopBtn.addEventListener("click", () => request ? cancelRequest() : runProbe("test_connection", profile.models[0]));
    headActions.append(testTopBtn);
    head.append(identity, headActions);

    const form = el("div", "provider-form");

    const aliasRow = el("div", "form-row");
    const aliasLabel = el("label", "", "名称");
    aliasLabel.htmlFor = `provider-alias-${profile.id}`;
    const aliasInput = el("input");
    aliasInput.dataset.providerField = "alias";
    aliasInput.id = aliasLabel.htmlFor;
    aliasInput.type = "text";
    aliasInput.value = profile.alias;
    aliasInput.addEventListener("input", () => {
      profile.alias = aliasInput.value;
      titleEl.textContent = aliasInput.value.trim() || profile.id;
      applyAvatar(avatar, { ...presetForProfile(profile), initial: profile.alias });
      renderList();
      commitWrite();
    });
    aliasRow.append(aliasLabel, aliasInput);

    const urlRow = el("div", "form-row");
    const urlLabel = el("label", "", "API 地址");
    urlLabel.htmlFor = `provider-url-${profile.id}`;
    const urlInput = el("input");
    urlInput.dataset.providerField = "base_url";
    urlInput.id = urlLabel.htmlFor;
    urlInput.type = "text";
    urlInput.value = profile.base_url;
    urlInput.placeholder = "通常以 /v1 结尾";
    urlInput.addEventListener("input", () => {
      profile.base_url = urlInput.value;
      applyAvatar(avatar, { ...presetForProfile(profile), initial: profile.alias });
      urlInput.classList.remove("is-invalid");
      invalidateProbe();
      renderList();
      commitWrite(false);
    });
    urlRow.append(urlLabel, urlInput);

    const keyRow = el("div", "form-row");
    const keyLabel = el("label", "", "API Key");
    keyLabel.htmlFor = `provider-key-${profile.id}`;
    const secretWrap = el("div", "provider-key-controls");
    const keyInput = el("input");
    keyInput.dataset.providerField = "api_key";
    keyInput.id = keyLabel.htmlFor;
    keyInput.type = "password";
    keyInput.value = profile.api_key;
    keyInput.autocomplete = "off";
    keyInput.placeholder = profile.configured ? "留空保留原密钥" : "填写 API Key";

    const eyeBtn = el("button", "provider-secret-toggle");
    eyeBtn.type = "button";
    function showSecret(visible) {
      keyInput.type = visible ? "text" : "password";
      eyeBtn.setAttribute("aria-label", visible ? "隐藏 API Key" : "显示 API Key");
      eyeBtn.replaceChildren(createEyeSvg(document, visible));
    }
    hideSecret = () => showSecret(false);
    hideSecret();
    eyeBtn.addEventListener("click", () => showSecret(keyInput.type === "password"));
    const keyField = el("div", "provider-secret-wrap");
    keyField.append(keyInput, eyeBtn);
    secretWrap.append(keyField);

    keyInput.addEventListener("input", () => {
      profile.api_key = keyInput.value;
      profile.credential_action = keyInput.value.trim() ? "replace" : profile.configured ? "keep" : "clear";
      invalidateProbe();
      commitWrite(false);
    });

    if (profile.configured) {
      const clear = el("button", "secondary-button compact-button", "清除凭据");
      clear.type = "button";
      clear.addEventListener("click", () => {
        invalidateProbe();
        profile.configured = false;
        profile.api_key = "";
        profile.credential_action = "clear";
        renderDetail();
        commitWrite(false);
      });
      secretWrap.append(clear);
    }
    keyRow.append(keyLabel, secretWrap);
    form.append(aliasRow, urlRow, keyRow);

    const view = createProviderModelList({ document,
      getUsages: id => getModelSlots().filter(({ selection }) => selection.serviceKey === serviceKey
        && selection.profileId === profile.id && selection.modelId === id).map(slot => slot.label),
      test: id => runProbe("test_connection", id), cancel: cancelRequest, onError,
      remove(id) {
        if (request?.modelId === id) cancelRequest();
        profile.models = profile.models.filter(model => model !== id);
        if (outcome?.id === id) outcome = null;
        modelsChanged();
      },
    });
    modelsView = view;
    const fetchBtn = el("button", "secondary-button", "获取模型列表");
    fetchBtn.type = "button";
    fetchBtn.addEventListener("click", () => request ? cancelRequest() : runProbe("list_models"));
    view.tools.append(fetchBtn);

    const addRow = el("div", "provider-model-add");
    const input = el("input");
    input.type = "text";
    input.placeholder = "手动添加模型 ID";
    input.value = manualDrafts.get(profile.id) || "";
    input.addEventListener("input", () => manualDrafts.set(profile.id, input.value));
    const add = el("button", "secondary-button compact-button", "添加");
    add.type = "button";
    function addModel() {
      const id = input.value.trim();
      if (!id) return;
      if (profile.models.includes(id)) { notify("该模型已存在。", "info"); return; }
      profile.models.push(id);
      input.value = "";
      manualDrafts.delete(profile.id);
      modelsChanged();
    }
    add.addEventListener("click", addModel);
    input.addEventListener("keydown", event => {
      if (event.key === "Enter" && !event.isComposing) { event.preventDefault(); addModel(); }
    });
    addRow.append(input, add);
    view.element.append(addRow);

    const foot = el("footer", "provider-detail-foot");
    const clearModelsBtn = el("button", "secondary-button provider-clear-models", "清空模型");
    clearModelsBtn.type = "button";
    clearModelsBtn.addEventListener("click", async () => {
      if (!await confirmAction(`确定移除「${profile.alias || profile.id}」下的全部模型吗？`) || disposed || modelsView !== view) return;
      invalidateProbe();
      profile.models = [];
      modelsChanged();
    });
    foot.append(clearModelsBtn);

    function modelsChanged() {
      updateModels();
      renderList();
      commitWrite();
    }

    function invalidateProbe() {
      if (request || dialog) cancelRequest();
      outcome = null;
      view.reset();
      updateModels();
    }

    updateModels = () => {
      const fetching = request?.operation === "list_models";
      const testing = request?.operation === "test_connection" ? request.modelId : "";
      fetchBtn.disabled = Boolean(testing);
      fetchBtn.textContent = fetching ? "取消获取" : "获取模型列表";
      testTopBtn.disabled = fetching;
      testTopBtn.textContent = testing ? "取消测试" : "测试连接";
      clearModelsBtn.hidden = profile.models.length < 2;
      view.update(profile.models, { testing, outcome, blocked: fetching });
    };
    updateModels();

    async function runProbe(operation, modelId = "") {
      const base_url = profile.base_url?.trim();
      if (!base_url) {
        urlInput.classList.add("is-invalid");
        urlInput.focus();
        notify("请先填写 API 地址。", "error");
        return;
      }
      if (operation === "test_connection" && !modelId) {
        notify("请先添加模型。", "info");
        return;
      }
      const ticket = { operation, modelId };
      request = ticket;
      if (operation === "test_connection") outcome = null;
      updateModels();
      try {
        const result = await probe(operation, { profileId: profile.id, base_url, modelId,
          credential: { action: profile.credential_action || "keep",
            value: profile.credential_action === "replace" ? profile.api_key.trim() : "" },
        });
        if (request !== ticket) return;
        if (operation === "test_connection") outcome = { id: modelId };
        else if (result.models.length) openModelPicker(profile, result.models, modelsChanged);
        else notify("未获取到模型列表。", "info");
      } catch (error) {
        if (request !== ticket) return;
        if (operation === "test_connection") outcome = { id: modelId, error };
        else onError(error, "获取模型列表失败");
      } finally {
        if (request === ticket) {
          request = null;
          updateModels();
          if (operation === "test_connection") notifyModelTestResult(notify, outcome.error);
        }
      }
    }

    const deleteBtn = el("button", "danger-button", "删除模型服务");
    deleteBtn.type = "button";
    deleteBtn.addEventListener("click", async () => {
      const ok = await confirmAction(`确定删除「${profile.alias || profile.id}」吗？`);
      if (!ok || disposed || modelsView !== view) return;
      state.profiles = state.profiles.filter((item) => item.id !== profile.id);
      cancelRequest();
      manualDrafts.delete(profile.id);
      state.selectedId = allProviders()[0]?.id || "";
      renderAll();
      commitWrite();
    });
    foot.append(deleteBtn);

    detailShell.append(head, form, view.element, foot);
  }

  function openModelPicker(profile, discovered, modelsChanged) {
    const existing = new Set(profile.models || []);
    const search = el("input", "model-picker-search");
    search.type = "search";
    search.autocomplete = "off";
    search.placeholder = "筛选模型";

    const toolbar = el("div", "model-picker-toolbar");
    const list = el("div", "model-picker-list");

    const rows = discovered.map(modelId => {
      const item = el("label", "check-control model-picker-item");
      const checkbox = document.createElement("input");
      checkbox.type = "checkbox";
      checkbox.value = modelId;
      checkbox.checked = !existing.has(modelId);
      const name = el("span", "", existing.has(modelId) ? `${modelId}（已添加）` : modelId);
      item.append(checkbox, name);
      list.append(item);
      return { item, checkbox, modelId };
    });

    search.addEventListener("input", () => {
      const q = search.value.trim().toLowerCase();
      for (const r of rows) {
        r.item.hidden = Boolean(q && !r.modelId.toLowerCase().includes(q));
      }
    });

    const mkBtn = (text, cls, fn) => {
      const b = el("button", cls, text);
      b.type = "button";
      b.addEventListener("click", fn);
      return b;
    };

    const setVisible = (pred) => {
      for (const r of rows) {
        if (!r.item.hidden) r.checkbox.checked = pred(r);
      }
    };

    toolbar.append(
      mkBtn("全选", "secondary-button compact-button", () => setVisible(() => true)),
      mkBtn("只选新增", "secondary-button compact-button", () => setVisible((r) => !existing.has(r.modelId))),
      mkBtn("全不选", "secondary-button compact-button", () => setVisible(() => false)),
    );

    const actions = el("div", "confirm-actions");
    actions.append(
      mkBtn("取消", "secondary-button", closeDialog),
      mkBtn("添加", "primary-button", () => {
        if (dialog !== picker) return;
        let added = 0;
        for (const r of rows) {
          if (!r.checkbox.checked) continue;
          if (!profile.models.includes(r.modelId)) {
            profile.models.push(r.modelId);
            added += 1;
          }
        }
        closeDialog();
        if (added) {
          modelsChanged();
          notify(`已添加 ${added} 个模型。`, "success");
        } else {
          notify("没有新增模型。", "info");
        }
      }),
    );

    const picker = openDialog("model-picker-dialog", `获取到 ${discovered.length} 个模型`, search, toolbar, list, actions);
  }

  function addApiProfile(preset) {
    const profile = {
      id: window.crypto.randomUUID(),
      alias: preset?.label || "新模型服务",
      base_url: preset?.base_url || "",
      api_key: "",
      configured: false,
      credential_action: "keep",
      createdAt: nextCreatedAt(),
      models: [],
    };
    state.profiles.push(profile);
    state.search = "";
    searchInput.value = "";
    selectProvider(profile.id);
    commitWrite();
  }

  function openAddDialog() {
    if (request) cancelRequest();
    const grid = el("div", "provider-preset-grid");
    for (const preset of presets) {
      const option = el("button", "provider-preset-option");
      option.type = "button";
      const avatar = el("span", "provider-avatar");
      applyAvatar(avatar, { iconUrl: preset.iconUrl, initial: preset.label });
      option.append(avatar, el("span", "", preset.label));
      option.addEventListener("click", () => {
        addApiProfile(preset);
        closeDialog();
      });
      grid.append(option);
    }

    for (const preset of modelServicePresets()) {
      const option = el("button", "provider-preset-option");
      option.type = "button";
      const avatar = el("span", "provider-avatar");
      applyAvatar(avatar, { ...preset, initial: preset.label });
      option.append(avatar, el("span", "", preset.label));
      option.addEventListener("click", async () => {
        option.disabled = true;
        try {
          const id = await preset.add({ createdAt: nextCreatedAt() });
          if (dialog !== chooser) return;
          state.search = searchInput.value = "";
          selectProvider(id);
          closeDialog();
        } catch (error) { if (!disposed) onError(error); }
        finally { option.disabled = false; }
      });
      grid.append(option);
    }

    const customOpt = el("button", "provider-preset-option");
    customOpt.type = "button";
    const customAvatar = el("span", "provider-avatar is-initial");
    customAvatar.append(createIcon(document, "plus"));
    customOpt.append(customAvatar, el("span", "", "自定义"));
    customOpt.addEventListener("click", () => {
      addApiProfile(null);
      closeDialog();
    });
    grid.append(customOpt);

    const actions = el("div", "confirm-actions");
    const cancelBtn = el("button", "secondary-button", "取消");
    cancelBtn.type = "button";
    cancelBtn.addEventListener("click", closeDialog);
    actions.append(cancelBtn);

    const chooser = openDialog("provider-add-dialog", "添加模型服务", grid, actions);
  }

  function renderAll() {
    if (disposed) return;
    renderList();
    renderDetail();
  }

  searchInput.addEventListener("input", () => {
    state.search = searchInput.value;
    renderList();
  });
  searchClear.addEventListener("click", () => {
    state.search = "";
    searchInput.value = "";
    renderList();
    searchInput.focus();
  });
  addBtn.addEventListener("click", openAddDialog);

  loadInitial();
  renderAll();

  return {
    element: root,
    cancel() {
      hideSecret();
      return cancelRequest();
    },
    update() {
      if (JSON.stringify(read() || []) !== lastValue) {
        cancelRequest();
        loadInitial();
        renderAll();
      } else {
        modelsView?.refreshUsages();
      }
    },
    updateContributions() {
      if (disposed) return;
      const providers = allProviders();
      const current = providers.find(p => p.id === state.selectedId);
      if (!current && (state.selectedId || providers.length)) {
        selectProvider(providers[0]?.id || "");
      } else {
        renderList();
        if (current?.service?.element !== selectedService?.element) renderDetail();
        modelsView?.refreshUsages();
      }
    },
    dispose() {
      disposed = true;
      cancelRequest();
      modelsView?.dispose();
      if (selectedService) void Promise.resolve(selectedService.cancel()).catch(onError);
      root.remove();
    },
  };
}
