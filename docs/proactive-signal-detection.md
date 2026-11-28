# P13 证据约束的经营信号探测

本地单用户宿主比较已付账单收入和期初订阅流失率。每次固定一份已批准数据源、指标定义、语义定义和摄取水位。四个连续的 28 日窗口分别通过原 scoped MCP／P3 取证，前三窗的中位数作为基线。收入比较 CNY 和相对变化，流失率按已验证的期初队列分母计算百分点差。信号表示数值越过描述性阈值。[P3 指标定义](semantic-metrics.md) · [统计与质量 ADR](adr/0028-proactive-signal-quality.md)

## 使用路径

1. 通过既有摄取、语义 Registry 和 Web 宿主授权登记数据、映射和指标。准备经可信操作员审阅的配置文件。固定数据和定义的版本与 SHA256，依据摄取交接记录填写闭合水位、全量覆盖、日历可比性及排除日期。示例中的 ID 和哈希是占位符。 [配置示例](examples/p13-signal-policy.json)
2. 在既有本地角色配置下运行 `datapilot migrate`，将元数据迁移到 `0017`。将实际宿主配置路径和审阅得到的配置原始文件 SHA256 传给命令。PowerShell 7 示例中的输出应留在可信本地目录。

```powershell
$policy = 'reviewed-p13-policy.json'
$approved = '<exact-reviewed-lowercase-sha256>'
$hostPolicy = 'trusted-web-host.json'
$end = '2025-05-26'
$signalArgs = @('--policy', $policy, '--approved-sha256', $approved, '--host-file', $hostPolicy)
$requests = python -m datapilot.operations.signal_host @signalArgs prepare --end $end
if ($LASTEXITCODE -ne 0 -or -not $requests.TrimStart().StartsWith('[')) {
    throw "P13 snapshot could not be pinned"
}
$requests | Set-Content -Encoding utf8NoBOM requests.json
python -m datapilot.cli semantics run requests.json | Set-Content -Encoding utf8NoBOM p3.json
if ($LASTEXITCODE -ne 0) { throw "P3 verification rejected one or more windows" }
$p3 = Get-Content p3.json -Raw | ConvertFrom-Json
$refs = @($p3.outcomes | ForEach-Object {
    @{evidence_id = $_.evidence_id; verification_id = $_.verification.verification_id}
})
ConvertTo-Json -InputObject $refs | Set-Content -Encoding utf8NoBOM references.json
python -m datapilot.operations.signal_host @signalArgs scan --end $end --references references.json
```

P3 已保存同一快照的四份精确窗口引用时，可直接传入按时间排序的引用文件。P13 会重查已存结果与六层验证记录，并用原 P3 路径独立复算。源修订或口径更新需要新审阅回执和对应的 P3 引用。信号记录内的回执哈希由已解析配置规范化计算，CLI 的批准哈希验证原文件字节。

| 状态 | 含义 |
| --- | --- |
| `normal` | 四窗通过质量门控，变化未达到阈值 |
| `signal` | 通过门控并越过阈值，新增候选记录 |
| `duplicate` | 同一宿主、源／定义版本、算法和窗口已有候选，只返回候选 ID |
| `insufficient` | 水位、覆盖、可比性或样本未达到要求 |
| `unavailable` | 当前授权、版本、业务定义或证据无法确认 |

P13 只在 `execution.p13_signal_events` 追加候选元数据。进入最终事务后，先复查该快照的授权世代，再生成结果。未授权、缺数据、迟到和未验证数据不生成候选。监测数据库角色无权读业务行或访问新表。应用层回退可停止运行 P13 命令，保留迁移和既有候选。自动降级会被拒绝以保护候选记录。

## 复验

合成数据和判定口径已在实现前固定。混淆矩阵仅统计带正常／异常标签的四个比较，独立记录质量拒绝、去重和源修订。真实 PG／MCP 复验使用新建隔离合成库。 [统计评测清单](research/p13-signal-evaluation.json)

```powershell
python -m pytest -q tests/test_p13_signals.py
python -m pytest -q tests/test_p13_signals_postgres.py -m "integration and not live"
```

第二条命令要求预先完成隔离 PG17 初始化，设置独立的 `DATAPILOT_*_DATABASE_URL`、`DATAPILOT_RUN_DB_TESTS=1` 和 `DATAPILOT_TEST_ISOLATED=1`。测试会在该隔离服务器新建合成数据库。定向复验记录可通过 `DATAPILOT_P13_EVAL_OUTPUT` 指定输出目录。

本地隔离 runner 使用已缓存的固定 PG17 和 Python 镜像，需传入新的批次名及未占用的私有 IPv4 `/28` 网段。它保存源码快照、JUnit 和评测记录，并停止此次创建的数据库容器。[隔离 runner](../artifacts/p13-signal-20261110/run_probe.py)

```powershell
$env:PYTHONPATH = 'scripts;artifacts/p12-control-20261110'
python artifacts/p13-signal-20261110/run_probe.py <new-attempt> <unused-private-subnet/28>
```

## 本地 Gate 结果

最终快照 `r4` 在隔离 PostgreSQL 17.11 和真实 scoped MCP 上通过。Python 3.11 与 3.13 各运行一个定向集成用例，覆盖四个带标签比较、十四项原生质量控制和三项附加检查，均无失败、错误或跳过。非集成回归两版本各通过 1,754 项，537 项由筛选排除。其中八项为 P13 单元用例，含小样本及大金额临界值。原 P12 封存保持一致。P12 集成夹具明确固定到迁移 `0016`，P13 的 `0017` 在独立库验证。[本地 Gate 封存](../artifacts/p13-signal-20261110/LOCAL-GATE-SEAL.json)

| 合成混淆矩阵 | 真阳性 | 真阴性 | 误报 | 漏报 |
| --- | ---: | ---: | ---: | ---: |
| 四个带标签比较 | 2 | 2 | 0 | 0 |

正常窗的 CNY 收入从 100 到 108，流失率从 5% 到 7.5%。异常窗的收入从基线 104 到 210，流失率从 7.5% 到 25%。两个异常均达到 critical。修订源另生成 260 CNY 的候选，原候选引用保留。样本为合成数据，正常和异常比较复用部分基线窗口，生产误报率和漏报率未测。[Python 3.11 原生结果](../artifacts/p13-signal-20261110/r4/311/P13-EVALUATION.json) · [Python 3.13 原生结果](../artifacts/p13-signal-20261110/r4/313/P13-EVALUATION.json)

质量门控覆盖迟到、覆盖不足、日历排除、窗口缺失、零分母、旧修订、口径与金额单位变更、跨 scope、虚构引用、金额被改写的 Evidence、最终写入前撤权及重复窗口。附加检查验证本地 CLI 的批准哈希、Web 元数据角色只可追加候选、单独确认新语义会阻断旧指标。首轮夹具 ID 不符合既有格式，修正后保留原失败记录。远端 CI 和完整历史数据库集成矩阵未运行。模型调用、Agent Run 和通知均为零。
