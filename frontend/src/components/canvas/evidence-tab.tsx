"use client";

import { Check, Copy, ShieldCheck } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";
import { Button, Notice } from "@/components/ui/primitives";
import { get } from "@/lib/api";
import { metricLabels, timeLabel } from "@/lib/format";
import { useAction } from "@/lib/hooks";
import type { Fact, Report } from "@/lib/types";

const hashes = [
  ["source_sha256", "源快照"], ["semantic_sha256", "语义映射"], ["metric_sha256", "指标定义"],
  ["query_sha256", "查询"], ["result_sha256", "结果"], ["evidence_sha256", "Evidence"], ["verification_sha256", "Verification"],
] as const;

function FactCard({ run, fact }: { run: string; fact: Fact }) {
  const [verified, setVerified] = useState(false);
  const { busy, run: action } = useAction();
  return <article className="surface min-w-0 space-y-3 p-4 sm:p-5">
    <div className="flex flex-wrap items-center justify-between gap-2">
      <div className="min-w-0"><h3 className="font-semibold">{metricLabels[fact.request.metric_id]}</h3>
        <p className="mt-1 text-xs text-muted-foreground tabular-nums">{timeLabel(fact.request)} · 快照 v{fact.request.dataset_version} · 语义 v{fact.request.semantic_version} · 指标 v{fact.request.metric_version}</p></div>
      <Button size="sm" disabled={busy} onClick={() => action(async () => {
        setVerified(false);
        const replay = await get<Fact>(`/tasks/${run}/evidence/${fact.evidence_id}`);
        if (replay.evidence_id !== fact.evidence_id || replay.verification_id !== fact.verification_id || hashes.some(([key]) => replay[key] !== fact[key])) {
          throw new Error("证据引用已变化，请刷新原任务后重新核对。");
        }
        setVerified(true);
      })}>{verified ? <Check /> : <ShieldCheck />}{verified ? "已核对原引用" : "单条核验"}</Button>
    </div>
    <dl className="grid gap-2 text-xs sm:grid-cols-2">
      <div><dt className="text-muted-foreground">验证 ID</dt><dd className="break-all font-mono">{fact.verification_id}</dd></div>
      <div><dt className="text-muted-foreground">Evidence ID</dt><dd className="break-all font-mono">{fact.evidence_id}</dd></div>
      <div><dt className="text-muted-foreground">口径与单位</dt><dd>{fact.request.intent === "explain_cause" ? "因果提问中的指标值" : "指标度量"} · {fact.value.unit}</dd></div>
      <div><dt className="text-muted-foreground">核验时间</dt><dd className="break-all font-mono tabular-nums">{fact.verified_at}</dd></div>
    </dl>
    <div className="text-xs"><h4 className="mb-1 font-medium">过滤条件</h4><dl className="space-y-1">
      {Object.entries(fact.filters).map(([key, value]) => <div className="flex flex-wrap gap-2 break-all" key={key}><dt className="text-muted-foreground">{key}</dt><dd>{Array.isArray(value) ? value.join("、") : value ?? "—"}</dd></div>)}
      {!Object.keys(fact.filters).length && <div className="text-muted-foreground">无额外过滤条件</div>}
    </dl></div>
    <div className="grid gap-2 sm:grid-cols-2">{hashes.map(([key, label]) => <div key={key} className="flex min-w-0 items-center gap-1 rounded-lg border border-border bg-secondary/50 pl-2">
      <div className="min-w-0 flex-1 py-1.5"><p className="text-xs font-medium">{label} SHA256</p><code className="block truncate text-[11px] text-muted-foreground tabular-nums" title={fact[key]}>{fact[key]}</code></div>
      <Button variant="ghost" size="icon" aria-label={`复制${label} SHA256`} onClick={() => action(async () => { await navigator.clipboard.writeText(fact[key]); toast.success(`已复制${label}指纹`); })}><Copy /></Button>
    </div>)}</div>
  </article>;
}

export function EvidenceTab({ report }: { report: Report }) {
  return <div className="space-y-4">
    {!report.facts.length && <Notice>当前报告没有可发布的 P3 数值证据。</Notice>}
    {report.facts.map((fact) => <FactCard key={fact.evidence_id} run={report.run_id} fact={fact} />)}
    <div className="surface space-y-3 p-4">
      <h3 className="font-semibold">文档引用位置</h3>
      {report.citations.length ? <div className="table-wrap"><table className="data-table">
        <thead><tr>{["Corpus", "文档与索引", "Chunk", "行号", "源 SHA256"].map((head) => <th key={head}>{head}</th>)}</tr></thead>
        <tbody>{report.citations.map(({ artifact_id, citation }) => <tr key={`${artifact_id}-${citation.chunk_id}`}>
          <td className="font-mono break-all">{citation.corpus_id}</td>
          <td className="min-w-40 font-mono break-all">{citation.document_id}<br />{citation.index_version}</td>
          <td className="min-w-32 font-mono break-all">{citation.chunk_id}</td><td className="whitespace-nowrap">{citation.line_start}–{citation.line_end}</td>
          <td className="min-w-32 font-mono break-all">{citation.source_sha256}</td>
        </tr>)}</tbody>
      </table></div> : <p className="text-sm text-muted-foreground">没有授权的文档引用。</p>}
    </div>
  </div>;
}
