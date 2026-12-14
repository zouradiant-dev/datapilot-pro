"use client";

import { useId, useState } from "react";
import { SlidersHorizontal } from "lucide-react";
import { Button, Notice, cn } from "@/components/ui/primitives";
import { post } from "@/lib/api";
import { useAction } from "@/lib/hooks";
import { modelProfileSelectSchema, type ModelProfilesView } from "@/lib/types";
import { useWorkspace } from "@/store/workspace-store";

const profileExample = `{
  "profiles": [
    {
      "id": "work-deepseek",
      "label": "团队 DeepSeek",
      "llm_mode": "live",
      "model_provider": "deepseek",
      "model": "deepseek-chat",
      "base_url": "https://api.deepseek.com",
      "api_key_env": "WORK_DEEPSEEK_API_KEY"
    }
  ]
}`;

export function ModelProfileSwitcher({ catalog, error, pending }: {
  catalog?: ModelProfilesView;
  error?: string;
  pending: boolean;
}) {
  const groupId = useId();
  const [choice, setChoice] = useState<{ id: string; from: string; confirmed: boolean }>();
  const { busy, run } = useAction();
  const updateModels = useWorkspace((state) => state.updateModels);
  const invalidate = useWorkspace((state) => state.invalidate);
  const activeId = catalog?.active_profile_id;
  const selectedId = choice && choice.from === activeId ? choice.id : activeId;
  const selected = catalog?.profiles.find((profile) => profile.id === selectedId);
  const changed = !!selected?.configured && selected.id !== activeId;
  const needsConfirmation = changed && selected.llm_mode === "live";
  const confirmed = needsConfirmation && choice?.confirmed === true;

  function apply() {
    if (!changed || (needsConfirmation && !confirmed)) return;
    const body = modelProfileSelectSchema.parse({ profile_id: selected.id, confirmed });
    return run(async () => {
      try {
        const updated = await post<ModelProfilesView>("/models/select", body, crypto.randomUUID());
        updateModels(updated);
        setChoice(undefined);
      } catch (error) {
        invalidate();
        throw error;
      }
    });
  }

  return <section className="surface space-y-4 p-5" aria-labelledby={`${groupId}-title`}>
    <h2 id={`${groupId}-title`} className="flex items-center gap-2 font-semibold">
      <SlidersHorizontal aria-hidden className="size-4 text-primary" /> 模型 Profile 切换
    </h2>
    {error && <Notice tone="error">{error}</Notice>}
    {pending && !catalog && <p role="status" className="text-sm text-muted-foreground">正在读取宿主配置…</p>}
    {catalog && <>
      <fieldset aria-labelledby={`${groupId}-title`} disabled={busy} className="space-y-2">
        {catalog.profiles.map((profile) => <label key={profile.id} className={cn(
          "flex items-start gap-3 rounded-lg border p-3 text-sm transition-colors focus-within:ring-2 focus-within:ring-primary/40",
          profile.configured ? "cursor-pointer hover:bg-slate-50" : "cursor-not-allowed bg-slate-50 text-slate-500",
          selectedId === profile.id ? "border-primary/50 bg-slate-50" : "border-border",
        )}>
          <input className="mt-0.5 size-4 shrink-0 accent-primary" type="radio" name={groupId}
            disabled={!profile.configured} checked={selectedId === profile.id}
            onChange={() => setChoice({ id: profile.id, from: catalog.active_profile_id, confirmed: false })} />
          <div className="min-w-0 space-y-1">
            <div className="flex flex-wrap items-center gap-2">
              <span className="font-medium">{profile.label}</span>
              <span className={cn("rounded-full px-2 py-0.5 text-xs font-medium", profile.llm_mode === "live" ? "bg-amber-100 text-amber-900" : "bg-slate-100 text-slate-700")}>{profile.llm_mode}</span>
              {profile.active && <span className="rounded-full bg-emerald-100 px-2 py-0.5 text-xs font-medium text-emerald-800">当前生效</span>}
            </div>
            <p className="break-words text-xs text-muted-foreground">{[profile.model_provider, profile.model || "本地决策替身", profile.endpoint_host].filter(Boolean).join(" · ")}</p>
            <p className="text-xs text-muted-foreground">{profile.configured ? "已就绪" : "未配置密钥"}{profile.description && ` · ${profile.description}`}</p>
          </div>
        </label>)}
      </fieldset>
      {needsConfirmation && <Notice tone="warning">
        <label className="flex items-start gap-2">
          <input type="checkbox" className="mt-0.5 size-4 shrink-0 accent-amber-700" checked={confirmed} disabled={busy}
            onChange={(event) => setChoice({ id: selected.id, from: catalog.active_profile_id, confirmed: event.target.checked })} />
          <span>我确认切换至该 Live 模型 Profile，后续新任务将按供应商实际用量计费；历史已完成报告可继续查看，待审批旧任务需取消后重新创建。</span>
        </label>
      </Notice>}
      <Button disabled={busy || pending || !changed || (needsConfirmation && !confirmed)} onClick={apply}>
        {busy ? "正在应用…" : "应用模型 Profile"}
      </Button>
    </>}
    <details className="border-t border-border pt-3 text-sm text-muted-foreground">
      <summary className="cursor-pointer font-medium text-foreground">如何添加更多本地预配置 Profile</summary>
      <p className="my-3 leading-relaxed">在宿主配置文件旁创建 <code>model_profiles.json</code>，或在宿主环境设置 <code>DATAPILOT_WEB_PROFILES_FILE</code>，然后重启 API。<code>api_key_env</code> 填变量名，密钥值只保存在宿主环境或 <code>.env</code> 中。</p>
      <pre className="overflow-x-auto rounded-lg bg-slate-50 p-3 text-xs text-slate-700">{profileExample}</pre>
    </details>
  </section>;
}
