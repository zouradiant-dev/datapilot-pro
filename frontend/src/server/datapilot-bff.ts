import "server-only";

import { constants } from "node:fs";
import { lstat, open, realpath } from "node:fs/promises";
import path from "node:path";
import { modelProfilesSchema } from "@/lib/types";

const MAX_POLICY_BYTES = 16 * 1024;
const MAX_UPLOAD_BYTES = 11 * 1024 * 1024;
const MAX_DOCUMENT_BYTES = 384 * 1024;
const MAX_JSON_BYTES = 384 * 1024;
const UPSTREAM_TIMEOUT_MS = 120_000;
const LOOPBACK_HOST = /^(?:127\.0\.0\.1|localhost|\[::1\])(?::[1-9][0-9]{0,4})?$/;
const UUID = "[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}";
const VERSION = "(?:[1-9][0-9]{0,5}|1000000)";
const datasetVersion = `datasets/${UUID}/versions/${VERSION}`;
const task = `tasks/${UUID}`;
const upload = `uploads/${UUID}`;
const messages = `conversations/${UUID}/messages`;

// Match methods as well as paths. Session creation has its own internal caller.
const getRoutes = new RegExp(`^(?:health|models|conversations|${messages}|${upload}|datasets|${datasetVersion}(?:/sample-mapping)?|corpora|tasks|${task}(?:/(?:review|report|trace|evidence/${UUID}))?)$`);
const postRoutes = new RegExp(`^(?:models/select|conversations|${messages}(?:/${UUID}/(?:launch|goal/reject))?|uploads|samples|${upload}/(?:confirm|import)|semantics/confirm|metrics/confirm|${datasetVersion}/documents|tasks|${task}/(?:approve|cancel|resume))$`);
const keyedWrites = new RegExp(`^(?:models/select|conversations|${messages}(?:/${UUID}/launch)?|tasks|${task}/(?:approve|cancel|resume))$`);

interface HostPolicy {
  secret: string;
  api_host: string;
  ui_origin: string;
  base: string;
}

interface Session {
  policy: HostPolicy;
  token: string;
  csrf: string;
}

class ProxyError extends Error {
  constructor(readonly status: number, readonly code: string, message: string) {
    super(message);
  }
}

function loopbackOrigin(value: string): string | null {
  if (!LOOPBACK_HOST.test(value)) return null;
  try { return new URL(`http://${value}`).origin; } catch { return null; }
}

function isLoopbackOrigin(value: string): boolean {
  return value.startsWith("http://") && loopbackOrigin(value.slice(7)) === value;
}

async function loadPolicy(): Promise<HostPolicy> {
  const file = path.resolve(process.env.DATAPILOT_WEB_HOST_FILE ?? "../artifacts/web/host.json");
  const named = await lstat(file);
  const canonical = await realpath(file);
  const comparable = (name: string) => process.platform === "win32" ? name.toLowerCase() : name;
  if (!named.isFile() || named.size > MAX_POLICY_BYTES || comparable(canonical) !== comparable(file)) {
    throw new Error("Invalid host policy file");
  }
  const handle = await open(file, constants.O_RDONLY | (constants.O_NOFOLLOW ?? 0));
  try {
    const current = await handle.stat();
    if (!current.isFile() || current.size > MAX_POLICY_BYTES || current.ino !== named.ino || current.dev !== named.dev) {
      throw new Error("Invalid host policy file");
    }
    const bytes = Buffer.alloc(MAX_POLICY_BYTES + 1);
    const { bytesRead } = await handle.read(bytes, 0, bytes.length, 0);
    if (bytesRead !== current.size) throw new Error("Invalid host policy file");
    const policy: Partial<HostPolicy> = JSON.parse(bytes.toString("utf8", 0, bytesRead));
    const { secret, api_host, ui_origin } = policy;
    if (typeof secret !== "string" || !/^[A-Za-z0-9_-]{16,256}$/.test(secret) ||
        typeof api_host !== "string" || !loopbackOrigin(api_host) ||
        typeof ui_origin !== "string" || !isLoopbackOrigin(ui_origin)) {
      throw new Error("Invalid host policy");
    }
    const base = process.env.DATAPILOT_WEB_API_URL ?? `http://${api_host}`;
    if (!isLoopbackOrigin(base)) throw new Error("Invalid API origin");
    return { secret, api_host, ui_origin, base };
  } finally {
    await handle.close();
  }
}

const responseHeaders = {
  "Cache-Control": "no-store",
  "X-Content-Type-Options": "nosniff",
  "Referrer-Policy": "no-referrer",
};

function errorResponse(status: number, code: string, message: string): Response {
  return Response.json({ schema_version: "api-v1", error: {
    code, message, retryable: false, manual_action_required: false,
  } }, { status, headers: responseHeaders });
}

function requestRoute(request: Request, segments: string[]) {
  const origin = loopbackOrigin(request.headers.get("host") ?? "");
  if (!origin) throw new ProxyError(403, "WEB_HOST", "仅允许回环地址访问。");
  const incomingOrigin = request.headers.get("origin");
  const fetchSite = request.headers.get("sec-fetch-site");
  if ((request.method === "POST" || incomingOrigin !== null) && incomingOrigin !== origin ||
      fetchSite === "cross-site" || fetchSite === "same-site") {
    throw new ProxyError(403, "WEB_ORIGIN", "请求必须来自同源工作台。");
  }
  if (!segments.length || segments.some((segment) => !/^[a-z0-9_-]+$/.test(segment))) {
    throw new ProxyError(404, "WEB_ROUTE", "此接口不可用。");
  }
  const route = segments.join("/");
  const url = new URL(request.url);
  if (url.pathname !== `/api/dp/${route}`) throw new ProxyError(404, "WEB_ROUTE", "此接口不可用。");
  const reconnect = request.method === "POST" && route === "_reconnect";
  if (!reconnect && !(request.method === "GET" && getRoutes.test(route)) &&
      !(request.method === "POST" && postRoutes.test(route))) {
    throw new ProxyError(404, "WEB_ROUTE", "此接口不可用。");
  }
  const query = request.method !== "GET" ? [] : route === "datasets" ? ["offset", "limit"] :
    new RegExp(`^${messages}$`).test(route) ? ["before"] : [];
  for (const [key, value] of url.searchParams) {
    if (!query.includes(key) || !/^\d{1,7}$/.test(value) || url.searchParams.getAll(key).length !== 1) {
      throw new ProxyError(422, "WEB_VALIDATION", "查询参数不符合接口契约。");
    }
  }
  return { route, query: url.search, reconnect };
}

function upstream(fetcher: typeof fetch, policy: HostPolicy, route: string, init: RequestInit) {
  const headers = new Headers(init.headers);
  headers.set("Host", policy.api_host);
  headers.set("Origin", policy.ui_origin);
  headers.set("Accept", "application/json");
  return fetcher(`${policy.base}/api/v1/${route}`, {
    ...init, headers, cache: "no-store", redirect: "manual", signal: AbortSignal.timeout(UPSTREAM_TIMEOUT_MS),
  });
}

function isObject(value: unknown): value is Record<string, unknown> {
  return value !== null && typeof value === "object" && !Array.isArray(value);
}

async function upstreamJson(response: Response): Promise<unknown> {
  if (!/^application\/json(?:;|$)/i.test(response.headers.get("content-type") ?? "")) {
    await response.body?.cancel();
    return null;
  }
  return response.json().catch(() => null);
}

function isExpired(status: number, body: unknown): boolean {
  if (!isObject(body) || !isObject(body.error)) return false;
  return status === 403 && body.error.code === "WEB_FORBIDDEN" &&
    body.error.message === "A current host-authorized session is required";
}

function browserResponse(status: number, body: unknown, credentials: Session): Response {
  // Reflect only API data and never reflect upstream headers or credentials.
  const sensitive = [credentials.policy.secret, credentials.token, credentials.csrf];
  const scrub = (key: string, value: unknown) => {
    if (/^(?:cookie|set-cookie|authorization|secret|datapilot_session|csrf_token|x-csrf-token|x-datapilot-host-key)$/i.test(key) ||
        sensitive.some((secret) => key.includes(secret))) return undefined;
    return typeof value === "string" && sensitive.some((secret) => value.includes(secret)) ? "[已脱敏]" : value;
  };
  if (status === 204 || status === 205 || status === 304) return new Response(null, { status, headers: responseHeaders });
  if (status >= 400 && isObject(body) && body.schema_version === "api-v1" && isObject(body.error)) {
    const { code, message, retryable, manual_action_required } = body.error;
    if (typeof code === "string" && /^[A-Z0-9_-]{1,64}$/.test(code) && typeof message === "string" && message.length <= 256) {
      body = { schema_version: "api-v1", error: { code, message, retryable: retryable === true, manual_action_required: manual_action_required === true } };
      return new Response(JSON.stringify(body, scrub), { status, headers: { ...responseHeaders, "Content-Type": "application/json" } });
    }
  }
  if (status >= 300 || !isObject(body)) {
    return errorResponse(status >= 300 ? status : 502, "HTTP_UNAVAILABLE", "API 返回无法识别的响应。");
  }
  return new Response(JSON.stringify(body, scrub), { status, headers: { ...responseHeaders, "Content-Type": "application/json" } });
}

function writeHeaders(request: Request, route: string): Headers {
  const headers = new Headers();
  const key = request.headers.get("idempotency-key");
  if ((key !== null && !/^[A-Za-z0-9_-]{8,128}$/.test(key)) || (!key && keyedWrites.test(route))) {
    throw new ProxyError(422, "WEB_VALIDATION", "需要有效的请求幂等键。");
  }
  if (key) headers.set("Idempotency-Key", key);
  const contentType = request.headers.get("content-type") ?? "";
  const multipart = route === "uploads" || route.endsWith("/documents");
  const validContentType = multipart ? /^multipart\/form-data;\s*boundary=.+$/i : /^application\/json(?:;|$)/i;
  if (request.body && !validContentType.test(contentType)) {
    throw new ProxyError(422, "WEB_VALIDATION", "请求内容类型不符合接口契约。");
  }
  if (contentType) headers.set("Content-Type", contentType);
  const length = request.headers.get("content-length");
  const limit = route === "uploads" ? MAX_UPLOAD_BYTES : multipart ? MAX_DOCUMENT_BYTES : MAX_JSON_BYTES;
  if (length !== null && (!/^\d+$/.test(length) || Number(length) > limit)) {
    throw new ProxyError(413, "WEB_BODY_LIMIT", "请求内容超出配额。");
  }
  return headers;
}

export function createDataPilotProxy(fetcher: typeof fetch = fetch, policyLoader = loadPolicy) {
  let cached: Session | undefined;
  let refresh: Promise<Session> | undefined;
  let generation = 0;

  async function createSession(): Promise<Session> {
    const policy = await policyLoader();
    const response = await upstream(fetcher, policy, "session", {
      method: "POST", headers: { "X-DataPilot-Host-Key": policy.secret },
    });
    const token = response.headers.getSetCookie().map((cookie) => /^datapilot_session=([A-Za-z0-9_-]{16,128})(?:;|$)/.exec(cookie)?.[1]).find(Boolean);
    const body = await upstreamJson(response);
  if (!response.ok || !token || !isObject(body) || body.schema_version !== "api-v1" ||
      body.deployment !== "trusted-local-single-user" || typeof body.csrf_token !== "string" ||
        !/^[A-Za-z0-9_-]{16,128}$/.test(body.csrf_token)) {
      throw new ProxyError(502, "WEB_SESSION", "无法建立宿主会话，请检查 API 与本地宿主配置。");
    }
    return { policy, token, csrf: body.csrf_token };
  }

  async function session(): Promise<Session> {
    for (;;) {
      if (cached) return cached;
      const currentGeneration = generation;
      const pending = refresh ?? (refresh = createSession());
      try {
        const result = await pending;
        if (currentGeneration === generation) {
          // A reconnect can invalidate an in-flight exchange before it completes.
          cached = result;
          return result;
        }
      } finally {
        if (refresh === pending) refresh = undefined;
      }
    }
  }

  return async function proxy(request: Request, segments: string[]): Promise<Response> {
    try {
      const { route, query, reconnect } = requestRoute(request, segments);
      const method = reconnect ? "GET" : request.method;
      const headers = method === "POST" ? writeHeaders(request, route) : new Headers();
      if (reconnect) {
        generation++;
        cached = undefined;
        refresh = undefined;
      }
      const send = (credentials: Session) => {
        headers.set("Cookie", `datapilot_session=${credentials.token}`);
        if (method === "POST") headers.set("X-CSRF-Token", credentials.csrf);
        const init: RequestInit & { duplex?: "half" } = { method, headers };
        if (method === "POST" && request.body) {
          init.body = request.body;
          init.duplex = "half";
        }
        return upstream(fetcher, credentials.policy, (reconnect ? "health" : route) + query, init);
      };
      let credentials = await session();
      let result = await send(credentials);
      let body = await upstreamJson(result);
      if (isExpired(result.status, body)) {
        if (cached === credentials) cached = undefined;
        if (method === "GET" && !reconnect) {
          credentials = await session();
          result = await send(credentials);
          body = await upstreamJson(result);
          if (isExpired(result.status, body) && cached === credentials) cached = undefined;
        }
      }
      if (result.ok && (route === "models" || route === "models/select")) {
        const profiles = modelProfilesSchema.safeParse(body);
        if (!profiles.success) {
          throw new ProxyError(502, "WEB_MODEL_PROFILE", "API 返回的模型 Profile 不符合接口契约。");
        }
        body = profiles.data;
      }
      return browserResponse(result.status, body, credentials);
    } catch (error) {
      if (error instanceof ProxyError) return errorResponse(error.status, error.code, error.message);
      if (error instanceof Error && error.name === "TimeoutError") {
        return errorResponse(504, "HTTP_TIMEOUT", "API 响应超时，请查看原请求的状态。");
      }
      return errorResponse(502, "HTTP_UNAVAILABLE", "API 暂时不可用，请检查连接和原请求状态。");
    }
  };
}

export const proxy = createDataPilotProxy();
