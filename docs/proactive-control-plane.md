# P12 本地持久监测控制面

P12 通过可信本机 CLI 管理版本化监测策略，处理数据库 UTC 时槽和人工合成事件。Worker 只领取并确认一条监测元数据 Run。P12 完成态仅代表这条监测记录已确认。P3 业务验证、异常信号、调查与通知分别留在其原有阶段。[ADR-027](adr/0027-proactive-monitor-control.md) · [P12 Gate](codex-prompts-v2.5.md)

## 部署边界

在新建的隔离 PostgreSQL 17 实例上使用原 `db-init` 和 `migrate`。前者由管理员创建 `monitoring` schema，后者由现有 Alembic 所有者应用 0016。全局开关初始为停止。随后从受控环境注入 `DATAPILOT_ADMIN_DATABASE_URL` 和两个不同的强密码 `DATAPILOT_MONITOR_OPERATOR_PASSWORD`、`DATAPILOT_MONITOR_WORKER_PASSWORD`，执行一次 `provision`。已存在的专用角色保留原密码。普通 CLI 分别使用 `DATAPILOT_MONITOR_OPERATOR_DATABASE_URL` 或 `DATAPILOT_MONITOR_WORKER_DATABASE_URL`，业务进程及浏览器不需要这些凭据。

已有库若今后获准升级，先由管理员仅准备 `monitoring` schema 并将其归属 `datapilot_owner`，再显式迁移和授予角色。停止时先执行 `stop`，再关闭唤醒器。0016 的自动降级会被拒绝，以保留历史。留存和清理需另审。

## CLI 演示

```powershell
uv run --locked python -m datapilot.operations.monitoring provision
uv run --locked python -m datapilot.operations.monitoring policy-set demo --expect 0 --enabled --period-seconds 60 --catch-up 2
uv run --locked python -m datapilot.operations.monitoring start
uv run --locked python -m datapilot.operations.monitoring event demo 1 sample-001
uv run --locked python -m datapilot.operations.monitoring event demo 1 sample-001
uv run --locked python -m datapilot.operations.monitoring worker-once
uv run --locked python -m datapilot.operations.monitoring policies
uv run --locked python -m datapilot.operations.monitoring history demo
uv run --locked python -m datapilot.operations.monitoring tick
uv run --locked python -m datapilot.operations.monitoring policy-set demo --expect 1 --no-enabled
uv run --locked python -m datapilot.operations.monitoring stop
```

相同版本的第二次事件返回 `duplicate` 和相同 Run ID。已有策略更新必须提供当前版本。省略周期表示只接受人工事件。可用本机调度器定期唤醒 `tick` 和 `worker-once`，数据库按自身 UTC 时间计算应补时槽。启动全局开关时从下一时槽继续，停止期间的时槽不补跑。历史命令显示最近 50 条记录。取消已排队或在途的 Run 使用 `cancel <run_id>`，租约和令牌不会出现在历史或 CLI 输出中。

积压满返回 `backlog_full`，活跃槽满或无任务时 Worker 返回 `idle`。逾期或三次领取仍未完成的任务在下一次唤醒进入 `dead_letter`，旧令牌不能再提交。人工查看终态后可通过新的合成事件重启检查。原型的上限和事务隔离见 ADR。

## 本地 Gate 结果

2026-11-10 最终快照 `r4` 在两套新建的 PostgreSQL 17.11 上完成 0015 → 0016 升级。Python 3.11 与 3.13 各通过 9 项，失败、错误、跳过均为 0。Windows 非集成回归以 UTF-8 运行，两版本各通过 1,746 项，536 项按过滤条件排除。全仓 Ruff lint 通过，本轮文件格式检查通过。全仓格式检查仍报告 3 份未改动文档的既有代码示例格式差异。

真实 PG 用例覆盖双 Worker 领取、事件和时槽去重、客户端时钟偏差、有限补跑、积压满后续跑、自然租约到期和接管、旧令牌提交拒绝、领取前及领取事务提交前后的进程退出、取消与死信、换版与全局停止、控制记录缺失拒绝、角色权限及 CLI。检查确认业务表和 Agent 执行记录保持为空，Saver 未初始化。验收新增的业务数据、Agent Run、模型调用和通知均为 0。

初轮 Windows 回归的旧 P7 用例因默认 GBK 解码失败，使用 UTF-8 后通过。`r2`、`r3` 的收尾断言使用 Alembic owner 直接解析 Saver schema，触发既有权限拒绝。最终改为通过 PostgreSQL 目录核验 Saver 未初始化，角色权限保持原样。完整历史数据库集成矩阵及远端 CI 本轮未运行。P12 本地 Gate 为 `passed`。[本地 Gate 封存](../artifacts/p12-control-20261110/LOCAL-GATE-SEAL.json) · [Python 3.11 原生](../artifacts/p12-control-20261110/r4/311/RESULT.json) · [Python 3.13 原生](../artifacts/p12-control-20261110/r4/313/RESULT.json)

复验使用 [本地隔离工具](../artifacts/p12-control-20261110/run_gate.py)。从仓库根目录将 `PYTHONPATH` 设为 `scripts`，以 Python 3.13 运行该工具，传入新批次名和经核对未占用的私有 IPv4 `/28` 网段。工具绑定已缓存的固定镜像，只创建新的内部网络、空数据库与数据卷。
