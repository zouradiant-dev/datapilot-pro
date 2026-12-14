"use client";

import { ChartNoAxesCombined, Fingerprint, Gauge, PanelRight } from "lucide-react";
import { useState } from "react";
import { Notice, Tab, TabsBar, TabsPanel, TabsRoot } from "@/components/ui/primitives";
import { TaskStatuses } from "@/components/chat/run-card";
import { shortId } from "@/lib/format";
import { useApi } from "@/lib/hooks";
import type { DTO, Report, Task, Upload } from "@/lib/types";
import { EvidenceTab } from "./evidence-tab";
import { ReportTab } from "./report-tab";
import { TraceTab } from "./trace-tab";
import { UploadPreview } from "./upload-preview";

export function ResultCanvas({ runId, runIds, onRun, uploadId, revision, override }: {
  runId?: string | null; runIds: string[]; onRun: (id: string) => void; uploadId?: string | null; revision: number; override?: Task;
}) {
  const [tab, setTab] = useState("report");
  const state = useApi<Task>(runId && !override ? `/tasks/${runId}` : null, revision);
  const task = override ?? state.data;
  const report = useApi<Report>(runId && task?.report_available && tab !== "trace" ? `/tasks/${runId}/report` : null, revision);
  const trace = useApi<DTO<"TraceView">>(runId && tab === "trace" ? `/tasks/${runId}/trace` : null, revision);
  const upload = useApi<Upload>(!runId && uploadId ? `/uploads/${uploadId}` : null, revision);
  return <TabsRoot value={tab} onValueChange={setTab} className="min-w-0">
    <div className="sticky top-0 z-10 flex flex-wrap items-center justify-between gap-2 border-b border-border bg-white/85 px-4 py-3 backdrop-blur-md sm:px-5">
      <div className="flex min-w-0 items-center gap-2 text-sm font-semibold"><PanelRight aria-hidden className="size-4 shrink-0 text-primary" /> 分析画布</div>
      {runIds.length > 0 && <label className="flex min-w-0 items-center gap-2 text-xs text-muted-foreground">Run
        <select className="field max-w-37 px-2 py-1 font-mono text-xs" value={runId ?? ""} onChange={(event) => onRun(event.target.value)}>
          {!runId && <option value="" disabled>选择任务</option>}
          {runIds.map((id) => <option key={id} value={id}>{shortId(id)}</option>)}
        </select>
      </label>}
      {runId && <TabsBar aria-label="分析结果" className="w-full sm:w-auto">
        <Tab value="report"><ChartNoAxesCombined /> 可信报告</Tab><Tab value="evidence"><Fingerprint /> 证据溯源</Tab><Tab value="trace"><Gauge /> 执行 Trace</Tab>
      </TabsBar>}
    </div>
    <div className="min-w-0 space-y-4 p-4 sm:p-5">
      {!runId && (upload.data ? <UploadPreview key={upload.data.upload_id} upload={upload.data} /> : upload.error ? <Notice tone="error">{upload.error}</Notice> :
        <div className="surface flex min-h-56 flex-col items-center justify-center gap-3 p-5 text-center"><PanelRight aria-hidden className="size-7 text-primary/70" />
          <h2 className="font-semibold">{upload.pending ? "正在读取 Schema" : "等待分析结果"}</h2>
          <p className="max-w-xs text-sm text-muted-foreground">上传文件后可查看字段画像。提交审批后，在这里查看经核验的报告与证据。</p>
        </div>)}
      {runId && <>
        {state.error && <Notice tone="error">{state.error}</Notice>}
        {task && <div className="surface p-4"><TaskStatuses task={task} /></div>}
        {(["report", "evidence"] as const).map((name) => <TabsPanel value={name} key={name}>
          {report.error ? <Notice tone="error">{report.error}</Notice> : report.data ? name === "report" ? <ReportTab report={report.data} /> : <EvidenceTab report={report.data} /> :
            !state.error && <Notice>{state.pending || report.pending ? "正在核对报告…" : "当前任务尚无可发布的已核验报告。"}
              {task?.business_completion && Object.entries(task.business_completion.missing_evidence ?? {}).map(([goal, codes]) => <p className="mt-1 text-xs break-words" key={goal}>{goal} · {codes.join("、")}</p>)}
            </Notice>}
        </TabsPanel>)}
        <TabsPanel value="trace">{trace.error ? <Notice tone="error">{trace.error}</Notice> : trace.data ? <TraceTab trace={trace.data} /> : <Notice>正在读取脱敏 Trace…</Notice>}</TabsPanel>
      </>}
    </div>
  </TabsRoot>;
}
