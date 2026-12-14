"use client";

import { useState } from "react";
import { toast } from "sonner";
import { Button, Checkbox, Notice } from "@/components/ui/primitives";
import { post } from "@/lib/api";
import { metricLabels } from "@/lib/format";
import { useAction, useApi } from "@/lib/hooks";
import { datasetKey, datasetPath, type Dataset, type DTO, type MetricId } from "@/lib/types";
import { useWorkspace } from "@/store/workspace-store";
import { DatasetPicker } from "./dataset-picker";
import { Documents } from "./documents";
import { SemanticMapper } from "./semantic-mapper";

function states(source: string, empty = false): string[] {
  let values: unknown;
  try { values = JSON.parse(source); } catch { throw new Error("状态值须使用 JSON 字符串数组。"); }
  if (!Array.isArray(values) || (!empty && !values.length) || values.length > 8 ||
      values.some((entry) => typeof entry !== "string" || !entry.length || Array.from(entry).length > 32 || entry.includes("\0")) || new Set(values).size !== values.length) {
    throw new Error("状态值须为不重复、最多 8 项且每项 1–32 字符的 JSON 数组。");
  }
  return values;
}

function MetricForm({ dataset, onConfirmed }: { dataset: Dataset; onConfirmed: () => void }) {
  const [id, setId] = useState<MetricId>("paid_invoice_revenue");
  const [semantic, setSemantic] = useState("");
  const [currency, setCurrency] = useState("CNY");
  const [paid, setPaid] = useState('["paid"]');
  const [churn, setChurn] = useState('["churned"]');
  const [nonChurn, setNonChurn] = useState('["downgraded", "plan_change"]');
  const [feature, setFeature] = useState("");
  const [reviewed, setReviewed] = useState(false);
  const { busy, run } = useAction();
  const semanticVersion = semantic || String(dataset.semantics.at(-1)?.semantic_version ?? "");
  return <section className="surface space-y-4 p-4 sm:p-5">
    <h2 className="text-base font-semibold">指标口径确认</h2>
    {!dataset.semantics.length ? <Notice>请先确认业务语义映射。</Notice> : <form className="space-y-4" onChange={() => { if (reviewed) setReviewed(false); }} onSubmit={(event) => {
      event.preventDefault();
      if (!reviewed) return;
      void run(async () => {
        if (!/^[A-Z]{3}$/.test(currency)) throw new Error("请输入三位大写 ISO 币种代码。");
        const churnValues = states(churn);
        const nonChurnValues = states(nonChurn, true);
        if (churnValues.some((value) => nonChurnValues.includes(value))) throw new Error("流失和非流失结束状态不得重叠。");
        const draft: DTO<"MetricDraft"> = {
          dataset_id: dataset.schema.dataset_id, dataset_version: dataset.schema.version, semantic_version: Number(semanticVersion),
          metric_id: id, policy: "saas_metrics_v1", currency, paid_values: states(paid), churn_values: churnValues,
          non_churn_end_values: nonChurnValues, feature: id === "usage" && feature ? feature : null,
        };
        const result = await post<DTO<"MetricVersion">>("/metrics/confirm", { draft, reviewed: true });
        setReviewed(false); onConfirmed(); toast.success(`指标 v${result.metric_version} 已确认`);
      });
    }}>
      <div className="grid gap-3 sm:grid-cols-2">
        <label className="form-label">指标<select className="field" value={id} onChange={(event) => setId(event.target.value as MetricId)}>
          {Object.entries(metricLabels).map(([metric, label]) => <option key={metric} value={metric}>{label}</option>)}
        </select></label>
        <label className="form-label">语义版本<select className="field" value={semanticVersion} onChange={(event) => setSemantic(event.target.value)}>
          {dataset.semantics.map((value) => <option key={value.semantic_version} value={value.semantic_version}>v{value.semantic_version}</option>)}
        </select></label>
        <label className="form-label">币种<input className="field" value={currency} maxLength={3} required onChange={(event) => setCurrency(event.target.value)} /></label>
        {id === "usage" && <label className="form-label">产品功能过滤（可选）<input className="field" value={feature} maxLength={64} onChange={(event) => setFeature(event.target.value)} /></label>}
        <label className="form-label">已支付状态（JSON 数组）<input className="field font-mono" value={paid} onChange={(event) => setPaid(event.target.value)} /></label>
        <label className="form-label">流失状态（JSON 数组）<input className="field font-mono" value={churn} onChange={(event) => setChurn(event.target.value)} /></label>
        <label className="form-label">非流失结束状态（JSON 数组）<input className="field font-mono" value={nonChurn} onChange={(event) => setNonChurn(event.target.value)} /></label>
      </div>
      <div onChange={(event) => event.stopPropagation()}><Checkbox checked={reviewed} onChange={(event) => setReviewed(event.target.checked)}>我确认所选语义版本、指标定义、单位和过滤值。</Checkbox></div>
      <Button variant="primary" type="submit" disabled={!reviewed || busy}>确认指标口径</Button>
    </form>}
    {!!dataset.metrics.length && <ul className="flex flex-wrap gap-2 border-t border-border pt-3 text-xs">{dataset.metrics.map((metric) => <li className="rounded-full bg-secondary px-3 py-1" key={`${metric.metric_id}:${metric.metric_version}`}>{metricLabels[metric.metric_id]} · v{metric.metric_version}</li>)}</ul>}
  </section>;
}

export function PolicyPanel({ initial }: { initial?: Dataset }) {
  const [selected, setSelected] = useState<Dataset | null>(initial ?? null);
  const revision = useWorkspace((state) => state.revision);
  const invalidate = useWorkspace((state) => state.invalidate);
  const detail = useApi<Dataset>(selected ? datasetPath(selected) : null, revision);
  const dataset = detail.data;
  return <div className="grid min-w-0 items-start gap-4 xl:grid-cols-[16rem_minmax(0,1fr)]">
    <aside className="surface space-y-3 p-4">
      <DatasetPicker value={selected} onChange={setSelected} />
      {dataset && <p className="text-xs text-muted-foreground tabular-nums">v{dataset.schema.version} · {dataset.schema.row_count} 行 · {dataset.schema.tables.length} 张表</p>}
    </aside>
    <div className="min-w-0 space-y-4">
      {detail.error && <Notice tone="error">{detail.error}</Notice>}
      {!dataset && !detail.error && <Notice>{detail.pending ? "正在核对授权快照与版本…" : "选择已授权数据快照后，确认语义映射、指标口径或授权文档。"}</Notice>}
      {dataset && <div key={datasetKey(dataset)} className="space-y-4">
        <SemanticMapper dataset={dataset} onConfirmed={invalidate} />
        <MetricForm dataset={dataset} onConfirmed={invalidate} />
        <section className="surface space-y-4 p-4 sm:p-5"><h2 className="text-base font-semibold">授权文档摄取</h2><Documents dataset={dataset} /></section>
      </div>}
    </div>
  </div>;
}
