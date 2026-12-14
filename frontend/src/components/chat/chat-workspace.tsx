"use client";

import { MessageCircle, PanelRight, RefreshCw } from "lucide-react";
import { useEffect, useRef, useState } from "react";
import { ResultCanvas } from "@/components/canvas/result-canvas";
import { Button, Checkbox, cn, Notice } from "@/components/ui/primitives";
import { get } from "@/lib/api";
import { errorText, shortId } from "@/lib/format";
import { useAction, useApi } from "@/lib/hooks";
import type { DTO, Message, Task } from "@/lib/types";
import { useIntent } from "@/lib/use-intent";
import { useWorkspace } from "@/store/workspace-store";
import { Composer } from "./composer";
import { PendingMessage, sendMessage } from "./message-intent";
import { MessageList } from "./message-list";
import { reconciliationRequired } from "./run-card";

type MessagePage = DTO<"MessagesView">;

export function ChatWorkspace({ id }: { id: string }) {
  const [text, setText] = useState("");
  const [mobile, setMobile] = useState<"messages" | "canvas">("messages");
  const [older, setOlder] = useState<MessagePage[]>([]);
  const [actionRevision, setActionRevision] = useState(0);
  const [edited, setEdited] = useState(false);
  const [poll, setPoll] = useState<Task>();
  const [pollNote, setPollNote] = useState("");
  const feed = useRef<HTMLDivElement>(null);
  const workspace = useWorkspace();
  const revision = workspace.revision + actionRevision;
  const pending = useIntent("message_intent");
  const page = useApi<MessagePage>(`/conversations/${id}/messages?before=201`, revision);
  const { busy, run } = useAction();
  const messages = page.error ? [] : [...older].reverse().flatMap((entry) => entry.messages).concat(page.data?.messages ?? []);
  const distinct = [...new Map(messages.map((message) => [message.message_id, message])).values()];
  const visible = distinct.filter((message) => !message.unavailable);
  const runs = Array.from(new Set(visible.flatMap((message) => message.run_id ? [message.run_id] : []))).reverse();
  const uploads = visible.flatMap((message) => message.upload_id ? [message.upload_id] : []);
  const explicitUpload = workspace.activeUpload && uploads.includes(workspace.activeUpload) ? workspace.activeUpload : null;
  const runId = explicitUpload ? null : workspace.reportRun && runs.includes(workspace.reportRun) ? workspace.reportRun : runs[0];
  const uploadId = explicitUpload ?? uploads.at(-1);
  const pollState = poll?.run_id === runId ? poll : undefined;
  const focusedTask = useApi<Task>(runId ? `/tasks/${runId}` : null, revision);
  const current = pollState ?? focusedTask.data;
  const canAutoRefresh = !!current && !reconciliationRequired(current) && ["pending", "running"].includes(current.status);
  const nextBefore = older.length ? older.at(-1)?.next_before : page.data?.next_before;
  const latestSequence = page.data?.messages.at(-1)?.sequence;
  const { autoRefresh, setAutoRefresh } = workspace;

  useEffect(() => {
    if (latestSequence && feed.current && mobile === "messages") feed.current.scrollTop = feed.current.scrollHeight;
  }, [latestSequence, mobile]);

  useEffect(() => {
    // Context changes always start with read-only polling switched off.
    setAutoRefresh(false);
    return () => setAutoRefresh(false);
  }, [id, setAutoRefresh]);

  useEffect(() => {
    if (!runId || !autoRefresh) return;
    const controller = new AbortController();
    let timer: ReturnType<typeof setTimeout>;
    let count = 0;
    async function pollOnce() {
      count++;
      try {
        const current = await get<Task>(`/tasks/${runId}`, controller.signal);
        if (controller.signal.aborted) return;
        setPoll(current);
        if (reconciliationRequired(current) || !["pending", "running"].includes(current.status)) {
          setPollNote("已停止自动刷新，当前任务已离开执行队列。");
          setAutoRefresh(false);
          return;
        }
        if (count >= 12) {
          setPollNote("已达到 12 次只读刷新上限，可手动刷新原任务。");
          setAutoRefresh(false);
          return;
        }
        timer = setTimeout(pollOnce, 5000);
      } catch (error) {
        if (!controller.signal.aborted) { setPollNote(errorText(error)); setAutoRefresh(false); }
      }
    }
    timer = setTimeout(pollOnce, 5000);
    return () => { clearTimeout(timer); controller.abort(); };
  }, [autoRefresh, runId, setAutoRefresh]);

  function refresh() {
    setPoll(undefined); setPollNote(""); setAutoRefresh(false);
    setActionRevision((current) => current + 1);
    if (older.length) {
      const cursors = [page.data?.next_before, ...older.slice(0, -1).map((entry) => entry.next_before)].filter((cursor): cursor is number => cursor != null);
      // Previously loaded pages are checked again under the original cursors.
      setOlder([]);
      void run(async () => setOlder(await Promise.all(cursors.map((cursor) => get<MessagePage>(`/conversations/${id}/messages?before=${cursor}`)))));
    }
  }

  function selectRun(runId: string) {
    setAutoRefresh(false); setPoll(undefined); setPollNote(""); workspace.focusRun(runId); setMobile("canvas");
  }

  async function append(body: Parameters<typeof sendMessage>[1]) {
    await sendMessage(id, body);
    setEdited(false);
    refresh();
  }

  return <div className="flex h-full min-h-0 min-w-0 flex-col">
    <div className="flex shrink-0 items-center gap-2 border-b border-border bg-white px-3 py-2 lg:hidden" aria-label="工作区面板">
      <Button size="sm" className={cn("flex-1", mobile === "messages" && "bg-accent text-accent-foreground")} aria-pressed={mobile === "messages"} onClick={() => setMobile("messages")}><MessageCircle /> 对话与审批</Button>
      <Button size="sm" className={cn("flex-1", mobile === "canvas" && "bg-accent text-accent-foreground")} aria-pressed={mobile === "canvas"} onClick={() => setMobile("canvas")}><PanelRight /> 报告与证据</Button>
    </div>
    <div className="flex min-h-0 min-w-0 flex-1">
      <section aria-label="对话与审批" className={cn("min-h-0 min-w-0 flex-1 flex-col border-r border-border lg:flex lg:w-[440px] lg:flex-none", mobile === "messages" ? "flex" : "hidden")}>
        <header className="shrink-0 space-y-2 border-b border-border bg-white px-4 py-3">
          <div className="flex flex-wrap items-center justify-between gap-2">
            <h1 className="flex items-center gap-2 font-semibold"><MessageCircle aria-hidden className="size-4 text-primary" /> 对话 <code className="text-xs text-muted-foreground">{shortId(id)}</code></h1>
            <Button size="sm" onClick={refresh} aria-label="刷新真实任务进度"><RefreshCw /> 刷新</Button>
          </div>
          <Checkbox checked={autoRefresh} disabled={!canAutoRefresh} onChange={(event) => { setPollNote(""); setAutoRefresh(event.target.checked); }}>
            <span className="text-xs">自动刷新 · 每 5 秒 · 最多 12 次 · 只读</span>
          </Checkbox>
          {pollNote && <p role="status" className="text-xs text-muted-foreground">{pollNote}</p>}
        </header>
        {pending && <div className="shrink-0 px-4 pt-3"><PendingMessage onSent={(conversation) => { if (id === conversation) refresh(); }} /></div>}
        <div ref={feed} className="min-h-0 flex-1 space-y-3 overflow-y-auto px-4 py-4">
          {page.error && <Notice tone="error">{page.error}</Notice>}
          {page.pending && !page.data && <p className="text-sm text-muted-foreground">正在读取对话…</p>}
          {!page.pending && !page.error && !distinct.length && <Notice>输入经营问题，或先上传一个业务快照。</Notice>}
          {nextBefore != null && !page.error && <Button size="sm" disabled={busy} onClick={() => run(async () => {
            const result = await get<MessagePage>(`/conversations/${id}/messages?before=${nextBefore}`);
            setOlder((pages) => [...pages, result]);
          })}>查看更早的消息</Button>}
          <MessageList id={id} messages={distinct} revision={revision} pending={!!pending} poll={current}
            onRun={selectRun} onLaunch={(id) => { selectRun(id); refresh(); }} onChange={refresh}
            onEdit={(question) => { setText(question); setEdited(true); }}
            onUpload={(id) => { setAutoRefresh(false); workspace.focusUpload(id); setMobile("canvas"); }}
            onClarify={(message: Message, selection) => append({ text: message.text, selection })} />
        </div>
        <div className="shrink-0 space-y-2 border-t border-border bg-white/85 p-3 backdrop-blur-md">
          {edited && <Notice>原任务已取消。修改问题后发送，将创建一条新消息。</Notice>}
          <Composer text={text} setText={setText} compact disabled={!!pending || !!page.error} onSend={(question) => append({ text: question })} onUpload={(upload) => append({ upload_id: upload.upload_id })} />
        </div>
      </section>
      <section aria-label="报告与证据" className={cn("min-h-0 min-w-0 flex-1 overflow-y-auto lg:block", mobile !== "canvas" && "hidden")}>
        <ResultCanvas runId={runId} runIds={runs} uploadId={uploadId} onRun={selectRun} revision={revision} override={current} />
      </section>
    </div>
  </div>;
}
