"use client";

import { Circle, Menu, RefreshCw } from "lucide-react";
import { post } from "@/lib/api";
import { useAction, useApi } from "@/lib/hooks";
import type { Health, ModelProfilesView } from "@/lib/types";
import { useWorkspace } from "@/store/workspace-store";
import { cn } from "@/components/ui/primitives";

export function useHealth() {
  const revision = useWorkspace((state) => state.revision);
  const selection = useWorkspace((state) => state.selectedModels);
  const health = useApi<Health>("/health", revision);
  const mode = selection?.profiles.find((profile) => profile.active)?.llm_mode;
  return {
    ...health,
    data: health.pending && health.data && mode ? { ...health.data, mode } : health.data,
  };
}

export function useModelProfiles() {
  const revision = useWorkspace((state) => state.revision);
  const selection = useWorkspace((state) => state.selectedModels);
  const profiles = useApi<ModelProfilesView>("/models", revision);
  return { ...profiles, data: (profiles.pending ? selection : null) ?? profiles.data };
}

export function useReconnect() {
  const { busy, run } = useAction();
  const invalidate = useWorkspace((state) => state.invalidate);
  return { busy, reconnect: () => run(async () => {
    try { await post<Health>("/_reconnect", {}); } finally { invalidate(); }
  }) };
}

export function ModeBanner() {
  const health = useHealth();
  const profiles = useModelProfiles();
  const { busy, reconnect } = useReconnect();
  const setMobileNav = useWorkspace((state) => state.setMobileNav);
  const ready = health.data?.status === "ready";
  const live = health.data?.mode === "live";
  const active = profiles.data?.profiles.find((profile) => profile.active && profile.llm_mode === health.data?.mode);
  return <div className={cn("z-20 flex h-7 shrink-0 items-center gap-2 border-b border-border px-3 text-[11px] backdrop-blur-md sm:gap-3 sm:px-4", live ? "bg-amber-50/90 text-amber-900" : "bg-white/85 text-slate-600")}>
    <button type="button" className="md:hidden" onClick={() => setMobileNav(true)} aria-label="打开导航"><Menu className="size-4" /></button>
    <p className="min-w-0 flex-1 truncate">
      {ready ? active?.label ?? (live ? "Live 模式" : "演示模式（Fake 决策）") : health.pending ? "正在连接本地 API" : "本地 API 未连接"}
      {ready && (live ? <span> · Live 模式按实际 API 用量计费</span> : <span className="hidden sm:inline"> · PostgreSQL / MCP / P3 验证均为真实服务 · 本地单用户</span>)}
    </p>
    <span className="whitespace-nowrap font-mono">Durable: {health.data?.durable ? "PG" : "—"}</span>
    <Circle aria-label={ready ? "API 已连接" : "API 未连接"} className={cn("size-2 shrink-0 fill-current", ready ? "text-emerald-500" : "text-slate-400")} />
    <button type="button" className="flex items-center gap-1 whitespace-nowrap font-medium hover:text-primary" onClick={reconnect} disabled={busy}>
      <RefreshCw aria-hidden className={cn("size-3", busy && "motion-safe:animate-spin")} /> 重新连接
    </button>
  </div>;
}
