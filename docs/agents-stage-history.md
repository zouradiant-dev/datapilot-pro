# DataPilot Pro 阶段封存与历史授权归档

本文件完整归档原 `AGENTS.md` 与 `AGENTS.en.md` 中按日期追加的阶段性准入、修复、候选快照哈希、STOP、`not_run` 与封存授权记录。所有历史批次范围、数字、限制与封闭许可均按原记录时间理解，不删除、不改写、不美化，也不作为新的付费执行或推送授权。当前常驻开发约束与协作规范见根目录 [AGENTS.md](../AGENTS.md) 与 [AGENTS.en.md](../AGENTS.en.md)。

---

## 2026-11-07 正式业务质量验收

455 文件 v4 候选的 48k 正式 Live 已完成并封存，严格分和业务分均为 60/60，边界均为 42/42。验收、工程范围和账单状态见 `docs/research/p7-formal60-48k-acceptance.md`。负责人决定暂停独立消融并收尾 P7 本地交付，Claude Code 产品对照已移出交付范围。单批许可已关闭。以下各轮范围与状态按原日期理解。

## 2026-11-06 收口修复与业务验收边界

负责人要求按建议继续零付费修复、工程验证及后续业务验收准备，见 `docs/research/p7-closeout-repair.md`。当前分段 Live 观测完整，选取结果为 56/60、边界 33/37；29/32 数值目标已完成且 29/29 正确，发布引用 34/34 核验通过。混合 18k／36k 结果与工程测试不能作为新的独立业务验收。

新候选使用专用 ReportPlan 表达已审批的非空有限目标，拒绝 unsupported 与非空任务矛盾；新准入必须验证实际 build/verify_report 及逐字事实是否发布；预算 Profile 评分重新鉴签并核对当前记录、预期 Profile 和 usage，保留旧评分及早期失败。预算视图检查只是原 Gateway 原子预留之前的诊断，不产生执行权限。

XSRC-010／015 的独立事实角色修订仅为提案；原题、partial Gold、两层 causal_requested、指标与来源 pin 不变。未经具体采用不得重用旧 attestation。新付费 Dev、正式独立集合及消融仍各自需要准入与明确授权。历史 447 快照、成绩、Gold、Seal、STOP 和所有现有实例保留，不自动提交或推送。

## 2026-11-06 首批双检索预算修复

负责人在新 60 题首次 Live 停止后明确要求修复，范围为零付费工程修复与验证，见 `docs/research/p7-first-batch-budget-repair.md`。新候选为 447 文件，Manifest SHA256 `9853cbf471c851ef7b43314913dab1b63691562d2fe5461005e0ec1125c911d3`；相对旧 444 仅修改 ContextManager 并新增三个公开测试文件。

- 首个已闭合工具批次有预算或尺寸压力时，先压紧合法 JSON，再以同一模型视图中更早的完整预览引用重复文档；完整顶层字段 overrides 保留查询差异，展开结果必须按严格 JSON 类型与原反馈完全一致。AI/Tool 配对、可信前缀、原始工件及权限保留，未扩展多轮 L1–L4，也未增加模型调用、降低估算或提高预算。
- Python 3.11/3.13 非集成各 1524 passed、真实隔离 PG/MCP/Journal 各 13 passed；固定生产镜像只读挂载测试工具后五项控制通过。测试只使用新 55455 合成实例，Provider 为零，旧实验库未写入。
- 原 444 快照、Gold/合同/Seal 与旧批次 23/24 Runtime 加 6 宿主拒绝、固定 29/60、30 not_run、STOP/关闭许可均保留。新工程候选不代表已测得 Live 改善，不沿用剩余额度续跑，不推送。

## 2026-11-05 新 60 题统一准入

最新审计修复：负责人授权处理现有工作审计的四项缺口，范围为零付费源码修复、双版本回归、固定镜像与隔离真实 PG/MCP 验收及新候选身份对齐，见 `docs/research/p7-audit-four-fixes.md`。L4 摘要与最大合法 follow-up 始终原子预留；模型只返回已有决策 ID，数量按原 ContextSummary 最多八项验证；benchmark、HTTP 和恢复探针统一该协议。当前候选以该报告 JSON 和新工程 Seal 为准，旧 v12/v14、入口原件及历史成绩保留。修复 Dev 已有 8 strict／1 blocked／1 not_run 的后续真实记录；009 冻结、010 不自动补跑。本次授权不包含新 Live、旧 Run 重发、正式新合同采用、全量 Holdout 或推送。

后续状态：负责人分别授权的 v1/v2 Live 已结束；v1 为派发前导入故障、零调用，v2 为 Runtime 45/54，加 6 宿主拒绝后 51/60（85%），业务 Gate 未通过。新授权只推进完成合同、九例后分析与零付费闭环，见 `docs/research/p7-completion-contract-closure.md`。e61b2a8、433 文件旧快照、正式 Gold/Seal/STOP/签名原件保留；新工作副本不能套用旧许可，不推送。以下准备记录按其发生时点理解。

再后续，负责人授权先处理发布与解释缺口、再处理双来源，仍限零付费：新增显式 evidence-reasons-v1 和 BGE SourceGoal/source-goals-v1（宿主审阅、最多两部分、绑定原授权来源、两次查询、阈值不降），原字段默认序列化保持；新评分适配器单独版本化，不修改旧评分器或复评提高正式成绩。详情 `docs/research/p7-publication-retrieval-repair.md`。这是受控问题分解的新策略，不能冒称原自由查询配置或模型自主分解的成绩；实际新合同、候选、评分与 Live 需分别准入。上一轮 437 文件快照及收口原件精确保留。

- 负责人明确采用 60 题统一合同并授权两份精确单文件索引追加；另行授权按固定原件与 pin 重建缺失的合成 PG 实例。新卷恢复 8 个 Dataset、7 项语义定义、63 项指标版本及 9 份原索引，全部静态 pin 一致；不重建历史 Run/Journal，不删除或重置其他实例。
- 20 道 SQL 完整语义、36 份文档合同、53 项逐字证明已确认；60/60 只读准入通过（54 运行绑定、6 真实宿主拒绝）。原题、已接受 Gold、历史 Freeze/Seal/STOP 保留。
- 新候选 433 文件，Manifest SHA256 `ef6c8afd433e72b8543a97b6be749cc51dca54f19278631de1a3ee63272afada`。新增显式 `retain_source_context` 允许 insufficient 来源背景保留，不把缺失事实或原文引述升为业务结果；默认行为不改。宿主适配器为 `p7-new-holdout-host-v3`，底层历史评分文件不改。
- 双版本非集成各 1458 passed、原生签名评分各 3 passed；故障恢复 35、运行适配器控制 22、实际容器独立公开 Dev 三条均通过。新 Seal 及 54 Run 的有界 Live 提案已准备，付费 Live 未授权、未启动。
- 负责人明确只保留本地，不推送；不得重试此前推送或用其他方式上传后续包含这些改动的提交。本轮详情见 `docs/research/p7-new-holdout-formal-admission.md`；不要将工程控制或 Gold 预期当作 Holdout 业务成绩。

## 2026-11-05 十题合同修复

- 负责人授权处理十题合同缺口，并明确接受五项新的完成状态修订；新 revision-02 只改变五条 expected_status，其余题目/数字 Oracle/来源/禁止行为约束保持。原 revision-01、此前十一题接受记录及旧 Gold/Freeze/Seal/STOP 不覆盖。
- 五题保留 Gold 补齐合同，另五题以独立审批接受状态修订；合并前轮后为 34 份可确认合同提案、2 份精确单文件来源待准入、4 份仅宿主拒绝。合同采用、索引物化、正式 Seal/原生准入和付费 Live 仍分别处理。
- 报告新增显式 UnboundMetricGoal 与 evidence_only 必需引用，不创建虚假指标定义/Worker，不将引用算作 verified 业务结果。默认旧序列化及原 v2/v3 评分文件不改；新 Holdout 宿主适配为 `p7-new-holdout-host-v2`。
- 新候选为 432 文件，Manifest SHA256 `bf250c0febe542018ead419e422ddff5325b02e89f6f0bdd847c1cfa5c538a90`。直接从快照运行双版本非集成各 1449 passed、原生 PG/MCP/Journal/Collector/签名评分各 2 passed；公开脚本模型，真实付费调用 0。测试仅使用新 55453 实例，未连接旧 Holdout 业务库。详情见 `docs/research/p7-ten-contract-gap-repair.md`。

## 2026-11-04 推进补充

- 负责人随后授权执行“文档合同的完整语义审阅”，本轮 40/40 已完成：24 份可确认提案、2 份精确单文件来源准入待补、4 份仅宿主拒绝、10 份语义/完成状态缺口。不得将审阅数当业务通过数，或为匹配 Gold 添造未完成目标。原题、已接受的 11 题修订/Gold、历史冻结与 430 文件候选保留；合同确认、索引写入、正式 Seal/原生准入及付费 Live 不由本次语义审阅自动批准。详见 `docs/research/p7-document-contract-semantic-review.md`。
- 前轮工程与 053 已收口后，负责人以“进行”同意继续提交/推送当前候选、新 60 题正式适配与 Gold 审阅材料，以及独立消融协议/新 Dev 草稿准备；允许与远端 CI 并行。`4460009` 已提交/推送。该授权不包含新 60 题或消融的付费调用、自动批准新 Gold/有限目标合同。最新记录见 `docs/research/p7-new-holdout-formal-preparation.md`。
- 随后负责人明确“接受这 11 题的修订及 Gold 提案”，只接受 revision-01 的 11 题变更。追加审批回执，保留原始 PENDING、原题/原 Gold；文档合同、P3 定义变更及付费 Live 未随之批准。见 `docs/research/p7-new-holdout-revised-gold-approval.json`。
- 当前状态入口为 `docs/current-status.md`。负责人明确授权收拢当前候选、补齐公开评测测试和 CI 范围、进行隔离工程回归；不要求所有独立准备都等待完整 CI PASS。
- 单独授权的 053 新 Run 已完成：v3 严格通过、partial，4 次真实调用／7,139 Token、unknown=false，STOP 已写入且 1/1 Run 许可已消费。原十题 v2 的 9/10 不改写；详见 `docs/research/p7-053-current-candidate-live-results.md`。不得沿用本次余量重跑。
- 新 60 题应使用工程修复后的候选与修复后的评分；当前已做独立候选绑定及只读来源预检。负责人随后明确：新 60 题正式 Live、独立消融实验准备留到本轮收口之后再讨论，不在本轮继续启动。
- 旧 Freeze/Gold/Seal/STOP 保留。以下各阶段 not_run、仅离线 Scorer、旧 CI 等限制与数字按其历史批次理解；不据此抹去后续已授权实现，也不把历史授权扩大到新的付费批次。

## P7 Qwen MCP Lifecycle 与 Migration Phase 1 阶段记录

- Qwen 仍为显式 opt-in，默认 BGE 不变。`rag_session` 先校验固定解释器/依赖与授权索引，再经宿主专用 `prepare_embedding` 显式加载及预热；就绪上限 60 秒与单次 MCP 调用 10 秒分别计时，不允许 lazy Search 预热、静默 CPU 回退或自动重试。
- 独立环境只能由固定 `.venv-qwen`、平台锁和显式 `qwen_runtime --install` 绑定，模型不能选择解释器、路径或初始化工具。子进程用 `-I` 和固定源码引导，只携带 RAG Reader；不得引入 Provider、管理员、Registry 或 Durable 写凭据。
- 只复用原 stdio：同会话模型/Goal 缓存、同部署数据库一个 PG 容量锁、客户端最多两个待准入 Qwen 会话；资源不足失败关闭。该锁不是跨数据库/跨主机全局 GPU 调度器。退出/超时/取消只清理 OS 验证的自有子进程；Linux 绑定父进程退出信号，不改变 Journal/Checkpoint/unknown-outcome 或业务完成标准。证据与未通过项见 `docs/research/p7-qwen3-mcp-lifecycle-reliability.md`。
- ADR-017 与 `docs/research/p7-qwen3-embedding-migration-phase1.md` 记录显式实验 profile。默认仍为原 BGE 512/ONNX；Qwen 1024 的 CPU-FP32/CUDA-FP16 只由可信 RagScope 绑定，模型/精度/校准策略/IndexVersion 不得混用。0008 只增新表，不改历史迁移；当时只对新隔离库执行，不自动迁移生产或切换 Web 默认。

## P7 Gate 1、Gate 2 与独立业务 Holdout 历史边界

- **Gate 1（`docs/p7-gate1.md`、ADR-016）**：默认 ChatService 仍为原 Rule-only；59 条意图 dev 与 59 条 sealed Holdout 分离；当时只实测获授权的 12 条 dev，两策略合计 13 次/11,783 Token。候选源码、Prompt/profile/规则/数据 hash 在 candidate-freeze 中固定；`holdout_authorized=false`。
- **Gate 2（`docs/p7-gate2.md`、`docs/research/p7-gate2-plan.json`）**：59 条合成意图 Holdout 首次评测，Rule-only 46/59、LLM-only 58/59、Hybrid 57/59；实际 67 次/59,640 Token，10 个冻结批次完成，授权结束。原 50 条业务任务为已观测 dev，不当独立业务 Holdout。
- **Gate 2B 准备与 2026-10-25 Live / Scorer 离线审计**：
  - `docs/research/p7-independent-business-holdout.json` 仅公开数量、版本提案和哈希；完整问题、Gold、来源和 canary 留在忽略的 `artifacts/p7/business-holdout/sealed-business-final`。
  - Gate 2B 容器 `datapilot-p7b-postgres-1`（端口 55440、`datapilot_p7b`）物化 13 个 Dataset 与 5 个原 index；原包 7 条 Document 子集 pin 通过五个精确子索引兼容（`docs/p7-gate2b-v2.md`）；P3 去重 34 项中批准登记 A/B 32 项，C 两项禁止登记；随后获准最小修复 NUMERIC 定点序列化（`docs/p7-numeric-serialization-fix.json`）。
  - 2026-10-25 首次 Live 在 `bh2-031` 预算预留失败后安全停止：观测 31/60（28 Runtime + 3 宿主拒绝），严格通过 25、未通过 6、`not_run` 29；61 次真实调用全部已结算、无 unknown（见 `docs/p7-gate2b-live.md`）。
  - 2026-10-25 后续离线审计仅允许 Scorer 版本键修复（见 `docs/scorer-audit.md`）：旧 v1 25/31 保留，离线复评 v2 26/31 不是新 Live，原 Campaign 不重启或续跑。
