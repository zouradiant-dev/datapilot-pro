"use client";

import { Clock3, RefreshCw } from "lucide-react";
import { useState } from "react";
import { RunCard } from "@/components/chat/run-card";
import { Button, cn, Notice, PageTitle } from "@/components/ui/primitives";
import { shortId } from "@/lib/format";
import { useApi } from "@/lib/hooks";
import type { DTO } from "@/lib/types";
import { useWorkspace } from "@/store/workspace-store";
import { ResultCanvas } from "./result-canvas";

export function TaskHistory({ initial }: { initial: string }) {
  const [id, setId] = useState(initial);
  const revision = useWorkspace((state) => state.revision);
  const invalidate = useWorkspace((state) => state.invalidate);
  const list = useApi<DTO<"TaskIDs">>("/tasks", revision);
  const runs = list.data?.run_ids ?? [];
  const runId = runs.includes(id) ? id : runs[0];
  return <div className="page-content">
    <div className="flex flex-wrap items-start justify-between gap-2">
      <PageTitle title="历史任务" description="最近 30 个仍在宿主保留期内的已授权任务。" />
      <Button size="sm" onClick={invalidate}><RefreshCw /> 刷新</Button>
    </div>
    {list.error && <Notice tone="error">{list.error}</Notice>}
    {list.data && runs.length === 0 && <Notice>暂无可查看的历史任务。</Notice>}
    {initial && list.data && !runs.includes(initial) && <Notice tone="warning">请求的 Run 不在最近 30 条已授权任务中。</Notice>}
    <div className="mt-4 grid min-w-0 items-start gap-4 lg:grid-cols-[minmax(15rem,19rem)_minmax(0,1fr)]">
      <div className="min-w-0 space-y-3">
        <div className="surface space-y-1 p-2" aria-label="最近任务">
          <h2 className="px-2 py-1 text-xs font-semibold text-muted-foreground">最近的 Run</h2>
          <div className="max-h-52 space-y-1 overflow-y-auto">
            {runs.map((run) => <Button key={run} variant="ghost" className={cn("w-full justify-start", run === runId && "bg-accent text-accent-foreground")}
              aria-pressed={run === runId} title={run} onClick={() => setId(run)}><Clock3 /> <code>{shortId(run)}</code></Button>)}
          </div>
        </div>
        {runId && <RunCard key={runId} id={runId} revision={revision} onChange={invalidate} />}
      </div>
      <section className="surface min-w-0 overflow-hidden"><ResultCanvas runId={runId} runIds={runs} onRun={setId} revision={revision} /></section>
    </div>
  </div>;
}
