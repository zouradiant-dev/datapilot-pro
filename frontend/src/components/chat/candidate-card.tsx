"use client";

import { ListChecks } from "lucide-react";
import { useState } from "react";
import { Button, Checkbox, Notice } from "@/components/ui/primitives";
import { post } from "@/lib/api";
import { metricLabels, timeLabel } from "@/lib/format";
import { useAction } from "@/lib/hooks";
import type { DTO, Message } from "@/lib/types";

export function CandidateCard({ conversation, message, onLaunch, onChange }: {
  conversation: string; message: Message; onLaunch: (id: string) => void; onChange: () => void;
}) {
  const goal = message.goal_contract;
  const request = goal?.review.request ?? message.draft?.request;
  const [reviewedVersion, setReviewedVersion] = useState<string>();
  const { busy, run } = useAction();
  if (!request) return null;
  const path = `/conversations/${conversation}/messages/${message.message_id}`;
  const reviewed = !!goal && reviewedVersion === goal.contract_sha256;
  const current = goal?.status === "pending_confirmation";
  const pin = goal ? { expected_version: goal.version, expected_contract_sha256: goal.contract_sha256 } : {};
  return <section className="surface space-y-3 p-4">
    <h3 className="flex items-center gap-2 font-semibold"><ListChecks aria-hidden className="size-4 text-primary" /> {goal ? "文档目标合同" : "候选分析请求"}</h3>
    <ul className="space-y-2 text-xs leading-relaxed">
      {request.metrics.map((metric) => <li key={metric.goal_id} className="rounded-md bg-secondary p-2">{metricLabels[metric.metric_id]} · 指标 v{metric.metric_version}<br />{timeLabel(metric)}</li>)}
      {!request.metrics.length && <li>文档问答 · 引用授权文档</li>}
      {request.documents && <li>已选 {request.documents.corpus_ids.length} 个授权语料库</li>}
    </ul>
    {message.draft?.notes?.map((note, index) => <p key={index} className="text-xs text-muted-foreground">{note}</p>)}
    {goal && <>
      <ul className="space-y-1 text-xs">
        {goal.datasets.map((dataset) => <li key={dataset.dataset_id}>{dataset.name} · 快照 v{dataset.version}</li>)}
        {goal.sources.map((source) => <li key={source.source_id}>{source.name} · {source.required ? "必需来源" : "授权来源"}</li>)}
      </ul>
      {goal.unresolved.map((item) => <Notice key={item} tone="warning">{item}</Notice>)}
      {goal.limitations.map((item) => <p key={item} className="text-xs text-muted-foreground">{item}</p>)}
      {current && goal.can_confirm && <Checkbox checked={reviewed} onChange={(event) => setReviewedVersion(event.target.checked ? goal.contract_sha256 : undefined)}>
        我已审阅合同，确认它覆盖原始目标、明确有限范围，并解决全部前置条件。
      </Checkbox>}
    </>}
    <details className="text-xs"><summary>查看冻结内容</summary><pre className="mt-2 max-h-48 overflow-auto rounded-lg bg-secondary p-2 font-mono">{JSON.stringify(goal ?? request, null, 2)}</pre></details>
    <div className="flex flex-wrap gap-2">
      <Button variant="primary" size="sm" disabled={busy || (goal ? !current || !goal.can_confirm || !reviewed : !!request.documents)}
        onClick={() => run(async () => {
          const decision = goal ? { ...pin, reviewed_contract: true, covers_original_goal: true, prerequisites_resolved: true } : {};
          const result = await post<DTO<"Acknowledgement">>(`${path}/launch`, { confirmed: true, ...decision }, `launch-${message.message_id}`);
          onLaunch(result.run_id);
        })}>提交并等待人工审批</Button>
      {current && <Button size="sm" disabled={busy} onClick={() => run(async () => {
        await post<Message>(`${path}/goal/reject`, pin);
        onChange();
      })}>拒绝合同</Button>}
    </div>
  </section>;
}
