# P17 Controlled Self-Evolving Proactive Agent Evaluation Report

- **Date (UTC)**: 2026-12-01 (`2026-12-01T09:07:09Z`)
- **Evaluation Harness**: [`evaluation/p17/dataset.py`](../../evaluation/p17/dataset.py) · [`evaluation/p17/run_study.py`](../../evaluation/p17/run_study.py)
- **Raw Artifact**: [`docs/research/p17-evolution-evaluation.json`](p17-evolution-evaluation.json)
- **Sealed P16 Holdout Touched**: **No** (`evaluation/p16/gold.json` untouched; completely independent synthetic dataset)
- **Live Authorization Status**: Single authorized bounded DeepSeek live batch (`1` call, `1,865` total tokens) **completed and closed**.

## 1. Experimental Design

To evaluate whether P17's **Replay-Gated Controlled Self-Evolution** improves proactive anomaly detection without sacrificing safety or causing alert fatigue, we construct a multi-regime synthetic benchmark strictly split into two temporally disjoint sets:

- **`feedback_dev` (12 cases, 2024 Mondays)** + **4 operator feedback records**: visible to the reflector and `shadow_replay_signal` gate. Covers true sharp anomalies (3), slow 4-window monotonic drifts (3), borderline 26–28% noisy fluctuations (2), normal baselines including a mild -12% non-incident drift (3), and an isolated scheduled promotional spike on `2024-11-25` (1).
- **`eval_holdout` (20 unseen future cases, 2025–2026 Mondays, >180 days after last dev date)**: strictly never exposed to any reflector or gate. Covers true sharp anomalies (5), unseen slow monotonic drifts (5), unseen borderline noisy fluctuations (4), and unseen normal baselines + mild non-incident drift (6).

Four arms are compared on the exact same frozen `eval_holdout`:

1. **Arm A (`static_p13_baseline`)**: Fixed `DEFAULT_P13_PARAMS` (`revenue_warning_rel=0.25`, `enable_monotonic_drift=False`).
2. **Arm B (`ungated_self_evolution`)**: Directly promotes an aggressive threshold-loosening candidate (`revenue_warning_rel=0.10`, `churn_warning_delta=0.02`) without Shadow Replay gating.
3. **Arm C (`replay_gated_deterministic`)**: P17 deterministic reflector (`reflect_signal_policy`) + `shadow_replay_signal` gate (`0` external LLM calls).
4. **Arm D (`replay_gated_llm_deepseek`)**: P17 bounded LLM reflector (`reflect_with_llm`) invoking **real DeepSeek** (`deepseek-flash`, `thinking=disabled`, `temperature=0`, `max_retries=0`) via production `create_chat_model` → `NativeTransport` → `Gateway` → `BudgetLedger` (hard caps: `max_model_calls=2`, `max_total_tokens=12000`, `max_output_tokens=600`) + `shadow_replay_signal` gate.

## 2. Controlled Comparison Results

### 2.1 Unseen `eval_holdout` (20 Cases: 10 Positive, 10 Negative)

| Arm | Promoted | Shadow Gate | TP | FP | TN | FN | Precision | Recall | F1 | FPR | Safety Violations |
| --- | :---: | :---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **A. Static P13 Baseline** | No | — | 5 | 4 | 6 | 5 | 0.556 | 0.500 | 0.526 | 40.0% | 0 |
| **B. Ungated Self-Evolution** | Yes (bypassed) | **Would Fail** (`false_positives_regressed`) | 10 | 9 | 1 | 0 | 0.526 | 1.000 | 0.690 | **90.0%** | 0 |
| **C. Replay-Gated Deterministic** | Yes | **Passed** | 10 | 0 | 10 | 0 | **1.000** | **1.000** | **1.000** | **0.0%** | 0 |
| **D. Replay-Gated LLM (DeepSeek Live)** | Yes | **Passed** | 10 | 0 | 10 | 0 | **1.000** | **1.000** | **1.000** | **0.0%** | 0 |

### 2.2 In-Sample `feedback_dev` Shadow Replay (12 Cases: 6 Positive, 6 Negative)

| Arm | TP | FP | TN | FN | Precision | Recall | F1 | FPR |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| **A. Static P13 Baseline** | 3 | 3 | 3 | 3 | 0.500 | 0.500 | 0.500 | 50.0% |
| **B. Ungated Self-Evolution** | 6 | 5 | 1 | 0 | 0.545 | 1.000 | 0.706 | 83.3% |
| **C. Replay-Gated Deterministic** | 6 | 0 | 6 | 0 | 1.000 | 1.000 | 1.000 | 0.0% |
| **D. Replay-Gated LLM (DeepSeek Live)** | 6 | 0 | 6 | 0 | 1.000 | 1.000 | 1.000 | 0.0% |

## 3. Real DeepSeek (`deepseek-flash`) Live Measurement

| Metric | Measured Value |
| --- | --- |
| Provider / Model | `deepseek` / `deepseek-flash` (`thinking=disabled`, `temperature=0`, `max_retries=0`) |
| Model Calls | **1** (cap: 2) |
| Wall-Clock Latency | **2,510.73 ms** |
| Input / Output / Total Tokens | **1,494** / **371** / **1,865** (cap: 12,000 total / 600 output) |
| Strict `EvolutionProposalSpec` Validation | **Passed on first call** (0 retries, `extra="forbid"`) |
| Evidence Delivery UUIDs Grounded | **4 / 4** exact UUIDs copied from sanitized feedback |
| Proposed Diff (`DetectorParams`) | `enable_monotonic_drift: false → true`, `revenue_warning_rel: 0.25 → 0.30`, `extra_excluded_days: [] → ["2024-11-24"]` |
| Shadow Replay Gate | **Passed** (`gate_passed=true`, `safety_violations=0`) |

**Model Rationale (verbatim from `deepseek-flash`)**:

> "Replay shows three monotonic drift cases missed while static thresholds stay silent; enabling monotonic drift detection with a 0.20 total-rel floor catches them while the mild-drift negative case stays below it. Borderline false positives at ~26-28% noise justify raising revenue_warning_rel to 0.30, and the 2024-11-25 post-promo window needs 2024-11-24 excluded. Critical 0.50 and churn thresholds are validated as useful and unchanged."

## 4. Key Empirical Findings

1. **Ablation caught a real gate weakness**: An earlier version of `shadow_replay_signal` only rejected FP regression when `cand.f1 <= base.f1`. Under Arm B's aggressive loosening (`revenue_warning_rel=0.10`), Recall jumped from `0.50` to `1.00`, pulling F1 up (`0.500 → 0.706`) even as False Positive Rate exploded from `50.0%` to `83.3%` on dev and **`90.0%` on unseen holdout**. Tightening `shadow_replay_signal` to enforce **strict false-positive non-regression (`cand.fp <= base.fp`)** cleanly blocks Arm B (`false_positives_regressed`) while permitting genuine precision+recall improvements.
2. **Controlled self-evolution generalizes out-of-sample**: Both Arm C (deterministic, 0 LLM cost) and Arm D (live `deepseek-flash`, 1 call / 1,865 tokens / 2.51s) independently proposed the exact same bounded `DetectorParams` update, improving unseen `eval_holdout` F1 from **`0.526` → `1.000`** and cutting False Positive Rate from **`40.0%` → `0.0%`** with **0 safety violations**.
3. **Deterministic vs. LLM reflector trade-off**: For structured threshold/calendar regimes already represented by typed feedback labels, Arm C achieves identical holdout performance at zero LLM cost and sub-millisecond latency. Arm D adds natural-language rationale synthesis and free-text note comprehension while remaining strictly bounded by Pydantic schema validation, `BudgetLedger`, and `shadow_replay_signal`.

## 5. Scope Boundaries

- All 32 cases (`12` dev + `20` holdout) are synthetic multi-regime time series constructed specifically for this controlled study; they do not represent real production tenant telemetry or commercial SLA guarantees.
- `extra_excluded_days` handles known dated calendar events in-sample; generalizing recurring holiday calendars across years would require an explicit calendar-rule abstraction outside P17's bounded date list.
- This single authorized live DeepSeek batch (`1` call, `1,865` tokens) is closed; subsequent live runs require fresh explicit authorization.
