"use client";

import { FileSpreadsheet } from "lucide-react";
import { PlainText } from "@/components/canvas/safe-markdown";
import { Notice, Status } from "@/components/ui/primitives";
import type { DTO, Message, Task } from "@/lib/types";
import { CandidateCard } from "./candidate-card";
import { ClarifyCard } from "./clarify-card";
import { RunCard } from "./run-card";
import { SchemaCard } from "./schema-card";

export function MessageList({ id, messages, revision, pending, poll, onLaunch, onRun, onUpload, onChange, onEdit, onClarify }: {
  id: string; messages: Message[]; revision: number; pending: boolean; poll?: Task;
  onLaunch: (id: string) => void; onRun: (id: string) => void; onUpload: (id: string) => void; onChange: () => void;
  onEdit: (question: string) => void; onClarify: (message: Message, selection: DTO<"ChatSelection">) => Promise<void>;
}) {
  return <ol className="space-y-5" aria-label="对话消息">
    {messages.map((message) => <li key={message.message_id} className="min-w-0 space-y-2.5">
      {message.unavailable ? <Notice><Status status="expired" /> <span className="ml-1">此消息的授权、版本或保留时间已失效。</span></Notice> : <>
        <div className="ml-auto max-w-[92%] rounded-xl rounded-br-sm border border-blue-100 bg-accent px-3.5 py-2.5 text-accent-foreground">
          {message.text ? <PlainText>{message.text}</PlainText> : <span className="flex items-center gap-2"><FileSpreadsheet aria-hidden className="size-4" /> 上传业务文件</span>}
        </div>
        {message.upload_id && <SchemaCard id={message.upload_id} onPreview={() => onUpload(message.upload_id!)} />}
        {message.run_id && <RunCard id={message.run_id} revision={revision} onChange={onChange} onFocus={() => onRun(message.run_id!)} onEdit={onEdit}
          override={poll?.run_id === message.run_id ? poll : undefined} />}
        {message.draft && !message.run_id && (message.draft.request ? <>
          <CandidateCard key={message.goal_contract?.contract_sha256 ?? message.message_id}
            conversation={id} message={message} onLaunch={onLaunch} onChange={onChange} />
          <details className="space-y-2"><summary className="px-1 text-xs font-medium text-primary">调整候选条件 / 选择文档</summary>
            <ClarifyCard message={message} disabled={pending} submit={(selection) => onClarify(message, selection)} />
          </details>
        </> : <ClarifyCard message={message} disabled={pending} submit={(selection) => onClarify(message, selection)} />)}
      </>}
    </li>)}
  </ol>;
}
