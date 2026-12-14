import { renderToStaticMarkup } from "react-dom/server";
import { afterEach, describe, expect, it, vi } from "vitest";
import { PlainText, SafeMarkdown } from "@/components/canvas/safe-markdown";
import { ModelProfileSwitcher } from "@/components/diagnostics/model-profile-switcher";
import { creationIntent, intentSnapshot, parseIntent, retryIntent, submitIntent } from "@/lib/intent";
import { modelProfileSelectSchema, modelProfilesSchema, type Dataset, type DTO, type ModelProfilesView, type SemanticDraft } from "@/lib/types";
import { replaceEntity, semanticFromJson, semanticToJson, validateSemantic } from "@/lib/validation";
import { useWorkspace } from "@/store/workspace-store";

const datasetId = "621b2928-a782-4411-85b5-c16b0845e708";
const runId = "9f234776-1bd3-4cae-97f3-af64ec373f2a";
const dataset: Dataset = {
  schema: {
    dataset_id: datasetId, version: 2, name: "Fixture", source_sha256: "0".repeat(64), row_count: 5,
    tables: [{ table_id: "invoice_table", source_name: "Invoice", primary_key: ["id"], row_count: 5,
      columns: ["id", "total", "currency"].map((name, index) => ({ position: index + 1, normalized_name: name,
        source_column: name, original_name: name, logical_type: "TEXT", sql_type: "text" })) }],
  },
  metrics: [], semantics: [],
};
const draft: SemanticDraft = {
  dataset_id: datasetId, dataset_version: 2, domain_version: "saas-1", entities: [{
    entity: "invoices", table_id: "invoice_table", fields: { record_id: "id", amount: "total" },
    grain: ["id"], coverage_start: "2025-10-01", coverage_end_exclusive: "2025-11-01", history_complete: true,
    subscription_identity: "unknown", amount_storage: "minor", currency_constant: "CNY", timezone: "UTC", null_policy: "reject_required",
  }],
};

afterEach(() => vi.unstubAllGlobals());

describe("模型 Profile", () => {
  const catalog: ModelProfilesView = {
    active_profile_id: "fake",
    profiles_file_name: "model_profiles.json",
    profiles: [
      { id: "fake", label: "Fake 演示模式", llm_mode: "fake", model_provider: "openai_compatible",
        model: "", endpoint_host: "", configured: true, active: true, description: "", billing_notice: "不调用付费模型。" },
      { id: "env-live", label: "默认 Live（.env）", llm_mode: "live", model_provider: "deepseek",
        model: "demo-fixture", endpoint_host: "fixture.invalid", configured: false, active: false,
        description: "", billing_notice: "后续新任务按供应商实际用量计费。" },
    ],
  };

  it("显示当前配置与模型元数据，并禁用密钥缺失的选项", () => {
    const html = renderToStaticMarkup(<ModelProfileSwitcher catalog={catalog} pending={false} />);
    expect(html).toContain("当前生效");
    expect(html).toContain("本地决策替身");
    expect(html).toContain("deepseek · demo-fixture · fixture.invalid");
    expect(html).toContain("未配置密钥");
    expect(html).toMatch(/<input[^>]*disabled=""[^>]*type="radio"|<input[^>]*type="radio"[^>]*disabled=""/);
  });

  it("切换将新配置发给订阅者并触发健康与目录重读", () => {
    const before = useWorkspace.getState();
    const observed = vi.fn();
    const unsubscribe = useWorkspace.subscribe(observed);
    try {
      before.updateModels(catalog);
      expect(useWorkspace.getState().selectedModels).toEqual(catalog);
      expect(useWorkspace.getState().revision).toBe(before.revision + 1);
      expect(observed).toHaveBeenCalledTimes(1);
    } finally {
      unsubscribe();
      useWorkspace.setState(before);
    }
  });

  it("要求严格的选择请求与一致的当前配置", () => {
    expect(modelProfilesSchema.safeParse(catalog).success).toBe(true);
    expect(modelProfilesSchema.safeParse({ ...catalog, active_profile_id: "env-live" }).success).toBe(false);
    expect(modelProfileSelectSchema.safeParse({ profile_id: "env-live", confirmed: true, api_key: "fixture" }).success).toBe(false);
  });
});

describe("写入意图", () => {
  it("保留快照、目标与幂等键，并拒绝用同一意图提交其他请求", () => {
    const body = { question: "收入", metrics: ["one", "two"] };
    const intent = creationIntent(null, "/tasks", body);
    body.metrics.reverse();
    expect(creationIntent(intent, "/tasks", { metrics: ["one", "two"], question: "收入" })).toBe(intent);
    expect(() => creationIntent(intent, "/tasks", body)).toThrow();
    expect(() => creationIntent(intent, "/conversations", intent.body)).toThrow();
  });

  it("保留未知创建结果，显式重试只发送原 body/key 并记住原 Run", async () => {
    const storage = new Map<string, string>();
    vi.stubGlobal("window", Object.assign(new EventTarget(), { sessionStorage: {
      setItem: (key: string, value: string) => storage.set(key, value), getItem: (key: string) => storage.get(key), removeItem: (key: string) => storage.delete(key),
    } }));
    const fetcher = vi.fn<typeof fetch>()
      .mockRejectedValueOnce(new TypeError("fixture transport ended"))
      .mockResolvedValueOnce(Response.json({ schema_version: "api-v1", run_id: runId, accepted: true }));
    vi.stubGlobal("fetch", fetcher);
    await expect(submitIntent("create_intent", "/tasks", { question: "收入" })).rejects.toThrow();
    const pending = parseIntent(intentSnapshot("create_intent"));
    expect(pending?.run_id).toBeUndefined();
    await expect(submitIntent("create_intent", "/tasks", { question: "其他" })).rejects.toThrow();
    expect(fetcher).toHaveBeenCalledTimes(1);
    expect((await retryIntent<DTO<"Acknowledgement">>("create_intent")).run_id).toBe(runId);
    const [first, second] = fetcher.mock.calls.map(([path, init]) => [path, init?.body, new Headers(init?.headers).get("idempotency-key")]);
    expect(first).toEqual(second);
    expect(pending?.key).toBe(second[2]);
    expect(parseIntent(intentSnapshot("create_intent"))?.run_id).toBe(runId);
    await expect(retryIntent("create_intent")).rejects.toThrow();
    expect(fetcher).toHaveBeenCalledTimes(2);
  });
});

describe("语义映射编辑器", () => {
  it("可视化更新写入 JSON，JSON 更新保留字段及双向同步", () => {
    const visual = replaceEntity(draft, { ...draft.entities[0], amount_storage: "major" });
    const changed = semanticFromJson(semanticToJson(visual), dataset);
    expect(changed).toEqual(visual);
    const source = semanticToJson(changed).replace('"currency_constant": "CNY"', '"currency_constant": "USD"');
    expect(semanticFromJson(source, dataset).entities[0].currency_constant).toBe("USD");
  });

  it.each([
    { coverage_end_exclusive: null },
    { coverage_end_exclusive: "2025-10-01" },
    { fields: { record_id: "id", amount: "id" } },
    { fields: { record_id: "id", amount: "missing_column" } },
    { fields: { currency: "currency" } },
    { fields: { unsupported: "currency" } },
    { grain: ["id", "id"] },
    { grain: [] },
    { table_id: "unbound_table" },
    { amount_storage: "cents" },
    { arbitrary_field: "unexpected" },
  ])("拒绝不合约束的映射 %o", (entry) => {
    expect(() => validateSemantic({ ...draft, entities: [{ ...draft.entities[0], ...entry }] }, dataset)).toThrow();
  });

  it("绑定当前数据版本并拒绝重复实体", () => {
    expect(() => validateSemantic({ ...draft, dataset_version: 3 }, dataset)).toThrow();
    expect(() => validateSemantic({ ...draft, entities: [...draft.entities, ...draft.entities] }, dataset)).toThrow();
  });
});

describe("报告与用户文本渲染", () => {
  it("用文本节点渲染用户消息的 HTML 标记", () => {
    const html = renderToStaticMarkup(<PlainText>{"<script>fixture text</script>"}</PlainText>);
    expect(html).toContain("&lt;script&gt;fixture text&lt;/script&gt;");
    expect(html).not.toContain("<script>");
  });

  it("允许 GFM 表格，丢弃 HTML 与图片，移除链接的导航行为", () => {
    const output = renderToStaticMarkup(<SafeMarkdown>{[
      "<script>fixture text</script>", "", "[可见标签](https://example.test)", "", "![Fixture](https://example.test/file.png)",
      "", "| 指标 | 值 |", "| --- | --- |", "| 收入 | 300.0000000000000000 |",
    ].join("\n")}</SafeMarkdown>);
    expect(output).toContain("<table");
    expect(output).toContain("300.0000000000000000");
    expect(output).toContain("可见标签");
    expect(output).not.toMatch(/<script|<img|https:\/\/example\.test|href=/);
  });
});
