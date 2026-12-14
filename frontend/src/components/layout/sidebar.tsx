"use client";

import { ChartNoAxesCombined, Database, History, Menu, MessageCircle, PanelLeftClose, PanelLeftOpen, Plus, Settings2 } from "lucide-react";
import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useState } from "react";
import { Button, cn } from "@/components/ui/primitives";
import { displayDate, shortId } from "@/lib/format";
import { useAction, useApi } from "@/lib/hooks";
import { submitIntent } from "@/lib/intent";
import type { DatasetPage, DTO } from "@/lib/types";
import { useIntent } from "@/lib/use-intent";
import { useWorkspace } from "@/store/workspace-store";

export const newConversation = () => submitIntent<DTO<"ConversationView">>("conversation_intent", "/conversations", {});

const links = [
  ["/", "对话工作台", MessageCircle],
  ["/data", "数据与口径", Database],
  ["/tasks", "历史任务", History],
  ["/diagnostics", "诊断与配置", Settings2],
] as const;

export function Sidebar({ mobile = false }: { mobile?: boolean }) {
  const router = useRouter();
  const current = usePathname();
  const revision = useWorkspace((state) => state.revision);
  const collapsed = useWorkspace((state) => state.sidebarCollapsed) && !mobile;
  const toggle = useWorkspace((state) => state.toggleSidebar);
  const close = useWorkspace((state) => state.setMobileNav);
  const invalidate = useWorkspace((state) => state.invalidate);
  const pending = useIntent("message_intent");
  const pendingConversation = useIntent("conversation_intent");
  const { busy, run } = useAction();
  const [offset, setOffset] = useState(0);
  const recent = useApi<DTO<"ConversationsView">>("/conversations", revision);
  const data = useApi<DatasetPage>(collapsed ? null : `/datasets?offset=${offset}&limit=6`, revision);
  const create = () => run(async () => {
    const conversation = await newConversation();
    invalidate();
    close(false);
    router.push(`/c/${conversation.conversation_id}`);
  });
  const SidebarIcon = collapsed ? PanelLeftOpen : PanelLeftClose;
  return <aside className={cn("flex h-full shrink-0 flex-col border-r border-sidebar-border bg-sidebar text-sidebar-foreground", collapsed ? "w-16" : "w-64", !mobile && "hidden md:flex")}>
    <div className={cn("flex min-h-17 items-center gap-2 px-4", collapsed && "justify-center px-0")}>
      {!collapsed && <Link href="/" className="flex min-w-0 flex-1 items-center gap-2.5" onClick={() => close(false)}>
        <span className="grid size-8 shrink-0 place-items-center rounded-lg bg-primary text-white"><ChartNoAxesCombined aria-hidden className="size-4.5" /></span>
        <span className="truncate text-[15px] font-semibold tracking-tight">DataPilot Pro</span>
      </Link>}
      <Button variant="ghost" className="size-8" size="icon" aria-label={mobile ? "关闭导航" : collapsed ? "展开侧栏" : "折叠侧栏"} onClick={() => mobile ? close(false) : toggle()}>
        {mobile ? <Menu /> : <SidebarIcon />}
      </Button>
    </div>
    <div className={cn("px-4", collapsed && "mx-auto px-0")}>
      <Button variant="primary" size={collapsed ? "icon" : "default"} className={cn(!collapsed && "w-full justify-start")} onClick={create} disabled={busy || !!pending} aria-label={pendingConversation ? "重试创建对话" : "新建对话"} title={pending ? "先处理待确认的消息" : "新建对话"}>
        <Plus />{!collapsed && (pendingConversation ? "重试创建对话" : "新建对话")}
      </Button>
    </div>
    <nav aria-label="工作台" className="mt-4 space-y-1 px-3">
      {links.slice(0, 3).map(([href, label, Icon]) => {
        const active = current === href || (href === "/" && current.startsWith("/c/"));
        return <Link key={href} href={href} onClick={() => close(false)} aria-current={active ? "page" : undefined} title={collapsed ? label : undefined}
          className={cn("flex min-h-9 items-center gap-2.5 rounded-lg px-3 text-[13px] font-medium hover:bg-sidebar-accent", active && "bg-accent text-accent-foreground", collapsed && "justify-center px-0")}>
          <Icon aria-hidden className="size-4 shrink-0" /><span className={cn(collapsed && "sr-only")}>{label}</span>
        </Link>;
      })}
    </nav>
    {!collapsed && <div className="mt-5 flex min-h-0 flex-1 flex-col border-t border-sidebar-border px-3 pt-4">
      <p className="px-2 text-xs font-semibold text-slate-600">最近对话</p>
      <div className="mt-2 min-h-0 flex-1 space-y-1 overflow-y-auto">
        {recent.data?.conversations.map((conversation) => <Link key={conversation.conversation_id} href={`/c/${conversation.conversation_id}`} onClick={() => close(false)}
          className={cn("flex items-center justify-between gap-1 rounded-md px-2 py-2 text-xs hover:bg-sidebar-accent", current === `/c/${conversation.conversation_id}` && "bg-accent text-accent-foreground")}>
          <span>对话 <span className="font-mono">{shortId(conversation.conversation_id)}</span></span>
          <time className="text-[11px] text-muted-foreground tabular-nums" dateTime={conversation.created_at}>{displayDate(conversation.created_at)}</time>
        </Link>)}
        {recent.data?.conversations.length === 0 && <p className="px-2 py-2 text-xs text-muted-foreground">暂无对话</p>}
        {recent.error && <p className="px-2 text-xs text-muted-foreground">对话索引暂不可用</p>}
      </div>
      <p className="px-2 py-3 text-[11px] text-muted-foreground">最多 30 条 · 按宿主 TTL 保留</p>
      <details className="border-t border-sidebar-border px-2 py-3">
        <summary className="text-xs font-medium">已授权数据集</summary>
        <ul className="mt-2 max-h-32 space-y-2 overflow-y-auto text-xs">
          {data.data?.datasets.map(({ schema }) => <li className="break-words" key={`${schema.dataset_id}:${schema.version}`}>
            {schema.name} <span className="font-mono text-muted-foreground">v{schema.version}</span>
          </li>)}
          {data.data?.datasets.length === 0 && <li className="text-muted-foreground">暂无授权快照</li>}
          {data.error && <li className="text-muted-foreground">数据集列表暂不可用</li>}
        </ul>
        <div className="mt-2 flex gap-1">
          <Button size="sm" variant="ghost" disabled={offset === 0} onClick={() => setOffset(Math.max(0, offset - 6))}>上一页</Button>
          <Button size="sm" variant="ghost" disabled={data.data?.next_offset == null} onClick={() => setOffset(data.data?.next_offset ?? offset)}>下一页</Button>
        </div>
      </details>
    </div>}
    <Link href="/diagnostics" onClick={() => close(false)} title="诊断与配置" aria-current={current === "/diagnostics" ? "page" : undefined}
      className={cn("mx-3 mb-3 flex min-h-9 items-center gap-2.5 rounded-lg px-3 text-[13px] font-medium hover:bg-sidebar-accent", collapsed && "mt-auto justify-center px-0", current === "/diagnostics" && "bg-accent text-accent-foreground")}>
      <Settings2 aria-hidden className="size-4 shrink-0" /><span className={cn(collapsed && "sr-only")}>诊断与配置</span>
    </Link>
  </aside>;
}
