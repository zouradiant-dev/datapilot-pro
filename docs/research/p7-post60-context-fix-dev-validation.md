# Post-60 Context Fix：009/010 零付费验证与新付费请求

日期：2026-11-05，Asia/Singapore。

## 1. 修复

- `src/datapilot/orchestration/context.py`
- 预算不足但窗口可容纳时，额外折叠一个已关闭批次；保留最新工具结果、authority prefix、archive/evidence refs。
- 不增加模型调用、不提高 18,000 上限、不自动重试。

测试：3.11/3.13 各 **58 passed**；Ruff、format、diff 通过。

## 2. 新候选

- 路径：`artifacts/p7/post60-context-fix-20261105/candidate-v1`
- 文件：443
- Manifest SHA256：`e6cc06d352ae00e475bd79807a386fdec4f8515d484e5aec0b53f81c66299d9b`
- 测试库：55453，已按原状态停止。

## 3. 009/010 零付费 Dev

使用新候选快照、真实隔离 PG/MCP、脚本决策模型，无 Provider：

| Case | 状态 | strict | usage |
|---|---|---|---:|
| `g2-bh-rag-009` | partial | true | 5 calls / 75 Token |
| `g2-bh-rag-010` | completed | true | 4 calls / 60 Token |

输出：

`artifacts/p7/post60-context-fix-20261105/dev09-10-candidate/`

限制：这两题没有触发 `context_compression`，因此只证明新候选下 009/010 的业务合同和脚本 Dev 能通过；**没有直接证明 009 原来的 629 Token 预算路径已修复**。修复本身由合成回归测试覆盖。

## 4. 新付费请求

未创建有效 Permit，未调用真实 Provider。请求范围：

- `g2-bh-rag-009`、`g2-bh-rag-010`
- 2 Runtime
- 最多 16 次调用 / 36,000 Token
- 每 Run 8 次 / 18,000 Token
- 输出上限 1,200，并发 1，单题 180 秒，全批 2,400 秒
- SDK/外层重试 0
- 最高档估算 US$0.0432，账单未对账
- 旧 Permit 不复用

请求文件：

`artifacts/p7/post60-context-fix-20261105/live-request-v1/request.json`

只有负责人明确批准这次新的两题范围后，才生成 Permit 并执行。
