"use client";

import { useState } from "react";
import { Button, Notice } from "@/components/ui/primitives";
import { useApi } from "@/lib/hooks";
import { datasetKey, type Dataset, type DatasetPage } from "@/lib/types";
import { useWorkspace } from "@/store/workspace-store";

export function DatasetPicker({ value, onChange }: { value: Dataset | null; onChange: (value: Dataset | null) => void }) {
  const [offset, setOffset] = useState(0);
  const revision = useWorkspace((state) => state.revision);
  const page = useApi<DatasetPage>(`/datasets?offset=${offset}&limit=20`, revision);
  const entries = page.data?.datasets ?? [];
  const selected = value ? datasetKey(value) : "";
  const containsSelected = entries.some((dataset) => datasetKey(dataset) === selected);
  return <div className="space-y-2">
    <label className="form-label">已授权数据快照
      <select className="field" value={selected} onChange={(event) => onChange(entries.find((dataset) => datasetKey(dataset) === event.target.value) ?? null)}>
        <option value="">{page.pending ? "正在加载授权快照…" : "请选择数据快照"}</option>
        {value && !containsSelected && <option value={selected}>{value.schema.name} · v{value.schema.version}</option>}
        {entries.map((entry) => <option value={datasetKey(entry)} key={datasetKey(entry)}>{entry.schema.name} · v{entry.schema.version}</option>)}
      </select>
    </label>
    {(offset > 0 || page.data?.next_offset != null) && <div className="flex flex-wrap items-center gap-2">
      <Button size="sm" disabled={!offset} onClick={() => setOffset(offset - 20)}>上一页</Button>
      <Button size="sm" disabled={page.data?.next_offset == null} onClick={() => setOffset(page.data?.next_offset ?? offset)}>下一页</Button>
      <span className="text-xs text-muted-foreground tabular-nums">第 {offset / 20 + 1} 页</span>
    </div>}
    {page.error && <Notice tone="error">{page.error}</Notice>}
    {page.data?.datasets.length === 0 && <p className="text-xs text-muted-foreground">尚无已授权数据快照。</p>}
  </div>;
}
