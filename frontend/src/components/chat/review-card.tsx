"use client";

import { ClipboardCheck } from "lucide-react";
import { useState } from "react";
import { Button, Checkbox, Notice } from "@/components/ui/primitives";
import { metricLabels, timeLabel } from "@/lib/format";
import { useApi } from "@/lib/hooks";
import type { DTO } from "@/lib/types";
import { PlainText } from "@/components/canvas/safe-markdown";

export function ReviewCard({ id, revision, busy, blocked, onApprove, onEdit }: {
  id: string; revision: number; busy: boolean; blocked: boolean; onApprove: () => void; onEdit?: () => void;
}) {
  const review = useApi<DTO<"ReviewView">>(`/tasks/${id}/review`, revision);
  const [approval, setApproval] = useState<DTO<"ReviewView"> | null>(null);
  const data = review.data;
  return <section className="space-y-3 rounded-lg border border-amber-200 border-l-4 border-l-amber-500 bg-amber-50 p-3.5">
    <h3 className="flex items-center gap-2 font-semibold text-amber-950"><ClipboardCheck aria-hidden className="size-4" /> 执行前人工审批</h3>
    {review.error && <Notice tone="error">{review.error}</Notice>}
    {!data && !review.error && <p className="text-xs text-amber-900">正在读取冻结请求…</p>}
    {data && <>
      <PlainText>{data.request.question}</PlainText>
      <div className="space-y-2 text-xs">
        {data.request.metrics.map((metric, i) => {
          const policy = data.definitions[i]?.definition;
          return <div className="space-y-1 rounded-md bg-white/70 p-2" key={metric.goal_id}>
            <p className="font-medium">{metricLabels[metric.metric_id]}</p>
            <p className="break-words">{data.dataset_names[i]} · 快照 v{metric.dataset_version} · 语义 v{metric.semantic_version} · 指标 v{metric.metric_version}</p>
            <p className="tabular-nums">{timeLabel(metric)}</p>
            {policy && <p className="break-words">币种 {policy.currency} · 已支付 {policy.paid_values?.join("、") || "—"} · 流失 {policy.churn_values?.join("、") || "—"} · 非流失结束 {policy.non_churn_end_values?.join("、") || "—"}{policy.feature ? ` · 功能 ${policy.feature}` : ""}</p>}
          </div>;
        })}
        {!data.request.metrics.length && <p>仅文档问答 · 不计算指标</p>}
        <details>
          <summary>文档范围（{data.document_scope.length}）</summary>
          <ul className="mt-1 space-y-2">{data.document_scope.map((entry) => <li className="break-all font-mono" key={entry.corpus_id}>{entry.corpus_id} · 快照 v{entry.dataset_version ?? "—"} · Index {entry.index_version}</li>)}</ul>
        </details>
        <p className="tabular-nums">模型 {data.model_mode} · 最多 {data.max_model_calls} 次调用 · {data.max_tokens} Token</p>
        <p className="text-amber-900">{data.cost}</p>
      </div>
      <Checkbox checked={approval === data} onChange={(event) => setApproval(event.target.checked ? data : null)}>我已核对目标、数据版本、口径、时间及费用。</Checkbox>
      <div className="flex flex-wrap gap-2">
        <Button variant="primary" size="sm" disabled={approval !== data || review.pending || busy || blocked} onClick={onApprove}>批准执行</Button>
        {onEdit && <Button size="sm" disabled={busy || blocked} onClick={onEdit}>返回修改（先取消原任务）</Button>}
      </div>
    </>}
  </section>;
}
