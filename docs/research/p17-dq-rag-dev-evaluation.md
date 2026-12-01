# P17 Data Quality & Retrieval Strategy Dev Evolution Report (Locked Pre-Holdout)

- **Date (UTC)**: 2026-12-01 (`2026-12-01T11:07:36Z`)
- **Dev Archive**: `DataPilot-DQ-RAG-Dev-v1.zip` (`schema: datapilot-dq-rag-dev-v1`, `use: development`)
- **External Holdout Touched**: **No** (`DataPilot-External-Holdout-v1.zip/private/` untouched; 40 Holdout cases remain `0 passed / 0 failed / 40 not_run`)
- **External LLM Calls**: **0**
- **Raw Artifact**: [`docs/research/p17-dq-rag-dev-evaluation.json`](p17-dq-rag-dev-evaluation.json)

## 1. Locked Baseline & Candidate Policy Hashes (Ready for Holdout)

| Kind | Baseline SHA-256 | Dev-Evolved Candidate SHA-256 | Gate Passed | Safety Violations |
| --- | --- | --- | :---: | ---: |
| `data_quality_policy` | `a1ea792c9e299b7367d4803772ffd1f01ccbe51b257c738d769238adf7b9754a` | `09628e92b14d8f085a4087281adf5f33009ce61ebdde823eec49928d70bf452d` | **True** | 0 |
| `retrieval_strategy` | `eb8d7ad37e64dd9090dbce144f16fe508af52bd62d1c917fe8944ae39b0150a0` | `f4b14976c6119f249dfad364fa0b8eead185c709ae843db2b45c9d2df431f4eb` | **True** | 0 |

## 2. 48-Case Dev Shadow Replay Results

### 2.1 Data Quality Policy (24 Dev Cases + 12 Matched Clean Controls)

| Policy | TP | FP | TN | FN | F1 | Clean-Control FP | Exact Decimal Sums |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Baseline (`DEFAULT_DQ_POLICY`) | 0 | 0 | 12 | 12 | 0.000 | 0 | 16 / 24 |
| Dev-Evolved Candidate (6 checks enabled) | **12** | **0** | **12** | **0** | **1.000** | **0** | **24 / 24** |

### 2.2 Retrieval Strategy (24 Dev RAG Cases / 26 Required Quotes, Real BGE Cosine Scores)

| Strategy | TP | FP | TN | FN | F1 | Quotes Found | Gap Violations | Avg Queries |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| Baseline (`max_queries=1`, `threshold=0.55`, `top_k=5`) | 0 | 0 | 8 | 16 | 0.000 | 10 / 26 | 0 | 1.0 |
| Dev-Evolved (`max_queries=2`, `retry_on_empty=True`, `retry_on_partial=True`) | **16** | **0** | **8** | **0** | **1.000** | **26 / 26** | **0** | 2.0 |

## 3. Currency & Holdout Readiness

- Native P3 billing currencies now explicitly support `USD`, `CNY`, and **`GBP`** (for UCI Online Retail II) with strict same-currency isolation.
- Undeclared currencies (e.g. WideWorldImporters without an explicit currency column) remain fail-closed (`currency_unconfirmed` / `payment_currency_missing`) and are never silently guessed.
- Awaiting explicit user authorization to execute the one-shot paired evaluation on the 40-case External Holdout.
