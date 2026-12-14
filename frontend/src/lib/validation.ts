import { z } from "zod";
import type { Dataset, EntityMapping, SemanticDraft, Upload } from "./types";

export const entities = ["invoices", "subscriptions", "usage_events"] as const;
export const roles = ["record_id", "customer_id", "amount", "invoice_date", "payment_status", "currency",
  "start_date", "end_date", "termination_kind", "event_date", "event_count", "feature"] as const;
export type Role = typeof roles[number];
export const entityLabels: Record<EntityMapping["entity"], string> = {
  invoices: "账单", subscriptions: "订阅", usage_events: "使用量事件", pos_transactions: "门店交易",
};
export const commonRoles: Record<EntityMapping["entity"], Role[]> = {
  invoices: ["record_id", "customer_id", "amount", "invoice_date", "payment_status", "currency"],
  subscriptions: ["record_id", "customer_id", "start_date", "end_date", "termination_kind"],
  usage_events: ["record_id", "customer_id", "event_date", "event_count", "feature"],
  pos_transactions: [],
};

const name = z.string().max(63).regex(/^[a-z_][a-z0-9_]*$/, "请输入有效的规范名称。");
const version = z.number().int().min(1).max(1_000_000);
const uuid = z.string().regex(/^[a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12}$/);
const date = z.iso.date().refine((value) => !value.startsWith("0000"), "请使用有效公历日期。");
const nullableDate = date.nullable().optional();
const unique = (values: readonly string[]) => new Set(values).size === values.length;

const entityMapping = z.strictObject({
  entity: z.enum(entities), table_id: name, fields: z.partialRecord(z.enum(roles), name),
  grain: z.array(name).min(1).max(3), coverage_start: nullableDate, coverage_end_exclusive: nullableDate,
  history_complete: z.boolean().default(false), subscription_identity: z.enum(["contract", "plan_period", "unknown"]).default("unknown"),
  amount_storage: z.enum(["minor", "major"]).nullable().optional(),
  currency_constant: z.string().regex(/^[A-Z]{3}$/, "币种须为三位大写字母。").nullable().optional(),
  timezone: z.literal("UTC").default("UTC"), null_policy: z.literal("reject_required").default("reject_required"),
}).superRefine((entry, ctx) => {
  if (!unique(Object.values(entry.fields)) || !unique(entry.grain)) {
    ctx.addIssue({ code: "custom", message: "同一实体的字段绑定和粒度分别不得重复。" });
  }
  const start = entry.coverage_start;
  const end = entry.coverage_end_exclusive;
  if (Boolean(start) !== Boolean(end) || (start && end && start >= end)) {
    ctx.addIssue({ code: "custom", message: "覆盖范围必须成对填写，开始须早于结束。" });
  }
  if (entry.currency_constant && entry.fields.currency) {
    ctx.addIssue({ code: "custom", message: "币种列与固定币种只能选择一种。" });
  }
});

const semanticDraft = z.strictObject({
  dataset_id: uuid, dataset_version: version, domain_version: z.literal("saas-1").default("saas-1"),
  entities: z.array(entityMapping).min(1, "至少添加一个实体。").max(3),
});

export function validateSemantic(input: unknown, dataset: Dataset): SemanticDraft {
  const draft = parseWith(semanticDraft, input);
  if (draft.dataset_id !== dataset.schema.dataset_id || draft.dataset_version !== dataset.schema.version) {
    throw new Error("映射须绑定当前数据快照与版本。");
  }
  if (!unique(draft.entities.map((entry) => entry.entity))) throw new Error("同一实体只能添加一次。");
  for (const entry of draft.entities) {
    const table = dataset.schema.tables.find((item) => item.table_id === entry.table_id);
    const names = new Set(table?.columns.map((column) => column.normalized_name));
    if (!table || [...Object.values(entry.fields), ...entry.grain].some((column) => !names.has(column))) {
      throw new Error(`${entityLabels[entry.entity]}的表或字段不属于当前数据快照。`);
    }
  }
  return draft;
}

export function semanticFromJson(source: string, dataset: Dataset) {
  return validateSemantic(parseJson(source), dataset);
}

export function semanticToJson(draft: SemanticDraft) {
  return JSON.stringify(draft, null, 2);
}

export function replaceEntity(draft: SemanticDraft, entry: EntityMapping) {
  return { ...draft, entities: draft.entities.map((value) => value.entity === entry.entity ? entry : value) };
}

const columnOverride = z.strictObject({
  table_id: name, column: name, normalized_name: name.nullable().optional(),
  logical_type: z.enum(["TEXT", "INTEGER", "NUMERIC", "BOOLEAN", "DATE", "TIMESTAMP"]).nullable().optional(),
  date_format: z.enum(["YYYY-MM-DD", "DD/MM/YYYY", "MM/DD/YYYY"]).nullable().optional(),
});

const overrides = z.strictObject({
  columns: z.array(columnOverride).max(1000).optional(),
  primary_keys: z.record(name, z.array(name).max(10)).optional(),
  relation_ids: z.array(z.string().max(128)).max(50).optional(),
});

export function validateOverrides(source: string, upload: Upload) {
  const value = parseWith(overrides, parseJson(source));
  const tables = new Map(upload.tables.map((table) => [table.table_id, new Set(table.columns.map((column) => column.column.normalized_name))]));
  const changes = value.columns ?? [];
  if (!unique(changes.map((column) => `${column.table_id}.${column.column}`)) ||
      changes.some((column) => !tables.get(column.table_id)?.has(column.column))) {
    throw new Error("列覆盖须引用画像中的唯一表和列。");
  }
  const keys = Object.entries(value.primary_keys ?? {});
  if (keys.length > 32 || keys.some(([table, columns]) => !tables.has(table) || !unique(columns))) {
    throw new Error("主键须引用画像中的表和唯一列。");
  }
  const relations = value.relation_ids ?? [];
  if (!unique(relations) || relations.some((id) => !upload.candidate_relations.some((relation) => relation.relation_id === id))) {
    throw new Error("关联 ID 须引用画像中的唯一候选关系。");
  }
  return value;
}

export function validateWindow(start: string, end: string) {
  if (!date.safeParse(start).success || !date.safeParse(end).success || start.startsWith("0000") || end.startsWith("0000") ||
      start >= end || (Date.parse(end) - Date.parse(start)) / 86_400_000 > 3660) {
    throw new Error("请选择非空右开时间窗口（最多 3660 天）。");
  }
  return { start, end_exclusive: end };
}

function parseJson(source: string): unknown {
  try { return JSON.parse(source); } catch { throw new Error("请输入有效的 JSON。"); }
}

function parseWith<T>(schema: z.ZodType<T>, input: unknown): T {
  const result = schema.safeParse(input);
  if (result.success) return result.data;
  throw new Error(result.error.issues.map((issue) => `${issue.path.join(".") || "JSON"} · ${issue.message}`).join("\n"));
}
