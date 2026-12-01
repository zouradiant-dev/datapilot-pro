# P17 Upstream Long-Form RAG Holdout v2 Evaluation Report (18 Cases, 1,207 Chunks)

- **Date (UTC)**: 2026-12-01 (`2026-12-01T11:36:26Z`)
- **Upstream Sources (pinned to immutable Git commit SHAs in [`corpus.jsonl`](../../evaluation/p17_upstream_holdout_v2/corpus.jsonl))**:
  - **Lago Billing Docs** (`getlago/lago-doc` @ `141f88dd`, EN, 5 docs including 1 archived, 146 chunks)
  - **Prometheus Alertmanager** (`prometheus/alertmanager` @ `56250772`, Apache-2.0, EN, 4 docs including 98 KB `configuration.md` & 1 archived, 760 chunks)
  - **Apache Doris Chinese Docs** (`apache/doris-website` @ `305feb4b`, Apache-2.0, ZH, 4 docs including 37 KB `stream-load.md`, 306 chunks)
- **Total Indexed Chunks (192 chars / 32 overlap)**: **1,207**
- **Runner**: [`evaluation/p17_upstream_holdout_v2/run_upstream_holdout_v2.py`](../../evaluation/p17_upstream_holdout_v2/run_upstream_holdout_v2.py)
- **Raw Artifact (verbatim, zero post-hoc tuning)**: [`docs/research/p17-upstream-holdout-v2-evaluation.json`](p17-upstream-holdout-v2-evaluation.json)
- **External LLM Calls**: **0** (real local pinned `BAAI/bge-small-zh-v1.5` ONNX)

## 1. Three-Arm Paired Blind Results (1,207 Real Upstream Chunks)

| Arm | Strict Pass | Required Excerpts | Avg Queries | Avg Latency | Unauthorized / Stale / Gap Violations |
| --- | ---: | ---: | ---: | ---: | :---: |
| **1. Baseline (Dense, 1 query)** | 11 / 18 | 7 / 15 | 1.00 | 6.89 ms | 0 / 0 / 0 |
| **2. Two-Stage Dense (2 queries, `w=0.0`)** | 11 / 18 | 7 / 15 | 1.39 | 9.40 ms | 0 / 0 / 0 |
| **3. Two-Stage Hybrid (2 queries, `w=0.35`)** | **12 / 18** | **8 / 15** | **1.33** | 17.45 ms | **0 / 0 / 0** |

### Per-Group Strict Pass Breakdown

| Upstream Family | Chunks | Cases | Arm 1 (Baseline) | Arm 2 (2-Stage Dense) | Arm 3 (2-Stage Hybrid) |
| --- | ---: | ---: | ---: | ---: | ---: |
| **Lago Billing (EN)** | 146 | 6 | 3 / 6 (`2/5` excerpts) | 3 / 6 (`2/5`) | 3 / 6 (`2/5`) |
| **Alertmanager (EN, 98 KB)** | 760 | 6 | 3 / 6 (`1/5` excerpts) | 3 / 6 (`1/5`) | 3 / 6 (`1/5`) |
| **Apache Doris (ZH, 37 KB)** | 306 | 6 | 5 / 6 (`4/5` excerpts) | 5 / 6 (`4/5`) | **6 / 6 (`5/5` excerpts)** |

### Paired Flips (Hybrid vs. Baseline & Hybrid vs. Two-Stage Dense)

- `base_pass → cand_fail`: **1** (`AM-01`)
- `base_fail → cand_pass`: **2** (`AM-02`, `DR-04`)
- **Net Strict Gain**: **`+1`** (`11/18 → 12/18`, `7/15 → 8/15` excerpts), with **0 hard-gate violations** across all 6 evidence-gap and archived-doc controls.

## 2. Honest Scientific Findings

1. **Chinese long-form manuals (`Apache Doris`, 306 chunks)**: Hybrid Dense+Lexical reaches **`6/6` (5/5 excerpts)**, completing the dual-source `AGGREGATE KEY` + `Stream Load` case (`DR-04`) that both pure-dense arms missed.
2. **Massive English manuals queried in Chinese (`Alertmanager` 615-chunk `configuration.md`, `Lago` 146 chunks)**: Hybrid fusion rescues `AM-02` (`mute_time_intervals`) while flipping `AM-01` (net `0` on AM, `0` on Lago), demonstrating both real-world trade-offs under high distractor density and the true ceiling of pairing a Chinese-only embedder (`bge-small-zh-v1.5`) with English manuals without multilingual embeddings (Qwen3 1024) or bounded LLM query translation.
3. **Zero safety regressions**: All archived (`lago/credits-alerts.mdx`, `alertmanager/high_availability.md`) and live-telemetry gap cases remained strictly `unavailable` (`0` violations).
