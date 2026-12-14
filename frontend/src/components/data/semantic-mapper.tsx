"use client";

import { Code2, Plus, Rows3, Trash2 } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";
import { Button, Checkbox, Notice, Tab, TabsBar, TabsPanel, TabsRoot } from "@/components/ui/primitives";
import { get, post } from "@/lib/api";
import { errorText } from "@/lib/format";
import { useAction } from "@/lib/hooks";
import { datasetPath, type Dataset, type DTO, type EntityMapping, type SemanticDraft } from "@/lib/types";
import { commonRoles, entities, entityLabels, replaceEntity, roles, semanticFromJson, semanticToJson, validateSemantic, type Role } from "@/lib/validation";

const roleLabels: Record<Role, string> = {
  record_id: "记录 ID", customer_id: "客户 ID", amount: "金额", invoice_date: "账单日期",
  payment_status: "支付状态", currency: "币种", start_date: "开始日期", end_date: "结束日期",
  termination_kind: "终止类型", event_date: "事件日期", event_count: "事件数量", feature: "产品功能",
};

function EntityForm({ dataset, entry, change, remove }: { dataset: Dataset; entry: EntityMapping; change: (entry: EntityMapping) => void; remove: () => void }) {
  const columns = dataset.schema.tables.find((table) => table.table_id === entry.table_id)?.columns ?? [];
  const primary = commonRoles[entry.entity];
  const rest = roles.filter((role) => !primary.includes(role));
  function field(role: Role) {
    return <label className="form-label" key={role}>{roleLabels[role]} <code className="text-[10px] text-muted-foreground">{role}</code>
      <select className="field" value={entry.fields[role] ?? ""} onChange={(event) => {
        const fields = { ...entry.fields };
        if (event.target.value) fields[role] = event.target.value;
        else delete fields[role];
        change({ ...entry, fields });
      }}>
        <option value="">不绑定</option>
        {columns.map((column) => <option key={column.normalized_name} value={column.normalized_name}
          disabled={Object.entries(entry.fields).some(([other, value]) => other !== role && value === column.normalized_name)}>{column.normalized_name}</option>)}
      </select>
    </label>;
  }
  return <fieldset className="min-w-0 space-y-4 rounded-lg border border-border p-3 sm:p-4">
    <legend className="px-2 text-sm font-semibold">{entityLabels[entry.entity]} <code className="text-xs text-muted-foreground">{entry.entity}</code></legend>
    <div className="flex items-end gap-2">
      <label className="form-label flex-1">来源数据表<select className="field" value={entry.table_id} onChange={(event) => change({ ...entry, table_id: event.target.value, fields: {}, grain: [] })}>
        <option value="">选择数据表</option>{dataset.schema.tables.map((table) => <option key={table.table_id} value={table.table_id}>{table.source_name} · {table.table_id}</option>)}
      </select></label>
      <Button variant="ghost" size="icon" onClick={remove} aria-label={`移除${entityLabels[entry.entity]}实体`}><Trash2 /></Button>
    </div>
    <div className="grid gap-3 sm:grid-cols-2 lg:grid-cols-3">{primary.map(field)}</div>
    <details open={rest.some((role) => !!entry.fields[role]) || undefined}>
      <summary className="text-xs font-medium text-primary">其他合法字段角色</summary>
      <div className="mt-2 grid gap-3 sm:grid-cols-2 lg:grid-cols-3">{rest.map(field)}</div>
    </details>
    <fieldset className="rounded-md border border-border p-2.5">
      <legend className="px-1 text-xs font-medium">粒度（1–3 列）</legend>
      {!columns.length && <p className="text-xs text-muted-foreground">请先选择来源数据表。</p>}
      <div className="flex max-h-28 flex-wrap gap-x-4 gap-y-2 overflow-y-auto">
        {columns.map((column) => {
          const id = column.normalized_name;
          return <Checkbox key={id} checked={entry.grain.includes(id)} disabled={entry.grain.length >= 3 && !entry.grain.includes(id)}
            onChange={(event) => change({ ...entry, grain: event.target.checked ? [...entry.grain, id] : entry.grain.filter((value) => value !== id) })}>
            <code className="text-xs break-all">{id}</code></Checkbox>;
        })}
      </div>
    </fieldset>
    <div className="grid grid-cols-2 gap-2 sm:gap-3">
      <label className="form-label">覆盖开始（含）<input className="field w-full px-2 tabular-nums" type="date" value={entry.coverage_start ?? ""} onChange={(event) => change({ ...entry, coverage_start: event.target.value || null })} /></label>
      <label className="form-label">覆盖结束（不含）<input className="field w-full px-2 tabular-nums" type="date" value={entry.coverage_end_exclusive ?? ""} onChange={(event) => change({ ...entry, coverage_end_exclusive: event.target.value || null })} /></label>
      <label className="form-label">订阅身份<select className="field" value={entry.subscription_identity} onChange={(event) => change({ ...entry, subscription_identity: event.target.value as EntityMapping["subscription_identity"] })}>
        <option value="unknown">未知</option><option value="contract">合同</option><option value="plan_period">计划周期</option>
      </select></label>
      <label className="form-label">金额存储<select className="field" value={entry.amount_storage ?? ""} onChange={(event) => change({ ...entry, amount_storage: (event.target.value || null) as EntityMapping["amount_storage"] })}>
        <option value="">不适用</option><option value="minor">minor（分）</option><option value="major">major（元）</option>
      </select></label>
      <label className="form-label">固定币种<input className="field" placeholder="CNY" maxLength={3} value={entry.currency_constant ?? ""} onChange={(event) => change({ ...entry, currency_constant: event.target.value || null })} /></label>
    </div>
    {entry.currency_constant && entry.fields.currency && <Notice tone="warning">请选择币种列或固定币种，两者互斥。</Notice>}
    <Checkbox checked={entry.history_complete} onChange={(event) => change({ ...entry, history_complete: event.target.checked })}>确认覆盖范围内的历史完整</Checkbox>
    <p className="text-xs text-muted-foreground">时区 <code>UTC</code> · 空值策略 <code>reject_required</code></p>
  </fieldset>;
}

export function SemanticMapper({ dataset, onConfirmed }: { dataset: Dataset; onConfirmed: () => void }) {
  const [draft, setDraft] = useState<SemanticDraft>(() => ({ dataset_id: dataset.schema.dataset_id, dataset_version: dataset.schema.version, domain_version: "saas-1", entities: [] }));
  const [source, setSource] = useState(() => semanticToJson(draft));
  const [tab, setTab] = useState("visual");
  const [reviewed, setReviewed] = useState(false);
  const [validation, setValidation] = useState("");
  const { busy, run } = useAction();
  function apply(value: SemanticDraft) {
    setDraft(value); setSource(semanticToJson(value)); setReviewed(false); setValidation("");
  }
  function editSource(text: string) {
    setSource(text); setReviewed(false);
    try { setDraft(semanticFromJson(text, dataset)); setValidation(""); }
    catch (error) { setValidation(errorText(error)); }
  }
  function add(entity: EntityMapping["entity"]) {
    apply({ ...draft, entities: [...draft.entities, {
      entity, table_id: "", fields: {}, grain: [], history_complete: false,
      subscription_identity: "unknown", timezone: "UTC", null_policy: "reject_required",
    }] });
  }
  let valid = false;
  let visualError = "";
  try { validateSemantic(draft, dataset); valid = true; } catch (error) { visualError = errorText(error); }
  const confirmed = dataset.semantics.filter((version) => version.definition.domain_version === "saas-1").at(-1);
  return <section className="surface min-w-0 space-y-4 p-4 sm:p-5">
    <header><h2 className="text-base font-semibold">业务语义映射</h2><p className="mt-1 text-xs text-muted-foreground">SaaS 口径版本 <code>saas-1</code> · 快照 v{dataset.schema.version}</p></header>
    <div className="flex flex-wrap gap-2">
      <Button size="sm" disabled={busy} onClick={() => run(async () => {
        const suggested = await get<SemanticDraft>(`${datasetPath(dataset)}/sample-mapping`);
        apply(validateSemantic(suggested, dataset)); toast.success("已加载合成样例映射建议，请审阅后确认。");
      })}>加载合成样例映射建议</Button>
      {confirmed && <Button size="sm" disabled={busy} onClick={() => apply(confirmed.definition)}>载入已确认的语义 v{confirmed.semantic_version}</Button>}
    </div>
    <TabsRoot value={tab} onValueChange={(value) => {
      if (value === "visual" && validation) return;
      setTab(value);
    }}>
      <TabsBar aria-label="语义映射编辑方式"><Tab value="visual" disabled={!!validation}><Rows3 /> 可视化表单</Tab><Tab value="json"><Code2 /> JSON 源码</Tab></TabsBar>
      <TabsPanel value="visual" className="mt-4 space-y-4">
        {draft.entities.map((entry) => <EntityForm key={entry.entity} dataset={dataset} entry={entry} change={(value) => apply(replaceEntity(draft, value))}
          remove={() => apply({ ...draft, entities: draft.entities.filter((value) => value.entity !== entry.entity) })} />)}
        <div className="flex flex-wrap gap-2">{entities.filter((entity) => !draft.entities.some((entry) => entry.entity === entity)).map((entity) =>
          <Button key={entity} size="sm" onClick={() => add(entity)}><Plus /> 添加{entityLabels[entity]}</Button>)}</div>
        {!!draft.entities.length && visualError && <p className="text-xs whitespace-pre-line text-muted-foreground">{visualError}</p>}
      </TabsPanel>
      <TabsPanel value="json" className="mt-4 space-y-2">
        <textarea aria-label="SemanticDraft JSON" className="json-editor min-h-64" value={source} spellCheck={false} onChange={(event) => editSource(event.target.value)} />
        {validation && <><Notice tone="error"><span className="whitespace-pre-line">{validation}</span></Notice><Button size="sm" onClick={() => apply(draft)}>还原可视化内容</Button></>}
        {!validation && visualError && <p className="text-xs whitespace-pre-line text-muted-foreground">{visualError}</p>}
      </TabsPanel>
    </TabsRoot>
    <form className="space-y-3 border-t border-border pt-4" onSubmit={(event) => {
      event.preventDefault();
      if (!reviewed || !valid || validation) return;
      void run(async () => {
        const result = await post<DTO<"SemanticVersion">>("/semantics/confirm", { draft: validateSemantic(draft, dataset), reviewed: true });
        setReviewed(false); onConfirmed(); toast.success(`业务语义 v${result.semantic_version} 已确认`);
      });
    }}>
      <Checkbox checked={reviewed} onChange={(event) => setReviewed(event.target.checked)}>我确认该业务映射与观察范围，未将账单收入当作 MRR。</Checkbox>
      <Button variant="primary" type="submit" disabled={!reviewed || !valid || !!validation || busy}>确认业务映射</Button>
    </form>
  </section>;
}
