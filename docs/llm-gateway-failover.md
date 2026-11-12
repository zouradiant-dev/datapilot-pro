# P11B 供应商健康、熔断与安全切换

P11B 是 P11A Durable 路由的宿主可选项。设置 `DATAPILOT_MODEL_ROUTING` 中的 `failover` 对象即可为新 Run 绑定 P11B 策略。策略版本、批准的 profile、数据用途、地域、能力和预算仍由原宿主控制。[故障与事务 ADR](adr/0021-provider-health-failover.md) · [P11A 路由](llm-gateway-routing.md)

## 什么时候会切换

| 情形 | 结果 |
| --- | --- |
| 首选端点在业务派发前已熔断、半开被占用或达到并发上限 | Gateway 在原有授权范围内择下一条兼容路由。当前业务逻辑请求仍只有一次 attempt |
| 401／403、撤权或其他宿主权限故障 | 拒绝当前请求。认证熔断期间，首选端点的身份失败仍阻断备用路由 |
| 普通 429、408、5xx、DNS／TLS／断连、读超时、在途取消或落库中断 | 已发出的 attempt 保留并保守结算。恢复返回 `RECOVERY_UNCERTAIN` |
| 429 且核验到本 attempt 的已签名未执行、零计费回执 | 原 attempt 持久化为 `rejected`，按 1 次调用和 0 Token 结算。只有余下父子预算、截止时间和退避上限都允许时，最多再发一次到另一获批端点 |
| 响应已提交 | 恢复沿用原逻辑请求和供应商身份，原始响应继续通过协议验证。先前已提交拒绝且未完成替换时，重启不会重置重试截止时间 |

签名协议按 profile 单独配置 `rejection.key_id` 和宿主私密的 `rejection.key`。端点须返回结构化 `datapilot_pre_execution_rejected`、原 attempt ID、`billable=false` 和绑定 429、attempt、未执行与零计费声明的 HMAC-SHA256。具体协议实现见 `RejectionContract`。真实供应商尚未验证支持该协议。普通 429 走保守处理。有效 `Retry-After` 支持秒数及 HTTP 日期，另加 25–100 ms 的 attempt 派生抖动。超过退避上限或同一逻辑请求的剩余截止时间时结束。[回执与退避实现](../src/datapilot/llm/failover.py)

## 健康状态与探针

本地部署可在现有宿主路由 JSON 中加入 `"failover": {"account_scope": "local-dev"}`，并为修改后的配置设置新路由版本。现有 profile 白名单和数据地域约束继续生效。默认禁用独立探针和签名拒绝协议。

| 策略项 | 默认值与边界 |
| --- | --- |
| `account_scope` | 必填的受信账户别名。连同 owner、provider、model、endpoint_alias 和配置哈希隔离统计 |
| `window_seconds`／`max_samples` | 60 秒／64 个有界样本 |
| `min_samples`／`failure_percent` | 4 个可归因样本／50%。认证失败在该账户内立即熔断 |
| `cooldown_seconds`／`max_in_flight` | 30 秒／4 个并发许可，半开固定只允许 1 个 |
| `max_backoff_ms` | 1,500 ms，且受逻辑请求剩余截止时间约束 |
| `probe_calls`／`probe_tokens` | 默认为 0。显式配置两项后，只有本机 HTTP Mock 的半开路径可发送无业务内容的合成探针 |

默认半开试探使用本来就获批的业务请求。独立探针使用固定文本、无工具和小输出上限。其调用与用量另记在健康窗口，未知 usage 保留预留，实际用量按原值记录。没有定时轮询或真实付费探针。Closed／Open／Half-Open、冷却、跨 Run 并发许可由 PostgreSQL 管理。健康快照提供窗口、样本数、最近状态、失败／429／超时分项、p50／p95、在途及探针预算。时延是已观察 attempt 的本地时延。[健康窗口实现](../src/datapilot/persistence/provider_health.py)

## 迁移、回退与复现

显式运行 `datapilot migrate` 升级到 0011。迁移只扩展原 Journal 状态并新增 `execution.provider_health`，历史 calls 行和官方 Saver schema 保留。新健康表仅授权 runtime 角色 SELECT／INSERT／UPDATE。回退时可移除新 Run 的 `failover` 配置，既有 P11B Run 的恢复仍需要其原绑定策略。降级迁移涉及历史保留，需另行决定。

用项目原隔离测试配置创建新的 PostgreSQL 17／pgvector 库，完成原 `db-init`、`migrate`、`runtime-init` 和 `seed`。保持真实模型测试关闭，然后运行以下命令。两个供应商替身均由测试创建本机 HTTP 端点。[隔离配置](../.github/workflows/test.yml)

```powershell
$env:PYTHONUTF8 = '1'
$env:DATAPILOT_LLM_MODE = 'fake'
$env:DATAPILOT_RUN_DB_TESTS = '1'
$env:DATAPILOT_TEST_ISOLATED = '1'
$env:DATAPILOT_RUN_LIVE_TESTS = '0'
uv run --locked python -m pytest tests/test_provider_health.py tests/test_provider_failover_postgres.py
uv run --locked python -m pytest tests/test_model_routing.py tests/test_model_routing_postgres.py
```

## 本地验收

2026-11-08，Python 3.11 和 3.13 的非集成回归各通过 1,661 项。最终源码在隔离 PostgreSQL 17、原生 MCP 与两个 HTTP Mock 上通过 17 项 P11B 集成用例。两项可切换控制均通过，分别验证了发出前绕开已熔断端点，以及已验签的未执行拒绝后切换一次。后者在新进程复用已提交的备用响应，并核对原回执、attempt 身份和账本。未知结果、认证失败、取消和落库断点用例均保持零重发、零切换。半开合成探针控制单独观测到 1 次调用、5 个 Mock Token。

非 Live 集成矩阵覆盖 458 项，396 通过、62 跳过、0 失败。跳过项需要另行启用本地 CUDA／Qwen 真模型。其余 441 项使用退避边界修正前的快照，两个快照只差 P11B 的 `Retry-After` 解析及对应单测。修正后的实现由双版本非集成回归和最终 17 项 P11B 原生复验覆盖。分片、节点与源码清单哈希的汇总保存在本地 `artifacts/p11b/MATRIX-RESULT.json`。

真实供应商的切换、签名回执支持和付费 Live 均为 `not_run`。上述用量仅来自本地 HTTP Mock。
