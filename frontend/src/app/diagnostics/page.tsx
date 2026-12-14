"use client";

import { Activity, RefreshCw, ShieldCheck } from "lucide-react";
import { ModelProfileSwitcher } from "@/components/diagnostics/model-profile-switcher";
import { useHealth, useModelProfiles, useReconnect } from "@/components/layout/mode-banner";
import { Button, Notice, PageTitle, Status } from "@/components/ui/primitives";

export default function DiagnosticsPage() {
  const health = useHealth();
  const profiles = useModelProfiles();
  const { busy, reconnect } = useReconnect();
  return <div className="page-content">
    <PageTitle title="诊断与配置" description="检查宿主 API 的连接、运行模式与持久状态。" />
    <div className="grid gap-4 lg:grid-cols-2">
      <div className="grid content-start gap-4">
        <section className="surface space-y-4 p-5">
          <div className="flex flex-wrap items-center justify-between gap-2"><h2 className="flex items-center gap-2 font-semibold"><Activity className="size-4 text-primary" /> API 健康</h2>
            <Button size="sm" disabled={busy} onClick={reconnect}><RefreshCw /> 重新连接</Button></div>
          {health.error && <Notice tone="error">{health.error}</Notice>}
          {health.pending && <p className="text-sm text-muted-foreground">正在检测宿主 API…</p>}
          {health.data && <dl className="grid grid-cols-2 gap-4 text-sm">
            <div><dt className="text-xs text-muted-foreground">连接状态</dt><dd className="mt-1"><Status status={health.data.status} /></dd></div>
            <div><dt className="text-xs text-muted-foreground">模型模式</dt><dd className="mt-1 font-mono">{health.data.mode}</dd></div>
            <div><dt className="text-xs text-muted-foreground">持久运行</dt><dd className="mt-1">{health.data.durable ? "PostgreSQL" : "—"}</dd></div>
            <div><dt className="text-xs text-muted-foreground">遥测配置</dt><dd className="mt-1 font-mono">{health.data.telemetry}</dd></div>
          </dl>}
        </section>
        <ModelProfileSwitcher catalog={profiles.data} error={profiles.error} pending={profiles.pending} />
      </div>
      <section className="surface space-y-3 p-5">
        <h2 className="flex items-center gap-2 font-semibold"><ShieldCheck className="size-4 text-primary" /> 本地可信单用户边界</h2>
        <p className="text-sm leading-relaxed text-muted-foreground">工作台绑定回环地址。浏览器通过同源代理访问已授权的快照、语料与任务。宿主会话凭据保留在服务端。</p>
        <p className="text-sm leading-relaxed text-muted-foreground">数据范围由宿主授权，生产多租户部署需独立认证与隔离。</p>
      </section>
    </div>
  </div>;
}
