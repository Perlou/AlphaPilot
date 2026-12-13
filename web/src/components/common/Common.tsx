/**
 * 全站共用原子组件：Num、SignedNum、EvidenceBadge、StatusBadge、IntegrityBanner、
 * PageHeader、StatTile、EmptyState、ErrorState、Forbidden、CopyButton（frontend.md §7 & §8.4）。
 */

import {
  AlertTriangle,
  Ban,
  Check,
  Copy,
  Info,
  RefreshCw,
  ShieldAlert,
} from "lucide-react";
import { useState, type ReactNode } from "react";
import { ProblemError } from "../../api/problem";
import { EVIDENCE_DESC, labelOf } from "../../i18n/enums";
import * as fmt from "../../lib/format";

export function Num({
  value,
  kind = "float",
  digits,
  className = "",
}: {
  value: number | null | undefined;
  kind?: "pct" | "bp" | "int" | "float" | "cny" | "cny_compact" | "usd" | "pvalue" | "tokens" | "dur";
  digits?: number;
  className?: string;
}) {
  let text = "—";
  switch (kind) {
    case "pct":
      text = fmt.pct(value, digits ?? 2);
      break;
    case "bp":
      text = fmt.bp(value, digits ?? 1);
      break;
    case "int":
      text = fmt.int(value);
      break;
    case "float":
      text = fmt.float(value, digits ?? 3);
      break;
    case "cny":
      text = fmt.cny(value, false);
      break;
    case "cny_compact":
      text = fmt.cny(value, true);
      break;
    case "usd":
      text = fmt.usd(value);
      break;
    case "pvalue":
      text = fmt.pvalue(value);
      break;
    case "tokens":
      text = fmt.tokens(value);
      break;
    case "dur":
      text = fmt.dur(value);
      break;
  }
  return <span className={`tabular-nums ${className}`}>{text}</span>;
}

export function SignedNum({
  value,
  kind = "pct",
  digits = 2,
  className = "",
}: {
  value: number | null | undefined;
  kind?: "pct" | "float";
  digits?: number;
  className?: string;
}) {
  if (typeof value !== "number" || !Number.isFinite(value)) {
    return <span className={`tabular-nums text-[var(--ink-muted)] ${className}`}>—</span>;
  }
  const isPos = value > 1e-12;
  const isNeg = value < -1e-12;
  const color = isPos ? "text-[var(--up)]" : isNeg ? "text-[var(--down)]" : "text-[var(--ink-2)]";
  const arrow = isPos ? "▲" : isNeg ? "▼" : "";
  const formatted =
    kind === "pct"
      ? fmt.signedPct(value, digits)
      : `${isPos ? "+" : ""}${value.toFixed(digits)}`;
  return (
    <span className={`inline-flex items-center gap-0.5 tabular-nums font-medium ${color} ${className}`}>
      {arrow && <span aria-hidden="true" className="text-[10px]">{arrow}</span>}
      <span>{formatted}</span>
    </span>
  );
}

export function EvidenceBadge({
  level,
  contamination,
}: {
  level: string | null | undefined;
  contamination?: string | null;
}) {
  const lv = level ?? "IS";
  const style =
    lv === "TRUE_OOS"
      ? "bg-blue-100 text-blue-800 border-blue-200 dark:bg-blue-950/60 dark:text-blue-300"
      : lv === "PSEUDO_OOS"
        ? "bg-amber-100 text-amber-900 border-amber-300 dark:bg-amber-950/60 dark:text-amber-300"
        : "bg-neutral-100 text-neutral-700 border-neutral-300 dark:bg-neutral-800 dark:text-neutral-300";
  const contamLabel = contamination === "unknown" ? "full" : contamination;
  return (
    <span
      title={EVIDENCE_DESC[lv] ?? lv}
      className={`inline-flex items-center gap-1 rounded border px-1.5 py-0.5 text-xs font-medium ${style}`}
    >
      <span>{lv}</span>
      {contamLabel && lv !== "IS" && (
        <span className="opacity-80">· 污染:{contamLabel}</span>
      )}
    </span>
  );
}

export function StatusBadge({
  status,
  labelMap,
}: {
  status: string;
  labelMap?: Record<string, string>;
}) {
  const text = labelMap ? labelOf(labelMap, status) : status;
  const tone =
    status === "completed" || status === "approved" || status === "production" || status === "ok" || status === "succeeded"
      ? "border-emerald-300 bg-emerald-50 text-emerald-800"
      : status === "awaiting_approval" || status === "pending" || status === "candidate" || status === "running"
        ? "border-amber-300 bg-amber-50 text-amber-900"
        : status === "failed" || status === "rejected" || status === "dead" || status === "P0" || status === "P1"
          ? "border-red-300 bg-red-50 text-red-800"
          : "border-[var(--border-1)] bg-[var(--surface-1)] text-[var(--ink-2)]";
  return (
    <span className={`inline-flex items-center rounded-full border px-2 py-0.5 text-xs font-medium ${tone}`}>
      {text}
    </span>
  );
}

export function IntegrityBanner({
  kind,
  message,
  details,
}: {
  kind: "synthetic" | "contamination" | "biases" | "kill_switch" | "faithfulness";
  message: string;
  details?: string;
}) {
  const isCritical = kind === "synthetic" || kind === "kill_switch" || kind === "faithfulness";
  const isWarn = kind === "contamination";
  const boxStyle = isCritical
    ? "border-red-400 bg-red-600 text-white"
    : isWarn
      ? "border-amber-400 bg-amber-50 text-amber-950"
      : "border-slate-300 bg-slate-50 text-slate-800";
  const Icon = isCritical ? Ban : isWarn ? AlertTriangle : Info;

  return (
    <div
      role={kind === "kill_switch" ? "alert" : "status"}
      className={`flex items-start gap-2.5 rounded-lg border px-3.5 py-2.5 text-sm ${boxStyle}`}
    >
      <Icon className="mt-0.5 h-4 w-4 shrink-0" />
      <div className="min-w-0 flex-1">
        <div className="font-medium">{message}</div>
        {details && <div className="mt-0.5 text-xs opacity-90">{details}</div>}
      </div>
    </div>
  );
}

export function PageHeader({
  title,
  subtitle,
  actions,
}: {
  title: string;
  subtitle?: string;
  actions?: ReactNode;
}) {
  return (
    <div className="mb-5 flex flex-wrap items-start justify-between gap-3">
      <div>
        <h1 className="text-xl font-semibold tracking-tight text-[var(--ink-1)]">{title}</h1>
        {subtitle && <p className="mt-1 text-sm text-[var(--ink-2)]">{subtitle}</p>}
      </div>
      {actions && <div className="flex items-center gap-2">{actions}</div>}
    </div>
  );
}

export function StatTile({
  label,
  value,
  hint,
}: {
  label: string;
  value: ReactNode;
  hint?: ReactNode;
}) {
  return (
    <div className="rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] p-4 shadow-xs">
      <div className="text-xs font-medium text-[var(--ink-muted)]">{label}</div>
      <div className="mt-1.5 text-xl font-semibold text-[var(--ink-1)] tabular-nums">{value}</div>
      {hint && <div className="mt-1 text-xs text-[var(--ink-2)]">{hint}</div>}
    </div>
  );
}

export function CopyButton({ text, label = "复制" }: { text: string; label?: string }) {
  const [copied, setCopied] = useState(false);
  return (
    <button
      type="button"
      onClick={() => {
        void navigator.clipboard?.writeText(text);
        setCopied(true);
        window.setTimeout(() => setCopied(false), 1500);
      }}
      className="inline-flex items-center gap-1 rounded border border-[var(--border-1)] bg-[var(--surface-1)] px-2 py-1 text-xs text-[var(--ink-2)] hover:bg-[var(--surface-0)]"
    >
      {copied ? <Check className="h-3.5 w-3.5 text-emerald-600" /> : <Copy className="h-3.5 w-3.5" />}
      <span>{copied ? "已复制" : label}</span>
    </button>
  );
}

export function EmptyState({
  title,
  description,
  action,
}: {
  title: string;
  description?: string;
  action?: ReactNode;
}) {
  return (
    <div className="flex flex-col items-center justify-center rounded-xl border border-dashed border-[var(--border-1)] bg-[var(--surface-1)] px-6 py-12 text-center">
      <div className="text-sm font-medium text-[var(--ink-1)]">{title}</div>
      {description && <p className="mt-1 max-w-md text-xs text-[var(--ink-muted)]">{description}</p>}
      {action && <div className="mt-4">{action}</div>}
    </div>
  );
}

export function ErrorState({
  error,
  onRetry,
}: {
  error: unknown;
  onRetry?: () => void;
}) {
  const isProb = error instanceof ProblemError;
  const title = isProb ? error.title : "加载失败";
  const detail = isProb ? error.detail : error instanceof Error ? error.message : String(error);
  const reqId = isProb ? error.requestId : null;
  return (
    <div
      role="alert"
      className="rounded-xl border border-red-300 bg-red-50/70 p-4 text-sm text-red-900"
    >
      <div className="flex items-start justify-between gap-3">
        <div className="flex items-start gap-2">
          <ShieldAlert className="mt-0.5 h-4 w-4 shrink-0 text-red-600" />
          <div>
            <div className="font-semibold">{title}</div>
            <div className="mt-0.5 text-xs">{detail}</div>
            {reqId && <div className="mt-1 font-mono text-[11px] opacity-80">request_id: {reqId}</div>}
          </div>
        </div>
        <div className="flex items-center gap-2">
          {reqId && <CopyButton text={`request_id=${reqId} detail=${detail}`} label="复制排障信息" />}
          {onRetry && (
            <button
              type="button"
              onClick={onRetry}
              className="inline-flex items-center gap-1 rounded bg-red-600 px-2.5 py-1 text-xs font-medium text-white hover:bg-red-700"
            >
              <RefreshCw className="h-3.5 w-3.5" />
              重试
            </button>
          )}
        </div>
      </div>
    </div>
  );
}

export function Forbidden({ message = "当前账号角色无权查看或操作此页面。" }: { message?: string }) {
  return (
    <div className="flex flex-col items-center justify-center rounded-xl border border-[var(--border-1)] bg-[var(--surface-2)] px-6 py-16 text-center">
      <Ban className="h-8 w-8 text-red-500" />
      <h2 className="mt-3 text-base font-semibold text-[var(--ink-1)]">权限不足 (403)</h2>
      <p className="mt-1 text-sm text-[var(--ink-2)]">{message}</p>
    </div>
  );
}
