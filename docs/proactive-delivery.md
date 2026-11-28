# P15 已验证站内通知、审批与反馈

P15 复用原 P14 验证链，只对已存在且通过检查的调查登记站内通知。通知展示指标、窗口、严重度、验证完成状态和原 Run 引用。完整报告及 Evidence 留在原 P14 链路。站内通知与审批均采用 P6C 的本机会话，收件人绑定可信宿主 owner。[设计 ADR](adr/0030-verified-inbox-delivery.md)

## 本机演示

在隔离本地库执行原 `datapilot migrate` 到 `0019`。可信宿主文件中设置 `"proactive_delivery": true`，用原 P6C 命令启动 API 和 Streamlit。在“站内通知”页主动订阅，再准备已完成的 P14 调查及其审阅策略文件。下列入口只适用于可信本机操作者。

```powershell
$hostArgs = @('--host-file', 'trusted-web-host.json')
python -m datapilot.operations.delivery_cli @hostArgs enable
python -m datapilot.operations.delivery_cli @hostArgs enqueue <signal-id> `
    --policy reviewed-investigation.json --approved-sha256 <exact-reviewed-sha256>
python -m datapilot.operations.delivery_cli @hostArgs work-once
python -m datapilot.operations.delivery_cli @hostArgs status <delivery-id>
python -m datapilot.operations.delivery_cli @hostArgs stop
```

Worker 一次领取一项，可由本机受控循环唤醒。丢失命令响应时查原 delivery ID。相同策略、窗口和数据快照重复入队会返回原 ID。两次有效租约之间不补做外部发送，站内 Inbox 与 sent 同库提交。租约耗尽或账目冲突时显示 `needs_reconciliation`，由操作者查看原记录。历史投递状态不会自动变成已读或已批准。

| P6C 端点 | 行为 |
| --- | --- |
| `GET /api/v1/proactive/preferences` | 读取当前版本和订阅状态 |
| `POST /api/v1/proactive/preferences` | 显式设置 `expected_version`、`subscribed` 和可选 `mute_seconds` |
| `GET /api/v1/proactive/inbox` | 最多读取最近 30 条当前可见摘要，读取不改变状态 |
| `POST /api/v1/proactive/inbox/{id}/feedback` | 明确提交 `acknowledged` 或 `ignored` |
| `POST /api/v1/proactive/proposals/{id}/decision` | 明确提交 `approved` 或 `rejected`，只生成审批回执 |

所有变更使用 P6C 会话、可信 Origin 和 CSRF。订阅有效期 30 天，最长静默 24 小时，通知可见期最多 24 小时且受原 Run 保留期限约束。撤回订阅隐藏既有摘要并抑制待投递项。停用并重新启用全局开关会使旧待投递项失效。同一源与定义下，较新已投递窗口优先。严重度升级仍受每 10 分钟 5 次与最多 20 项待投递约束。

审批只接受宿主生成的固定复核提案。原报告、文档、提示、客户行和完整会话令牌不复制到 Inbox 或审计。审计保留状态、对象 ID、策略版本和单向会话标识。切回关闭 P15 时保留迁移、审计和已有送达证明。

## 复验命令

```powershell
python -m pytest -q tests/test_p15_delivery.py
$env:PYTHONPATH = 'scripts;artifacts/p12-control-20261110'
python artifacts/p15-delivery-20261110/run_probe.py <new-attempt> <unused-private-subnet/28>
```

原生复验在新建的隔离 PG17 合成库中运行，使用真实 P14／MCP 与 P6C API。测试通过本地子进程在事务边界退出，核对原 Outbox、Inbox、提案和审计。第二个合成 owner 用于跨所有者拒绝检查。产品界面使用 HTTP Mock 复验操作和展示。

## 本地 Gate 结果

最终快照 `r2` 在 PostgreSQL 17.11 和真实 scoped MCP 上通过。Python 3.11 与 3.13 各通过 3 项原生用例，失败、错误、跳过均为 0。非集成回归两版各通过 1,759 项，551 项由筛选排除。首轮 P6C 测试客户端的默认 Host 不符合夹具的宿主地址，改用既有可信地址后复验通过。P14 原封存及当时的路线图字节保留。[Gate 封存](../artifacts/p15-delivery-20261110/LOCAL-GATE-SEAL.json)

真实进程在领取后、Inbox 写入后和提交后分别退出。最终记录为 1 条 Outbox、1 条 Inbox、1 条提案和 1 条显式审批回执。两消费者领取不同任务，较旧窗口晚到时未展示。压力场景的 10 个额外候选中 4 个入队、6 个被容量限制，之前已有 1 次投递。领取后撤权产生 `authorization_changed`，未写入 Inbox 或提案。租约耗尽进入人工对账。API 验证了跨 owner 和错误 CSRF 的拒绝，界面验证了浏览与审批的状态独立。[崩溃和 API 证据](../artifacts/p15-delivery-20261110/r2/313/verified-inbox.json) · [策略与并发](../artifacts/p15-delivery-20261110/r2/313/policy-controls.json) · [领取后撤权](../artifacts/p15-delivery-20261110/r2/313/revocation-before-send.json)

租户投递保持关闭。外部通知、模型调用和生产业务数据写入均为 0。完整历史数据库矩阵与远端 CI 未运行。
