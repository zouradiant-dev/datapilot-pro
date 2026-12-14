"use client";

import { useState } from "react";
import { toast } from "sonner";
import { Button, Checkbox, Notice } from "@/components/ui/primitives";
import { fileBody, post } from "@/lib/api";
import { shortId } from "@/lib/format";
import { useAction, useApi } from "@/lib/hooks";
import { datasetPath, type Corpus, type Dataset, type DTO } from "@/lib/types";
import { useWorkspace } from "@/store/workspace-store";

export function scopedCorpora(dataset: Dataset | null, corpora: Corpus[] | undefined) {
  return corpora?.filter((corpus) => corpus.dataset_id === dataset?.schema.dataset_id && corpus.dataset_version === dataset.schema.version) ?? [];
}

export function Documents({ dataset, onDone }: { dataset: Dataset; onDone?: () => void }) {
  const [file, setFile] = useState<File | null>(null);
  const [reviewed, setReviewed] = useState(false);
  const [formVersion, setFormVersion] = useState(0);
  const { busy, run } = useAction();
  const revision = useWorkspace((state) => state.revision);
  const invalidate = useWorkspace((state) => state.invalidate);
  const corpora = useApi<DTO<"CorporaView">>("/corpora", revision);
  const entries = scopedCorpora(dataset, corpora.data?.corpora);
  return <div className="space-y-4">
    <form className="space-y-3" key={formVersion} onSubmit={(event) => {
      event.preventDefault();
      if (!file || !reviewed) return;
      void run(async () => {
        const result = await post<DTO<"DocumentIngested">>(`${datasetPath(dataset)}/documents`, fileBody(file, "document"));
        toast.success(`文档已授权 · Corpus ${shortId(result.corpus_id)}`);
        setFile(null); setReviewed(false); setFormVersion((value) => value + 1); invalidate(); onDone?.();
      });
    }}>
      <label className="form-label">TXT / Markdown（最多 256 KiB）
        <input className="field w-full" type="file" accept=".txt,.md" onChange={(event) => setFile(event.target.files?.[0] ?? null)} />
      </label>
      <Checkbox checked={reviewed} onChange={(event) => setReviewed(event.target.checked)}>我授权此文档用于本快照的本地 Embedding 和只读检索。</Checkbox>
      <Button variant="primary" type="submit" disabled={!file || !reviewed || busy}>摄取授权文档</Button>
    </form>
    <div className="border-t border-border pt-3">
      <h3 className="mb-2 text-sm font-medium">当前快照的语料库</h3>
      {corpora.error && <Notice tone="error">{corpora.error}</Notice>}
      {corpora.data && !entries.length && <p className="text-sm text-muted-foreground">暂无授权文档。</p>}
      <ul className="space-y-1 text-xs">
        {entries.map((entry) => <li key={entry.corpus_id} className="break-all rounded-md bg-secondary p-2 font-mono tabular-nums">{entry.corpus_id} · Index {shortId(entry.index_version)}</li>)}
      </ul>
    </div>
  </div>;
}
