/**
 * 全局通知 SSE 订阅与计数上下文（frontend.md §4.3）。
 */

import { useQueryClient } from "@tanstack/react-query";
import { createContext, useContext, useEffect, useState, type ReactNode } from "react";
import { qk } from "../keys";
import { NotificationSnapshotSchema, type NotificationSnapshot } from "./events";

const DEFAULT_SNAPSHOT: NotificationSnapshot = {
  pending_approvals: 0,
  pending_by_kind: {},
  open_alerts: 0,
  kill_switch_engaged: false,
};

const NotificationsContext = createContext<NotificationSnapshot>(DEFAULT_SNAPSHOT);

export function NotificationsProvider({ enabled, children }: { enabled: boolean; children: ReactNode }) {
  const [snapshot, setSnapshot] = useState<NotificationSnapshot>(DEFAULT_SNAPSHOT);
  const qc = useQueryClient();

  useEffect(() => {
    if (!enabled) return;
    let es: EventSource | null = null;
    try {
      es = new EventSource("/api/v1/notifications/stream", { withCredentials: true });
      es.addEventListener("snapshot", (raw) => {
        try {
          const parsed = NotificationSnapshotSchema.safeParse(JSON.parse((raw as MessageEvent<string>).data));
          if (parsed.success) setSnapshot(parsed.data);
        } catch {
          // 忽略格式异常
        }
      });
      es.addEventListener("notification", (raw) => {
        try {
          const msg = JSON.parse((raw as MessageEvent<string>).data) as { t?: string; r?: string };
          const t = msg.t ?? "";
          if (t.startsWith("approval.")) void qc.invalidateQueries({ queryKey: qk.approvals.all });
          if (t === "run.status") {
            void qc.invalidateQueries({ queryKey: ["runs", "list"] });
            if (msg.r) void qc.invalidateQueries({ queryKey: qk.runs.detail(msg.r) });
          }
          if (t.startsWith("kill_switch")) void qc.invalidateQueries({ queryKey: qk.killSwitch() });
          if (t.startsWith("alert.")) void qc.invalidateQueries({ queryKey: ["alerts"] });
        } catch {
          // 忽略格式异常
        }
      });
    } catch {
      // jsdom 等无 EventSource 环境安全跳过
    }
    return () => {
      es?.close();
    };
  }, [enabled, qc]);

  return <NotificationsContext.Provider value={snapshot}>{children}</NotificationsContext.Provider>;
}

export function useNotifications(): NotificationSnapshot {
  return useContext(NotificationsContext);
}
