"use client";

import * as Dialog from "@radix-ui/react-dialog";
import { ArrowUp, Database, FileText, FileUp, Plus, X } from "lucide-react";
import { useRef, useState } from "react";
import { DatasetPicker } from "@/components/data/dataset-picker";
import { Documents } from "@/components/data/documents";
import { Button, cn } from "@/components/ui/primitives";
import { fileBody, post } from "@/lib/api";
import { validQuestion } from "@/lib/format";
import { useAction } from "@/lib/hooks";
import type { Dataset, Upload } from "@/lib/types";

interface ComposerProps {
  text: string;
  setText: (text: string) => void;
  onSend: (text: string) => Promise<void>;
  onUpload: (upload: Upload) => Promise<void>;
  disabled?: boolean;
  compact?: boolean;
}

export function Composer({ text, setText, onSend, onUpload, disabled, compact }: ComposerProps) {
  const [documentOpen, setDocumentOpen] = useState(false);
  const [dataset, setDataset] = useState<Dataset | null>(null);
  const menu = useRef<HTMLDetailsElement>(null);
  const file = useRef<HTMLInputElement>(null);
  const { busy, run } = useAction();
  const ready = !disabled && !busy;
  const canSend = ready && validQuestion(text, 2000);
  const send = () => {
    if (!canSend) return;
    void run(async () => { await onSend(text); setText(""); });
  };
  const closeMenu = () => { if (menu.current) menu.current.open = false; };
  function attach(input?: File) {
    closeMenu();
    void run(async () => {
      const upload = input ? await post<Upload>("/uploads", fileBody(input, "snapshot")) : await post<Upload>("/samples", {});
      await onUpload(upload);
    });
  }
  return <>
    <form className={cn("surface relative rounded-2xl bg-white", !compact && "shadow-[0_8px_28px_rgba(30,64,115,0.07)]")} onSubmit={(event) => { event.preventDefault(); send(); }}>
      <textarea name="question" aria-label="经营分析问题" value={text} maxLength={4000} rows={compact ? 2 : 3}
        className={cn("block w-full resize-y rounded-t-2xl px-4 py-3 leading-relaxed placeholder:text-slate-500 focus-visible:outline-offset-[-2px]", compact ? "text-sm" : "px-5 pt-5 text-base")}
        placeholder={compact ? "继续提问或补充分析目标…" : "输入经营问题，例如：分析 2025 年 10 月已支付账单收入"}
        onChange={(event) => setText(Array.from(event.target.value.replaceAll("\0", "")).slice(0, 2000).join(""))}
        onKeyDown={(event) => { if ((event.ctrlKey || event.metaKey) && event.key === "Enter" && !event.nativeEvent.isComposing) { event.preventDefault(); send(); } }} />
      <div className="flex items-center justify-between gap-2 px-3 pb-3 sm:px-4">
        <div className="flex items-center gap-2">
          <input ref={file} type="file" hidden accept=".csv,.xlsx" onChange={(event) => {
            const input = event.currentTarget.files?.[0]; event.currentTarget.value = ""; if (input && ready) attach(input);
          }} />
          <details className="relative" ref={menu}>
            <summary className={cn("grid size-8 list-none place-items-center rounded-lg border border-border text-slate-600 hover:bg-secondary [&::-webkit-details-marker]:hidden", !ready && "pointer-events-none opacity-50")}
              aria-label="添加文件或样例" onClick={(event) => { if (!ready) event.preventDefault(); }}><Plus aria-hidden className="size-4" /></summary>
            <div className="absolute bottom-10 left-0 z-10 grid w-54 gap-1 rounded-lg border border-border bg-popover p-1.5 shadow-lg">
              <Button variant="ghost" className="justify-start" disabled={!ready} onClick={() => { closeMenu(); file.current?.click(); }}><FileUp /> 上传 CSV / XLSX</Button>
              <Button variant="ghost" className="justify-start" disabled={!ready} onClick={() => attach()}><Database /> 加载合成 SaaS 样例</Button>
              <Button variant="ghost" className="justify-start" disabled={!ready} onClick={() => { closeMenu(); setDocumentOpen(true); }}><FileText /> 上传授权 TXT / MD</Button>
            </div>
          </details>
          {!compact && <span className="text-xs text-muted-foreground">数据文件、合成样例或授权文档</span>}
        </div>
        <div className="flex items-center gap-2.5">
          <span className="text-xs text-muted-foreground tabular-nums">{Array.from(text).length}/2000</span>
          <Button variant="primary" size="icon" type="submit" aria-label="发送问题" title="发送（Ctrl+Enter）" disabled={!canSend}><ArrowUp /></Button>
        </div>
      </div>
    </form>
    <Dialog.Root open={documentOpen} onOpenChange={setDocumentOpen}>
      <Dialog.Portal>
        <Dialog.Overlay className="fixed inset-0 z-40 bg-slate-950/25" />
        <Dialog.Content className="surface fixed top-1/2 left-1/2 z-50 max-h-[85dvh] w-[min(92vw,32rem)] -translate-x-1/2 -translate-y-1/2 space-y-4 overflow-auto p-5 sm:p-6">
          <div className="flex items-center justify-between gap-2">
            <Dialog.Title className="text-lg font-semibold">上传授权文档</Dialog.Title>
            <Dialog.Close asChild><Button variant="ghost" size="icon" aria-label="关闭"><X /></Button></Dialog.Close>
          </div>
          <Dialog.Description className="text-sm text-muted-foreground">选择一个已授权的数据快照。文档使用本地 Embedding，并关联到该版本。</Dialog.Description>
          <DatasetPicker value={dataset} onChange={setDataset} />
          {dataset && <Documents key={`${dataset.schema.dataset_id}:${dataset.schema.version}`} dataset={dataset} />}
        </Dialog.Content>
      </Dialog.Portal>
    </Dialog.Root>
  </>;
}
