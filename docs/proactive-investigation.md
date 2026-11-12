# P14 有界主动调查

可信本机入口从已提交的 P13 信号启动原 P5B Durable Run。启动前重新计算四窗信号，核对原 Evidence／Verification、源版本、指标及语义版本。调查任务只包括信号窗口、前一个可比窗口和回执内批准的可选背景索引。信号中的三窗基线仍由 P13 证据解释。背景仅作可核验引用，根因标为未调查。[设计 ADR](adr/0029-bounded-proactive-investigation.md)

P6B Planner 只可重排已批准任务。任务 ID、能力和依赖由原验证器约束，交给 Worker 的指令取自宿主菜单。原 P4 有界重规划保留同一范围。固定模板对照使用原 Planner 节点的宿主选单，运行同一 DAG、P3 复核、P6A 检索与报告完成门禁。

## 本地运行

先在隔离本地库通过原 `datapilot migrate` 应用 `0018`，并用 `datapilot runtime-init` 初始化官方 Saver。使用现有 Web 宿主文件及经审阅的调查策略，填写已获批准且实际已生成信号的 P13 配置。可选 `background` 需要该数据快照已获批准的完整 Corpus pin 和一条具体有限检索问题。[调查策略示例](examples/p14-investigation-policy.json)

```powershell
$opts = @('--policy', 'reviewed-investigation.json', '--approved-sha256',
          '<exact-reviewed-lowercase-sha256>', '--host-file', 'trusted-web-host.json')
python -m datapilot.operations.investigation @opts dispatch-ready
python -m datapilot.operations.investigation @opts dispatch <signal-id>
python -m datapilot.operations.investigation @opts resume <signal-id>
python -m datapilot.operations.investigation @opts cancel <signal-id>
```

`dispatch-ready` 每次选择一条符合当前审阅回执的未绑定信号，可由可信本机事件循环唤醒。`dispatch` 也可直接接收已提交信号的 ID。重复触发返回原 Run 的已验证报告或受限状态。需要继续原 checkpoint 时使用显式 `resume`。出现未知调用、撤权、预算耗尽或旧快照时不生成替代 Run。若绑定提交后、P5B 注册前进程退出，原绑定保留，缺失运行记录需要人工对账。保留期过后也不会自动重新派发。

输出区分 P6B 的 completed 和 partial、暂停、繁忙、快照过期及阻断。只有通过原 Verifier 和最终宿主复查的结果才返回报告。假设与事实分开，首版不生成根因假设。只运行本地 Fake 或测试注入的环回 HTTP Mock，付费供应商状态为 `not_run`。回退时可停止调用入口，保留永久绑定和 Saver 证据。

## 复验

对照在同一合成收入异常和同一模型、工具、预算下分开运行。比较分母为每个对照分支的逻辑启动数，故障注入另列。自动重入与重复触发计入各自控制，不重复计入对照成功。费用以本地 Mock 用量和实际外部调用分别记录。[评测清单](research/p14-investigation-evaluation.json)

```powershell
python -m pytest -q tests/test_p14_investigation.py
python -m pytest -q tests/test_p14_investigation_postgres.py -m "integration and not live"
```

原生复验要求隔离 PG17、既有独立角色、固定 BGE 以及 `DATAPILOT_RUN_DB_TESTS=1`、`DATAPILOT_TEST_ISOLATED=1`。测试会新建合成数据库，不连接现有业务库。

本地隔离 runner 固定 PG、Python 和 BGE 镜像或文件哈希。传入新的批次名和未占用的私有 IPv4 `/28` 网段。[隔离 runner](../artifacts/p14-investigation-20261110/run_probe.py)

```powershell
$env:PYTHONPATH = 'scripts;artifacts/p12-control-20261110'
python artifacts/p14-investigation-20261110/run_probe.py <new-attempt> <unused-private-subnet/28> native
```

## 同信号对照

两组都核实了前一个可比窗口的 108 CNY 和信号窗口的 210 CNY。每组使用一个逻辑 Run，Python 双版本用于复验同一设计。

| 分支 | 有用调查 | 验证报告 | 失败 | HTTP Mock 调用 | Mock Token |
| --- | ---: | ---: | ---: | ---: | ---: |
| 模型重排宿主选单 | 1/1 | 1/1 | 0/1 | 1 | 42 |
| 固定宿主选单 | 1/1 | 1/1 | 0/1 | 0 | 0 |

单个合成信号上，两组结论相同，模型组增加一次规划调用。重复触发只复用原 Run，额外调用为 0。真实供应商对照为 `not_run`，Mock Token 只用于验证协议与账本。[模型组 Trace](../artifacts/p14-investigation-20261110/r6/313/trace-planner.json) · [模板组 Trace](../artifacts/p14-investigation-20261110/r6/313/trace-template.json)

## 本地 Gate 结果

最终同一源码快照 `r6` 在 PostgreSQL 17.11、真实 scoped MCP 和固定本地 BGE 上通过。Python 3.11 和 3.13 各通过 11 项原生检查，失败、错误、跳过均为 0。非集成回归两版各通过 1,756 项，548 项因筛选排除。P13 原生回归及原 Reactive 指标报告通过。完整历史数据库集成矩阵和远端 CI 未运行。[Gate 封存](../artifacts/p14-investigation-20261110/LOCAL-GATE-SEAL.json)

重复和并发触发复用已绑定 Run，两个不同信号各完成自己的调查。模型尝试改变宿主目标时阻断，模型给出的虚构数字和归因不进入报告。429 与超时保留 `RECOVERY_UNCERTAIN`，复验恢复请求未再次调用模型。预算不足时未发出请求。新进程从 Planner checkpoint 恢复并生成验证报告，保持原 Run 和一次已结算的 Mock 调用。取消、撤权和旧快照阻止报告返回。缺少相关背景时保留两项验证数值并返回 partial，匹配背景返回含核验引用的完成报告。

早期冒烟发现仅追加信号表的读锁权限冲突，以及重建引用时重复传入窗口字段。文档合同初次验收又发现定位目的带入了独立事实标志。修正保留原授权及 P6B 规则，所有失败批次和定向复验均独立留档。真实供应商调用、通知和生产业务数据写入均为 0。
