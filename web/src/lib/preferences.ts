/**
 * 主题与涨跌配色偏好（frontend.md §8.1–§8.2）。
 */

export type ThemeMode = "light" | "dark";
export type ColorConvention = "cn" | "intl";

const THEME_KEY = "ap.theme";
const UPDOWN_KEY = "ap.colorConvention";
const SIDEBAR_KEY = "ap.sidebarCollapsed";

export function loadTheme(): ThemeMode {
  const saved = localStorage.getItem(THEME_KEY);
  if (saved === "light" || saved === "dark") return saved;
  return window.matchMedia?.("(prefers-color-scheme: dark)").matches ? "dark" : "light";
}

export function applyTheme(mode: ThemeMode): void {
  localStorage.setItem(THEME_KEY, mode);
  document.documentElement.dataset.theme = mode;
}

export function loadColorConvention(): ColorConvention {
  const saved = localStorage.getItem(UPDOWN_KEY);
  return saved === "intl" ? "intl" : "cn";
}

export function applyColorConvention(conv: ColorConvention): void {
  localStorage.setItem(UPDOWN_KEY, conv);
  document.documentElement.dataset.updown = conv;
}

export function loadSidebarCollapsed(): boolean {
  return localStorage.getItem(SIDEBAR_KEY) === "1";
}

export function saveSidebarCollapsed(collapsed: boolean): void {
  localStorage.setItem(SIDEBAR_KEY, collapsed ? "1" : "0");
}

export function initPreferences(): void {
  applyTheme(loadTheme());
  applyColorConvention(loadColorConvention());
}
