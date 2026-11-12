# P11 交付审阅清单

初次审阅日期为 2026-11-09，2026-11-10 补记 P11D 本地收尾。基线为分支 p7-engineering-candidate-v1 的提交 4bf49ab49a3e81709902b62a75fe018870fc6a12。原盘点时暂存区为空，20 个已跟踪修改及 76 个未跟踪文件按下表归属复核。原 P7 文件继续留在工作区。

## 文件与阶段归属

| 分组 | 本轮盘点内容 |
| --- | --- |
| 共享运行时代码，19 个已跟踪文件 | src/datapilot/config.py、llm/provider.py、orchestration/{coordinator,loop,model}.py、persistence/{backend,inspection,journal,retention,session}.py、reporting/service.py、web/{app,chat,chat_routes,cli,config,service,store,worker}.py。多阶段共用的文件按 diff hunk 与调用链复核 |
| P11A 新增文件 | 0010 路由元数据迁移、llm/routing.py、test_model_routing.py、test_model_routing_postgres.py、ADR-020 与 llm-gateway-routing.md |
| P11B 新增文件 | 0011 健康与签名拒绝迁移、llm/failover.py、persistence/provider_health.py、test_provider_health.py、test_provider_failover_postgres.py、ADR-021 与 llm-gateway-failover.md |
| P11C 新增文件 | 0012 缓存与授予世代、0013 结构回执迁移、web/metric_cache.py、test_exact_metric_cache_postgres.py、test_structural_metric_cache_postgres.py、test_p11c_{operations,publication_guard,journal_cache}_postgres.py、test_web_metric_scope_gaps.py、ADR-022／023、degradation-policy.md、semantic-cache.md 及两份 research/p11c-* 封存协议 |
| P11D 新增文件 | 0014 现有 outbox 的队列及时间字段、web/{service_policy,service_quota,service_observation,slo}.py、test_{service_policy,service_slo,p11d_capacity_postgres}.py、ADR-024、service-tiers.md、slo-sla-policy.md、llm-gateway-evaluation.md 与 research/p11d-local-capacity-summary.json |
| 共享交付状态 | docs/roadmap-v2.md 同步 P11A–D 的本地验收边界 |

迁移按 0009 → 0010 → 0011 → 0012 → 0013 → 0014 递进。旧迁移保持原样。审阅边界按 P11A → P11B → P11C → P11D 组织，阶段之间的共享文件按依赖拆审。私有运行产物、Docker 卷、凭据和 P7 封存原件留在各自原位置。若后续需要形成 Git 交付，先审阅选择的完整文件和共享 hunk，再核对索引范围。

## 验收证据

| 阶段 | 已核对的范围 | 结果 |
| --- | --- | --- |
| P11A | 固定镜像原生定向及分片集成 | 定向 17 通过。集成 379 通过、62 个 CUDA／Qwen opt-in 跳过。早期串行停止原件保留 |
| P11B | 真实隔离 PG／MCP、环回 Mock、签名拒绝与未知结果 | 最终原生 17 通过。集成跨快照 396 通过、62 跳过。真实备用切换及 Live 为 not_run |
| P11C | 缓存关闭、按问法精确、结构精确三组 | 69 历史通过 + SAFE-18/off 修复后复验 1 + 续跑 29，跨源码快照累计 99 个唯一组合通过。原停止与夹具失败单独保留。v1 BGE 在 0.80 阈值下 1／2，向量准入未通过 |
| P11D | 真实隔离 PG／MCP 与环回 Mock 下的本地准入、争抢、恢复及观测 | 本地验收完成。原生基线、观测修复与最后三项补验各自留证。真实供应商验证与生产合同型 SLA 分列 |

P11A 原汇总 SHA256 为 95116760a190755fd5210fc6a112592c7389a82d234674d921522b3fcb0c48df，P11B 为 6d32f2d28fcc9ba6da9179b14966cca43c53afa96976ec7c0dd9762c8b694baa。P11C 续跑汇总为 8b2fb261c934f4af95b08f4aff1748c13bae6f2cea3d9c0df81cded7983a743b，P11D 可公开的本地合成汇总为 a2f5956efff300113303c9cc3f56336bcc10787967ad1b8c3f402e45286f2cc2。[P11A 汇总](../artifacts/p11a/MATRIX-RESULT.json) · [P11B 汇总](../artifacts/p11b/MATRIX-RESULT.json) · [P11C 汇总](../artifacts/p11c-safe18-20261109/SAFE18-CONTINUATION-RESULT.json) · [P11D 汇总](research/p11d-local-capacity-summary.json)

2026-11-09 的 P11D 基线为 8 项原生和 2 项默认兼容通过。早期 `r2` 的合成夹具遗漏由 `r3` 单项复验闭合，双 Python 非集成各 1,703 项通过。两份源码清单的差异限于 P11C 合成输入与路线图，证据归属各自快照。[r2 原记录](../artifacts/p11d-capacity-20261109/r2/RESULT.json) · [r3 复验](../artifacts/p11d-capacity-20261109/r3/RESULT.json)

### P11D 本地收尾封存

复核 `r11`、`r12`、`r13` 的源码清单、JUnit、原始观测及清理回执。每批核对 818 个源码成员，其中 143 个产品及迁移成员与 `r6` 和当前工作区逐字节一致。`r11` 与 `r12` 使用同一快照，`r13` 仅修订超时用例的测试断言。原始记录分批保留，封存清单绑定 35 份文件及其 SHA256。清单 SHA256 为 `6c936f34cd20eca9551b1f073619ef297f6c70d9cbe60550ea7eb0339afc388b`。[本地收尾封存](../artifacts/p11d-capacity-20261109/LOCAL-CLOSEOUT-SEAL.json)

| 验收边界 | 结论 |
| --- | --- |
| 本地验收 | `passed`。持续争抢、同策略域并发恢复、原生非零错误预算 3 项通过。原单进程恢复兼容另计 1 项通过。最终所需用例失败、跳过和未运行均为 0。历史 `r12` 的 1 次断言失败和 1 项未运行保留，`r7`～`r10` 启动中止均无用例执行。外部模型调用为 0。[最后补验](llm-gateway-evaluation.md#最后补验) · [观测修复](slo-sla-policy.md#观测修复复验) |
| 真实供应商验证 | P11D 的真实 DeepSeek 与真实备用供应商均为 `not_run`。 |
| 生产 SLA | 合同型 SLA 为 `not_implemented`，生产容量实测为 `not_run`。正式承诺另需现场准入、运行证据与合同审阅。 |

## 合入前审阅发现

1. **离线宿主的队头可占住空闲容量。** 当全局槽位为 1、离线宿主留下排名第一且仍未超时的命令时，全局查询只返回该命令。其他在线宿主再按各自 owner 过滤，拿不到可执行项，直到队头超时或原宿主恢复。当前负载验收使用的是持续在线的测试宿主。后续启用多宿主时应验证消费方租约或受信统一派发，并加入空闲槽与离线队头并存的反例。此项为静态调用链发现。[全局候选](../src/datapilot/web/service_quota.py#L98) · [宿主候选过滤](../src/datapilot/web/store.py#L686)
2. **容量统计以统一启用服务策略为前提。** 同一 PostgreSQL 中若混跑旧版或关闭 service_policy 的派发者，其 Worker 不持有全局槽，相关活动行也不进入分级占用统计。当前交付只能把全局容量解释为参与同一策略的宿主集合。扩大部署范围前需阻断混合容量域或证明原子纳管，并测试停用和滚动切换。此项为静态调用链发现。[开关绑定](../src/datapilot/web/store.py#L44) · [全局槽位](../src/datapilot/web/worker.py#L72)

发布审阅还需核对生产保留期间的迁移回退。0010–0014 均拒绝自动降级。停止新任务使用新策略时，保留历史行和原恢复身份。现有本地证据与上述发布风险分别记录。此次审阅只整理清单和检查证据。

2026-11-09，P10A 在独立真实 PostgreSQL／MCP 夹具中复验上述两项。消费方断开后，在线宿主取得空闲槽。首次启用发现无策略 Worker 在途时拒绝启用，随后启用的容量域拒绝无策略准入和派发。早于守卫的进程需先退出容量域。证据与适用范围见[租户隔离验收](tenant-isolation.md)。
