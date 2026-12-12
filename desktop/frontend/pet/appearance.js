import { settingBoolean, clampSetting, settingLimits } from "../core/setting-values.js";
import { FALLBACK_THEME_TOKENS, normalizeThemeTokens } from "../core/theme.js";

const THEME_KEYS = Object.keys(FALLBACK_THEME_TOKENS);
export const APPEARANCE_LIMITS = {
  portraitScalePercent: [50, 150, 100], controlPanelWidth: [420, 860, 640], bubbleMaxHeight: [96, 400, 128],
  controlPanelVerticalOffset: [-400, 400, 0], inputBarOffset: [0, 400, 0], speechFontSize: [10, 24, 19],
  nameFontSize: [10, 20, 13], inputFontSize: [12, 20, 15],
};
const VISUAL_EFFECT_MODES = new Set(["solid", "gaussian_blur", "liquid_glass"]);

export function createAppearanceMutationGuard() {
  let revision = 0;
  return Object.freeze({
    begin() {
      revision += 1;
      return revision;
    },
    supersede() {
      revision += 1;
    },
    isCurrent(candidate) {
      return candidate === revision;
    },
  });
}

export function validateAppearancePublication(publication, presentation) {
  if (
    !presentation?.generationId || !presentation?.characterId
    || publication?.coreGenerationId !== presentation.generationId
    || publication.characterId !== presentation.characterId
  ) {
    throw new Error("APPEARANCE_IDENTITY_STALE");
  }
  return validateAppearanceValues(publication.values, undefined, presentation.themeTokens);
}

export function validateAppearanceValues(values, limits, theme) {
  const ranges = settingLimits(APPEARANCE_LIMITS, limits);
  const numbers = Object.fromEntries(Object.entries(ranges).map(([field, range]) =>
    [field, clampSetting(values?.[field], range)]));
  return Object.freeze({
    ...numbers,
    visualEffectMode: VISUAL_EFFECT_MODES.has(values?.visualEffectMode) ? values.visualEffectMode : "solid",
    bubbleAutoExpand: settingBoolean(values?.bubbleAutoExpand),
    themeTokens: normalizeThemeTokens(values?.themeTokens, theme),
  });
}

export function constrainedPortraitScale({ requestedPercent, sourceSize, portraitRect, windowSize }) {
  const [sourceWidth, sourceHeight] = sourceSize || [];
  const [x, y, targetWidth, targetHeight] = portraitRect || [];
  const [windowWidth, windowHeight] = windowSize || [];
  if (
    ![sourceWidth, sourceHeight, x, y, targetWidth, targetHeight, windowWidth, windowHeight].every(Number.isFinite)
    || sourceWidth <= 0
    || sourceHeight <= 0
    || targetWidth <= 0
    || targetHeight <= 0
    || requestedPercent < 50
    || requestedPercent > 150
  ) {
    throw new Error("APPEARANCE_PORTRAIT_SCALE_INVALID");
  }
  const contain = Math.min(targetWidth / sourceWidth, targetHeight / sourceHeight);
  const baseWidth = sourceWidth * contain;
  const baseHeight = sourceHeight * contain;
  const centerX = x + targetWidth / 2;
  const bottom = y + targetHeight;
  const maxWidth = 2 * Math.min(centerX, windowWidth - centerX);
  const maxHeight = Math.min(bottom, windowHeight);
  return Math.min(requestedPercent / 100, maxWidth / baseWidth, maxHeight / baseHeight);
}

export function applyAppearanceVariables(values, root = document.documentElement) {
  root.style.setProperty("--speech-font-size", `${values.speechFontSize}px`);
  root.style.setProperty("--name-font-size", `${values.nameFontSize}px`);
  root.style.setProperty("--input-font-size", `${values.inputFontSize}px`);
}

export function appearanceChanges(previous, next) {
  const theme = THEME_KEYS.some((key) => previous?.themeTokens?.[key] !== next?.themeTokens?.[key]);
  const fonts = ["speechFontSize", "nameFontSize", "inputFontSize"]
    .some((field) => previous?.[field] !== next?.[field]);
  const layout = ["controlPanelWidth", "bubbleMaxHeight", "bubbleAutoExpand", "controlPanelVerticalOffset", "inputBarOffset"]
    .some((field) => previous?.[field] !== next?.[field]);
  return Object.freeze({
    theme,
    fonts,
    layout,
    visualEffect: previous?.visualEffectMode !== next?.visualEffectMode,
    portrait: previous?.portraitScalePercent !== next?.portraitScalePercent,
  });
}
