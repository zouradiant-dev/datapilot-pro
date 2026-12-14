import type { DTO } from "./types";

type ApiErrorInfo = DTO<"ErrorInfo">;

export class ApiError extends Error {
  constructor(readonly info: ApiErrorInfo, readonly status: number) {
    super(info.message);
  }
}

export async function get<T>(path: string, signal?: AbortSignal): Promise<T> {
  return request<T>(path, { method: "GET", signal });
}

export async function post<T>(path: string, body: object, key?: string): Promise<T> {
  const multipart = body instanceof FormData;
  const headers = new Headers();
  if (!multipart) headers.set("Content-Type", "application/json");
  if (key) headers.set("Idempotency-Key", key);
  return request<T>(path, { method: "POST", headers, body: multipart ? body : JSON.stringify(body) });
}

async function request<T>(path: string, init: RequestInit): Promise<T> {
  if (!/^\/[a-z0-9_/-]+(?:\?[a-z0-9=&]+)?$/.test(path)) {
    throw new Error("请求路径不符合接口契约。");
  }
  const response = await fetch(`/api/dp${path}`, {
    ...init, mode: "same-origin", cache: "no-store", redirect: "error",
  });
  const payload = await response.json().catch(() => null);
  if (!response.ok || !payload) {
    throw new ApiError(payload?.error ?? { code: "HTTP_UNAVAILABLE", message: "API 暂时不可用，请检查连接。" }, response.status);
  }
  return payload as T;
}

export function fileBody(file: File, kind: "snapshot" | "document"): FormData {
  const original = kind === "snapshot";
  const accepted = original ? /\.(csv|xlsx)$/i : /\.(txt|md)$/i;
  const limit = original ? 10 * 1024 * 1024 : 256 * 1024;
  if (!accepted.test(file.name) || file.size > limit || !file.size) {
    throw new Error(original ? "请选择非空 CSV / XLSX 文件（最多 10 MiB）。" : "请选择非空 TXT / Markdown 文件（最多 256 KiB）。");
  }
  const body = new FormData();
  body.set("file", file);
  if (!original) body.set("reviewed", "true");
  return body;
}
