/**
 * 研究任务实时 SSE 订阅 Hook（frontend.md §4.3）：
 * - 按 event id 严格去重，防止补发与实时流重叠
 * - CLOSED 时按指数退避带 ?last_event_id= 重连；终态后自动停止，避免 204 死循环
 * - 超过 5000 条时仅保留重要事件与最新事件，防止长跑内存膨胀
 */

import { useQueryClient } from "@tanstack/react-query";
import { useEffect, useReducer, useRef } from "react";
import { apiRequest } from "../client";
import { qk } from "../keys";
import type { RunOut } from "../types";
import {
  PERSISTED_EVENT_TYPES,
  RunEventEnvelopeSchema,
  RunStatusEventSchema,
  TERMINAL_RUN_STATUSES,
  type RunEvent,
  type RunStatusEvent,
} from "./events";

export type ConnectionState = "connecting" | "open" | "retrying" | "closed";

export interface RunEventsState {
  events: RunEvent[];
  status: RunStatusEvent | null;
  connection: ConnectionState;
  lastId: number;
}

type Action =
  | { type: "reset" }
  | { type: "conn"; value: ConnectionState }
  | { type: "event"; event: RunEvent }
  | { type: "status"; status: RunStatusEvent };

const MAX_EVENTS_IN_MEMORY = 5000;

function trimEvents(events: RunEvent[]): RunEvent[] {
  if (events.length <= MAX_EVENTS_IN_MEMORY) return events;
  const keepPinned = events.slice(0, events.length - 4000).filter((e) =>
    e.type === "guardrail" || e.type === "interrupt" || e.type === "error",
  );
  return [...keepPinned, ...events.slice(-4000)];
}

function reducer(state: RunEventsState, action: Action): RunEventsState {
  switch (action.type) {
    case "reset":
      return { events: [], status: null, connection: "connecting", lastId: 0 };
    case "conn":
      return { ...state, connection: action.value };
    case "event":
      return {
        ...state,
        events: trimEvents([...state.events, action.event]),
        lastId: Math.max(state.lastId, action.event.id),
      };
    case "status":
      return { ...state, status: action.status };
  }
}

export function useRunEvents(runId: string, enabled = true): RunEventsState {
  const [state, dispatch] = useReducer(reducer, {
    events: [],
    status: null,
    connection: "closed",
    lastId: 0,
  });
  const lastIdRef = useRef(0);
  const terminalRef = useRef(false);
  const attemptRef = useRef(0);
  const lastTrialsInvalidateRef = useRef(0);
  const qc = useQueryClient();

  useEffect(() => {
    if (!enabled || !runId) return;

    lastIdRef.current = 0;
    terminalRef.current = false;
    attemptRef.current = 0;
    dispatch({ type: "reset" });

    let es: EventSource | null = null;
    let timer: number | undefined;
    let disposed = false;

    const open = () => {
      if (disposed || terminalRef.current) return;
      const qs = lastIdRef.current > 0 ? `?last_event_id=${lastIdRef.current}` : "";
      const url = `/api/v1/runs/${encodeURIComponent(runId)}/events${qs}`;
      es = new EventSource(url, { withCredentials: true });
      dispatch({ type: "conn", value: "connecting" });

      es.onopen = () => {
        attemptRef.current = 0;
        dispatch({ type: "conn", value: "open" });
      };

      for (const etype of PERSISTED_EVENT_TYPES) {
        es.addEventListener(etype, (raw) => {
          const msg = raw as MessageEvent<string>;
          const evId = Number(msg.lastEventId);
          if (Number.isFinite(evId) && evId > 0 && evId <= lastIdRef.current) return;
          try {
            const parsed = RunEventEnvelopeSchema.safeParse(JSON.parse(msg.data));
            if (!parsed.success) return;
            if (parsed.data.id <= lastIdRef.current) return;
            lastIdRef.current = parsed.data.id;
            dispatch({ type: "event", event: parsed.data });

            if (parsed.data.type === "tool") {
              const now = Date.now();
              if (now - lastTrialsInvalidateRef.current > 1000) {
                lastTrialsInvalidateRef.current = now;
                void qc.invalidateQueries({ queryKey: ["runs", "trials", runId] });
                void qc.invalidateQueries({ queryKey: qk.runs.detail(runId) });
              }
            } else if (parsed.data.type === "interrupt") {
              void qc.invalidateQueries({ queryKey: qk.approvals.all });
              void qc.invalidateQueries({ queryKey: qk.runs.detail(runId) });
            }
          } catch {
            // 忽略畸形事件帧，不崩溃页面
          }
        });
      }

      es.addEventListener("status", (raw) => {
        const msg = raw as MessageEvent<string>;
        try {
          const parsed = RunStatusEventSchema.safeParse(JSON.parse(msg.data));
          if (!parsed.success) return;
          dispatch({ type: "status", status: parsed.data });
          qc.setQueryData<RunOut | undefined>(qk.runs.detail(runId), (prev) =>
            prev
              ? {
                  ...prev,
                  status: parsed.data.status,
                  outcome: parsed.data.outcome ?? prev.outcome,
                }
              : prev,
          );
          if (TERMINAL_RUN_STATUSES.has(parsed.data.status)) {
            terminalRef.current = true;
            es?.close();
            dispatch({ type: "conn", value: "closed" });
            void qc.invalidateQueries({ queryKey: qk.runs.detail(runId) });
            void qc.invalidateQueries({ queryKey: qk.runs.report(runId) });
            void qc.invalidateQueries({ queryKey: ["runs", "trials", runId] });
          }
        } catch {
          // 忽略畸形状态帧
        }
      });

      es.onerror = () => {
        if (terminalRef.current || disposed) return;
        if (es && es.readyState === EventSource.CONNECTING) {
          dispatch({ type: "conn", value: "retrying" });
          return;
        }
        es?.close();
        dispatch({ type: "conn", value: "retrying" });
        const delay = Math.min(15_000, 1000 * 2 ** attemptRef.current++) * (0.85 + Math.random() * 0.3);
        timer = window.setTimeout(async () => {
          if (disposed || terminalRef.current) return;
          try {
            const detail = await apiRequest<RunOut>(`/api/v1/runs/${encodeURIComponent(runId)}`);
            if (TERMINAL_RUN_STATUSES.has(detail.status)) {
              terminalRef.current = true;
              dispatch({ type: "conn", value: "closed" });
              qc.setQueryData(qk.runs.detail(runId), detail);
              return;
            }
          } catch {
            // 仍继续重连，若 401 由上层处理
          }
          open();
        }, delay);
      };
    };

    open();
    return () => {
      disposed = true;
      es?.close();
      if (timer !== undefined) window.clearTimeout(timer);
    };
  }, [runId, enabled, qc]);

  return state;
}
