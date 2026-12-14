"use client";

import Link from "next/link";
import { useState } from "react";
import { toast } from "sonner";
import { metricKey } from "@/components/chat/clarify-card";
import { Button, Checkbox, Notice } from "@/components/ui/primitives";
import { metricLabels, validQuestion } from "@/lib/format";
import { useAction, useApi } from "@/lib/hooks";
import { discardIntent, retryIntent, submitIntent } from "@/lib/intent";
import { datasetPath, type Dataset, type DTO, type MetricRequest } from "@/lib/types";
import { useIntent } from "@/lib/use-intent";
import { validateWindow } from "@/lib/validation";
import { useWorkspace } from "@/store/workspace-store";
import { DatasetPicker } from "./dataset-picker";

export function ManualTaskPanel() {
  const [snapshot, setSnapshot] = useState<Dataset | null>(null);
  const [selected, setSelected] = useState<string[]>([]);
  const [question, setQuestion] = useState("");
  const [start, setStart] = useState("2025-10-01");
  const [end, setEnd] = useState("2025-11-01");
  const [review, setReview] = useState(true);
  const [causal, setCausal] = useState(false);
  const pending = useIntent("create_intent");
  const revision = useWorkspace((state) => state.revision);
  const invalidate = useWorkspace((state) => state.invalidate);
  const detail = useApi<Dataset>(snapshot ? datasetPath(snapshot) : null, revision);
  const dataset = detail.data;
  const chosen = dataset?.metrics.filter((metric) => selected.includes(metricKey(metric))) ?? [];
  const { busy, run } = useAction();

  function buildTask(): DTO<"CreateTask"> {
    const metrics: MetricRequest[] = chosen.map((metric, index) => ({
      goal_id: `goal_${index + 1}`, dataset_id: metric.dataset_id, dataset_version: metric.dataset_version,
      semantic_version: metric.semantic_version, metric_id: metric.metric_id, metric_version: metric.metric_version, intent: "measure",
      ...(metric.metric_id === "active_subscriptions" ? { as_of: end } : { window: validateWindow(start, end) }),
    }));
    if (metrics.some((metric) => metric.as_of) && (!end || !/^\d{4}-\d{2}-\d{2}$/.test(end))) throw new Error("请选择有效的 as_of 日期。");
    if (selected.length !== metrics.length) throw new Error("请选择当前仍有效的指标版本。");
    if (!validQuestion(question, 8000)) throw new Error("请输入有效的经营问题。");
    if (!metrics.length) throw new Error("请至少选择一项指标。");
    return { question, metrics, require_review: review, causal_requested: causal };
  }

  async function created(result: DTO<"Acknowledgement">) {
    invalidate(); toast.success(`任务已关联原 Run ${result.run_id.slice(0, 8)}`);
  }

  return <section className="surface max-w-4xl space-y-4 p-4 sm:p-6">
    <h2 className="text-base font-semibold">手动创建持久分析任务</h2>
    <Link href="/" className="text-sm text-primary underline underline-offset-2">在对话中创建并确认文档目标合同</Link>
    {pending && <Notice tone={pending.run_id ? "neutral" : "warning"}>
      <p>{pending.run_id ? "原请求已关联持久任务。" : "创建结果尚未确认。请优先使用原请求与幂等键重试，或先查看历史任务。"}</p>
      <div className="mt-2 flex flex-wrap gap-2">
        {pending.run_id ? <Button asChild size="sm" variant="primary"><Link href={`/tasks?run=${pending.run_id}`}>查看原任务</Link></Button> :
          <><Button variant="primary" size="sm" disabled={busy} onClick={() => run(async () => created(await retryIntent<DTO<"Acknowledgement">>("create_intent")))}>重试同一创建请求</Button>
            <Button asChild size="sm"><Link href="/tasks">查看历史任务</Link></Button></>}
        <Button size="sm" disabled={busy} onClick={() => run(async () => discardIntent("create_intent"))}>明确创建新的分析任务</Button>
      </div>
    </Notice>}
    <form onSubmit={(event) => {
      event.preventDefault();
      if (pending) return;
      void run(async () => created(await submitIntent<DTO<"Acknowledgement">>("create_intent", "/tasks", buildTask())));
    }}>
      <fieldset disabled={!!pending || busy} className="space-y-4">
        <DatasetPicker value={snapshot} onChange={(value) => { setSnapshot(value); setSelected([]); }} />
        {detail.error && <Notice tone="error">{detail.error}</Notice>}
        <label className="form-label">经营分析目标<textarea className="field min-h-20" value={question} required maxLength={8000} onChange={(event) => setQuestion(event.target.value)} /></label>
        {!!dataset?.metrics.length && <fieldset className="space-y-2"><legend className="mb-1 font-medium">必需指标（最多 6 项）</legend>
          {dataset.metrics.map((metric) => <Checkbox key={metricKey(metric)} checked={selected.includes(metricKey(metric))}
            disabled={selected.length >= 6 && !selected.includes(metricKey(metric))} onChange={(event) => setSelected(event.target.checked ? [...selected, metricKey(metric)] : selected.filter((key) => key !== metricKey(metric)))}>
            {metricLabels[metric.metric_id]} · v{metric.metric_version}</Checkbox>)}
        </fieldset>}
        {!!chosen.length && <div className="grid grid-cols-2 gap-2">
          {chosen.some((metric) => metric.metric_id !== "active_subscriptions") && <label className="form-label">开始日期（含）<input className="field w-full px-2 tabular-nums" type="date" required value={start} onChange={(event) => setStart(event.target.value)} /></label>}
          <label className="form-label">{chosen.every((metric) => metric.metric_id === "active_subscriptions") ? "截至日期（as_of）" : "结束日期（不含）"}
            <input className="field w-full px-2 tabular-nums" type="date" required value={end} onChange={(event) => setEnd(event.target.value)} /></label>
        </div>}
        {chosen.some((metric) => metric.metric_id === "active_subscriptions") && <p className="text-xs text-muted-foreground">活跃订阅使用结束日期作为 as_of。请核对预填的示例日期。</p>}
        <Checkbox checked={causal} onChange={(event) => setCausal(event.target.checked)}>问题涉及因果，保留证据覆盖限制</Checkbox>
        <Checkbox checked={review} onChange={(event) => setReview(event.target.checked)}>执行前等待宿主审核</Checkbox>
        <Button type="submit" variant="primary" disabled={!!pending || busy || !dataset || !chosen.length}>创建持久分析任务</Button>
      </fieldset>
    </form>
  </section>;
}
