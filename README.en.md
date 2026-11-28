# DataPilot Pro — English Overview

DataPilot Pro is an evidence-driven agent for SaaS analytics. Upload CSV/XLSX files, confirm the metric and authorized scope, then ask a question in the browser. The agent returns independently recomputed figures, authorized document citations, and a business completion status. The host enforces access, approval, budgets, and verification.

[Run the local demo](#run-the-demo-locally-synthetic-data) · [Chinese README](README.md) · [Architecture](docs/architecture-overview.md) · [Delivery status](docs/current-status.md)

## Status

| Dimension | State |
|---|---|
| Engineering Demo Candidate | **ACCEPTED** (local single-user, synthetic data, scripted worker) |
| P9–P16 verified source (Python 3.11 / 3.13) | **PASS** (commit `57de608`, [GitHub Actions #43](https://github.com/zouradiant-dev/datapilot-pro/actions/runs/43219225129)) |
| Independent Business Quality | **PASS** (formal 60-case set, 455-file v4 candidate) |
| DeepSeek Live Gate | **PASS** (48k, strict 60/60, business 60/60) |
| Independent human semantic review | **NOT_VERIFIED** |

The public version covers SaaS analysis and P9–P16. The local demo uses synthetic data and runs without a model API key. [Delivery scope and evidence](docs/current-status.md)

## What it solves

SaaS analytics is less about generating SQL and more about making a number **defensible**:

- one question can map to several definitions (paid-invoice revenue vs MRR, customer churn vs subscription churn, half-open windows, CNY minor units);
- every published figure must answer *where it came from, which version, who confirmed it, and whether it can be recomputed*;
- documents are often mistaken for numeric proof, and correlation for causation;
- long agent runs mix model calls, tool calls and state commits across transactions, so naive retries duplicate spend or hide unknown outcomes.

DataPilot Pro encodes these constraints in types, permissions and verifiers rather than in prompts.

## Why an agent

A single text-to-SQL call cannot handle multi-source questions with dependencies, structured feedback, explicit approval and crash recovery. The agent plans a task DAG, runs a bounded tool loop, and keeps every step inside host-enforced boundaries.

```mermaid
flowchart LR
  U["User"] --> UI["Streamlit chat UI"]
  UI -->|HTTP only| API["FastAPI host<br/>session · CSRF"]
  API --> G["Goal v4 confirmation<br/>+ Journal approval"]
  G --> R["LangGraph coordinator"]
  R --> W["Worker loop<br/>SQL / RAG / Analysis / Report"]
  W --> M["MCP gateway<br/>least-privilege read-only"]
  M --> P[("PostgreSQL 17<br/>+ pgvector")]
  W --> V["P3 six-layer verification<br/>deterministic report"]
  V --> R
  R -.->|checkpoint / journal / ledger| E[("execution metadata")]
```

Full diagrams (layers, dual loop, end-to-end sequence, trust boundaries, recovery) are in [docs/architecture-overview.md](docs/architecture-overview.md); the long-form design is [docs/architecture.md](docs/architecture.md).

## Implemented features and limits

Implemented: chat-first UI and versioned `/api/v1` host; CSV/XLSX preview, confirmation and restricted ingestion; versioned dataset/semantic/metric registry; SQL MCP with SQLGlot AST whitelist, read-only roles and quotas; P3 six-layer metric verification with independent recomputation; scoped TXT/Markdown ingestion with fixed BGE embeddings and pgvector search; cross-source reports with claims, chart specs and four business-completion states; Goal v4 finite-scope confirmation and separate execution approval; durable LangGraph execution with official PostgreSQL checkpoints, journal, atomic budget ledger, artifacts and conservative unknown-outcome handling; maintenance/retention CLI.

| Area | Delivered scope |
|---|---|
| P9 POS reporting | Local dry-cleaning workbook workflow through the shared agent and P3. [Domain pack](docs/p9-drycleaning.md) |
| P10A/B isolation and recovery | Synthetic identities, isolated PostgreSQL cells, application-table RLS, local encrypted backup and recovery drills. [Release validation](docs/p10-release-validation.md) |
| P11A–D model governance | Local routing, constrained failover, reviewed exact caching and internal SLOs. [Delivery review](docs/p11-delivery-review.md) |
| P12–P16 proactive agent | Accepted local single-user MVP with deterministic detection, bounded investigation and in-app notifications. [Evaluation](docs/proactive-evaluation.md) |

BGE 512/ONNX is the default embedding profile. The optional Qwen3 profile has separate validation requirements.

## Verification evidence

The standard P9–P16 CI matrix passed on Python 3.11 and 3.13 for commit `57de608`. P10A, P10B and P16 specialist rehearsals have separate test scopes. [GitHub Actions #43](https://github.com/zouradiant-dev/datapilot-pro/actions/runs/43219225129) · [Release validation](docs/p10-release-validation.md)

Historical P7 CI passed on both versions for `23c44c7`. It covered unit and protocol regressions, real PostgreSQL/MCP integration with HTTP mocks, Ruff and formatting. [P7 CI scope](docs/research/p7-formal60-48k-acceptance.md#远端-ci) · [Earlier JUnit summary](docs/research/p7-actions-28-junit-summary.json)

Engineering demo (five real runs, real PostgreSQL 17/pgvector, MCP, BGE, P3 and durable execution; scripted/Fake model decisions): three `completed`, one `unavailable` (missing document fact, no fabrication), one `blocked` with `RECOVERY_UNCERTAIN` (no automatic re-send). The SQL and SQL+RAG runs publish **1432.25 CNY** bound to P3 Evidence/Verification; the combined report cites an authorized document chunk without claiming causation. API/UI restarts reproduce identical run signatures; revoking the RAG contract makes the report return `403 GOAL_REVOKED`. The **1432.25 CNY** figure belongs to the P7 demo's own synthetic dataset (2026-06 window); the **300 CNY** figure in the local quickstart is a different first-deployment sample (2025-10). They must not be compared or reused across datasets.

The formal DeepSeek Flash 48k evaluation covered 54 Runtime runs and six host refusals. The refusals incurred zero model calls. Strict and business scores were both 60/60, with boundary scores of 42/42 under both measures. [Formal acceptance report](docs/research/p7-formal60-48k-acceptance.md)

The historical 59-case intent holdout scored 46/59 for Rule-only, 58/59 for LLM-only and 57/59 for Hybrid. The earlier Gate 2B business batch stopped at `bh2-031` after a budget reservation failure, with 25 strict passes across 31 observed cases and 29 `not_run`. [Evaluation history](docs/evaluation.md)

## Run the demo locally (synthetic data)

Requires Python 3.11–3.13, [uv](https://docs.astral.sh/uv/) and Docker Desktop (WSL 2 / Linux containers on Windows).

```powershell
$env:PYTHONUTF8 = '1'
uv sync --locked --python 3.11
uv run --locked python scripts/configure_local.py
docker compose up -d --wait
uv run --locked datapilot db-init
uv run --locked datapilot migrate
uv run --locked datapilot runtime-init   # official Saver/checkpoint metadata (explicit ops step)
uv run --locked datapilot seed
uv run --locked datapilot health
.\scripts\start_demo.ps1
```

Open <http://127.0.0.1:8501/> (API on `127.0.0.1:8000`). Load the synthetic SaaS sample, confirm the schema, import, confirm the mapping and `paid_invoice_revenue`, ask a question, confirm the finite scope, then approve execution separately. The first-deployment sample (October 2025) revenue is **300 CNY**; it is separate from the P7 demo's 1432.25 CNY dataset. Fake mode replaces only model decisions; PostgreSQL, MCP, computation and verification really execute. Never run `docker compose down -v` or reset the database.

## Documentation map

- [Architecture overview](docs/architecture-overview.md) (Mermaid, current implementation)
- [Orchestration](docs/orchestration.md) · [Semantic metrics](docs/semantic-metrics.md) · [RAG pipeline](docs/rag-pipeline.md) · [Cross-source report](docs/cross-source-report.md) · [Recovery](docs/recovery.md)
- [Chat-first UI](docs/chat-first-ui.md) · [ADR-015](docs/adr/0015-chat-first-conversation.md) · [ADR-018](docs/adr/0018-trusted-goal-scope.md) · [ADR-019](docs/adr/0019-web-goal-confirmation.md)
- [P7 release index](docs/releases/p7-engineering-candidate-v1/README.md) · [Demo acceptance](docs/releases/p7-engineering-candidate-v1/frozen/p7-demo-acceptance.md) · [Evaluation status](docs/evaluation.md)
- [Career showcase](docs/showcase.md) · [Engineering history](docs/engineering-history.md) · [API contract](docs/api-v1.md)
- [Project constraints and Chinese agent guidelines](AGENTS.md) · [English agent guidelines](AGENTS.en.md)

## Development guidelines

Collaboration follows direct communication, continued execution of authorized work, the smallest correct change and factual delivery. Lead with the conclusion, keep investigating, implementing and verifying until the task is complete, focus code changes on the actual problem, and report what changed and what was checked.

Let errors surface where they should. Required configuration and internal contract errors must not be hidden behind defaults, empty results or layers of fallbacks. Keep the project's required input validation, authorization checks, timeouts, recovery protocols and handling of demonstrated failures.

The full guidelines are in [AGENTS.md](AGENTS.md) (project-specific constraints and Chinese general guidelines) and [AGENTS.en.md](AGENTS.en.md) (English general guidelines). Adapt the general sections to the project's needs, keep the relevant Chinese and English guidance aligned, and preserve the project-specific constraints and stage records.

## Boundaries

The default demo targets a trusted local single user. P10A also verifies local isolation backed by synthetic identities, PostgreSQL cells, and application-table RLS. Production identity, key management, offsite WAL, cutover and contractual SLAs require deployment evidence. Store model credentials in an ignored `.env` or the host environment. MCP subprocesses use separate least-privilege credentials. [Production admission](docs/production-security.md)
