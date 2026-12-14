"use client";

import { FileSpreadsheet, TableProperties } from "lucide-react";
import { useState } from "react";
import { toast } from "sonner";
import { Button, Checkbox, Notice } from "@/components/ui/primitives";
import { post } from "@/lib/api";
import { errorText } from "@/lib/format";
import { useAction, useApi } from "@/lib/hooks";
import type { DTO, Upload } from "@/lib/types";
import { validateOverrides } from "@/lib/validation";
import { useWorkspace } from "@/store/workspace-store";

export function SchemaCard({ id, onPreview }: { id: string; onPreview: () => void }) {
  const revision = useWorkspace((state) => state.revision);
  const load = useApi<Upload>(`/uploads/${id}`, revision);
  if (load.error) return <Notice tone="error">{load.error}</Notice>;
  if (!load.data) return <p className="text-xs text-muted-foreground">正在加载字段画像…</p>;
  return <SchemaReview upload={load.data} onUpdated={load.refresh} onPreview={onPreview} chat />;
}

export function SchemaReview({ upload, onUpdated, onPreview, onImported, chat = false }: {
  upload: Upload; chat?: boolean; onUpdated: (value: Upload) => void; onPreview?: () => void; onImported?: (result: DTO<"ImportResult">) => void;
}) {
  const [source, setSource] = useState("{}");
  const [reviewed, setReviewed] = useState(false);
  const [name, setName] = useState("");
  const [imported, setImported] = useState<DTO<"ImportResult">>();
  const { busy, run } = useAction();
  const invalidate = useWorkspace((state) => state.invalidate);
  let errors = "";
  let overrides: DTO<"ConfirmationOverrides"> = {};
  try { overrides = validateOverrides(source, upload); } catch (error) { errors = errorText(error); }
  const count = upload.tables.reduce((sum, table) => sum + table.columns.filter((column) => column.requires_confirmation).length, 0);
  const path = `/uploads/${upload.upload_id}`;
  return <section className="surface min-w-0 space-y-3 p-4">
    <div className="flex items-start gap-3"><FileSpreadsheet aria-hidden className="mt-0.5 size-5 shrink-0 text-primary" />
      <div className="min-w-0"><h3 className="font-semibold">Schema 确认与入库</h3>
        <p className="mt-1 text-xs break-all text-muted-foreground">{upload.upload.filename} · {upload.tables.length} 张表 · {count} 列需确认</p></div>
    </div>
    {onPreview && <Button size="sm" onClick={onPreview}><TableProperties /> 在右侧查看完整画像</Button>}
    <form className="space-y-3" onSubmit={(event) => {
      event.preventDefault();
      if (!reviewed || errors) return;
      void run(async () => {
        const next = await post<Upload>(`${path}/confirm`, { proposal_sha256: upload.proposal_sha256, reviewed: true, overrides });
        setReviewed(false); setImported(undefined); onUpdated(next); invalidate(); toast.success("Schema 已确认");
      });
    }}>
      <details>
        <summary className="text-xs font-medium">字段覆盖（可选 JSON）</summary>
        <textarea className="json-editor mt-2" aria-label="Schema 字段覆盖 JSON" value={source} onChange={(event) => { setSource(event.target.value); setReviewed(false); }} spellCheck={false} />
      </details>
      {errors && <Notice tone="error">{errors}</Notice>}
      <Checkbox checked={reviewed} onChange={(event) => setReviewed(event.target.checked)}>我已审阅字段、类型与歧义，确认此 Schema。</Checkbox>
      <Button size="sm" type="submit" disabled={!reviewed || !!errors || busy}>确认 Schema</Button>
    </form>
    {upload.confirmation && <form className="space-y-3 border-t border-border pt-3" onSubmit={(event) => {
      event.preventDefault();
      if (!upload.confirmation || (!chat && !name.trim())) return;
      const confirmation = upload.confirmation.confirmation_sha256;
      void run(async () => {
        const result = await post<DTO<"ImportResult">>(`${path}/import`, { confirmation_sha256: confirmation, name: chat ? `chat-${upload.upload_id}` : name.trim() });
        setImported(result); invalidate(); onImported?.(result); toast.success("已导入授权快照，请确认业务映射与指标口径。");
      });
    }}>
      <p className="text-xs font-medium text-emerald-700">Schema 已确认</p>
      {!chat && <label className="form-label">数据集名称<input className="field" value={name} maxLength={110} placeholder="例如：合成 SaaS 样例" onChange={(event) => setName(event.target.value)} /></label>}
      <Button variant="primary" type="submit" size="sm" disabled={busy || (!chat && !name.trim())}>受限导入 PostgreSQL</Button>
      {imported && <p className="text-xs text-muted-foreground">已授权 v{imported.version} · {imported.row_count} 行{imported.reused ? " · 复用快照" : ""}</p>}
    </form>}
  </section>;
}
