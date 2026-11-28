# DataPilot Pro

DataPilot Pro answers questions about SaaS operations and shows where each figure came from. Upload a CSV or Excel workbook, confirm the field mappings and metric definition, then ask a question in the browser. The agent queries PostgreSQL and independently recomputes the figures in Python. Its reports link numbers to verification records and document claims to source passages.

**Example question (translated)**  “How much revenue came from paid invoices in October? How does that compare with September?” In the bundled synthetic sample, October totals **300 CNY** and September **400 CNY**. The report records the metric version, date range and verification for each figure. [Recorded browser walkthrough](docs/chat-first-ui.md)

[Run locally](#run-the-demo-locally-synthetic-data) · [Evaluation](#evaluation) · [Architecture diagrams](docs/architecture-overview.md) · [Paper (PDF)](paper/DataPilot-Pro-English.pdf) · [LaTeX and reproduction instructions](paper/README.md) · [中文](README.md)

## Run the demo locally (synthetic data)

For a first installation, use Python 3.11–3.13, [uv](https://docs.astral.sh/uv/) and Docker Desktop (WSL 2 with Linux containers on Windows). Run the following in PowerShell at the repository root. The default demo uses scripted model decisions and runs PostgreSQL, tool calls and verification locally. It requires no model API key. For an existing database, follow the [incremental setup](docs/product-demo.md#windows-增量部署).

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

1. Open the [local web app](http://127.0.0.1:8501/), load the synthetic SaaS sample, review the schema and confirm the import.
2. In data management, confirm the field mappings and the `paid_invoice_revenue` metric. Return to chat and ask `十月份的收入是多少？` (What was October revenue?).
3. Check the time window and metric, confirm the scope, then approve execution. Refresh the report to see **300 CNY** and its Evidence and Verification records. [Sample window and steps](docs/product-demo.md#操作流程与验收边界)

To search authorized TXT or Markdown documents, first download the default BGE model with `uv run --locked datapilot rag model-fetch`. [Document retrieval setup](docs/rag-pipeline.md)

## How an answer is verified

| Stage | What happens |
|---|---|
| Scope | Streamlit collects the question. The FastAPI host binds the dataset version, metric definition and document access. The user confirms the scope and separately approves execution. |
| Query | LangGraph schedules SQL, retrieval and reporting tasks. Tools access business data through MCP with scoped read-only credentials. SQLGlot checks the SQL syntax tree. |
| Verify | The verifier reads source columns and independently recomputes the metric in Python. For citations, it checks the source document and passage. A partial report identifies the verified results and missing evidence. |
| Recover | PostgreSQL stores checkpoints, a call journal and a budget ledger. Recovery reuses committed results and flags calls with unknown outcomes for reconciliation. |

[Architecture and sequence diagrams](docs/architecture-overview.md) · [Metric definitions and verification](docs/semantic-metrics.md) · [Cross-source reports](docs/cross-source-report.md) · [Recovery](docs/recovery.md)

## Evaluation

| Scope | Result and evidence |
|---|---|
| Live model on 60 synthetic SaaS cases | The frozen DeepSeek Flash candidate, with a cumulative budget of 48k tokens per run, scored **60/60** on both the strict and business criteria. The runtime handled 54 cases, and the host correctly refused six. All **36/36** required numeric checks and **36/36** required citations passed. [Formal evaluation](docs/research/p7-formal60-48k-acceptance.md) |
| Five local engineering scenarios | With scripted decisions and real PostgreSQL/MCP, three runs completed, one reported unavailable evidence and one blocked on an unknown call outcome. All five run signatures matched after restarting the API and UI. [Demo acceptance](docs/releases/p7-engineering-candidate-v1/frozen/p7-demo-acceptance.md) |
| Engineering regression | The general Python 3.11 and 3.13 CI jobs passed at commit `57de608`. Database isolation, backup recovery and proactive-agent checks have separate test scopes. [GitHub Actions](https://github.com/zouradiant-dev/datapilot-pro/actions/runs/43219225129) · [Release verification](docs/p10-release-validation.md) |

The formal evaluation used developer-authored synthetic cases and host-reviewed scopes. Independent human review of the task semantics remains open. The public repository includes evaluation summaries. Raw logs, signed bundles and business data stay local. [Evaluation history and earlier failures](docs/evaluation.md) · [Delivery status](docs/current-status.md)

## Code and extensions

| Start here | What to look for |
|---|---|
| [Web app and API](src/datapilot/web/) · [HTTP API reference](docs/api-v1.md) | Conversations, metric confirmation, approvals, reports and traces |
| [Orchestration](src/datapilot/orchestration/) · [Execution flow](docs/orchestration.md) | Planner, scheduler and worker tool loops |
| [Metric verification](src/datapilot/semantics/) · [Retrieval](src/datapilot/rag/) | Independent recomputation, evidence records, BGE and pgvector |
| [Dry-cleaning POS reporting](docs/p9-drycleaning.md) · [Proactive investigation and notifications](docs/proactive-evaluation.md) | Two local applications of the analytics workflow |
| [Tenancy and deployment](docs/production-security.md) · [Model routing and caching](docs/p11-delivery-review.md) | Local validation and production admission requirements |

After installing the locked development environment, run the checks that use neither a business database nor a live model API:

```powershell
uv run --locked pytest -m 'not integration and not live' -q
```

[Integration test setup](docs/p10-release-validation.md) · [Engineering history](docs/engineering-history.md) · [Development guidelines](AGENTS.en.md)
