/**
 * RFC 9457 application/problem+json 错误封装（frontend.md §4.1）。
 */

export interface ProblemPayload {
  type?: string;
  title?: string;
  status?: number;
  detail?: string;
  instance?: string;
  request_id?: string;
  [key: string]: unknown;
}

export class ProblemError extends Error {
  readonly status: number;
  readonly type: string;
  readonly code: string;
  readonly title: string;
  readonly detail: string;
  readonly requestId: string | null;
  readonly extra: ProblemPayload;

  constructor(payload: ProblemPayload, headerRequestId?: string | null) {
    const detail = payload.detail || payload.title || "请求处理失败";
    super(detail);
    this.name = "ProblemError";
    this.status = payload.status ?? 500;
    this.type = payload.type ?? "about:blank";
    this.code = this.type.split("/").pop() ?? "unknown";
    this.title = payload.title ?? "请求错误";
    this.detail = detail;
    this.requestId = payload.request_id ?? headerRequestId ?? null;
    this.extra = payload;
  }
}
