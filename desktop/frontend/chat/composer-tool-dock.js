import { errorText } from "../core/error-display.js";
import { createIcon, hasIcon } from "../core/icons.js";
const MAX_VISIBLE_TOOLS = 4;

export function normalizeComposerToolsSnapshot(value) {
  const ids = new Set();
  const tools = [];
  for (const item of Array.isArray(value?.tools) ? value.tools : []) {
    if (typeof item?.id !== "string" || !item.id.trim() || typeof item.label !== "string" || !item.label.trim()) {
      console.warn("跳过缺少标识或名称的输入栏工具", item?.id);
      continue;
    }
    if (ids.has(item.id)) continue;
    ids.add(item.id);
    const icon = item.icon === "note" ? "sticky-note" : item.icon;
    tools.push({ id: item.id, label: item.label, description: item.description || "",
      icon: hasIcon(icon) ? icon : "sparkles" });
  }
  return { coreGenerationId: value?.coreGenerationId, tools };
}

function toolButton(document, tool, activate) {
  const button = document.createElement("button");
  button.type = "button";
  button.className = "composer-tool-dock__item";
  button.dataset.pluginTool = "true";
  button.dataset.toolId = tool.id;
  button.setAttribute("role", "menuitem");
  button.tabIndex = -1;

  const icon = document.createElement("span");
  icon.className = "composer-tool-dock__icon";
  icon.dataset.toolIcon = tool.icon;
  icon.setAttribute("aria-hidden", "true");
  icon.append(createIcon(document, tool.icon));

  const copy = document.createElement("span");
  copy.className = "composer-tool-dock__copy";
  const label = document.createElement("strong");
  label.textContent = tool.label;
  const description = document.createElement("small");
  description.textContent = tool.description || "插件扩展";
  copy.append(label, description);
  button.append(icon, copy);
  button.addEventListener("click", () => { void activate(tool, button); });
  return button;
}

export function createComposerToolRegistry({
  list,
  invoke,
  beforeActivate = async () => {},
  afterActivate = async () => {},
  onError = () => {},
} = {}) {
  if (!list || typeof invoke !== "function") {
    throw new Error("composer tool registry requires complete dependencies");
  }
  const document = list.ownerDocument;
  let disposed = false;
  let revision = 0;

  function syncScrollableState() {
    const toolCount = list.querySelectorAll?.(".composer-tool-dock__item").length || 0;
    list.dataset.scrollable = toolCount > MAX_VISIBLE_TOOLS ? "true" : "false";
  }

  function clearPluginTools() {
    for (const item of list.querySelectorAll?.("[data-plugin-tool='true']") || []) item.remove();
    syncScrollableState();
  }

  async function activate(tool, button) {
    if (disposed || button.disabled) return false;
    button.disabled = true;
    try {
      await beforeActivate();
      await invoke("composer_tool_invoke", { toolId: tool.id });
      await afterActivate(tool);
      return true;
    } catch (error) {
      onError(errorText(error));
      return false;
    } finally {
      button.disabled = false;
    }
  }

  async function refresh() {
    const current = ++revision;
    try {
      const snapshot = normalizeComposerToolsSnapshot(await invoke("composer_tools_get"));
      if (disposed || current !== revision) return false;
      clearPluginTools();
      for (const tool of snapshot.tools) list.append(toolButton(document, tool, activate));
      syncScrollableState();
      return true;
    } catch {
      if (!disposed && current === revision) clearPluginTools();
      return false;
    }
  }

  return Object.freeze({
    refresh,
    invalidate() {
      revision += 1;
      clearPluginTools();
    },
    dispose() {
      disposed = true;
      revision += 1;
      clearPluginTools();
    },
  });
}
