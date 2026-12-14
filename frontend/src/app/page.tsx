"use client";

import { ArrowRight, ChartNoAxesCombined, Database, FileCheck2, MessageCircle, ReceiptText, Workflow } from "lucide-react";
import Link from "next/link";
import { useRouter } from "next/navigation";
import { useRef, useState } from "react";
import { Composer } from "@/components/chat/composer";
import { PendingMessage, sendMessage, type MessageInput } from "@/components/chat/message-intent";
import { newConversation } from "@/components/layout/sidebar";
import { useApi } from "@/lib/hooks";
import type { DatasetPage } from "@/lib/types";
import { useIntent } from "@/lib/use-intent";
import { useWorkspace } from "@/store/workspace-store";

const examples = [
  ["账单收入", "分析2025年10月已支付账单收入", ReceiptText],
  ["产品使用", "查询上个月产品使用量", ChartNoAxesCombined],
  ["客户流失", "分析客户流失情况", Workflow],
] as const;

export default function Home() {
  const [text, setText] = useState("");
  const router = useRouter();
  const revision = useWorkspace((state) => state.revision);
  const invalidate = useWorkspace((state) => state.invalidate);
  const dataset = useApi<DatasetPage>("/datasets?offset=0&limit=100", revision);
  const pending = useIntent("message_intent");
  const conversation = useRef<string | null>(null);
  const hasMetrics = dataset.data?.datasets.some((snapshot) => snapshot.metrics.length > 0);
  async function send(body: MessageInput) {
    conversation.current ??= (await newConversation()).conversation_id;
    invalidate();
    await sendMessage(conversation.current, body);
    router.push(`/c/${conversation.current}`);
  }
  return <div className="relative min-h-full overflow-hidden">
    <div aria-hidden className="hero-grid pointer-events-none absolute inset-x-0 top-0 h-[30rem]" />
    <section className="relative mx-auto max-w-3xl px-4 pt-14 pb-10 sm:px-7 sm:pt-[clamp(4rem,12vh,8.5rem)]">
      <header className="mb-8 text-center sm:mb-10">
        <div className="mx-auto mb-5 grid size-13 place-items-center rounded-2xl border border-blue-100 bg-white text-primary shadow-[0_4px_14px_rgba(30,64,115,0.09)]">
          <ChartNoAxesCombined aria-hidden className="size-6" />
        </div>
        <h1 className="text-[clamp(1.75rem,4vw,2.85rem)] font-semibold leading-tight tracking-[-0.045em]">SaaS 经营分析工作台</h1>
        <p className="mt-3 text-sm text-muted-foreground sm:text-base">数据有来源，指标有口径，执行需审批</p>
      </header>
      <div className="space-y-3">
        <PendingMessage />
        <Composer text={text} setText={setText} disabled={!!pending} onSend={(question) => send({ text: question })} onUpload={(upload) => send({ upload_id: upload.upload_id })} />
      </div>
      <div className="mt-5 grid gap-2.5 sm:grid-cols-3">
        {examples.map(([label, question, Icon]) => <button type="button" key={label} onClick={() => setText(question)}
          className="surface group flex min-w-0 items-start gap-3 p-3 text-left transition hover:border-slate-300 hover:shadow-[0_4px_12px_rgba(15,23,42,0.06)] sm:flex-col">
          <Icon aria-hidden className="mt-0.5 size-4 shrink-0 text-primary" />
          <span className="min-w-0 flex-1">
            <span className="flex items-center justify-between gap-1 font-medium">{label} <ArrowRight aria-hidden className="size-3.5 shrink-0 text-slate-400 group-hover:text-primary" /></span>
            <span className="mt-1 block text-xs leading-relaxed text-muted-foreground">{question}</span>
          </span>
        </button>)}
      </div>
      {dataset.data && !hasMetrics && <div className="mt-10 border-t border-border pt-5">
        <h2 className="mb-3 text-xs font-semibold text-slate-700">开始分析</h2>
        <div className="grid gap-2 sm:grid-cols-3">
          {([["上传数据快照", Database, "/data"], ["确认业务映射和指标", FileCheck2, "/data?tab=policy"], ["发起分析并审核", MessageCircle, "/"]] as const).map(([label, Icon, href]) =>
            <Link key={label} href={href} className="flex items-center gap-2 rounded-md p-2 text-xs text-slate-600 hover:bg-accent hover:text-accent-foreground"><Icon aria-hidden className="size-4 shrink-0 text-primary" />{label}</Link>)}
        </div>
      </div>}
    </section>
  </div>;
}
