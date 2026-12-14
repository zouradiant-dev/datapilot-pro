import type { DTO } from "@/lib/types";

export function TraceTab({ trace }: { trace: DTO<"TraceView"> }) {
  return <section className="surface min-w-0 space-y-4 p-4 sm:p-5">
    <div className="flex flex-wrap items-center gap-3"><h3 className="font-semibold">脱敏执行 Trace</h3>
      <span className="rounded-full bg-accent px-2 py-1 text-xs text-accent-foreground">用量来源 · {trace.usage_source}</span>
      <span className="text-xs text-muted-foreground tabular-nums">{trace.calls.length} 条观测</span>
    </div>
    <p className="text-xs text-muted-foreground">远程遥测关闭。Journal 重放记录与供应商缓存分别统计。</p>
    {trace.calls.length ? <div className="table-wrap"><table className="data-table">
      <thead><tr>{["节点 / 调用", "状态", "延迟 (ms)", "输入 Token", "输出 Token", "缓存读取 Token"].map((head) => <th key={head}>{head}</th>)}</tr></thead>
      <tbody>{trace.calls.map((call, index) => <tr key={`${call.call_attempt_id ?? call.task_id ?? "entry"}-${index}`}>
        <td className="min-w-32 break-all font-mono">{call.task_id ?? "—"}{(call.model_call || call.tool_call_id) && <><br />{call.model_call || call.tool_call_id}</>}</td>
        <td className="break-all">{call.status ?? call.error_category ?? "—"}</td><td>{call.latency_ms ?? "—"}</td>
        <td>{call.input_tokens ?? "—"}</td><td>{call.output_tokens ?? "—"}</td><td>{call.cache_read_tokens ?? "—"}</td>
      </tr>)}</tbody>
    </table></div> : <p className="text-sm text-muted-foreground">尚无已记录的调用观测。</p>}
  </section>;
}
