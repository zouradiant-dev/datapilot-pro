"use client";

import { FileUp, Settings2, Workflow } from "lucide-react";
import { useState } from "react";
import { PageTitle, Tab, TabsBar, TabsPanel, TabsRoot } from "@/components/ui/primitives";
import { useApi } from "@/lib/hooks";
import type { Dataset, DTO } from "@/lib/types";
import { useWorkspace } from "@/store/workspace-store";
import { ManualTaskPanel } from "./manual-task-panel";
import { PolicyPanel } from "./policy-panel";
import { UploadPanel } from "./upload-panel";

export function DataCenter({ initial }: { initial: string }) {
  const [tab, setTab] = useState(initial);
  const [imported, setImported] = useState<DTO<"ImportResult">>();
  const revision = useWorkspace((state) => state.revision);
  const dataset = useApi<Dataset>(imported ? `/datasets/${imported.dataset_id}/versions/${imported.version}` : null, revision);
  return <div className="page-content">
    <PageTitle title="数据与口径" description="管理业务快照、确认计算口径并控制分析的授权范围。" />
    <TabsRoot value={tab} onValueChange={setTab}>
      <TabsBar aria-label="数据与口径"><Tab value="uploads"><FileUp /> 上传与入库</Tab><Tab value="policy"><Settings2 /> 语义与指标口径</Tab><Tab value="manual"><Workflow /> 手动任务</Tab></TabsBar>
      <TabsPanel value="uploads" forceMount className="mt-5 data-[state=inactive]:hidden"><UploadPanel onImported={setImported} onPolicy={() => setTab("policy")} /></TabsPanel>
      <TabsPanel value="policy" className="mt-5"><PolicyPanel key={dataset.data?.schema.dataset_id ?? "initial"} initial={dataset.data} /></TabsPanel>
      <TabsPanel value="manual" className="mt-5"><ManualTaskPanel /></TabsPanel>
    </TabsRoot>
  </div>;
}
