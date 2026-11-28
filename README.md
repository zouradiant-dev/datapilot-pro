# DataPilot Pro

DataPilot Pro 是一个能说明数字从哪里来的 SaaS 经营分析 Agent。你可以上传 CSV 或 Excel，确认业务字段和指标口径，再用自然语言提问。它从 PostgreSQL 查询数据，用 Python 独立复算指标，并在报告里列出数字和文档引文各自的依据。

**示例问题** “十月份已支付账单的收入是多少？那和九月份比呢？”在仓库自带的合成样例上，十月是 **300 CNY**，九月是 **400 CNY**。打开报告可以看到采用的指标版本、时间窗口和验证记录。[查看这次浏览器演示](docs/chat-first-ui.md)

[本地运行](#本地运行安全合成数据) · [评测结果](#评测结果) · [架构图](docs/architecture-overview.md) · [英文论文（PDF）](paper/DataPilot-Pro-English.pdf) · [论文源码与复现](paper/README.md) · [English](README.en.md)

## 本地运行（安全合成数据）

首次安装需要 Python 3.11–3.13、[uv](https://docs.astral.sh/uv/) 和 Docker Desktop（Windows 使用 WSL 2 / Linux 容器）。在仓库根目录的 PowerShell 中执行下面的命令。默认使用脚本模拟模型决策，无需 API Key；数据库、工具调用及数值核验均在本机实际运行。已有数据库请使用[增量部署步骤](docs/product-demo.md#windows-增量部署)。

```powershell
$env:PYTHONUTF8 = '1'
uv sync --locked --python 3.11
uv run --locked python scripts/configure_local.py
docker compose up -d --wait
uv run --locked datapilot db-init
uv run --locked datapilot migrate
uv run --locked datapilot runtime-init
uv run --locked datapilot seed
uv run --locked datapilot health
.\scripts\start_demo.ps1
```

1. 打开 [本地网页](http://127.0.0.1:8501/)，选择“加载合成 SaaS 样例”，审阅字段后确认入库。
2. 在数据管理页确认字段映射和 `paid_invoice_revenue`（已支付账单收入），回到对话页询问十月份的收入。
3. 核对时间窗口和指标口径，确认分析范围，再批准执行。刷新报告，查看 **300 CNY** 及对应的 Evidence 和 Verification 记录。[样例窗口与操作步骤](docs/product-demo.md#操作流程与验收边界)

如需检索自己授权的 TXT 或 Markdown 文档，先运行 `uv run --locked datapilot rag model-fetch` 下载默认的 BGE 模型。[文档检索配置](docs/rag-pipeline.md)

## 一个答案怎样得到验证

| 环节 | 系统怎样处理 |
|---|---|
| 确认问题 | Streamlit 收集问题，FastAPI 将数据版本、指标定义和可读文档绑定到这次请求。用户分别确认范围和批准执行。 |
| 取数与检索 | LangGraph 调度 SQL、检索和报告任务。工具通过 MCP 使用各自的只读凭据；SQLGlot 检查查询语法树。 |
| 验证与报告 | 对数值，系统读取原始列，在 Python 中重算并与 SQL 结果对照。对引文，系统核对已授权原件和引用位置。部分证据缺失时，报告列出已经核实的结果和缺口。 |
| 恢复中断 | PostgreSQL 保存检查点、调用日志和预算记录。恢复时复用已提交的结果，结果未知的调用留待核对。 |

[架构与时序图](docs/architecture-overview.md) · [指标定义与六层验证](docs/semantic-metrics.md) · [跨源报告](docs/cross-source-report.md) · [中断恢复](docs/recovery.md)

## 评测结果

| 验证范围 | 结果与证据 |
|---|---|
| 真实模型，60 道合成 SaaS 业务题 | 封存的 DeepSeek Flash 候选使用每次运行 48k token 的累计预算，严格评分和业务评分均为 **60/60**。其中 54 道进入执行流程，6 道由宿主按预期拒绝。应验证的数值和必需引文各 **36/36**。 [正式评测报告](docs/research/p7-formal60-48k-acceptance.md) |
| 本地工程演示，5 个场景 | 使用脚本模型和真实 PostgreSQL/MCP，3 项完成、1 项因证据不足返回不可用、1 项因调用结果未知被阻断。重启 API 和 UI 后，五项运行签名均一致。[演示验收](docs/releases/p7-engineering-candidate-v1/frozen/p7-demo-acceptance.md) |
| 工程回归 | 发布提交 `57de608` 的 Python 3.11 和 3.13 通用 CI 矩阵通过。隔离数据库、备份恢复与主动 Agent 的专项测试分别记录。[GitHub Actions](https://github.com/zouradiant-dev/datapilot-pro/actions/runs/43219225129) · [发布验证](docs/p10-release-validation.md) |

正式评测使用开发者构造的合成题和经宿主审阅的分析范围。独立人工语义审查仍待完成。仓库公开评测汇总和证据摘要，原始日志、签名包及业务数据保存在本地。[评测历史与早期未通过项](docs/evaluation.md) · [交付状态](docs/current-status.md)

## 代码与扩展

| 从哪里开始 | 可以找到什么 |
|---|---|
| [网页与 API](src/datapilot/web/) · [HTTP 接口文档](docs/api-v1.md) | 对话、指标确认、执行审批、报告和运行记录 |
| [任务编排](src/datapilot/orchestration/) · [执行流程](docs/orchestration.md) | 规划器、调度器和 Worker 的工具循环 |
| [指标验证](src/datapilot/semantics/) · [文档检索](src/datapilot/rag/) | 数值复算、证据记录、BGE 与 pgvector |
| [干洗店 POS 报表](docs/p9-drycleaning.md) · [主动调查与通知](docs/proactive-evaluation.md) | 复用分析流程的两个本地示例 |
| [租户与部署](docs/production-security.md) · [模型路由与缓存](docs/p11-delivery-review.md) | 已验证的本机能力及面向生产的准入条件 |

开发环境安装后，可运行无需业务数据库和模型 API 的测试：

```powershell
uv run --locked pytest -m 'not integration and not live' -q
```

[集成测试运行条件](docs/p10-release-validation.md) · [工程历史与复现命令](docs/engineering-history.md) · [开发约定](AGENTS.md)
