export const PRODUCT_LAYOUT_STATE = "product";
const MAX_PLACEHOLDER_TEXT = 4096;
const ADJUSTMENT_KEYS = Object.freeze([
  "controlPanelWidth",
  "bubbleMaxHeight",
  "controlPanelVerticalOffset",
  "inputBarOffset",
]);

function copyRect(rect) {
  return rect.map((value) => Number(value));
}

function bootstrapSurface(value, layout) {
  const bounds = value?.logicalBounds;
  const fallback = [...layout.activeOffset, ...layout.activeWindowSize];
  const activeBounds = fallback.map((n, i) => normalizedMeasurement(bounds?.[i], i < 2 ? 0 : 1,
    layout.windowSize[i % 2], n));
  const scale = Number(value?.contentScale);
  return { activeBounds, revision: Math.max(0, Math.round(Number(value?.revision) || 0)),
    contentScale: Number.isFinite(scale) && scale > 0 ? Math.min(1, scale) : 1 };
}

function normalizedInteger(value, range) {
  const parsed = Number(value);
  if (!Number.isFinite(parsed)) return range.default;
  return Math.max(range.minimum, Math.min(range.maximum, Math.round(parsed)));
}

function normalizedMeasurement(value, minimum, maximum, fallback) {
  const parsed = Number(value);
  if (!Number.isFinite(parsed)) return fallback;
  return Math.max(minimum, Math.min(maximum, Math.round(parsed)));
}

export function normalizeLayoutAdjustments(contract, adjustments = {}) {
  const panel = contract?.controlPanel;
  if (!panel) throw new Error("missing control panel layout contract");
  return Object.freeze(Object.fromEntries(ADJUSTMENT_KEYS.map((key) => [
    key,
    normalizedInteger(adjustments?.[key], panel[key]),
  ])));
}

function computeControlPanelRects(contract, adjustments, measurements = {}) {
  const panel = contract.controlPanel;
  const width = adjustments.controlPanelWidth;
  const inputHeight = normalizedMeasurement(
    measurements.inputHeight,
    panel.inputBaseHeight,
    panel.inputMaxHeight,
    panel.inputBaseHeight,
  );
  const x = Math.round(panel.centerX - width / 2);
  const referenceBubbleBottom = panel.bubbleBottom - adjustments.controlPanelVerticalOffset;
  const requestedInputTop = referenceBubbleBottom + panel.inputGap + adjustments.inputBarOffset;
  // Reserve the maximum composer height at every settings position. Content can then grow
  // downward without moving the bubble; only an explicit layout setting may reposition both.
  const reservedOverflow = Math.max(
    0,
    requestedInputTop + panel.inputMaxHeight - contract.viewport.windowSize[1],
  );
  const inputTop = requestedInputTop - reservedOverflow;
  const bubbleBottom = referenceBubbleBottom - reservedOverflow;
  const bubbleHeightMaximum = normalizedMeasurement(
    measurements.bubbleHeightMaximum,
    adjustments.bubbleMaxHeight,
    bubbleBottom,
    adjustments.bubbleMaxHeight,
  );
  const bubbleHeight = normalizedMeasurement(
    measurements.bubbleHeight,
    panel.bubbleMinHeight,
    bubbleHeightMaximum,
    adjustments.bubbleMaxHeight,
  );
  const bubbleRect = [x, bubbleBottom - bubbleHeight, width, bubbleHeight];
  const inputRect = [x, inputTop, width, inputHeight];
  const controlsRect = [x + width - 40, bubbleRect[1] + 10, 30, 30];
  return Object.freeze({ bubbleRect, inputRect, controlsRect });
}

export function computePetLayout(
  contract,
  state = PRODUCT_LAYOUT_STATE,
  placeholderText = "",
  layoutAdjustments = {},
  measurements = {},
  visibility = {},
) {
  const source = contract.states[PRODUCT_LAYOUT_STATE];
  const adjustments = normalizeLayoutAdjustments(contract, layoutAdjustments);
  const controlPanel = computeControlPanelRects(contract, adjustments, measurements);
  const bubbleVisible = visibility.bubbleVisible !== false;
  const inputVisible = visibility.inputVisible !== false;
  const visibleRects = [[source.portraitRect, 2]];
  if (bubbleVisible) {
    visibleRects.push([controlPanel.bubbleRect, 2], [controlPanel.controlsRect, 4]);
  }
  if (inputVisible) visibleRects.push([controlPanel.inputRect, 4]);
  const left = Math.max(0, Math.min(...visibleRects.map(([rect, outset]) => rect[0] - outset)));
  const top = Math.max(0, Math.min(...visibleRects.map(([rect, outset]) => rect[1] - outset)));
  const right = Math.min(source.windowSize[0], Math.max(...visibleRects.map(([rect, outset]) => rect[0] + rect[2] + outset)));
  const bottom = Math.min(source.windowSize[1], Math.max(...visibleRects.map(([rect, outset]) => rect[1] + rect[3] + outset)));
  return Object.freeze({
    contractVersion: contract.schemaVersion,
    state: PRODUCT_LAYOUT_STATE,
    windowSize: copyRect(contract.viewport.windowSize),
    activeWindowSize: Object.freeze([right - left, bottom - top]),
    activeOffset: Object.freeze([left, top]),
    portraitRect: copyRect(source.portraitRect),
    bubbleRect: copyRect(controlPanel.bubbleRect),
    inputRect: copyRect(controlPanel.inputRect),
    controlsRect: copyRect(controlPanel.controlsRect),
    bubbleVisible,
    inputVisible,
    portraitAnchor: copyRect(contract.viewport.portraitAnchor),
    layoutAdjustments: adjustments,
    measurements: Object.freeze({
      bubbleHeight: controlPanel.bubbleRect[3],
      inputHeight: controlPanel.inputRect[3],
    }),
    placeholderText: String(placeholderText).slice(0, MAX_PLACEHOLDER_TEXT),
  });
}

function setRect(root, name, rect) {
  const [x, y, width, height] = rect;
  root.style.setProperty(`--${name}-x`, `${x}px`);
  root.style.setProperty(`--${name}-y`, `${y}px`);
  root.style.setProperty(`--${name}-width`, `${width}px`);
  root.style.setProperty(`--${name}-height`, `${height}px`);
}

export function applyControlPanelWidth(root, contract, adjustments = {}) {
  const normalized = normalizeLayoutAdjustments(contract, adjustments);
  const width = normalized.controlPanelWidth;
  const x = Math.round(contract.controlPanel.centerX - width / 2);
  for (const name of ["bubble", "input"]) {
    root.style.setProperty(`--${name}-x`, `${x}px`);
    root.style.setProperty(`--${name}-width`, `${width}px`);
  }
  return normalized;
}

export function applyPetLayout(root, layout, contentScale, activeBounds = null) {
  const [windowWidth, windowHeight] = layout.windowSize;
  // macOS moves a fixed native WebView inside the dynamic window. Its DOM stays canonical;
  // applying the window crop here as well would translate the content twice.
  const [activeX, activeY] = root.dataset.nativeViewport === "true"
    ? [0, 0]
    : activeBounds ?? [layout.activeOffset[0], layout.activeOffset[1]];
  root.style.setProperty("--stage-width", `${windowWidth}px`);
  root.style.setProperty("--stage-height", `${windowHeight}px`);
  root.style.setProperty("--content-scale", String(contentScale));
  root.style.left = `${-activeX * contentScale}px`;
  root.style.top = `${-activeY * contentScale}px`;
  root.dataset.surfaceX = String(activeX);
  root.dataset.surfaceY = String(activeY);
  setRect(root, "portrait", layout.portraitRect);
  setRect(root, "bubble", layout.bubbleRect);
  setRect(root, "input", layout.inputRect);
  setRect(root, "controls", layout.controlsRect);
  root.dataset.layoutState = PRODUCT_LAYOUT_STATE;
}

export function samePetSurfaceGeometry(
  currentContentScale,
  currentActiveBounds,
  nextSurface,
) {
  return (
    currentContentScale === nextSurface?.contentScale
    && Array.isArray(currentActiveBounds)
    && Array.isArray(nextSurface?.activeBounds)
    && currentActiveBounds.length === 4
    && nextSurface.activeBounds.length === 4
    && currentActiveBounds.every((value, index) => value === nextSurface.activeBounds[index])
  );
}

export function applyBootstrapPetLayout(root, layout, diagnostics) {
  const bootstrap = bootstrapSurface(diagnostics, layout);
  root.dataset.nativeViewport = String(diagnostics?.backendMode === "macos_cursor_router");
  applyPetLayout(root, layout, bootstrap.contentScale, bootstrap.activeBounds);
  return bootstrap;
}
