# 009 合同冻结记录（选择 A）

日期：2026-11-05，Asia/Singapore。

负责人选择 **A：接受 009 在当前 18,000 Token 冻结合同下不可完成，冻结该题，不再付费重跑。**

## 结果

- Campaign：`p7-post60-context-fix-009-v12`
- Case：`g2-bh-rag-009`
- Run：`1182328d-e81f-4156-b0bf-1d01ee20b4c4`
- 状态：**blocked**
- `strict_correct=false`
- 调用：**4 次 / 9,752 Token**
- 错误：`CONTEXT_LIMIT`
- 010：**not_run**
- STOP：已写入
- 测试库：已停止

## 失败性质

不是普通业务错误，也不是评分器误判。

009 的 summary 视图仍包含完整 anchor：

- 完整 anchor：5,608 Token
- compact anchor：592 Token
- summary 前：13,036 Token
- summary 后：17,668 Token
- summary_calls：1

即使 compact anchor 的可用值只有 592，最终 summary 视图仍保留 5,608 Token 的完整 anchor，超过冻结的最大上下文/预算边界。

## 决定

- 保留 009 blocked，不修改 Gold、Scorer、任务合同或历史结果；
- 010 保持 not_run；
- 旧 STOP 和本次 Permit 终止；
- 不再重跑 009/010；
- 不把该结果计为业务失败或业务成功；
- 未来只有在单独批准新的合同/预算设计后，才重新评估 009。

## 状态文件

- `artifacts/p7/post60-context-fix-20261105/009-contract-closure.json`
- `artifacts/p7/post60-context-fix-20261105/live-009-v12/`
- `artifacts/p7/post60-context-fix-20261105/live-pack-009-v12/STOP`

当前没有新的有效 Permit；本轮未 Commit/Push。
