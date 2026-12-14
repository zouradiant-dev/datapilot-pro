"use client";

import { Bar, BarChart, CartesianGrid, ResponsiveContainer, Tooltip, XAxis, YAxis } from "recharts";
import { metricLabels, shortId, timeLabel } from "@/lib/format";
import type { Report } from "@/lib/types";
import { Notice, Status } from "@/components/ui/primitives";
import { SafeMarkdown } from "./safe-markdown";

function chartPoints(chart: Report["charts"][number], facts: Report["facts"]) {
  if (!Array.isArray(chart.points)) return [];
  return chart.points.flatMap((item: unknown) => {
    if (!item || typeof item !== "object" || !("evidence_id" in item) || !("goal_id" in item) || !("value" in item)) return [];
    const fact = facts.find((entry) => entry.evidence_id === item.evidence_id && entry.goal_id === item.goal_id && entry.value.unit === chart.unit);
    const exact = fact?.value.value;
    if (!fact || typeof exact !== "string" || exact !== item.value) return [];
    // Recharts uses coordinates only. All rendered metric values use the original string.
    const height = Number(exact);
    return Number.isFinite(height) ? [{ label: timeLabel(fact.request), height, exact, unit: fact.value.unit }] : [];
  });
}

export function ReportTab({ report }: { report: Report }) {
  const completion = report.business_completion;
  return <div className="space-y-5">
    <Notice tone={completion.status === "blocked" ? "error" : completion.status === "completed" ? "neutral" : "warning"}>
      <div className="flex flex-wrap items-center gap-2"><strong>业务完成</strong><Status status={completion.status} />
        <span className="text-xs tabular-nums">{completion.verified_goals.length} / {completion.required_goals.length} 个必需目标已覆盖</span>
      </div>
      {completion.status !== "completed" && <ul className="mt-2 list-disc space-y-1 pl-5 text-xs">
        {report.missing_requirements.map((item, index) => <li key={index}>{String(item.message ?? item.code ?? "需要补充信息")}</li>)}
        {Object.entries(completion.missing_evidence ?? {}).map(([goal, codes]) => <li key={goal}>{goal} · {codes.join("、")}</li>)}
        {completion.unconfirmed_claims?.map((message, index) => <li key={`claim-${index}`}>{message}</li>)}
      </ul>}
    </Notice>
    {report.facts.length > 0 && <div className="grid gap-3 sm:grid-cols-2 2xl:grid-cols-3">
      {report.facts.map((fact) => <article className="surface min-w-0 space-y-2 p-4" key={fact.evidence_id}>
        <h3 className="text-xs font-medium text-muted-foreground">{metricLabels[fact.request.metric_id]}</h3>
        <p className="break-all text-xl font-semibold tracking-tight tabular-nums">{fact.value.value ?? "—"} <span className="text-xs font-medium tracking-normal text-muted-foreground">{fact.value.unit}</span></p>
        <p className="text-xs text-muted-foreground tabular-nums">{timeLabel(fact.request)}</p>
      </article>)}
    </div>}
    {report.charts.map((chart, index) => {
      const points = chartPoints(chart, report.facts);
      if (!points.length) return null;
      return <figure className="surface min-w-0 p-4" key={index}>
        <figcaption className="mb-2 font-medium">已验证指标 · {String(chart.unit)}</figcaption>
        <div className="h-50 w-full min-w-0">
          <ResponsiveContainer width="100%" height="100%" initialDimension={{ width: 400, height: 200 }}>
            <BarChart data={points} margin={{ top: 10, right: 12, left: 8, bottom: 4 }}>
              <CartesianGrid vertical={false} stroke="var(--border)" />
              <XAxis dataKey="label" axisLine={false} tickLine={false} hide />
              <YAxis axisLine={false} tickLine={false} hide />
              <Tooltip cursor={{ fill: "var(--accent)" }} content={({ active, payload }) => {
                const item = payload?.[0]?.payload as typeof points[number] | undefined;
                return active && item ? <div className="surface p-2 text-xs"><p>{item.label}</p><strong className="tabular-nums">{item.exact} {item.unit}</strong></div> : null;
              }} />
              <Bar dataKey="height" fill="var(--primary)" radius={[5, 5, 0, 0]} maxBarSize={64} isAnimationActive={false} />
            </BarChart>
          </ResponsiveContainer>
        </div>
        <ul className="flex flex-wrap gap-x-4 gap-y-1 border-t border-border pt-2 text-xs text-muted-foreground tabular-nums">{points.map((point, position) => <li key={position}>{point.label}</li>)}</ul>
        <p className="mt-2 text-xs text-muted-foreground">柱图按已核验的数值绘制。并列时间窗口不代表已计算同比或环比。</p>
      </figure>;
    })}
    {report.markdown && <article className="surface p-4 sm:p-5"><SafeMarkdown>{report.markdown}</SafeMarkdown></article>}
    {report.citations.some((entry) => !!entry.quotation) && <section className="surface space-y-3 p-4 sm:p-5">
      <h3 className="font-semibold">授权原文引述</h3>
      {report.citations.filter((entry) => !!entry.quotation).map(({ quotation, citation, artifact_id }) =>
        <figure key={`${artifact_id}-${citation.chunk_id}`} className="rounded-lg border border-border bg-secondary/50 p-3">
          <blockquote className="break-words whitespace-pre-wrap">{quotation}</blockquote>
          <figcaption className="mt-2 text-xs break-all text-muted-foreground tabular-nums">行 {citation.line_start}–{citation.line_end} · Chunk <code title={citation.chunk_id}>{shortId(citation.chunk_id)}</code></figcaption>
        </figure>)}
    </section>}
  </div>;
}
