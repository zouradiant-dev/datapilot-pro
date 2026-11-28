# P11C 可缓存任务与验收

当前只覆盖可信宿主确认的单项 CNY `paid_invoice_revenue` 测量。按问法精确和结构精确缓存均已接入本地 Web，默认关闭。v2 封存矩阵跨源码快照累计通过 99 组。v1 BGE 语义候选未通过预登记正例准入。P11B 的真实备用供应商和签名拒绝协议支持单独列为 `not_run`。[缓存与撤销 ADR](adr/0022-evidence-safe-cache-revocation.md) · [结构精确 ADR](adr/0023-reviewed-structural-cache.md)

## 允许复用的业务结果

| 检查项 | 首版准入 |
| --- | --- |
| 入口 | 可信宿主确认的单目标 `ReportScope`，固定 owner、一个已导入且可重新证明新鲜度的 uploads Dataset 版本、一个原生 `MetricRequest`。完整请求相同，包含原 `goal_id` |
| 指标与时间 | `paid_invoice_revenue`，`intent=measure`，已审阅的 CNY 口径，明确 DATE `[start, end_exclusive)`，仅使用原支付状态、币种和金额单位定义，无额外筛选或维度 |
| 填充 | 经原 P3 封闭配方、独立复算和六层 Verification 得到 `verified`，原 Evidence／Verification 与 Report 均已提交且可读，业务状态为 `completed`。已核对源 Run 无未决派发。只保存引用 |
| 读取 | 当前请求重新获授权，结构键一致，来源投影、P3 证明、TTL 和撤销守卫全部通过。原报告构建器用原验证引用重新生成数值及可选确定性图表，保留原 Evidence 身份和观察时间 |
| 范围外 | 多指标、普通自由 SQL、可变 SaaS 表、无窗口或相对日期、额外过滤、USD／换汇、因果和开放式解释、RAG／跨源、审批或写操作、部分／不可用报告以及不确定调用 |

精确缓存使用宿主核准表述的摘要。语义只比较经宿主确认、已绑定到同一完整业务请求的短表述。2026-11-09 使用固定本地 BGE 512 维 ONNX、原查询前缀、余弦阈值 `0.80` 和 `top_k=3` 复算。POS-02 为 0.801123，POS-03 为 0.789333，预登记正例仅通过 1／2。原矩阵及阈值保留，语义候选未接入。完整得分和模型哈希保存在本地 `artifacts/p11c/SEMANTIC-POSITIVE-PROBE-V1.json`。[嵌入规格](../src/datapilot/rag/models.py) · [原 P3 指标规则](semantic-metrics.md)

## 精确缓存开关与发布

在隔离库使用 `datapilot migrate` 应用 0012，在可信 Web host JSON 中设置 `"exact_metric_cache": true`，然后创建新任务并通过原审批入口。审批将当前 Web 会话和 Dataset 授予世代绑定到 Run。精确候选存在时，由宿主按单指标和报告生成固定任务图；原 P3 执行节点复核候选。可确认的陈旧候选回到当前 P3 计算，未知结果按原 Journal 阻断。最终 Web outbox 确认与授权／来源／TTL 检查处于同一短事务；确认提交前，Web 不提供缓存报告。复用值仍来自原 Evidence，业务报告继续走原验证。[迁移 0012](../migrations/versions/0012_exact_metric_cache.py)

关闭开关使新任务走原路径。开关参与宿主策略绑定，已有任务的恢复按原策略一致性约束执行。当前缓存只记录私有引用与校验元数据，TTL 为 15 分钟或审批会话及 Run 先到期的时间。同键过期行可更新；达到硬容量后暂停填充。[受限降级](degradation-policy.md)

## 过期维护

使用既有 `datapilot_maintenance` 角色。命令默认只给出过期条目数和计划哈希。执行时须指定审阅及当前计划哈希。服务用 PostgreSQL 时间复核过期，并与填充共用事务锁；计划变化会中止，成功后写入现有维护审计。操作范围仅为缓存引用。

```powershell
uv run --locked datapilot-web cache-retention
uv run --locked datapilot-web cache-retention --execute --reviewed --confirm-hash <PLAN_SHA256>
```

## v1 零付费准入

使用全新隔离 PostgreSQL 17／pgvector 与真实 MCP，按矩阵生成独立合成数据和 Oracle。运行缓存关闭、精确缓存、精确加语义三组，等额模型预算与同一份宿主输入。P11B 可用性故障只由本机 HTTP Mock 注入。伪造满分相似度用于定向验证后置门禁；语义正例须走实际固定 BGE。计时分开记录候选、证据复核和端到端，并报告模型调用、Token、P3 新增证据、缓存体积及命中原因。原 P3 指标计算本身可无模型，任何模型调用差额须按实际观察填写。另用只读结构键命中率作诊断，量化向量候选相对结构精确匹配能否带来增益。

矩阵保留为预登记测试合同。语义离线正例未通过，完整三组对照为 `not_run`。精确切片及后续零付费控制单列。[用例与通过条件](research/p11c-zero-paid-admission-matrix.json)

2026-11-08，真实 PostgreSQL／MCP 定向验收 11 项通过，其中精确缓存 8 项，原路由与缓存关闭的原 Web 路径 3 项。固定合成请求在本机 HTTP Mock 的冷路径为 1 次调用、30 Token，精确命中为 0 次、0 Token，原 P3 引用保持一致。同版本改写（含汇总值不变）、伪造证据哈希、日期变化、撤权与重新授予、发布前到期和未知结果恢复均已验证。Python 3.11／3.13 非集成回归各 1,661 项通过，外部供应商调用 0。定向结果及源码绑定位于本地 `artifacts/p11c/EXACT-CACHE-RESULT.json`。

使用与 P11A／B 相同的隔离 PG 角色与环境变量，保持 `DATAPILOT_RUN_LIVE_TESTS=0`，应用 0012 后运行 `uv run --locked python -m pytest tests/test_exact_metric_cache_postgres.py`。HTTP 对照端点由测试在环回创建。

2026-11-09，两种可用模式的固定请求各跑两次。关闭缓存共 2 次 Mock HTTP、60 Token，开启精确缓存共 1 次、30 Token。原生回归累计 34 项通过，其中 15 项 P11C 控制、19 项 P11A／B 回归。缓存维护夹具的首轮 SQL 参数绑定错误已修正，复验通过，两轮源码仅有该测试文件差异。双版本非集成各 1,661 项通过。外部供应商调用为 0。v1 含 BGE 的完整三组对照及向量候选相对结构键的增益仍为 `not_run`。[本地运维验证汇总](../artifacts/p11c-operations-20261109/OPERATIONS-RESULT.json)

受限降级和清理可在同一隔离环境运行 `uv run --locked python -m pytest tests/test_p11c_operations_postgres.py`。

## v2 结构精确缓存验收

2026-11-09，使用隔离 PostgreSQL 17／pgvector、真实 scoped MCP、原 P3／Verifier／Report 和环回 HTTP Mock 完成本地工程验收。封存协议为 33 个用例 × 3 种模式，覆盖 18 个正例组合、66 个安全组合和 15 个运维组合。协议 SHA256 为 `54c66bb4e51477b47af33a94c2679d5922d79fa6ca637b9ce0d233f7a9bec019`，保留原预登记文件。[封存矩阵](research/p11c-structural-cache-admission-v2.json) · [结构精确 ADR 与操作命令](adr/0023-reviewed-structural-cache.md)

| 执行批次 | 新增通过 | 首轮中断及复验 | `SOURCE.json` SHA256 |
| --- | ---: | --- | --- |
| 历史矩阵 `s7-r1` | 36 | `SAFE-07/off` 的新版本导入夹具使用了错误的 Dataset 名称 | `bb42b327d840d919ea7148cfd6def66a01a7665a126dad44f771012c5c6a3fc4` |
| 历史续跑 `s7-r2` | 33 | `SAFE-07/off` 复验通过。随后停在 `SAFE-18/off`，范围未覆盖客户筛选仍标为 `completed` | `768b9be8d177da17409baa4ca3ca9c201dd04bfc0a3e4582974737770831d6a1` |
| 修复后定向复验 `retest-r1` | 1 | `SAFE-18/off` 的六个分支通过 | `a1498395382e6b0d921e62b369690c1cf96d6449ef6d1b2ca18fc22cdc7c834d` |
| 修复后续跑 `remaining-r1` | 18 | `OPS-02/wording_exact` 的夹具用 Web 角色清理测试条目，PostgreSQL 按权限拒绝 | `a1498395382e6b0d921e62b369690c1cf96d6449ef6d1b2ca18fc22cdc7c834d` |
| 修复后续跑 `remaining-r2` | 11 | 夹具用现有维护角色清理本用例创建的键。复验 `OPS-02/wording_exact` 并完成最后 10 组 | `4e4bfac85a5f79daada53243a1ee49f3a20e5a6b178f1fdfdf72de5705a41f6f` |

**最终跨源码快照累计通过 99 组，0 失败、0 跳过、0 未运行。** 历史 69 组原样保留，修复后单独复验 `SAFE-18/off`，其余 29 组续跑通过。五批记录对应四份源码／夹具清单和两个产品源码状态。原失败和首轮中断原件保留。单一源码快照的完整矩阵未运行。续跑汇总 SHA256 为 `8b2fb261c934f4af95b08f4aff1748c13bae6f2cea3d9c0df81cded7983a743b`。[本地续跑汇总](../artifacts/p11c-safe18-20261109/SAFE18-CONTINUATION-RESULT.json) · [历史矩阵汇总](../artifacts/p11c-journal-20261109/JOURNAL-REPAIR-RESULT.json) · [原停止记录](../artifacts/p11c-journal-20261109/MATRIX-STOP.json)

四个独立改写正例 `POS-02` 至 `POS-05` 均由结构缓存有效命中，关闭缓存和按问法精确组均重新计算。相对按问法精确组，结构组在这四个配对新增 4 次有效命中，暖路径合计少 4 次环回调用、120 Token 和 4 条新增 P3 Evidence。`POS-06` 为冷进程重复控制，单列。[本地正例观察日志](../artifacts/p11c-journal-20261109/s7-r1/MATRIX-OBSERVATIONS.jsonl)

`OPS-05` 对每种模式使用相同问法的两个独立 Run。下表调用和 Token 为冷暖合计，时延为每组一次本机暖请求观测。

| 模式 | 环回 Mock 调用 | Token | 暖路径新增 P3 Evidence | 暖端到端耗时（ms） | 命中后 scoped MCP 复核（ms） |
| --- | ---: | ---: | ---: | ---: | ---: |
| 关闭缓存 | 2 | 60 | 1 | 17101.26 | 不适用 |
| 按问法精确 | 1 | 30 | 0 | 16586.08 | 30.98 |
| 结构精确 | 1 | 30 | 0 | 15585.77 | 30.66 |

授权撤销、授予世代及回执撤销专项共 7 项通过，Journal 恢复及缓存命中专项共 15 项通过。修复后 Python 3.11／3.13 非集成回归各通过 1,677 项。定向与非集成结果均单列。外部供应商调用为 0，验收范围限于可信本地单用户、预登记合成用例和上述指标。[本地专项汇总](../artifacts/p11c-journal-20261109/JOURNAL-REPAIR-RESULT.json) · [本地运维观察日志](../artifacts/p11c-safe18-20261109/remaining-r2/MATRIX-OBSERVATIONS.jsonl)
