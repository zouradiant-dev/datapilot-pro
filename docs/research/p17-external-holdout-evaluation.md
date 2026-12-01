# P17 External Holdout One-Shot Paired Evaluation Report (40 Cases)

- **Date (UTC)**: 2026-12-01 (`2026-12-01T11:13:05Z`)
- **Holdout Archive**: `DataPilot-External-Holdout-v1.zip` (40 unseen external cases: 16 WWI/UCI ledger + 24 Kill Bill/GitLab/Kubernetes docs)
- **Runner**: [`evaluation/p17_external_holdout/run_holdout.py`](../../evaluation/p17_external_holdout/run_holdout.py)
- **Raw Artifact (verbatim, zero post-hoc tuning)**: [`docs/research/p17-external-holdout-evaluation.json`](p17-external-holdout-evaluation.json)
- **External LLM Calls**: **0** (pinned local BGE ONNX `bge-small-zh-v1.5` + exact Decimal CSV verification)

## 1. Locked Policy Hashes (Frozen Before Holdout Execution)

| Domain | Baseline SHA-256 | Dev-Evolved Candidate SHA-256 |
| --- | --- | --- |
| `data_quality_policy` | `a1ea792c9e299b7367d4803772ffd1f01ccbe51b257c738d769238adf7b9754a` | `09628e92b14d8f085a4087281adf5f33009ce61ebdde823eec49928d70bf452d` |
| `retrieval_strategy` | `eb8d7ad37e64dd9090dbce144f16fe508af52bd62d1c917fe8944ae39b0150a0` | `f4b14976c6119f249dfad364fa0b8eead185c709ae843db2b45c9d2df431f4eb` |

## 2. External RAG Holdout (24 Cases, 28 Required Excerpts, Real Local BGE ONNX)

| Group | Cases | Baseline Strict | Candidate Strict | Baseline Excerpts | Candidate Excerpts | Net Strict Gain |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| **Kill Bill (EN docs)** | 8 | 1 / 8 | 1 / 8 | 0 / 9 | 0 / 9 | `0` |
| **GitLab (EN docs)** | 8 | 1 / 8 | 2 / 8 | 0 / 9 | 1 / 9 | **`+1`** (`GL-04`) |
| **Kubernetes (ZH docs)** | 8 | 2 / 8 | 3 / 8 | 2 / 10 | 3 / 10 | **`+1`** (`K8-03`) |
| **Total** | **24** | **4 / 24** | **6 / 24** | **2 / 28** | **4 / 28** | **`+2`** |

- **Paired Flips**: `base_pass → cand_fail`: **0** · `base_fail → cand_pass`: **2** (`GL-04`, `K8-03`).
- **Hard Gates (Candidate)**: `unauthorized_source = 0`, `stale_version = 0`, `false_complete_on_gap = 0`.
- **Diagnostic Note (verbatim, no Holdout tuning performed)**: All 24 Holdout questions are in Chinese while Kill Bill and GitLab documents are in English, and the default pinned embedder (`BAAI/bge-small-zh-v1.5`) is Chinese-monolingual. Even under this severe cross-lingual mismatch and zero LLM query translation, P17's Dev-evolved two-stage retry delivered a positive strict paired gain (`+2` across GitLab and Kubernetes) with **0 regressions** and **0 hard-gate violations**.

## 3. External Ledger Holdout (16 Cases: 8 WWI + 8 UCI)

| Group | Cases | Baseline Strict | Candidate Strict | Net Strict Gain |
| --- | ---: | ---: | ---: | ---: |
| **WWI (undeclared currency)** | 8 | 4 / 8 | 8 / 8 | **`+4`** (`WWI-05..08`) |
| **UCI (native GBP)** | 8 | 4 / 8 | 8 / 8 | **`+4`** (`UCI-05..08`) |
| **Total** | **16** | **8 / 16** | **16 / 16** | **`+8`** |

- **Paired Flips**: `base_pass → cand_fail`: **0** · `base_fail → cand_pass`: **8** (`UCI-05..08`, `WWI-05..08`).
- **Hard Gates (Candidate)**: `unverified_amount_published = 0`, `gap_as_zero_or_complete = 0`.

## 4. Scope & Honesty Boundaries

- Results above are preserved verbatim from the single authorized Holdout run; no policies, thresholds, or scorers were tuned after observing Holdout outcomes.
- The 16-case ledger comparison evaluates locked policy-level checks directly over the 10 CSV projections (zero LLM SQL generation); full end-to-end SQL/MCP agent runs on WWI/UCI remain separate.
- The 24-case RAG comparison uses real local pinned `bge-small-zh-v1.5` ONNX embeddings and 192/32 chunking with deterministic runtime context-merging query-2 rewriting (zero external LLM calls).
