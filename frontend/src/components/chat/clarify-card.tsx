"use client";

import Link from "next/link";
import { useState } from "react";
import { DatasetPicker } from "@/components/data/dataset-picker";
import { scopedCorpora } from "@/components/data/documents";
import { Button, Checkbox, Notice } from "@/components/ui/primitives";
import { metricLabels, validQuestion } from "@/lib/format";
import { useAction, useApi } from "@/lib/hooks";
import type { Dataset, DTO, Message, Metric } from "@/lib/types";
import { validateWindow } from "@/lib/validation";
import { useWorkspace } from "@/store/workspace-store";

export const metricKey = (metric: Metric) => `${metric.metric_id}:${metric.metric_version}`;

export function ClarifyCard({ message, disabled, submit }: {
  message: Message; disabled: boolean; submit: (selection: DTO<"ChatSelection">) => Promise<void>;
}) {
  const revision = useWorkspace((state) => state.revision);
  const [dataset, setDataset] = useState<Dataset | null>(null);
  const [selected, setSelected] = useState("");
  const [start, setStart] = useState("2025-10-01");
  const [end, setEnd] = useState("2025-11-01");
  const [docs, setDocs] = useState<string[]>([]);
  const [documentPurpose, setDocumentPurpose] = useState<DTO<"ChatSelection">["document_purpose"]>(null);
  const [factsText, setFactsText] = useState("");
  const [reviewed, setReviewed] = useState(false);
  const corpora = useApi<DTO<"CorporaView">>(dataset ? "/corpora" : null, revision);
  const corpusChoices = scopedCorpora(dataset, corpora.data?.corpora);
  const metric = dataset?.metrics.find((entry) => metricKey(entry) === selected);
  const documentOnly = selected === "document";
  const facts = factsText.split(/\r?\n/).map((line) => line.trim()).filter(Boolean);
  const needsFacts = documentPurpose === "facts";
  const documentsReady = !docs.length || (
    documentPurpose && (!needsFacts || (facts.length > 0 && facts.length <= 8 && facts.every((fact) => validQuestion(fact, 256))))
  );
  const ready = !!(reviewed && documentsReady && (metric || (documentOnly && docs.length)));
  const { busy, run } = useAction();
  return <section className="surface min-w-0 space-y-3 p-4">
    <h3 className="font-semibold">补充分析条件</h3>
    {(message.draft?.missing ?? []).map((reason, index) => <Notice key={index} tone="warning">{reason}</Notice>)}
    <DatasetPicker value={dataset} onChange={(value) => { setDataset(value); setDocs([]); setSelected(""); setReviewed(false); }} />
    {!dataset && <Link href="/data" className="text-xs font-medium text-primary underline underline-offset-2">管理数据集与指标</Link>}
    {dataset && <form className="space-y-3" onSubmit={(event) => {
      event.preventDefault();
      if (disabled || !ready) return;
      void run(async () => {
        const selection: DTO<"ChatSelection"> = {
          dataset_id: dataset.schema.dataset_id, dataset_version: dataset.schema.version,
          corpus_ids: docs, document_facts_independent: false,
          ...(docs.length ? {
            document_purpose: documentPurpose,
            ...(needsFacts ? { required_facts: facts.map((description, index) => ({ fact_id: `fact_${index + 1}`, description })) } : {}),
          } : {}),
        };
        if (metric) Object.assign(selection, { metric_id: metric.metric_id, metric_version: metric.metric_version, window: validateWindow(start, end) });
        await submit(selection); setReviewed(false);
      });
    }}>
      <label className="form-label">已确认指标与版本<select className="field" value={selected} onChange={(event) => { setSelected(event.target.value); setReviewed(false); }}>
        <option value="">请选择</option><option value="document">不计算指标（仅文档问答）</option>
        {dataset.metrics.map((entry) => <option key={metricKey(entry)} value={metricKey(entry)}>{metricLabels[entry.metric_id]} · v{entry.metric_version}</option>)}
      </select></label>
      {metric && <><div className="grid grid-cols-2 gap-2">
        <label className="form-label">开始（含）<input className="field w-full px-1.5 tabular-nums" type="date" required value={start} onChange={(event) => { setStart(event.target.value); setReviewed(false); }} /></label>
        <label className="form-label">结束（不含）<input className="field w-full px-1.5 tabular-nums" type="date" required value={end} onChange={(event) => { setEnd(event.target.value); setReviewed(false); }} /></label>
      </div><p className="text-xs text-muted-foreground">预填为合成样例日期，请核对。{metric.metric_id === "active_subscriptions" && "活跃订阅取结束日期为 as_of。"}</p></>}
      {documentOnly && <p className="text-xs text-muted-foreground">仅引用已授权文档，至少选择一个语料库。</p>}
      {corpora.error && <Notice tone="error">{corpora.error}</Notice>}
      {!!corpusChoices.length && <fieldset className="max-h-44 space-y-2 overflow-auto"><legend className="mb-1 text-xs font-medium">关联授权文档（最多 8 项）</legend>
        {corpusChoices.map((entry) => <Checkbox key={entry.corpus_id} checked={docs.includes(entry.corpus_id)} disabled={docs.length >= 8 && !docs.includes(entry.corpus_id)}
          onChange={(event) => { setDocs(event.target.checked ? [...docs, entry.corpus_id] : docs.filter((id) => id !== entry.corpus_id)); setReviewed(false); }}>
          <code className="text-xs break-all">{entry.corpus_id}</code>
        </Checkbox>)}
      </fieldset>}
      {!!docs.length && <label className="form-label">文档用途
        <select className="field" value={documentPurpose ?? ""} onChange={(event) => {
          setDocumentPurpose((event.target.value || null) as DTO<"ChatSelection">["document_purpose"]);
          setReviewed(false);
        }}>
          <option value="">请选择</option><option value="locate">定位原文</option><option value="summary">总结</option>
          <option value="facts">提取事实</option><option value="conclusion">分析结论</option>
        </select>
      </label>}
      {!!docs.length && needsFacts && <label className="form-label">待核验事实（每行一项，最多 8 项）
        <textarea className="field min-h-16" value={factsText} maxLength={2056} onChange={(event) => {
          setFactsText(event.target.value); setReviewed(false);
        }} />
      </label>}
      <Checkbox checked={reviewed} onChange={(event) => setReviewed(event.target.checked)}>我已确认快照、指标、时间与文档范围。</Checkbox>
      <Button variant="primary" size="sm" type="submit" disabled={disabled || busy || !ready}>补充条件并重新确认</Button>
    </form>}
  </section>;
}
