# P7 当前工程候选与正式评测边界

四项审计修复及零付费工程验收已完成，详情见[修复报告](p7-audit-four-fixes.md)。

- 当前候选：`artifacts/p7/audit-four-fixes-20261105/candidate-final`，444 文件。
- Manifest：`6d8c79a6bfcecc7e199714ec8c61ecb5ee2c70fe7d97d49e6b11720f6871765b`。
- 状态：**ENGINEERING_VERIFIED_LIVE_NOT_AUTHORIZED**。
- 双版本完整非集成各 1500 passed；关联真实 PG/MCP 各 13 passed；固定镜像内四项直接验收控制通过。
- 本轮新增 Provider 调用 0，未生成付费 Permit，正式题包尚未另行采用或完成新绑定。

先前本页指向 v12 的原始正文与 JSON 已按原字节归档于 `artifacts/p7/audit-four-fixes-20261105/entry-originals/`；旧 v12/v14 快照与旧 60 题预算请求不改。当前源码、快照和工程 Seal 统一使用上述新身份。

原 60 题 51/60、修复 Dev 8 strict／1 blocked／1 not_run 保留；009/010 不按旧许可补跑。后续正式 Live 须先完成具体题目/合同/Gold/来源/评分的新题包准入，再取得单独付费授权。本页不再将“工程冻结，等待付费授权”当作正式 Live 已具备全部条件。
