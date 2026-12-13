/**
 * 同源 API 客户端（openapi-fetch + CSRF 双重提交 + 单飞 401 刷新重放 + RFC 9457 ProblemError）。
 */

import createClient, { type Middleware } from "openapi-fetch";
import { ProblemError, type ProblemPayload } from "./problem";
import type { paths } from "./schema.gen";

function readCsrfCookie(): string | null {
  const m = document.cookie.match(/(?:^|; )ap_csrf=([^;]+)/);
  return m && m[1] ? decodeURIComponent(m[1]) : null;
}

let refreshPromise: Promise<boolean> | null = null;

async function refreshOnce(): Promise<boolean> {
  if (!refreshPromise) {
    refreshPromise = fetch("/api/v1/auth/refresh", {
      method: "POST",
      credentials: "same-origin",
    })
      .then((res) => res.ok)
      .catch(() => false)
      .finally(() => {
        refreshPromise = null;
      });
  }
  return refreshPromise;
}

const csrfMiddleware: Middleware = {
  onRequest({ request }) {
    if (request.method !== "GET" && request.method !== "HEAD") {
      const token = readCsrfCookie();
      if (token) request.headers.set("X-CSRF-Token", token);
    }
    if (!request.headers.has("X-Request-ID") && typeof crypto !== "undefined" && crypto.randomUUID) {
      request.headers.set("X-Request-ID", crypto.randomUUID());
    }
    return request;
  },
};

type ReplayableRequest = Request & { _replay?: Request; _retried?: boolean };

const problemMiddleware: Middleware = {
  async onRequest({ request }) {
    (request as ReplayableRequest)._replay = request.clone();
    return request;
  },
  async onResponse({ request, response }) {
    const req = request as ReplayableRequest;
    if (response.status === 401 && !response.url.includes("/auth/") && !req._retried) {
      const ok = await refreshOnce();
      if (ok && req._replay) {
        const retryReq = req._replay as ReplayableRequest;
        retryReq._retried = true;
        if (retryReq.method !== "GET" && retryReq.method !== "HEAD") {
          const token = readCsrfCookie();
          if (token) retryReq.headers.set("X-CSRF-Token", token);
        }
        const retried = await fetch(retryReq);
        if (!retried.ok && retried.headers.get("content-type")?.includes("problem+json")) {
          throw new ProblemError(
            (await retried.clone().json()) as ProblemPayload,
            retried.headers.get("X-Request-ID"),
          );
        }
        return retried;
      }
    }
    if (!response.ok && response.headers.get("content-type")?.includes("problem+json")) {
      throw new ProblemError(
        (await response.clone().json()) as ProblemPayload,
        response.headers.get("X-Request-ID"),
      );
    }
    return response;
  },
};

export const api = createClient<paths>({
  baseUrl: "",
  credentials: "same-origin",
});

api.use(csrfMiddleware, problemMiddleware);

/** 轻量统一请求包装：携带 CSRF / 401 刷新 / ProblemError 语义，返回解析后的 JSON。 */
export async function apiRequest<T>(
  path: string,
  init: RequestInit & { ifMatch?: string; idempotencyKey?: string } = {},
): Promise<T> {
  const headers = new Headers(init.headers);
  const method = (init.method ?? "GET").toUpperCase();
  if (method !== "GET" && method !== "HEAD") {
    const csrf = readCsrfCookie();
    if (csrf) headers.set("X-CSRF-Token", csrf);
    if (init.body && !headers.has("Content-Type")) {
      headers.set("Content-Type", "application/json");
    }
  }
  if (init.ifMatch) headers.set("If-Match", init.ifMatch);
  if (init.idempotencyKey) headers.set("Idempotency-Key", init.idempotencyKey);
  if (typeof crypto !== "undefined" && crypto.randomUUID) {
    headers.set("X-Request-ID", crypto.randomUUID());
  }

  let res = await fetch(path, { ...init, headers, credentials: "same-origin" });
  if (res.status === 401 && !path.includes("/auth/")) {
    const ok = await refreshOnce();
    if (ok) {
      if (method !== "GET" && method !== "HEAD") {
        const csrf = readCsrfCookie();
        if (csrf) headers.set("X-CSRF-Token", csrf);
      }
      res = await fetch(path, { ...init, headers, credentials: "same-origin" });
    }
  }
  if (!res.ok) {
    if (res.headers.get("content-type")?.includes("problem+json")) {
      throw new ProblemError((await res.json()) as ProblemPayload, res.headers.get("X-Request-ID"));
    }
    throw new ProblemError(
      { status: res.status, title: res.statusText || "HTTP 错误", detail: `请求失败 (${res.status})` },
      res.headers.get("X-Request-ID"),
    );
  }
  if (res.status === 204) return undefined as T;
  return (await res.json()) as T;
}
