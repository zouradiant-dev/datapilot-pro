# P10 发布验证入口

通用 GitHub Actions 集成测试使用新建的合成 PostgreSQL 实例，验证真实 MCP、PG 和本地 HTTP Mock。P10A、P10B 和 P16 专项各需独立的库、身份或镜像配置。历史 P10 验收与发布候选分别留证。

| 验证范围 | pytest 选择器 | 环境 |
| --- | --- | --- |
| 非集成与协议 | `not integration and not live` | 原锁定 Python 环境 |
| 通用 PG／MCP | `integration and not live and not p10a and not p10b and not p16` | 单个新建 PG17／pgvector 测试库，Fake／HTTP Mock |
| P10A 专项 | `integration and p10a and not live` | 专用 Runner 创建两个合成租户及独立容量夹具 |
| P10B 专项 | `integration and p10b and not live` | 专用 Runner 创建源库、空恢复库和外部租户夹具。物理 PITR 另有固定镜像入口 |
| P16 专项 | `integration and p16 and not live` | 供应商 Mock 或重启演练的专用库。[主动 Agent 评测](proactive-evaluation.md) |

专项 Runner 设置各自的显式 opt-in 和隔离库配置。未选择专项时对应夹具跳过。已请求专项但缺少夹具时直接报错。P10A／P10B 在发布验收中保留独立结果。

在仓库根目录运行。使用未占用的批次编号和固定的本地测试镜像。封存复验时，`DATAPILOT_RELEASE_CANDIDATE_ROOT` 指向含 `SOURCE.json` 与 `source/` 的本地候选目录，Runner 复核并使用已封存文件。

```powershell
.venv-313/Scripts/python.exe -B scripts/p10a_tenant_admission.py r9
.venv-313/Scripts/python.exe -B scripts/p10b_rehearsal.py r7
.venv-313/Scripts/python.exe -B scripts/p10b_pitr_drill.py 9
```

候选清单绑定源码逐文件 SHA256、镜像标识、选择器、JUnit 和结果原件。受限评测、数据库、模型权重和凭据通过各自的受控机制管理。既有 GitHub Actions 结果只归对应提交。生产部署与 P10C 需各自准入。[P10A 原始验收](tenant-isolation.md) · [P10B 原始验收](backup-retention.md)
