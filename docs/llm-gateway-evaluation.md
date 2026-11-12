# P11D 本地分级容量评测

本阶段在可信本地宿主及模拟身份上验证分级准入、现有 Durable 派发与证据门禁。Basic 和 Pro 是测试配置名。P10A 的生产多租户身份与 RLS、P10B 的生产安全与灾备尚未验收，合同型 SLA、生产计费、分布式配额和公网安全均为 `not_implemented`。[路线图](roadmap-v2.md) · [服务等级](service-tiers.md) · [SLI 与 SLO](slo-sla-policy.md)

## 已验收的前置能力

| 阶段 | 采用的证据 |
| --- | --- |
| P11A | 固定 Linux 镜像定向验证 17 项通过。全 Linux 集成矩阵 379 项通过、62 项 CUDA／Qwen opt-in 跳过。备用供应商真实 smoke 为 `not_run` |
| P11B | 最终 17 项原生用例通过。隔离 PostgreSQL／MCP 及双环回 HTTP Mock 证明发出前绕过熔断、签名拒绝后受控切换及未知结果停止。真实备用切换为 `not_run` |
| P11C | 99 个组合跨源码快照累计通过，由历史 69 组、修复后复验 1 组及续跑 29 组构成。v1 BGE 语义准入仍未通过 |

[P11A 路由验收](llm-gateway-routing.md) · [P11B 切换验收](llm-gateway-failover.md) · [P11C 验收](semantic-cache.md)

## 预注册负载与判定

两种负载均使用新隔离 PostgreSQL 17／pgvector、真实 scoped MCP、固定合成发票原件、原 P3／Verifier／Report 和环回 HTTP Mock。对照组和分级组采用相同的请求、容量、模型与业务 Oracle。无分级组把可信优先级设为相同值，分级组启用优先级差。业务结果需读取实际 Report 并核对 P3 Evidence、Verification、金额和单位。每个请求按实际可信等级单列状态与时延。待定、权限拒绝、队列过期、取消和结果未知均独立记账。

| 负载 | 施加的竞争 | 验收判定 |
| --- | --- | --- |
| 突发到达 | 固定一个 Worker 名额，环回 HTTP 屏障保持首任务运行，两个可信身份提交后续请求 | 实测活跃 Worker 上限。FIFO 对照和可信优先级对照的顺序可核对。所有合法完成均通过 P3。按等级记录 admission、排队、处理与端到端时延 |
| 持续高等级到达 | 保持首任务运行。较早的低等级请求在同一队列等待，较高等级请求随后到达。使用短老化步长 | 核对低等级任务可在容量释放后完成。单列取消、超时和配额控制。按等级记录已完成数、最长等待及尾延迟 |

故障控制单列合法签名拒绝和普通断连。只有前者可以在授权允许时切换，后者保留原 Journal 的 uncertain 并禁止重发。负向控制检查伪造等级、未授权身份的任务与证据、同一身份重复或并发提交、恢复时策略变化、等级间缓存隔离。运行结果中的 `not_run` 表示该项无实测观测。

## 固定源码实测

隔离批次 `r2` 的 8 项 P11D 原生测试均通过，源码清单 SHA256 为 `2519cd5f625924d187f2b33fc912528bfec5959535955fac6546df47a8a717b2`。两种负载共 14 个合法 Run，全部发布经原 P3 校验的 90.00 CNY 报告。每个负载组实测同时执行的模型请求上限均为 1，每组的 Basic 请求都完成。突发负载启用分级后，较晚的 Pro 请求先于较早的 Basic 请求派发。老化负载中，较早的 Basic 请求先于两个随后到达的 Pro 请求派发。四组都复核了生产入口生成的本地观测流。每个 Run 的待执行和终态记录按修订去重，并核对原 Journal attempt、可信等级、实际 Mock 用量和报告完成态。[固定批次源码清单](../artifacts/p11d-capacity-20261109/r2/SOURCE.json) · [JUnit](../artifacts/p11d-capacity-20261109/r2/junit.xml)

时延单位为秒，来自实际 Web admission 和 PostgreSQL outbox 观测。端到端从接纳后创建 Run 至终态，admission 单列。每个分组仅有 1–3 项，表中尾部值用于本次配对核查。统计样本量、缺失值和分位区间见机器可读汇总。

| 负载 | 可信等级 | 验证完成／样本 | API p50／p95 | 排队 p50／p95／p99 | 处理 p50／p95／p99 | 端到端 p50／p95／p99 |
| --- | --- | ---: | ---: | ---: | ---: | ---: |
| 突发，无分级 | Basic | 1／1 | 3.20／3.20 | 5.73／5.73／5.73 | 15.33／15.33／15.33 | 21.06／21.06／21.06 |
| 突发，无分级 | Pro | 2／2 | 3.02／3.07 | 0.02／18.01／18.01 | 14.60／21.62／21.62 | 21.65／32.61／32.61 |
| 突发，有分级 | Basic | 1／1 | 3.17／3.17 | 19.89／19.89／19.89 | 12.99／12.99／12.99 | 32.89／32.89／32.89 |
| 突发，有分级 | Pro | 2／2 | 3.09／3.55 | 0.03／2.46／2.46 | 13.84／19.79／19.79 | 16.31／19.82／19.82 |
| 老化，无分级 | Basic | 1／1 | 3.13／3.13 | 11.78／11.78／11.78 | 12.92／12.92／12.92 | 24.70／24.70／24.70 |
| 老化，无分级 | Pro | 3／3 | 3.18／3.19 | 18.47／27.80／27.80 | 12.35／26.58／26.58 | 30.82／40.02／40.02 |
| 老化，有分级 | Basic | 1／1 | 2.99／2.99 | 11.00／11.00／11.00 | 12.72／12.72／12.72 | 23.72／23.72／23.72 |
| 老化，有分级 | Pro | 3／3 | 2.85／2.88 | 17.78／27.42／27.42 | 12.46／24.07／24.07 | 30.24／39.59／39.59 |

14 个负载 Run 各收到 30 个 Mock Token，按合成价表每项估算 4 µUSD。验证完成的内部目标为本批合成样本全部正确，四组均满足。该目标的错误预算为 0，burn 比率没有定义，机器结果保留空值。外部供应商调用为 0。[突发无分级](../artifacts/p11d-capacity-20261109/r2/p11d-burst-flat.json) · [突发有分级](../artifacts/p11d-capacity-20261109/r2/p11d-burst-ranked.json) · [老化无分级](../artifacts/p11d-capacity-20261109/r2/p11d-aging-flat.json) · [老化有分级](../artifacts/p11d-capacity-20261109/r2/p11d-aging-ranked.json)

- **身份和配额**。伪造等级头没有改变可信绑定，伪造请求字段未创建 Run。刷新会话与改走对话 launch 均无法绕过配额。两个跨 owner 读取被拒绝。分别验证了 owner 和全局队列满、取消和队列到期。到期控制只推进隔离用例的持久化截止时间，这批拒绝、取消与超时合计产生 0 次模型调用。[准入与队列证据](../artifacts/p11d-capacity-20261109/r2/p11d-queue-identity.json)
- **故障与 unknown**。已验签拒绝在 Pro 的允许范围内触发一次备用调用并发布经核验的报告。Basic 的单供应商配置保留拒绝，断连保留 uncertain。受控场景总计 3 次主端点和 1 次备用端点环回调用，恢复未知结果没有新增请求。[故障证据](../artifacts/p11d-capacity-20261109/r2/p11d-failover.json)
- **策略降级与缓存隔离**。同级新 Run 只复用本 owner 的 Evidence。测试中两次复用均使用原授权和 P3 复核。策略降级后恢复旧 Run 被拒绝，原 attempt 保持不变。新 Run 重新计算，旧缓存命中 0 次。[缓存与策略证据](../artifacts/p11d-capacity-20261109/r2/p11d-cache-policy-change.json)
- **新进程恢复**。在 Planner 响应已提交后注入中断，独立 Worker 进程恢复并发布经核验的报告。原 route、attempt、响应哈希及 30 Token 结算均保持一致。全程共 1 次环回请求，恢复阶段新增 0 次。[冷进程恢复证据](../artifacts/p11d-capacity-20261109/r2/p11d-cold-recovery.json)


两个旧入口兼容控制单列并均已通过。`r2` 的原 Web 指标报告通过，P11C 关闭缓存控制在准备阶段因快照遗漏原预登记夹具而报错。`r3` 只补齐原夹具并单独复验该用例，结果 1 项通过，原始报错保留，产品源码保持一致。机器可读汇总绑定两批 JUnit、源码清单和观察结果。[公开脱敏汇总](research/p11d-local-capacity-summary.json) · [r2 测试记录](../artifacts/p11d-capacity-20261109/r2/RESULT.json) · [r3 复验记录](../artifacts/p11d-capacity-20261109/r3/RESULT.json)

## 最后补验

2026-11-10，以隔离 PG17／MCP 和环回 HTTP Mock 完成三项补验。应用与迁移源码和此前 `r6` 一致。原单进程恢复兼容回归另计 1 项通过。

| 用例 | 结果 |
| --- | --- |
| 持续争抢 | 分两轮加入 Pro 请求，共 5 个 Run，全部经 P3 核验。Basic 在唯一槽位被占用的两个时点均未派发，老化后在仍有 2 个 Pro 请求排队时取得下一槽位。模型请求并发峰值为 1。Basic 等待 31.802 秒，样本量为 1。Pro 排队 p95 为 42.699 秒，样本量为 4。结论适用于本次有限负载。[r11 证据](../artifacts/p11d-capacity-20261109/r11/p11d-sustained-arrivals.json) |
| 同策略域并发恢复 | 两个独立进程同时恢复同一个 Run。胜出者在发布前确认另一进程已返回，共 1 次命令确认和 1 次未取得执行权。原 attempt 与 30 Token 结算保持一致，1 条恢复证明，恢复阶段新增模型调用为 0。[r12 证据](../artifacts/p11d-capacity-20261109/r12/p11d-concurrent-recovery.json) |
| 原生非零错误预算 | 原生观测流包含 1 项核验完成和 1 项排队超时。仅推进合成任务的排队截止时间，由既有队列处理超时。目标为本地 75%，允许失败量 0.5，实际消耗 1，`burn = 2.0`，状态为 `breached`。超时任务模型调用为 0。[r13 证据](../artifacts/p11d-capacity-20261109/r13/p11d-native-nonzero-burn.json) |

`r7`～`r10` 因网段重叠或地址池耗尽止于环境初始化，执行用例为 0。`r12` 保留并发恢复通过和超时测试断言失败，单进程兼容用例因遇错即停未运行。失败来自测试对未派发任务使用了要求已有 Runtime 授权的 Journal 查询。改用 Outbox 派发时间和 Mock 请求数后，`r13` 的超时与单进程恢复均通过。各批次按源码清单分别留存，外部模型调用为 0。[r12 原记录](../artifacts/p11d-capacity-20261109/r12/RESULT.json) · [r13 复验结果](../artifacts/p11d-capacity-20261109/r13/RESULT.json)

## 比较边界

P7 冻结基线使用 DeepSeek Flash 单模型在独立正式集合上得到严格分 60/60、业务分 60/60，其中 54 项实际 Runtime 与 6 项正确宿主拒绝，140 次真实模型调用和 273,365 Token。P7 的公开时延表是模型调用时延，整题端到端时延没有统一测量口径。本阶段只读取公开汇总，容量负载使用独立新合成样本，两阶段的用量、时延、分母和运行环境分别报告。[P7 正式业务验收](research/p7-formal60-48k-acceptance.md)

本阶段真实 DeepSeek、真实备用供应商和生产容量验证均为 `not_run`。真实模型实验需显式授权供应商、外发范围、样本量、费用和停止规则。环回 Mock 记录中的用量来自脚本回执，价格按配置估算。

## 复现

使用项目既有的隔离测试角色与显式初始化，创建新测试库后运行 `db-init`、`migrate`、`runtime-init` 与 `seed`。保持真实供应商和本地 Qwen opt-in 关闭。[隔离环境配置](../.github/workflows/test.yml)

```powershell
$env:PYTHONUTF8 = '1'
$env:DATAPILOT_LLM_MODE = 'fake'
$env:DATAPILOT_RUN_DB_TESTS = '1'
$env:DATAPILOT_TEST_ISOLATED = '1'
$env:DATAPILOT_RUN_LIVE_TESTS = '0'
$env:DATAPILOT_RUN_QWEN_TESTS = '0'
uv run --locked python -m pytest tests/test_p11d_capacity_postgres.py
```

如需保留每组 JSON，将 `DATAPILOT_P11D_EVAL_OUTPUT` 指向本地私有输出目录。默认写入 pytest 临时目录。原生证据批次使用固定镜像、新内部 Docker 网络及单独数据卷。先核对镜像和权限配置，再用新的批次名运行本地工具。[隔离批次工具](../artifacts/p11d-capacity-20261109/run_linux.py)

Docker 自动地址池耗尽时，先核对现有网络，再通过 `DATAPILOT_P11D_TEST_SUBNET` 指定一个未占用的私有 IPv4 `/28` 网段。仍新建内部网络，现有网络与数据卷保留。
