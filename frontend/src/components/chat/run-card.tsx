"use client";

import { ArrowUpRight, Workflow } from "lucide-react";
import { useRef } from "react";
import { Button, Notice, Status } from "@/components/ui/primitives";
import { post } from "@/lib/api";
import { shortId } from "@/lib/format";
import { useAction, useApi } from "@/lib/hooks";
import type { DTO, Task } from "@/lib/types";
import { ReviewCard } from "./review-card";

const workers = { sql: "指标查询", rag: "文档检索", analysis: "确定性分析", report: "证据验证与报告" };

export function TaskStatuses({ task }: { task: Task }) {
  return <dl className="flex flex-wrap gap-x-4 gap-y-2">
    <div className="space-y-1"><dt className="text-[11px] text-muted-foreground">任务 / 审批</dt><dd><Status status={task.status} /></dd></div>
    <div className="space-y-1"><dt className="text-[11px] text-muted-foreground">Runtime 执行</dt><dd><Status status={task.execution_status} empty="尚未执行" /></dd></div>
    <div className="space-y-1"><dt className="text-[11px] text-muted-foreground">业务完成</dt><dd><Status status={task.business_completion?.status} /></dd></div>
  </dl>;
}

export function reconciliationRequired(task: Task) {
  return task.error?.manual_action_required === true || task.error?.code === "RECOVERY_UNCERTAIN";
}

export function RunCard({ id, revision, override, onChange, onFocus, onEdit }: {
  id: string; revision: number; override?: Task; onChange: () => void; onFocus?: () => void; onEdit?: (question: string) => void;
}) {
  const state = useApi<Task>(override ? null : `/tasks/${id}`, revision);
  const task = override ?? state.data;
  const { busy, run } = useAction();
  const resumeKey = useRef<string | null>(null);
  if (state.error && !override) return <Notice tone="error">{state.error}</Notice>;
  if (!task) return <p className="text-xs text-muted-foreground">正在读取任务 {shortId(id)}…</p>;
  const manual = reconciliationRequired(task);
  const cancel = (edit?: boolean) => run(async () => {
    await post<DTO<"Acknowledgement">>(`/tasks/${id}/cancel`, {}, `cancel-${id}`);
    onChange();
    if (edit) onEdit?.(task.question);
  });
  const canCancel = ["pending", "running", "paused", "awaiting_review"].includes(task.status);
  return <section className="surface min-w-0 space-y-3 p-4">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <h3 className="flex items-center gap-2 font-semibold"><Workflow aria-hidden className="size-4 text-primary" /> Run <code className="font-mono text-xs">{shortId(id)}</code></h3>
      {onFocus && <Button variant="ghost" size="sm" onClick={onFocus}>查看结果 <ArrowUpRight /></Button>}
    </div>
    <TaskStatuses task={task} />
    {task.error && <Notice tone="error">{task.error.code} · {task.error.message}</Notice>}
    {manual && <Notice tone="error"><strong>需人工对账</strong>。请核查已发出的调用与原 Run 账本，保留原有预算与记录。自动刷新及发送恢复命令已停止。</Notice>}
    {task.status === "awaiting_review" && <ReviewCard id={id} revision={revision} busy={busy} blocked={manual || state.pending}
      onApprove={() => run(async () => { await post(`/tasks/${id}/approve`, { confirmed: true }, `approve-${id}`); onChange(); })}
      onEdit={onEdit ? () => cancel(true) : undefined} />}
    {!!task.tasks?.length && <ol aria-label="工作流节点" className="ml-2 space-y-3 border-l border-border pl-4">
      {task.tasks.map((node) => <li className="relative flex flex-wrap items-center justify-between gap-2 text-xs" key={`${node.plan_version}-${node.task_id}`}>
        <span aria-hidden className="absolute -left-[21px] size-2.5 rounded-full border-2 border-white bg-primary/75" />
        <span className="break-all">{workers[node.worker]} <span className="font-mono text-muted-foreground">{node.task_id} · v{node.plan_version}</span></span>
        <Status status={node.status} />
      </li>)}
    </ol>}
    {(canCancel || (!manual && ["paused", "failed"].includes(task.status))) && <div className="flex flex-wrap gap-2">
      {canCancel && (!onEdit || task.status !== "awaiting_review") && <Button size="sm" variant="danger" disabled={busy || state.pending} onClick={() => cancel()}>取消任务</Button>}
      {!manual && ["paused", "failed"].includes(task.status) && <Button size="sm" disabled={busy || state.pending} onClick={() => run(async () => {
        resumeKey.current ??= `resume-${crypto.randomUUID()}`;
        await post(`/tasks/${id}/resume`, {}, resumeKey.current);
        resumeKey.current = null;
        onChange();
      })}>请求安全恢复</Button>}
    </div>}
  </section>;
}
