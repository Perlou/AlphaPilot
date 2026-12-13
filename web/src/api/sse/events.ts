/**
 * SSE 事件 Zod Schema 与解析器（frontend.md §4.3，与后端 core/events.py 对齐）。
 */

import { z } from "zod";

export const PERSISTED_EVENT_TYPES = [
  "node_start",
  "node_end",
  "llm",
  "tool",
  "interrupt",
  "guardrail",
  "error",
] as const;

export type PersistedEventType = (typeof PERSISTED_EVENT_TYPES)[number];

export const RunEventEnvelopeSchema = z.object({
  id: z.number().int().positive(),
  run_id: z.string(),
  type: z.enum(PERSISTED_EVENT_TYPES),
  node: z.string().nullable().optional(),
  step: z.number().int().nullable().optional(),
  ts: z.string(),
  payload: z.record(z.unknown()),
});

export type RunEvent = z.infer<typeof RunEventEnvelopeSchema>;

export const RunStatusEventSchema = z.object({
  run_id: z.string(),
  status: z.enum(["queued", "running", "awaiting_approval", "completed", "failed", "cancelled"]),
  outcome: z.string().nullable().optional(),
});

export type RunStatusEvent = z.infer<typeof RunStatusEventSchema>;

export const NotificationSnapshotSchema = z.object({
  pending_approvals: z.number().int().nonnegative(),
  pending_by_kind: z.record(z.number().int().nonnegative()),
  open_alerts: z.number().int().nonnegative(),
  kill_switch_engaged: z.boolean(),
});

export type NotificationSnapshot = z.infer<typeof NotificationSnapshotSchema>;

export const TERMINAL_RUN_STATUSES = new Set(["completed", "failed", "cancelled"]);
