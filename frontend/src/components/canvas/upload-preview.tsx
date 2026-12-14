"use client";

import { useState } from "react";
import { Columns3 } from "lucide-react";
import { Checkbox, Notice } from "@/components/ui/primitives";
import type { Upload } from "@/lib/types";

export function UploadPreview({ upload }: { upload: Upload }) {
  const [tableId, setTableId] = useState("");
  const [confirmOnly, setConfirmOnly] = useState(false);
  const table = upload.tables.find((item) => item.table_id === tableId) ?? upload.tables[0];
  if (!table) return <Notice>此文件没有可展示的字段画像。</Notice>;
  const columns = table.columns.filter((column) => !confirmOnly || column.requires_confirmation);
  return <section className="surface min-w-0 space-y-4 p-4 sm:p-5">
    <div className="flex items-start gap-3">
      <span className="grid size-9 shrink-0 place-items-center rounded-lg bg-accent text-primary"><Columns3 aria-hidden className="size-4" /></span>
      <div className="min-w-0 flex-1"><h2 className="font-semibold">Schema 字段画像</h2>
        <p className="mt-1 text-xs break-all text-muted-foreground">{upload.upload.filename} · 已隐藏原始业务行</p></div>
    </div>
    <div className="flex flex-wrap items-center gap-x-4 gap-y-2">
      <label className="flex min-w-0 items-center gap-2 text-xs font-medium">数据表
        <select className="field max-w-[14rem]" value={table.table_id} onChange={(event) => setTableId(event.target.value)}>
          {upload.tables.map((item) => <option key={item.table_id} value={item.table_id}>{item.source_name}</option>)}
        </select>
      </label>
      <Checkbox checked={confirmOnly} onChange={(event) => setConfirmOnly(event.target.checked)}>仅需确认列</Checkbox>
      <span className="text-xs tabular-nums text-muted-foreground">{table.row_count} 行 · {table.columns.length} 列 · {table.duplicate_rows} 重复行</span>
    </div>
    <div className="table-wrap">
      <table className="data-table"><thead><tr>{["原始字段", "规范名", "类型建议", "空值", "不同值", "重复", "精度 / 小数位", "需确认", "问题"].map((header) => <th key={header}>{header}</th>)}</tr></thead>
        <tbody>{columns.map((column) => <tr key={column.column.normalized_name}>
          <td className="max-w-40 break-all">{column.column.original_name ?? "—"}</td>
          <td className="font-mono">{column.column.normalized_name}</td><td>{column.suggested_type}</td><td>{column.null_count}</td>
          <td>{column.distinct_count}</td><td>{column.duplicate_count}</td><td>{column.precision ?? "—"} / {column.scale ?? "—"}</td>
          <td>{column.requires_confirmation ? <span className="whitespace-nowrap rounded-full bg-amber-50 px-2 py-1 text-amber-800">需确认</span> : "—"}</td>
          <td className="min-w-36">{column.issues.map((issue, index) => <p key={`${issue.code}-${index}`}>{issue.code} · {issue.message}</p>)}</td>
        </tr>)}</tbody>
      </table>
      {!columns.length && <p className="px-3 py-3 text-sm text-muted-foreground">没有符合筛选条件的列。</p>}
    </div>
    {table.issues.length > 0 && <details className="text-sm"><summary>表级问题（{table.issues.length}）</summary>
      <ul className="mt-2 list-disc space-y-1 pl-5 text-xs">{table.issues.map((issue, index) => <li key={`${issue.code}-${index}`}>{issue.code} · {issue.message}</li>)}</ul>
    </details>}
    {upload.candidate_relations.length > 0 && <details className="text-sm"><summary>候选关联（{upload.candidate_relations.length}）</summary>
      <ul className="mt-2 space-y-2 text-xs">{upload.candidate_relations.map((relation) => <li key={relation.relation_id} className="break-all">
        <code>{relation.relation_id}</code> · {relation.child_table}.{relation.child_column} → {relation.parent_table}.{relation.parent_column}</li>)}</ul>
    </details>}
  </section>;
}
