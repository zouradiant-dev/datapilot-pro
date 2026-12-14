import { lstat, mkdir, mkdtemp, rmdir, symlink, unlink, writeFile } from "node:fs/promises";
import { join } from "node:path";
import { afterEach, describe, expect, it, vi } from "vitest";
import contract from "../../docs/api-v1-openapi.json";
import { createDataPilotProxy } from "@/server/datapilot-bff";

vi.mock("server-only", () => ({}));

const policy = {
  secret: "synthetic_host_credential_01",
  api_host: "127.0.0.1:8000",
  ui_origin: "http://127.0.0.1:8501",
  base: "http://127.0.0.1:8000",
};
const token = "synthetic_session_cookie_01";
const csrf = "synthetic_request_token_01";
const origin = "http://127.0.0.1:3000";
const uuid = "621b2928-a782-4411-85b5-c16b0845e708";
const models = {
  profiles_file_name: "model_profiles.json",
  active_profile_id: "fake",
  profiles: [{ id: "fake", label: "Fake 演示模式", llm_mode: "fake", model_provider: "openai_compatible",
    model: "", endpoint_host: "", configured: true, active: true, description: "", billing_notice: "不调用付费模型。" }],
};

function local(route: string, method = "GET", extra: Record<string, string> = {}, body?: BodyInit) {
  return new Request(`${origin}/api/dp/${route}`, { method, headers: {
    Host: "127.0.0.1:3000", ...(method === "POST" ? { Origin: origin, "Idempotency-Key": "test-intent-01" } : {}), ...extra,
  }, body });
}

function issueSession(deployment = "trusted-local-single-user") {
  return Response.json({ schema_version: "api-v1", csrf_token: csrf, deployment }, {
    headers: { "Set-Cookie": `datapilot_session=${token}; HttpOnly; SameSite=Strict` },
  });
}

function expired() {
  return Response.json({ schema_version: "api-v1", error: { code: "WEB_FORBIDDEN",
    message: "A current host-authorized session is required", retryable: false, manual_action_required: false } }, { status: 403 });
}

function harness(handler: (url: string, options?: RequestInit) => Response | Promise<Response> =
  (url) => Response.json(/\/models(?:\/select)?$/.test(url) ? models : { ok: true })) {
  const backend = vi.fn(async (url: string, options?: RequestInit) => url.endsWith("/session") ? issueSession() : handler(url, options));
  return { backend, proxy: createDataPilotProxy(backend as typeof fetch, async () => policy) };
}

afterEach(() => vi.unstubAllEnvs());

describe("本地 BFF", () => {
  it("仅代理亮色工作台所需的 OpenAPI 路径和任务动作", async () => {
    const paths = Object.entries(contract.paths).filter(([name]) => name !== "/api/v1/session");
    const { proxy, backend } = harness();
    const outsideWorkbench = /^\/api\/v1\/(?:drycleaning\/|proactive\/)|\/goal$/;
    for (const [name, methods] of paths) {
      const route = name.slice(8).replace("{version}", "1").replace("{action}", "approve").replace(/\{[^}]+\}/g, uuid);
      for (const method of Object.keys(methods)) {
        const expected = outsideWorkbench.test(name) ? 404 : 200;
        expect((await proxy(local(route, method.toUpperCase()), route.split("/"))).status, `${method} ${name}`).toBe(expected);
      }
    }
    for (const action of ["resume", "cancel"]) {
      expect((await proxy(local(`tasks/${uuid}/${action}`, "POST"), ["tasks", uuid, action])).status).toBe(200);
    }
    expect(backend.mock.calls.filter(([url]) => url.endsWith("/session"))).toHaveLength(1);
  });

  it("仅接收可信本地宿主会话", async () => {
    const backend = vi.fn(async () => issueSession("isolated-tenant-pilot"));
    const proxy = createDataPilotProxy(backend as typeof fetch, async () => policy);
    expect((await proxy(local("health"), ["health"])).status).toBe(502);
    expect(backend).toHaveBeenCalledTimes(1);
  });

  it("模型切换要求本地同源请求与幂等键，并携带宿主 CSRF", async () => {
    const route = ["models", "select"];
    const { proxy, backend } = harness();
    for (const key of ["", "bad!key"]) {
      const rejected = await proxy(local("models/select", "POST", { "Idempotency-Key": key }), route);
      expect(rejected.status).toBe(422);
    }
    expect((await proxy(local("models/select", "POST", { Origin: "https://fixture.invalid" }), route)).status).toBe(403);
    expect(backend).not.toHaveBeenCalled();
    const body = JSON.stringify({ profile_id: "fake", confirmed: false });
    const response = await proxy(local("models/select", "POST", { "Content-Type": "application/json" }, body), route);
    expect(await response.json()).toEqual(models);
    const [url, options] = backend.mock.calls[1];
    const forwarded = new Request(url, { ...options, duplex: "half" } as RequestInit);
    expect(forwarded.headers.get("x-csrf-token")).toBe(csrf);
    expect(forwarded.headers.get("idempotency-key")).toBe("test-intent-01");
    expect(await forwarded.text()).toBe(body);
  });

  it("拒绝投影含私密字段或原始地址的模型目录", async () => {
    for (const extra of [{ api_key_env: "FIXTURE_KEY" }, { endpoint_host: "https://fixture.invalid/v1?token=private" }]) {
      const { proxy } = harness(() => Response.json({ ...models, profiles: [{ ...models.profiles[0], ...extra }] }));
      const response = await proxy(local("models"), ["models"]);
      expect(response.status).toBe(502);
      expect(await response.text()).not.toMatch(/FIXTURE_KEY|token=private/);
    }
  });

  it("拒绝运维路径、编码路径片段和方法不匹配", async () => {
    const { proxy, backend } = harness();
    for (const segments of [["session"], ["docs"], ["openapi.json"], ["uploads", "..", "health"],
      ["uploads", "%2e%2e", "health"], ["uploads", "%252e%252e", "health"], ["tasks", uuid, "unsupported"], ["health"], ["%68ealth"]]) {
      const method = ["session", "health"].includes(segments[0]) ? "POST" : "GET";
      expect((await proxy(local(segments.join("/"), method), segments)).status).toBe(404);
    }
    expect((await proxy(local("%68ealth"), ["health"])).status).toBe(404);
    expect(backend).not.toHaveBeenCalled();
  });

  it("拒绝非回环 Host、跨源 POST 与缺少 Origin 的 POST", async () => {
    const { proxy, backend } = harness();
    const requests = [
      local("health", "GET", { Host: "example.test" }),
      local("samples", "POST", { Origin: "http://localhost:3000" }),
      local("samples", "POST", { Origin: "" }),
      local("samples", "POST", { Origin: "https://example.test" }),
      new Request(`${origin}/api/dp/samples`, { method: "POST", headers: { Host: "127.0.0.1:3000" } }),
    ];
    for (const request of requests) expect((await proxy(request, [request.url.split("/").at(-1)!])).status).toBe(403);
    expect(backend).not.toHaveBeenCalled();
  });

  it("并发共享会话，仅在读取遇到过期会话时刷新一次", async () => {
    let reads = 0;
    const { proxy, backend } = harness(() => ++reads === 1 ? expired() : Response.json({ status: "ready" }));
    const results = await Promise.all([proxy(local("health"), ["health"]), proxy(local("health"), ["health"])]);
    expect(results.map((result) => result.status)).toEqual([200, 200]);
    expect(reads).toBe(3);
    expect(backend.mock.calls.filter(([url]) => url.endsWith("/session"))).toHaveLength(2);
  });

  it("普通授权拒绝不触发会话刷新", async () => {
    const { proxy, backend } = harness(() => Response.json({ schema_version: "api-v1", error: { code: "WEB_FORBIDDEN", message: "请求被拒绝或证据无法校验；请检查授权、版本与确认状态" } }, { status: 403 }));
    expect((await proxy(local("health"), ["health"])).status).toBe(403);
    expect(backend).toHaveBeenCalledTimes(2);
  });

  it.each(["过期", "超时", "重定向"])("写请求遇到%s只发送一次并保留原键", async (failure) => {
    const { proxy, backend } = harness(() => {
      if (failure === "过期") return expired();
      if (failure === "重定向") return new Response(null, { status: 307, headers: { Location: "/api/v1/tasks" } });
      throw new DOMException("synthetic timeout", "TimeoutError");
    });
    const response = await proxy(local("tasks", "POST", { "Content-Type": "application/json" }, "{}"), ["tasks"]);
    expect(response.status).toBe(failure === "过期" ? 403 : failure === "超时" ? 504 : 307);
    expect(response.headers.has("location")).toBe(false);
    expect(backend).toHaveBeenCalledTimes(2);
    expect(new Headers(backend.mock.calls[1][1]?.headers).get("Idempotency-Key")).toBe("test-intent-01");
    expect(backend.mock.calls[1][1]?.redirect).toBe("manual");
  });

  it("透传两类 multipart 的边界和原字节", async () => {
    const bytes = new Uint8Array([0, 1, 128, 255]);
    const file = new File([bytes], "fixture.txt");
    const body = new FormData(); body.set("file", file); body.set("reviewed", "true");
    const { proxy } = harness(async (url, options) => {
      const forwarded = new Request(url, { ...options, duplex: "half" } as RequestInit);
      expect(forwarded.headers.get("content-type")).toMatch(/^multipart\/form-data; boundary=/);
      const parsed = await forwarded.formData();
      expect(new Uint8Array(await (parsed.get("file") as File).arrayBuffer())).toEqual(bytes);
      expect(parsed.get("reviewed")).toBe("true");
      return Response.json({ ok: true });
    });
    for (const route of ["uploads", `datasets/${uuid}/versions/1/documents`]) {
      expect((await proxy(local(route, "POST", {}, body), route.split("/"))).status).toBe(200);
    }
  });

  it("代理响应与错误均不包含宿主凭据或上游会话头", async () => {
    const { proxy } = harness((url) => url.endsWith("/health") ? Response.json(
      { status: "ready", nested: { csrf_token: csrf, text: token }, secret: policy.secret }, { headers: { "Set-Cookie": `datapilot_session=${token}`, "X-CSRF-Token": csrf } },
    ) : Response.json({ schema_version: "api-v1", error: { code: "RECOVERY_UNCERTAIN", message: `synthetic ${policy.secret}`, manual_action_required: true, raw: csrf } }, { status: 409 }));
    const success = await proxy(local("health"), ["health"]);
    const error = await proxy(local("tasks"), ["tasks"]);
    expect(error.status).toBe(409);
    for (const response of [success, error]) {
      expect(response.headers.has("set-cookie")).toBe(false);
      expect(response.headers.has("x-csrf-token")).toBe(false);
      const text = await response.text();
      for (const value of [policy.secret, token, csrf]) expect(text).not.toContain(value);
      if (response.status === 409) expect(JSON.parse(text).error.manual_action_required).toBe(true);
    }
  });

  it("显式重连只换取会话并读取健康状态", async () => {
    const { proxy, backend } = harness();
    await proxy(local("health"), ["health"]);
    expect((await proxy(local("_reconnect", "POST"), ["_reconnect"])).status).toBe(200);
    expect(backend.mock.calls.map(([url, options]) => [url.split("/").at(-1), options?.method])).toEqual([
      ["session", "POST"], ["health", "GET"], ["session", "POST"], ["health", "GET"],
    ]);
  });

  it("拒绝过大的宿主文件和符号链接", async () => {
    const ignored = join(process.cwd(), "node_modules", ".cache");
    await mkdir(ignored, { recursive: true });
    const directory = await mkdtemp(join(ignored, "datapilot-bff-"));
    const file = join(directory, "oversize.json");
    const link = join(directory, "linked.json");
    const backend = vi.fn(async (url: string) => url.endsWith("/session") ? issueSession() : Response.json({ status: "ready" }));
    let junction = false;
    try {
      vi.stubEnv("DATAPILOT_WEB_API_URL", policy.base);
      await writeFile(file, " ".repeat(16 * 1024 + 1));
      vi.stubEnv("DATAPILOT_WEB_HOST_FILE", file);
      const proxy = createDataPilotProxy(backend as typeof fetch);
      expect((await proxy(local("health"), ["health"])).status).toBe(502);
      expect(backend).not.toHaveBeenCalled();
      await writeFile(file, JSON.stringify(policy));
      expect((await proxy(local("health"), ["health"])).status).toBe(200);
      backend.mockClear();
      // Windows machines without link privileges can still exercise a directory junction.
      try { await symlink(file, link, "file"); }
      catch (error) {
        if (process.platform !== "win32" || (error as NodeJS.ErrnoException).code !== "EPERM") throw error;
        await symlink(directory, link, "junction");
        junction = true;
      }
      expect((await lstat(link)).isSymbolicLink()).toBe(true);
      vi.stubEnv("DATAPILOT_WEB_HOST_FILE", junction ? join(link, "oversize.json") : link);
      expect((await createDataPilotProxy(backend as typeof fetch)(local("health"), ["health"])).status).toBe(502);
      expect(backend).not.toHaveBeenCalled();
    } finally {
      await unlink(link).catch(() => undefined);
      await unlink(file).catch(() => undefined);
      await rmdir(directory);
    }
  });
});
