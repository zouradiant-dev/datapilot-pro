# P11A 模型路由与恢复

P11A 给可信本地单用户的 Durable 路径增加显式模型路由。默认仍使用原单模型配置。P6C 的浏览器和公开 API 保持原请求契约，路由策略由宿主提供。[路由与恢复 ADR](adr/0020-durable-model-routing.md)

## 配置与选择

宿主可在受保护的本地环境或忽略的 `.env` 中设定 `DATAPILOT_LLM_MODE=live` 和 `DATAPILOT_MODEL_ROUTING`。后者为 `RoutingConfig` 的 JSON，使用前应确认允许的 profile、来源用途与出站地域。测试使用的两个完整配置定义见 `routing_input`，端点及用量均为本机测试替身。[配置契约](../src/datapilot/llm/routing.py) · [本机样例](../tests/test_model_routing.py)

| 字段组 | 作用 |
| --- | --- |
| `version`、`business_policy`、`allowed_profiles`、`allowed_regions` | 宿主审核后的策略版本、数据用途和外发范围。服务等级固定为 `local` |
| `max_latency_ms`、`max_cost_microusd` | 单次派发时限与整 Run 费用准入上界。后者单位为百万分之一美元 |
| `profiles` 的 provider、model、version、endpoint_alias | 每个模型的协议适配、身份和非秘密端点别名。实际端点与密钥为宿主私有字段 |
| 任务、工具调用、JSON、窗口、最大输出、timeout | 按实际模型视图筛选。任务或协议未知时拒绝派发 |
| token usage、cache usage、streaming | 明确记录已知能力。路由要求 usage 支持。流式能力记录为元数据，本阶段使用非流式请求 |
| 输入／输出单价、来源标识、生效日期、latency_hint_ms、available | 先按窗口、权限、能力、费用和时限过滤，再按静态可用性、估算请求成本、时延提示与 ID 确定择模 |

Planner 和 L4 需要相应的 JSON 契约，SQL Worker 与 RAG Worker 同时需要原工具调用协议。RAG 的上下文窗口按实际发送视图核验。P6B Report 仍由宿主确定性生成，组合报告的模型调用来自 Planner 和 RAG。快路径没有模型调用时也没有路由记录。DeepSeek 复用非思考 Chat Completions 适配，OpenAI-compatible 仍需按实际端点验证 SDK 请求字段和工具协议。已收到的响应需符合 profile 登记的模型标识及原 Gateway 的输出协议。

费用准入以本 Run 的原 Token 上限乘所选 profile 的最高输入或输出单价。请求排序按本次输入估算和输出预留。真实 Token 与保守未知用量由原父子 Ledger 处理，账单仍需按供应商实际 usage 核对。路由选择耗时和失败类别可在 Trace 中查看。

## 恢复、迁移与回退

- Web 任务绑定脱敏宿主策略哈希。Durable Run 同时固定路由策略、profile 版本、参数能力和端点哈希，真实端点及凭据不进入投影。
- 原 Journal 调用键继续使用压缩前消息和工具契约。路由与 attempt 记录在 Alembic 0010 新增的 `execution.calls.model_route` 和 `model_route_sha256` 中，与 issued 和父子预算票据同事务写入。已提交响应恢复时重核此记录，使用原收据结算。未知结果保留原 attempt 并拒绝恢复派发。
- 升级通过原 `datapilot migrate`。原 runtime 表级 DML 授权继续生效，原业务 Reader 角色、Web API 和官方 Saver schema 不变。历史模型行的路由字段为 NULL，无需回填。
- 停用 `DATAPILOT_MODEL_ROUTING` 可让新 Run 使用旧单模型入口。已有路由 Run 仍需匹配原策略身份；改版或停用后的恢复明确返回 `RECOVERY_IDENTITY`。路由行作为原 Run 的一部分保留。0010 的降级须单独处理历史保留。
- 路由适用于 Durable CLI 与 Web Worker。配置来自本机宿主，HTTP 客户端禁用自动重定向与环境代理。旧内存 `ask` 和早期独立 JSON 客户端使用原单模型配置。

## 复现

按项目 CI 的隔离配置准备一套新 PostgreSQL 17／pgvector 测试库，设置原有按角色区分的测试连接和 `DATAPILOT_TEST_ISOLATED=1`、`DATAPILOT_RUN_DB_TESTS=1`。完整集成矩阵使用仓库固定的 BGE 缓存。以下命令在锁定依赖下执行，两个 HTTP Mock 端点由测试在本机随机端口创建。[CI 配置](../.github/workflows/test.yml)

```powershell
$env:PYTHONUTF8 = '1'
$env:DATAPILOT_LLM_MODE = 'fake'
$env:DATAPILOT_RUN_LIVE_TESTS = '0'
uv run --locked datapilot db-init
uv run --locked datapilot migrate
uv run --locked datapilot runtime-init
uv run --locked datapilot seed
uv run --locked python -m pytest tests/test_model_routing.py tests/test_model_routing_postgres.py
uv run --locked python -m pytest -m "not integration and not live"
uv run --locked python -m pytest -m "integration and not live"
```

跨进程恢复测试覆盖两套 HTTP Mock 的选择和原始工具协议、真实 MCP 查数、路由及 attempt 行哈希、重复恢复、策略变化阻断以及真实 HTTP 响应已返回但尚未提交时的未知结果。真实 DeepSeek 与备用供应商调用另列，P11A 新增付费调用为 0，备用供应商真实 smoke 为 `not_run`。自动熔断和故障切换属于 P11B。

## 本地验收记录

| 检查 | 实测 |
| --- | --- |
| Python 3.11／3.13 非集成 | 各 1,645 项通过 |
| 固定 Linux 镜像 P11A 定向验证 | 17 项通过，包含两项真实 PG／MCP 与 HTTP Mock 跨进程用例 |
| 完整 Linux 集成矩阵 | 441 个节点按 JUnit 逐项核对，379 项通过、62 项 Qwen／CUDA opt-in 跳过、0 失败、0 漏跑 |
| Ruff 与格式 | 全部通过 |
| 外部 Provider | 0 次新调用。备用供应商真实 smoke 为 `not_run` |

已提交响应场景在新进程中保留原供应商、三条 attempt、工具工件和 90 个模拟 usage Token，实际 MCP 查询返回 240 条客户记录。重复恢复与只读检查没有新增 HTTP 请求。未提交响应场景保留已发出的 DeepSeek Mock attempt 与原票据，恢复返回 `RECOVERY_UNCERTAIN` 并保留保守计账。改变路由策略后恢复返回 `RECOVERY_IDENTITY`。

集成结果来自八个独立数据库的分片，并集覆盖实际收集的完整节点。最初的串行尝试改为分片后终止，保留为单独记录。0010 只应用于本轮隔离库，测试实例已停止并保留卷。逐节点汇总和原 JUnit 在本地 `artifacts/p11a/`。
