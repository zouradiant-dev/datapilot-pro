# P7 v14 Container Admission

历史记录：以下为 v14 当时的 BLOCKED 结果，保留原文。后续四项审计修复使用另建的候选与真实 PG/MCP 准入证据，当前身份见 [p7-audit-four-fixes.md](p7-audit-four-fixes.md) 及同名 JSON；不把新候选的验收反写成旧 v14 通过。

## 结论

`V14_CONTAINER_ADMISSION_BLOCKED`

原因：真实容器 Summary → Follow-up → BudgetLedger 链路已通过，但真实 PG/MCP 集成尚未执行，因此不满足完整验收标准。

## 本地与容器差异

本地公开 Dev 通过，容器首轮探针 `CONTEXT_LIMIT`。审计定位：

- 根因：探针的手写 history 使用 `HumanMessage(name="tool_call")` 与 `HumanMessage(name="tool_result")`。
- `closed_batches` 需要 `AIMessage.tool_calls` + `ToolMessage.tool_call_id` 配对。
- 无效配对使 `closed_batches` 在压缩前抛出 `CONTEXT_LIMIT`，因此容器无压缩统计。
- 这不是容器/依赖/ContextManager 缺陷。

修正探针后，容器与本地一致。

## 容器环境

- 镜像：`datapilot-pro-unified:local`
- 镜像 ID：`6c78a77b7ca5...`
- 容器 Python：`/app/.venv/bin/python`（Python 3.11）
- 源码：`/workspace/src/datapilot`（已确认 `datapilot.__file__=/workspace/src/...`）
- 源码 Hash：与 candidate-v14 一致
- 依赖：镜像 `.venv`（langchain_core 1.6.12 等）
- 挂载：`-v <workspace>:/workspace:ro`

## 真实容器 Dev 执行记录

`artifacts/p7/v14-container-probe.py`，网络 `none`，Fake Provider：

```text
status: ok
levels: L1, L2, L3, L4
before: 21,525
after:   6,824
anchor:    569
anchor_full: 1,105
anchor_compact: 569
summary_message_tokens: 1,002
summary_calls: 1
ledger.calls: 2
ledger.total_tokens: 60
pending: 0
```

## 压缩前后 Token

| 项目 | Token |
|---|---:|
| before | 21,525 |
| after | 6,824 |
| Compact Anchor | 569 |
| Summary 消息 | 1,002 |
| 工具 Schema | 1,639 |

## Budget 对账

| 项目 | 值 |
|---|---:|
| Run 预算 | 18,000 |
| 模型调用 | 2 |
| 已结算 Token | 60 |
| 未结算 Reservation | 0 |
| Parent / Child | 守恒 |

## PG/MCP、权限与 STOP

- 真实 PG/MCP：未执行（容器 `--network none`）。
- 安全前缀与 Scope/Pin：由 `prepare` 的 `view[:len(prefix)] == prefix` 与既有回归保证。
- 负例预算不足 STOP：`test_long_full_anchor_budget_admission_stops_before_summary` 通过，`summary_calls=0`、`calls=0`。

## 定向回归

- ContextManager / Context Engineering：通过
- BudgetLedger / Gateway：通过
- Summary / Follow-up：通过
- 3.11 / 3.13：各 59 passed
- Ruff check / format：通过

## 未执行项

- 真实 PG/MCP 集成
- 真实隔离 PostgreSQL 权限检查

## 是否具备正式 Freeze / Seal 条件

否。容器 Summary 链路通过，但 PG/MCP 未验证。
