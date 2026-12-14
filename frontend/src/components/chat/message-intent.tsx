"use client";

import { useRouter } from "next/navigation";
import { Button, Notice } from "@/components/ui/primitives";
import { useAction } from "@/lib/hooks";
import { discardIntent, retryIntent, submitIntent } from "@/lib/intent";
import type { DTO, Message } from "@/lib/types";
import { useIntent } from "@/lib/use-intent";
import { useWorkspace } from "@/store/workspace-store";

export type MessageInput = Pick<DTO<"MessageCreate">, "upload_id" | "selection"> & { text?: string };

export const sendMessage = (id: string, body: MessageInput) =>
  submitIntent<Message>("message_intent", `/conversations/${id}/messages`, { schema_version: "chat-v1", ...body });

export function PendingMessage({ onSent }: { onSent?: (conversation: string) => void }) {
  const pending = useIntent("message_intent");
  const router = useRouter();
  const invalidate = useWorkspace((state) => state.invalidate);
  const { busy, run } = useAction();
  if (!pending) return null;
  return <Notice tone="warning">
    <p>上次消息响应尚未确认。重试会沿用原会话、原内容和幂等键。</p>
    <p className="mt-1 text-xs">放弃本地记录前，可先查看原会话中是否已有该消息。</p>
    <div className="mt-2 flex flex-wrap gap-2">
      <Button size="sm" disabled={busy} onClick={() => run(async () => {
        const id = pending.path.split("/")[2];
        await retryIntent<Message>("message_intent");
        invalidate(); onSent?.(id); router.push(`/c/${id}`);
      })}>重试同一消息</Button>
      <Button size="sm" variant="ghost" disabled={busy} onClick={() => run(async () => discardIntent("message_intent"))}>放弃本地记录</Button>
    </div>
  </Notice>;
}
