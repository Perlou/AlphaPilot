/**
 * 统一数字与时间格式化（frontend.md §8.3，基于 Intl.NumberFormat('zh-CN')）。
 */

const nfInt = new Intl.NumberFormat("zh-CN", { maximumFractionDigits: 0 });
const nfCny = new Intl.NumberFormat("zh-CN", {
  style: "currency",
  currency: "CNY",
  minimumFractionDigits: 2,
  maximumFractionDigits: 2,
});

function isNum(x: number | null | undefined): x is number {
  return typeof x === "number" && Number.isFinite(x);
}

export function pct(x: number | null | undefined, digits = 2): string {
  if (!isNum(x)) return "—";
  return `${(x * 100).toFixed(digits)}%`;
}

export function signedPct(x: number | null | undefined, digits = 2): string {
  if (!isNum(x)) return "—";
  if (Math.abs(x) < 1e-12) return `${(0).toFixed(digits)}%`;
  const sign = x > 0 ? "+" : "-";
  return `${sign}${(Math.abs(x) * 100).toFixed(digits)}%`;
}

export function bp(x: number | null | undefined, digits = 1): string {
  if (!isNum(x)) return "—";
  return `${(x * 10_000).toFixed(digits)} bp`;
}

export function int(x: number | null | undefined): string {
  if (!isNum(x)) return "—";
  return nfInt.format(Math.round(x));
}

export function float(x: number | null | undefined, digits = 3): string {
  if (!isNum(x)) return "—";
  return x.toFixed(digits);
}

export function pvalue(p: number | null | undefined): string {
  if (!isNum(p)) return "—";
  if (p < 0.001) return "<0.001";
  return p.toFixed(3);
}

export function cny(x: number | null | undefined, compact = false): string {
  if (!isNum(x)) return "—";
  if (!compact) return nfCny.format(x);
  const abs = Math.abs(x);
  const sign = x < 0 ? "-" : "";
  if (abs >= 1e8) return `${sign}¥${(abs / 1e8).toFixed(2)} 亿`;
  if (abs >= 1e4) return `${sign}¥${(abs / 1e4).toFixed(2)} 万`;
  return nfCny.format(x);
}

export function usd(x: number | null | undefined): string {
  if (!isNum(x)) return "—";
  const abs = Math.abs(x);
  const digits = abs > 0 && abs < 1 ? 4 : 2;
  return `${x < 0 ? "-" : ""}$${abs.toFixed(digits)}`;
}

export function tokens(n: number | null | undefined): string {
  if (!isNum(n)) return "—";
  if (n >= 1_000_000) return `${(n / 1_000_000).toFixed(2)}M`;
  if (n >= 1_000) return `${(n / 1_000).toFixed(1)}k`;
  return String(Math.round(n));
}

export function dur(ms: number | null | undefined): string {
  if (!isNum(ms)) return "—";
  if (ms < 1000) return `${Math.round(ms)}ms`;
  if (ms < 60_000) return `${(ms / 1000).toFixed(1)}s`;
  return `${Math.round(ms / 60_000)}m`;
}

export function formatTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString("zh-CN", {
    timeZone: "Asia/Shanghai",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    second: "2-digit",
    hour12: false,
  });
}

export function formatDateTime(iso: string | null | undefined): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (Number.isNaN(d.getTime())) return iso;
  return d.toLocaleString("zh-CN", {
    timeZone: "Asia/Shanghai",
    year: "numeric",
    month: "2-digit",
    day: "2-digit",
    hour: "2-digit",
    minute: "2-digit",
    hour12: false,
  });
}
