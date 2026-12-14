"use client";

import { Database, UploadCloud } from "lucide-react";
import { useRef, useState } from "react";
import { UploadPreview } from "@/components/canvas/upload-preview";
import { SchemaReview } from "@/components/chat/schema-card";
import { Button, cn } from "@/components/ui/primitives";
import { fileBody, post } from "@/lib/api";
import { useAction } from "@/lib/hooks";
import type { DTO, Upload } from "@/lib/types";

export function UploadPanel({ onImported, onPolicy }: { onImported: (result: DTO<"ImportResult">) => void; onPolicy?: () => void }) {
  const [upload, setUpload] = useState<Upload>();
  const [imported, setImported] = useState(false);
  const [dragging, setDragging] = useState(false);
  const input = useRef<HTMLInputElement>(null);
  const { busy, run } = useAction();
  function load(file?: File) {
    void run(async () => {
      setUpload(file ? await post<Upload>("/uploads", fileBody(file, "snapshot")) : await post<Upload>("/samples", {}));
      setImported(false);
    });
  }
  return <div className="space-y-4">
    <div className={cn("surface flex flex-wrap items-center gap-4 border-dashed p-5", dragging && "border-primary bg-accent")}
      onDragOver={(event) => { event.preventDefault(); setDragging(true); }} onDragLeave={() => setDragging(false)}
      onDrop={(event) => { event.preventDefault(); setDragging(false); const file = event.dataTransfer.files[0]; if (file && !busy) load(file); }}>
      <UploadCloud aria-hidden className="size-6 shrink-0 text-primary" />
      <div className="min-w-0 flex-1"><h2 className="font-semibold">上传或拖放业务文件</h2><p className="mt-1 text-xs text-muted-foreground">CSV / XLSX · 最大 10 MiB · 先解析，审核后入库</p></div>
      <input ref={input} type="file" hidden accept=".csv,.xlsx" onChange={(event) => {
        const file = event.currentTarget.files?.[0]; event.currentTarget.value = ""; if (file) load(file);
      }} />
      <Button disabled={busy} onClick={() => input.current?.click()}>选择文件</Button>
      <Button variant="primary" disabled={busy} onClick={() => load()}><Database /> 加载合成样例</Button>
    </div>
    {upload && <>
      <UploadPreview key={`preview-${upload.upload_id}`} upload={upload} />
      <SchemaReview key={`review-${upload.upload_id}`} upload={upload} onUpdated={setUpload} onImported={(result) => { setImported(true); onImported(result); }} />
      {imported && onPolicy && <Button variant="primary" onClick={onPolicy}>配置语义与指标</Button>}
    </>}
  </div>;
}
