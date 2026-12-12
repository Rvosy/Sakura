const STATUSES = new Set(["available", "read_only", "unavailable"]);

function normalizeManifest(manifest) {
  const sections = {};
  for (const [section, value] of Object.entries(manifest.sections || {})) {
    if (!value || typeof value !== "object" || Array.isArray(value)) {
      console.warn("跳过无效的设置分区", section);
      continue;
    }
    const status = STATUSES.has(value.status) ? value.status : "unavailable";
    const features = Object.fromEntries(Object.entries(value.features || {}).map(([key, state]) =>
      [key, STATUSES.has(state) ? state : "unavailable"]));
    sections[section] = Object.freeze({ status, features });
  }
  const availableSections = Object.keys(sections).filter((key) => sections[key].status === "available");
  const readOnlySections = Object.keys(sections).filter((key) => sections[key].status === "read_only");
  return Object.freeze({
    schemaVersion: 1,
    windowGeneration: manifest.windowGeneration,
    sections: Object.freeze(sections),
    availableSections: Object.freeze(availableSections),
    readOnlySections: Object.freeze(readOnlySections),
    unavailableReasons: Object.fromEntries(Object.entries(manifest.unavailableReasons || {}).filter(([, reason]) => typeof reason === "string")),
  });
}

export function validateCapabilityManifest(manifest) {
  if (!manifest || typeof manifest !== "object" || Array.isArray(manifest)) {
    throw new Error("invalid settings capability manifest");
  }
  if (manifest.schemaVersion !== 1) throw new Error("unsupported settings capability schema");
  if (!Number.isSafeInteger(manifest.windowGeneration) || manifest.windowGeneration < 1) {
    throw new Error("invalid settings window generation");
  }
  return normalizeManifest(manifest);
}

export function featureStatus(manifest, feature) {
  for (const section of Object.values(manifest.sections || {})) {
    if (feature in section.features) return section.features[feature];
  }
  return "unavailable";
}

export function inputVisualEffectModes(manifest) {
  const modes = [
    { id: "solid", label: "纯色块", feature: null },
    {
      id: "gaussian_blur",
      label: "高斯模糊",
      feature: "appearance.input_visual_effect.gaussian_blur",
    },
    {
      id: "liquid_glass",
      label: "液态玻璃",
      feature: "appearance.input_visual_effect.liquid_glass",
    },
  ];
  return Object.freeze(modes.map(({ id, label, feature }) => {
    const disabled = feature ? featureStatus(manifest, feature) !== "available" : false;
    return Object.freeze({
      id,
      label,
      disabled,
      reason: disabled
        ? manifest.unavailableReasons?.[feature] || "当前系统不支持此效果"
        : "",
    });
  }));
}

export function applyCapabilityManifest(document, input) {
  const manifest = validateCapabilityManifest(input);
  const available = new Set(manifest.availableSections);
  const readOnly = new Set(manifest.readOnlySections);
  const enabled = new Set([...available, ...readOnly]);
  document.body.dataset.settingsHost = "runtime-v2";
  document.body.dataset.windowGeneration = String(manifest.windowGeneration);

  for (const item of document.querySelectorAll(".nav-item[data-page]")) {
    const section = item.dataset.page;
    const unavailable = !enabled.has(section);
    if (item.hasAttribute?.("data-hide-when-unavailable")) item.hidden = unavailable;
    item.disabled = unavailable;
    item.classList.remove("is-active");
    item.removeAttribute("aria-current");
    if (unavailable) item.dataset.tooltip = manifest.unavailableReasons[section] || "暂不可用";
  }
  for (const page of document.querySelectorAll(".settings-page")) {
    page.classList.remove("is-active");
    page.hidden = true;
  }

  const shell = document.getElementById("capabilityShell");
  shell.hidden = enabled.size > 0;
  if (enabled.size === 0) {
    document.getElementById("pageTitle").textContent = "设置";
    document.getElementById("pageSubtitle").textContent = "";
    document.getElementById("pageSubtitle").hidden = true;
  }

  const firstSection = Array.from(document.querySelectorAll(".nav-item[data-page]"))
    .map((item) => item.dataset.page)
    .find((section) => enabled.has(section));
  if (firstSection) {
    const item = document.querySelector(`.nav-item[data-page="${firstSection}"]`);
    const page = document.getElementById(`page-${firstSection}`);
    item?.classList.add("is-active");
    item?.setAttribute("aria-current", "page");
    if (page) {
      page.hidden = false;
      page.classList.add("is-active");
      if (readOnly.has(firstSection)) {
        for (const control of page.querySelectorAll("input, select, textarea, button")) control.disabled = true;
      }
    }
  }

  for (const control of document.querySelectorAll("[data-settings-feature]")) {
    const status = featureStatus(manifest, control.dataset.settingsFeature);
    if (status !== "available") control.disabled = true;
    if (status === "unavailable") {
      control.dataset.tooltip = manifest.unavailableReasons[control.dataset.settingsFeature] || "暂不可用";
    }
  }

  for (const item of document.querySelectorAll(".nav-item[data-page]")) {
    if (!enabled.has(item.dataset.page)) continue;
    item.addEventListener("click", () => {
      for (const page of document.querySelectorAll(".settings-page")) {
        page.hidden = page.id !== `page-${item.dataset.page}`;
      }
    });
  }

  const writable = [...available].some((section) => manifest.sections[section]?.status === "available");
  document.getElementById("applyButton").hidden = !writable;
  document.getElementById("saveButton").hidden = !writable;
  const cancel = document.getElementById("cancelButton");
  cancel.textContent = writable ? "取消" : "关闭";
  return manifest;
}
