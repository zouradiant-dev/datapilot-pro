# P17 RAG Holdout v2 Three-Arm Paired Evaluation Report (18 Cases)

- **Date (UTC)**: 2026-12-01 (`2026-12-01T11:25:06Z`)
- **Provenance**: Locally authored technical reference corpus covering 3 families strictly disjoint from Dev and External Holdout v1 (**PostgreSQL 17 ZH**, **Redis Persistence/Replication EN**, **Docker Storage/Networking EN**; 10 docs including 2 archived/unauthorized controls, 18 cases / 15 required excerpts).
- **Runner**: [`evaluation/p17_rag_holdout_v2/run_holdout_v2.py`](../../evaluation/p17_rag_holdout_v2/run_holdout_v2.py)
- **Raw Artifact (verbatim, zero post-hoc tuning)**: [`docs/research/p17-rag-holdout-v2-evaluation.json`](p17-rag-holdout-v2-evaluation.json)
- **External LLM Calls**: **0** (real local pinned `BAAI/bge-small-zh-v1.5` ONNX + 192/32 chunking)

## 1. Three-Arm Paired Comparison (Locked Strategies)

| Arm | Strict Pass | Required Excerpts | Avg Queries | Avg Latency | Unauthorized / Stale / Gap Violations |
| --- | ---: | ---: | ---: | ---: | :---: |
| **1. Baseline (Dense, 1 query)** | 14 / 18 | 11 / 15 | 1.00 | 6.50 ms | 0 / 0 / 0 |
| **2. Two-Stage Dense (2 queries, `w=0.0`)** | 16 / 18 | 13 / 15 | 1.39 | 9.37 ms | 0 / 0 / 0 |
| **3. Two-Stage Hybrid (2 queries, `w=0.35`)** | **18 / 18** | **15 / 15** | **1.33** | **8.34 ms** | **0 / 0 / 0** |

### Per-Group Strict Pass Breakdown

| Document Family | Cases | Arm 1 (Baseline) | Arm 2 (2-Stage Dense) | Arm 3 (2-Stage Hybrid) |
| --- | ---: | ---: | ---: | ---: |
| **PostgreSQL 17 (ZH)** | 6 | 6 / 6 | 6 / 6 | **6 / 6** |
| **Redis (EN docs, ZH queries)** | 6 | 3 / 6 | 4 / 6 | **6 / 6** |
| **Docker (EN docs, ZH queries)** | 6 | 5 / 6 | 6 / 6 | **6 / 6** |

### Paired Flips

- **Hybrid vs. Baseline**: `base_pass → cand_fail`: **0** · `base_fail → cand_pass`: **`+4`** (`DK-03`, `RD-02`, `RD-03`, `RD-04`).
- **Hybrid vs. Two-Stage Dense**: `base_pass → cand_fail`: **0** · `base_fail → cand_pass`: **`+2`** (`RD-02`, `RD-04`) — while also reducing average queries (`1.39 → 1.33`) and latency (`9.37 ms → 8.34 ms`) because exact English identifiers (`BGSAVE`, `appendfsync`) resolved on Query 1.

## 2. Scope & Honesty Boundaries

- This corpus is locally authored (not fetched from upstream Git repositories) and uses concise technical documents (~200–300 chars each), which makes absolute pass rates higher than long-form multi-page upstream manuals (like Kill Bill / GitLab in Holdout v1).
- The controlled 3-arm ablation isolates the incremental contribution of two-stage retry (`+2`) and bilingual lexical fusion (`+2` additional, `+4` total) with **0 regressions** and **0 hard-gate violations** on archived/unauthorized/gap controls.
