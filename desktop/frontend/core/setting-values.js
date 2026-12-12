export function clampSetting(value, [minimum, maximum, fallback]) {
  const number = typeof value === "number" || (typeof value === "string" && value.trim()) ? Number(value) : NaN;
  return Math.max(minimum, Math.min(maximum, Number.isFinite(number) ? Math.round(number) : fallback));
}

export function settingLimits(defaults, supplied) {
  return Object.fromEntries(Object.entries(defaults).map(([field, fallback]) => {
    const range = supplied?.[field];
    return [field, Array.isArray(range) && range.length >= 3 && range.slice(0, 3).every(Number.isFinite)
      && range[0] <= range[1] ? range : fallback];
  }));
}

export function settingBoolean(value, fallback = false) {
  if (value === true || value === 1 || value === "true" || value === "1") return true;
  if (value === false || value === 0 || value === "false" || value === "0") return false;
  return fallback;
}
