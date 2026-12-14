# DataPilot Pro 亮色前端设计方案与开发规范

> 定位：借鉴 `atoms-demo` 的「左侧导航 + 聚焦控制台首页 + 左右分栏工作台（Split-Pane）+ 结构化审批/时间线卡片」交互骨架，采用**高清晰度亮色专业数据工作台视觉体系**，以独立 `frontend/` 目录作为现有 Streamlit UI 的现代替代端（保留原 Streamlit `8501` 并行），**零改动复用现有 FastAPI `/api/v1/*` 后端契约**。

---

## 1. 架构定位与不可违背边界

实施时以下约束为硬性红线（源于 `AGENTS.md`、`docs/adr/0013-local-product-boundary.md`、`docs/api-v1.md` 与 `docs/chat-first-ui.md`）：

1. **零侵入现有冻结基线**：
   - 允许新增/编辑范围：仅限 `frontend/`、`scripts/start_frontend.ps1`（以及 `frontend/.gitignore`）。
   - **严禁修改**：`src/datapilot/`、`migrations/`、`tests/`、`docs/research/`、`pyproject.toml`、`uv.lock`、`scripts/start_demo.ps1` 及任何 P7 冻结文件。
   - **禁止自动 `git commit` / `git push`**，禁止调用付费 Live 模型（仅允许 `fake` 模式联调验证）。
2. **仅 HTTP 通信，无直连 DB/LLM/MCP**：
   - 前端不接入 PostgreSQL、不调用任何 LLM SDK、不引入 Sandpack 沙箱、不实现公网分享 `/p/[slug]` 或发现广场。
3. **本地可信 BFF 代理（核心安全要求）**：
   - Next.js 仅绑定回环地址 `127.0.0.1:3000`。
   - 宿主密钥（`artifacts/web/host.json` 中的 `secret`）、FastAPI 会话 Cookie（`datapilot_session`）、`X-CSRF-Token` **严格留在 Next.js 服务端内存**，绝对不透传到浏览器或进入前端 bundle。
   - 浏览器只调用同源 `/api/dp/*`；Next.js BFF 校验浏览器 `Host` 与 `Origin` 同源性后，再由服务端携带真实 `Host`、`Origin`、Session Cookie、`X-CSRF-Token` 与 `Idempotency-Key` 转发至 FastAPI。
4. **严格业务与展示契约**：
   - `status`（任务/审批态）、`execution_status`（Runtime 执行态）、`business_completion.status`（业务完成四态：`completed` / `partial` / `unavailable` / `blocked`）**必须分开展示**，绝不混同。
   - 金额与指标值直接渲染后端返回的**精确 Decimal 字符串**（禁止 JS `Number` 重算口径或自动计算未经验证的同比/环比）。
   - 遇到 `RECOVERY_UNCERTAIN` 或 `manual_action_required: true`，必须显式阻断自动重试并提示人工对账。
   - Markdown 渲染禁用 raw HTML（严禁 `dangerouslySetInnerHTML`、`rehype-raw`）；前端不展示原始业务行、SQL、Prompt、文档正文或凭据。

---

## 2. 亮色视觉设计系统（Crisp Analytical Light）

整体风格：**干净、克制、高信噪比的现代数据工作台**（参考 Linear Light / Notion / 现代专业 BI），摒弃暗黑主题和重型 WebGL 特效，用微冷云白画布 + 纯白卡片 + 1px 精致冷灰边框 + 清晰语义徽标构建可信感。

### 2.1 OKLCH 亮色 Design Tokens（Tailwind CSS v4 `globals.css`）

```css
:root {
  --radius: 0.625rem;

  /* 表面层级：云白画布 -> 浅灰侧栏 -> 纯白悬浮卡片 */
  --background: oklch(0.985 0.003 250);       /* #F8FAFC 画布底色 */
  --foreground: oklch(0.185 0.015 260);       /* #111827 主文字（深墨灰） */
  --sidebar: oklch(0.966 0.004 250);          /* #F1F5F9 左侧导航栏 */
  --sidebar-foreground: oklch(0.24 0.014 260);
  --sidebar-border: oklch(0.905 0.006 250);
  --sidebar-accent: oklch(0.935 0.010 255);

  --card: oklch(1 0 0);                       /* #FFFFFF 纯白卡片 */
  --card-foreground: oklch(0.185 0.015 260);
  --popover: oklch(1 0 0);
  --popover-foreground: oklch(0.185 0.015 260);

  /* 品牌主色：沉稳靛蓝（分析与可信交互） */
  --primary: oklch(0.47 0.165 258);
  --primary-foreground: oklch(0.99 0 0);

  --secondary: oklch(0.955 0.005 250);
  --secondary-foreground: oklch(0.25 0.015 260);
  --muted: oklch(0.958 0.004 250);
  --muted-foreground: oklch(0.49 0.012 255);  /* #64748B 次要说明 */
  --accent: oklch(0.945 0.018 258);           /* 极浅靛蓝选中态 */
  --accent-foreground: oklch(0.35 0.12 258);

  --destructive: oklch(0.55 0.21 25);
  --border: oklch(0.912 0.006 250);           /* #E2E8F0 精致 1px 描边 */
  --input: oklch(0.89 0.007 250);
  --ring: oklch(0.55 0.15 258);
}
```

### 2.2 状态语义色板（严格区隔，禁止混用）

| 语义状态 | 适用字段值 | 亮色胶囊配色（Tailwind） | 图标 |
|---|---|---|---|
| **已验证 / 完成** | `business_completion: completed`、`status: completed` | `bg-emerald-50 text-emerald-700 border-emerald-200` | `ShieldCheck` |
| **待人工审批** | `status: awaiting_review` | `bg-amber-50 text-amber-800 border-amber-300`（卡片左边框 `border-l-4 border-l-amber-500`） | `ClipboardCheck` |
| **执行中 / 排队** | `status: pending / running` | `bg-blue-50 text-blue-700 border-blue-200` + 呼吸圆点 | `Loader2` |
| **部分完成 / 数据不足** | `partial`、`unavailable`、`paused` | `bg-orange-50 text-orange-800 border-orange-200` | `AlertTriangle` |
| **阻断 / 失败 / 需对账** | `blocked`、`failed`、`RECOVERY_UNCERTAIN` | `bg-rose-50 text-rose-700 border-rose-300` | `ShieldAlert` |
| **已取消 / 已失效** | `cancelled`、`unavailable: true` | `bg-slate-100 text-slate-600 border-slate-200` | `Ban` |

### 2.3 排版与质感细节

- **字体栈**：
  - 正文：`Inter`, `-apple-system`, `"PingFang SC"`, `"Microsoft YaHei"`, `sans-serif`（避免强依赖外网 Google Fonts 下载导致离线构建失败，优先本地/系统字体回退）。
  - 数据/指纹：`JetBrains Mono`, `ui-monospace`, `Consolas`, `monospace`，**KPI 数值、表格数字、时间戳、SHA256 哈希一律加 `tabular-nums`**。
- **轻量玻璃质感**：顶栏与右栏 Tab 切换条采用纯 CSS `bg-white/80 backdrop-blur-md border-b border-border`，不引入 WebGL2 渲染管线。
- **卡片阴影**：默认 `shadow-[0_1px_2px_rgba(15,23,42,0.04)]`，可点击卡片 hover 轻微加深 `shadow-[0_4px_12px_rgba(15,23,42,0.06)] border-slate-300`。

---

## 3. 技术栈与目录结构

- **框架**：Next.js 15 (App Router) + React 19 + TypeScript 5
- **样式与组件**：Tailwind CSS v4 + shadcn/ui 原语 + `lucide-react` + `sonner`
- **状态与渲染**：`zustand` + `react-markdown` + `remark-gfm`（禁 `rehype-raw`）+ `recharts`
- **包管理**：`pnpm`（`frontend/pnpm-lock.yaml`），`frontend/.gitignore` 忽略 `node_modules/`、`.next/`、`out/`、`coverage/`、`*.tsbuildinfo`
- **启动脚本**：新增独立 `scripts/start_frontend.ps1`（支持 `-Mode fake|live`、`-ApiOnly:$false`、`-SkipApi`、`-Port 3000` 等参数；检测本地 `127.0.0.1:8000` FastAPI 是否已运行，未运行时调用 `datapilot-web bootstrap` + `serve`，并在 `127.0.0.1:3000` 启动 Next.js 前端，Ctrl+C 安全收尾；不修改原 `scripts/start_demo.ps1`）。

```text
frontend/
├── .gitignore
├── package.json
├── pnpm-lock.yaml
├── next.config.ts
├── tsconfig.json
└── src/
    ├── app/
    │   ├── layout.tsx              # 亮色 RootLayout + 全局模式横幅 + AppShell
    │   ├── globals.css             # 亮色 OKLCH Token
    │   ├── page.tsx                # 控制台首页（聚焦输入 + 示例 + 新手引导）
    │   ├── c/[conversationId]/
    │   │   └── page.tsx            # 核心左右分栏工作台（对话流 + 结果画布）
    │   ├── data/
    │   │   └── page.tsx            # 数据与口径管理中心（上传/导入/可视化语义映射+JSON/指标/文档/手动任务）
    │   ├── tasks/
    │   │   └── page.tsx            # 历史任务与报告列表（最近 30 条 Run）
    │   ├── diagnostics/
    │   │   └── page.tsx            # 系统健康与宿主安全配置诊断
    │   └── api/dp/[...path]/
    │       └── route.ts            # 本地可信 BFF 代理（严格路由白名单 + Host/Origin 校验）
    ├── server/
    │   └── datapilot-bff.ts        # "server-only"：读取 host.json、管理 Session/CSRF、透传 FastAPI
    ├── lib/
    │   ├── types.ts                # 严格对齐 contracts.py / chat_contracts.py / semantics/contracts.py
    │   ├── api.ts                  # 浏览器端类型安全客户端（只请求 /api/dp/*）
    │   ├── format.ts               # 指标中文名、右开时间区间、哈希短码、安全错误文案
    │   └── intent.ts               # 对齐 client.py creation_intent 的幂等创建意图持久化
    ├── store/
    │   └── workspace-store.ts      # 当前焦点 Run/Upload、轮询状态、未确认 intent、侧栏折叠
    └── components/
        ├── layout/
        │   ├── mode-banner.tsx     # 顶部 28px Fake/Live + Durable + 连接状态细条
        │   └── sidebar.tsx         # 左侧导航、新建对话、历史对话(30)、数据集摘要
        ├── chat/
        │   ├── composer.tsx        # 大圆角输入框 + `+` 上传/样例/文档菜单 + 字数/NUL 校验
        │   ├── message-list.tsx    # 分页消息流 + 未确认意图重试横幅
        │   ├── schema-card.tsx     # 上传文件字段画像、JSON 覆盖、确认与受限入库
        │   ├── clarify-card.tsx    # 缺失条件补充表单（数据集/指标/右开日期/文档）
        │   ├── candidate-card.tsx  # 候选请求确认提交审批卡
        │   ├── review-card.tsx     # 执行前人工审批卡（琥珀金高亮，对齐 atoms-demo PlanCard）
        │   └── run-card.tsx        # 对话内 Run 状态、三状态徽章、节点竖向时间线、操作按钮
        ├── canvas/
        │   ├── result-canvas.tsx   # 右侧自适应画布（顶部 Run 切换 + 3 Tab 胶囊）
        │   ├── report-tab.tsx      # 结论横幅 + 精确 Decimal KPI 网格 + Recharts 柱图 + Markdown + 引述
        │   ├── evidence-tab.tsx    # P3 Evidence/Verification 7-Hash 溯源卡 + 单条核验 + RAG Chunk 表
        │   ├── trace-tab.tsx       # 脱敏调用表 + Usage/延迟汇总 + 口径免责声明
        │   └── upload-preview.tsx  # 未启动 Run 时右侧展示完整 Schema 字段画像表
        ├── data/
        │   ├── upload-panel.tsx    # 拖拽上传/加载样例/Schema 确认/导入
        │   ├── semantic-mapper.tsx # 可视化语义映射表单（实体/表/角色列下拉/粒度/覆盖窗口/单位）+ JSON 双向切换器
        │   ├── policy-panel.tsx    # 数据集分页列表 + 语义映射确认 + 指标确认 + 文档摄取
        │   └── manual-task-panel.tsx # 高级手动创建任务（POST /tasks + create_intent 保护）
        └── ui/                     # shadcn/ui 基础原语
```

---

## 4. 本地可信 BFF 代理设计（核心安全机制）

1. **禁止暴露敏感信息**：
   - `src/server/datapilot-bff.ts` 首行引入 `import "server-only";`。
   - 配置文件读取 `process.env.DATAPILOT_WEB_HOST_FILE ?? path.resolve(process.cwd(), "../artifacts/web/host.json")`（拒绝 symlink 与 >16 KiB 文件）；API 基址读取 `process.env.DATAPILOT_WEB_API_URL ?? "http://" + policy.api_host`。
2. **浏览器侧防本机跨站请求（防 Localhost CSRF）**：
   - 校验入站 `Host` 仅允许回环地址（如 `127.0.0.1:<port>` 或 `localhost:<port>`）。
   - 所有 `POST` 请求必须校验 `Origin` 等于同源地址，否则直接返回 `403` 与标准 `ErrorResponse`（`WEB_ORIGIN`）。
3. **路径白名单与防穿越**：
   - 仅允许 `GET` / `POST`；拒绝含 `..`、编码穿越或非白名单路径；**严禁代理 `/session`、`/docs`、`/openapi.json`** 到浏览器。
   - 允许白名单对应 `docs/api-v1-openapi.json` 中的 23 个业务/健康路由（除 `/api/v1/session` 外）。
4. **会话换取与绝不盲重试写操作**：
   - 服务端首次请求前向 FastAPI `POST /api/v1/session` 提交 `X-DataPilot-Host-Key: policy.secret`、`Host: policy.api_host`、`Origin: policy.ui_origin`，解析 `Set-Cookie` 中的 `datapilot_session` 与响应体 `csrf_token`，缓存在服务端单例（带并发互斥 Promise）。
   - 对 **GET 请求**返回会话过期 `403` 时可自动重签一次会话并重发该 GET。
   - 对 **POST 请求**失败或超时，**严禁自动重发**；原样返回脱敏错误，由前端保留 `Idempotency-Key` 交由用户显式重试。
   - 提供显式重连端点（如 `POST /api/dp/_reconnect` 仅清除本地 BFF 缓存并重新检测 `GET /api/v1/health`）。
5. **multipart 与响应透传**：
   - `/uploads` 与 `/datasets/{id}/versions/{v}/documents` 透传原始 `Content-Type`（含 boundary）和二进制流；禁用重定向跟随（`redirect: "manual"`）；透传 `Idempotency-Key`。

---

## 5. 页面与核心交互设计

### 5.1 全局框架（App Shell）

- **顶部模式横幅（高 28px，吸顶）**：
  - `fake`：浅灰蓝条 `演示模式（Fake 决策）· PostgreSQL / MCP / P3 验证均为真实服务 · 本地单用户`。
  - `live`：浅琥珀条 `Live 模式 · 沿用宿主模型配置，执行将产生实际 API 费用`。
  - 右侧：`Durable: PG` 微标签 + API 健康绿点 +「重新连接」按钮。
- **左侧导航栏（宽 256px，`bg-sidebar`，桌面可折叠，移动端抽屉）**：
  - 品牌区 `DataPilot Pro` + 主按钮 `+ 新建对话`（存在未确认 `message_intent` 时禁用）。
  - 主导航：`对话工作台 (/)`、`数据与口径 (/data)`、`历史任务 (/tasks)`。
  - 历史对话列表（`GET /conversations`，最多 30 条，底部注明宿主 TTL 保留边界）。
  - 底部折叠区：`已授权数据集`（支持 `offset/limit` 翻页）+ `诊断与配置 (/diagnostics)`。

### 5.2 控制台首页（`/`）

- 居中单列聚焦布局（max-w-3xl）：
  - 主标题：`SaaS 经营分析工作台` · 副标题：`数据有来源，指标有口径，执行需审批`。
  - 大圆角纯白输入卡：多行输入框（限 2000 字符、阻止 NUL）、左下角 `+` 菜单（上传 CSV/XLSX ≤10 MiB、加载合成 SaaS 样例、上传授权 TXT/MD ≤256 KiB Modal）、右下角字符计数与发送按钮。
  - 3 张示例提问卡片：
    1. `分析2025年10月已支付账单收入`
    2. `查询上个月产品使用量`
    3. `分析客户流失情况`
  - 若尚无已授权数据集或已确认指标，底部显示 3 步上手引导条（直达 `/data`）。

### 5.3 核心左右分栏工作台（`/c/[conversationId]`）

- **桌面端（`lg+`）**：左栏对话与审批流固定 `440px` + 右栏可信分析画布 `flex-1 min-w-0`，各自独立滚动。
- **移动端 / 窄屏（480px 验证无横向溢出）**：顶部 `[ 对话与审批 ] [ 报告与证据 ]` 分段切换条。

#### 左栏：对话与审批流

- 顶条：对话短码、历史翻页（`next_before`）、手动刷新按钮、**有界自动刷新开关**（默认关闭，每 5 秒只读 `GET /tasks/{run}`，最多 12 次，状态离开 `pending/running` 自动停止并提示）。
- 未确认消息意图保护条：挂起时置顶，提供「重试同一消息（复用原幂等键）」与「放弃」。
- 5 类结构化消息卡片：
  1. **用户消息**：纯文本 `whitespace-pre-wrap`（防 XSS）。
  2. **Schema 确认与导入卡（`upload_id`）**：展示文件摘要、需确认列提示、「在右侧查看完整画像」按钮、JSON `overrides` 折叠输入、审阅勾选与 `确认 Schema`、确认后 `受限导入 PostgreSQL`（固定名称 `chat-{upload_id}`）。
  3. **澄清 / 补充条件卡（`draft && !draft.request`）**：展示 `draft.missing`、数据集下拉（联动刷新指标与文档）、指标下拉（含 `不计算指标（仅文档问答）`）、右开时间选择器（标明默认样例日期需核对）、关联文档多选、必选确认勾选 + `补充条件并重新确认`。
  4. **候选待提交卡（`draft.request && !run_id`）**：展示指标/时间/文档摘要与 `notes`，折叠查看 JSON 与调整条件，`提交并等待人工审批`（固定键 `launch-${message_id}`）。
  5. **任务运行与人工审批卡（`run_id`）**：
     - 点击聚焦右侧画布；三状态胶囊分列展示 `status` / `execution_status` / `business_completion`。
     - `awaiting_review` 时拉取 `GET /tasks/{run}/review`，渲染琥珀金高亮 **执行前人工审批卡**：冻结问题、指标/数据集版本/Metric 版本/右开窗口/单位与状态口径、文档 Scope、模型模式与调用/Token 上限与费用提示、必选复选框、`批准执行`（固定键 `approve-${run_id}`）与 `返回修改（先取消原任务）`（固定键 `cancel-${run_id}`，取消后带回原问题编辑）。
     - 节点竖向工作流时间线（`sql` / `rag` / `analysis` / `report`）。
     - 异常与 `RECOVERY_UNCERTAIN` 阻断提示卡（禁自动重发）。
     - `取消任务` / `恢复执行` 按钮（严格遵循状态边界）。
  6. **失效占位卡（`unavailable === true`）**：中性灰提示授权/版本/TTL 已失效。

#### 右栏：可信分析画布（Result Canvas）

- 顶栏：当前会话内 Run 快速切换下拉 + 3 胶囊 Tab（`可信报告` / `证据溯源` / `执行 Trace`）；尚无 Run 且有上传文件时直接展示全宽 Schema 字段画像表。
- **Tab 1 可信报告**：`business_completion` 结论横幅（非 `completed` 直接展开 `missing_requirements`）、精确 Decimal KPI 卡片网格（`tabular-nums`，禁浮点改写）、Recharts 亮色柱图 + 明确口径免责注、安全 Markdown（禁 HTML）、授权原文引述纯文本块（含行号与 Chunk ID）。
- **Tab 2 证据溯源**：每个 Verified Fact 的口径/过滤元数据、7 项 SHA256 指纹网格（一键复制）与「单条核验（`GET /tasks/{run}/evidence/{id}`）」按钮、文档引用定位表。
- **Tab 3 执行 Trace**：用量来源（`mock`/`provider`）、调用数、延迟、固定标明 `remote_telemetry: false` 与 `journal_replay_is_provider_cache: false`、脱敏调用明细表。

### 5.4 数据与口径管理中心（`/data`）

1. **Tab 1：上传与入库** — 拖拽上传 CSV/XLSX 或加载合成样例 → 全宽 Schema 字段画像表（按表切换、筛「需确认」列、查看 `issues`）→ JSON `overrides` 实时校验 + 确认 Schema → 命名导入 PostgreSQL。
2. **Tab 2：语义与指标口径（含可视化映射表单 + JSON 双向切换器）**：
   - 左侧分页已授权数据集列表（`offset/limit`）。
   - 右侧 3 张卡片：
     - **A. 业务语义映射确认（`POST /semantics/confirm`）**：
       - 顶部操作栏：**「可视化表单 / JSON 源码」双向同步切换 Tab** + 「加载合成样例映射建议」（调用 `GET .../sample-mapping`，填充到同一状态，可视化与 JSON 同步更新）。
       - **可视化映射表单**严格对齐 `src/datapilot/semantics/contracts.py` 中的 `SemanticDraft` 与 `EntityMapping`：
         - 支持添加/编辑最多 3 个实体卡片（不可重复）：`invoices`（账单）、`subscriptions`（订阅）、`usage_events`（使用量事件）。
         - 每个实体卡片内：
           - `table_id`：从当前 Dataset 的 `schema.tables` 下拉选择。
           - `fields`（按 `Role` 角色映射列）：从所选表的 `columns` 下拉选择对应规范列名（自动校验同一实体内不可重复绑定同一列）：
             - `invoices` 常用角色：`record_id`、`customer_id`、`amount`、`invoice_date`、`payment_status`、`currency`（可选）
             - `subscriptions` 常用角色：`record_id`、`customer_id`、`start_date`、`end_date`、`termination_kind`
             - `usage_events` 常用角色：`record_id`、`customer_id`、`event_date`、`event_count`、`feature`
             - 同时支持按需添加其余合法 `Role`。
           - `grain`：从所选表列多选（1–3 列）。
           - `coverage_start` / `coverage_end_exclusive`：成对日期选择器（校验两者同空或 `start < end_exclusive`）。
           - `history_complete`：布尔开关。
           - `subscription_identity`：`contract` / `plan_period` / `unknown` 下拉。
           - `amount_storage`（可选）：`minor`（分）/ `major`（元）/ 不适用。
           - `currency_constant`（可选，3 位大写 ISO 如 `CNY`）：与 `fields.currency` 互斥提示。
           - 只读固定展示 `domain_version: "saas-1"`、`timezone: "UTC"`、`null_policy: "reject_required"`。
       - 底部必选勾选框「我确认该业务映射与观察范围，未将账单收入当作 MRR」+ `确认业务映射` 按钮。
     - **B. 指标口径确认（`POST /metrics/confirm`）**：选择 `metric_id`、`semantic_version`、`currency`、`paid_values`、`churn_values`、`non_churn_end_values`、`feature`（仅 `usage` 可填），审阅勾选并提交。
     - **C. 授权文档摄取（`POST .../documents`）**：上传 `.txt`/`.md`（≤256 KiB）+ 必选本地 Embedding 与只读检索授权勾选 + 下方展示当前快照关联的 `GET /corpora` 清单。
3. **Tab 3：高级手动任务（`POST /tasks`）** — 多指标、日期窗口、`active_subscriptions` 自动映射 `as_of`、审批开关、完整 `create_intent` 挂起保护。文档与跨来源任务在对话中选择文档用途、核对有限目标合同并完成确认。

### 5.5 历史任务（`/tasks`）与系统诊断（`/diagnostics`）

- `/tasks`：拉取 `GET /tasks` 最近 30 个授权 Run，左侧列表选择后右侧直接复用 `ResultCanvas` 展示完整状态、报告、证据与 Trace。
- `/diagnostics`：拉取 `GET /health` 展示当前模式、Durable、Telemetry 和本地单用户状态。可信本地宿主可从预配置目录切换模型 Profile，选择 Live 时必须确认费用。

---

## 6. 接口防坑与硬性验收清单

1. **后端真值参考文件**（实施前必读）：
   - `docs/api-v1-openapi.json`
   - `src/datapilot/web/contracts.py`（注意 `DatasetView.dataset_schema` 的 JSON 别名是 `schema`！）
   - `src/datapilot/web/chat_contracts.py`
   - `src/datapilot/semantics/contracts.py`
   - `src/datapilot/web/app.py`、`src/datapilot/web/client.py`
2. **所有 DTO 均为 `extra="forbid"`**，绝不向后端提交未定义字段。
3. **验证与测试必须真跑并报告真实输出**：
   - `pnpm exec tsc --noEmit`、`pnpm lint`、`pnpm build` 通过；
   - BFF 与前端单元/安全测试（Vitest 或 Node test）：覆盖路径白名单、目录穿越拒绝、跨 Origin 拒绝、POST 不自动重发、Host Secret 不泄露、`creation_intent` 幂等保护、`SemanticDraft` 可视化与 JSON 双向同步、Markdown 防 XSS；
   - 若本地 PostgreSQL/FastAPI 可启动，运行 `fake` 模式真实端到端联调（不调用付费 Live 模型），核对加载样例 → Schema 确认/导入 → 语义与指标确认 → 对话提问 → 人工审批 → 300 CNY Verified 报告/Evidence/Trace → 追问对比九月；
   - 检查 `git status`，确认未修改任何禁止触碰的后端/迁移/测试/P7 冻结文件。
