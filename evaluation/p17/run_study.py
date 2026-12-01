"""P17 4-arm controlled comparison study runner (offline + optional bounded live DeepSeek).

Arms evaluated on the exact same frozen unseen `eval_holdout`:
  A. static_p13_baseline:       DEFAULT_P13_PARAMS, zero evolution.
  B. ungated_self_evolution:    Direct promotion of an aggressive threshold-loosening candidate
                                without Shadow Replay gating (demonstrates FP explosion).
  C. replay_gated_deterministic: P17 deterministic reflector + Shadow Replay gate (0 LLM calls).
  D. replay_gated_llm_deepseek: P17 bounded LLM reflector (`reflect_with_llm`) via production
                                Gateway + BudgetLedger + Shadow Replay gate.
"""

import argparse
import asyncio
import json
import time
from datetime import UTC, datetime
from decimal import Decimal
from pathlib import Path

from langchain_core.messages import AIMessage

from datapilot.config import Settings
from datapilot.contracts import AgentFailure
from datapilot.operations.evolution import (
    ReplayMetrics,
    evaluate_signal_cases,
    reflect_signal_policy,
    reflect_with_llm,
    shadow_replay_signal,
)
from datapilot.operations.signals import DEFAULT_P13_PARAMS, DetectorParams
from datapilot.orchestration.budget import BudgetLedger
from datapilot.orchestration.contracts import BudgetLimits
from datapilot.orchestration.model import Gateway, live_transport
from datapilot.orchestration.runtime import Cancellation
from evaluation.p17.dataset import build_p17_study_dataset


class _MeteredTransport:
    """Thin transport wrapper recording exact latency and token usage metadata."""

    def __init__(self, inner):
        self.inner = inner
        self.calls: list[dict] = []

    async def respond(self, messages, tools, *, attempt=None):
        t0 = time.perf_counter()
        response = await self.inner.respond(messages, tools, attempt=attempt)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        usage = dict(response.usage_metadata or {})
        details = usage.get("input_token_details") or {}
        self.calls.append(
            {
                "elapsed_ms": elapsed_ms,
                "input_tokens": usage.get("input_tokens"),
                "output_tokens": usage.get("output_tokens"),
                "total_tokens": usage.get("total_tokens"),
                "cache_read_tokens": details.get("cache_read"),
            }
        )
        return response


class _StaticMockTransport:
    def __init__(self, reply_json: str):
        self.reply_json = reply_json

    async def respond(self, messages, tools, *, attempt=None):
        return AIMessage(
            content=self.reply_json,
            usage_metadata={"input_tokens": 420, "output_tokens": 110, "total_tokens": 530},
        )


def _metrics_dict(m: ReplayMetrics) -> dict:
    neg = m.fp + m.tn
    fpr = round(m.fp / neg, 6) if neg else None
    return {
        **m.model_dump(mode="json"),
        "false_positive_rate": fpr,
    }


def _params_diff(base: DetectorParams, cand: DetectorParams) -> dict:
    b = base.model_dump(mode="json")
    c = cand.model_dump(mode="json")
    return {k: {"from": b[k], "to": c[k]} for k in b if b[k] != c[k]}


async def run_p17_study(
    *,
    live: bool = False,
    mock_llm_json: str | None = None,
    max_model_calls: int = 2,
    max_total_tokens: int = 12000,
    max_output_tokens: int = 600,
) -> dict:
    """Execute the 4-arm P17 controlled comparison study and return structured results."""
    dataset = build_p17_study_dataset()
    baseline = DEFAULT_P13_PARAMS

    # Arm A: Static P13 baseline
    arm_a_dev = evaluate_signal_cases(dataset.feedback_dev, baseline)
    arm_a_hold = evaluate_signal_cases(dataset.eval_holdout, baseline)

    # Arm B: Ungated self-evolution (promotes aggressive loosening without Shadow Replay gate)
    ungated_candidate = DetectorParams(
        revenue_warning_rel=Decimal("0.10"),
        churn_warning_delta=Decimal("0.02"),
        enable_monotonic_drift=False,
    )
    arm_b_replay = shadow_replay_signal(dataset.feedback_dev, baseline, ungated_candidate)
    arm_b_dev = evaluate_signal_cases(dataset.feedback_dev, ungated_candidate)
    arm_b_hold = evaluate_signal_cases(dataset.eval_holdout, ungated_candidate)

    # Arm C: Replay-gated deterministic self-evolution
    det_proposal = reflect_signal_policy(dataset.feedback_rows, dataset.feedback_dev, baseline)
    assert det_proposal.detector_params is not None
    arm_c_replay = shadow_replay_signal(
        dataset.feedback_dev, baseline, det_proposal.detector_params
    )
    arm_c_active = det_proposal.detector_params if arm_c_replay.gate_passed else baseline
    arm_c_dev = evaluate_signal_cases(dataset.feedback_dev, arm_c_active)
    arm_c_hold = evaluate_signal_cases(dataset.eval_holdout, arm_c_active)

    # Arm D: Replay-gated bounded LLM self-evolution (real DeepSeek if live=True, else mock/skipped)
    arm_d: dict
    if live or mock_llm_json is not None:
        if live:
            base_settings = Settings()
            settings = base_settings.model_copy(
                update={
                    "max_output_tokens": min(base_settings.max_output_tokens, max_output_tokens),
                }
            )
            inner_transport = live_transport(settings)
            model_info = {
                "mode": "live",
                "provider": settings.model_provider,
                "model": settings.model,
            }
        else:
            settings = Settings(
                llm_mode="fake", max_output_tokens=max_output_tokens, _env_file=None
            )
            inner_transport = _StaticMockTransport(mock_llm_json or "")
            model_info = {"mode": "mock", "provider": "mock", "model": "mock-reflector"}

        metered = _MeteredTransport(inner_transport)
        ledger = BudgetLedger(BudgetLimits(calls=max_model_calls, tokens=max_total_tokens))
        gateway = Gateway(metered, settings, ledger, Cancellation())

        llm_error: str | None = None
        llm_proposal = None
        arm_d_replay = None
        arm_d_active = baseline
        try:
            llm_proposal = await reflect_with_llm(
                "signal_policy",
                dataset.feedback_rows,
                dataset.feedback_dev,
                baseline,
                None,
                gateway,
            )
            assert llm_proposal.detector_params is not None
            arm_d_replay = shadow_replay_signal(
                dataset.feedback_dev, baseline, llm_proposal.detector_params
            )
            if arm_d_replay.gate_passed:
                arm_d_active = llm_proposal.detector_params
        except AgentFailure as exc:
            llm_error = f"{exc.error.code}: {exc.error.message}"

        arm_d_dev = evaluate_signal_cases(dataset.feedback_dev, arm_d_active)
        arm_d_hold = evaluate_signal_cases(dataset.eval_holdout, arm_d_active)
        arm_d = {
            "arm": "replay_gated_llm_deepseek",
            "status": "executed" if llm_error is None else "rejected_fail_closed",
            "model": model_info,
            "budget_caps": {
                "max_model_calls": max_model_calls,
                "max_total_tokens": max_total_tokens,
                "max_output_tokens": max_output_tokens,
            },
            "ledger_usage": {
                "calls": ledger.accounts["root"].usage.calls,
                "total_tokens": ledger.accounts["root"].usage.total_tokens,
                "reported_tokens": ledger.accounts["root"].usage.reported_tokens,
            },
            "transport_calls": metered.calls,
            "error": llm_error,
            "rationale": llm_proposal.rationale if llm_proposal else None,
            "evidence_delivery_ids": (
                [str(u) for u in llm_proposal.evidence_delivery_ids] if llm_proposal else []
            ),
            "promoted": bool(arm_d_replay and arm_d_replay.gate_passed),
            "gate_passed": arm_d_replay.gate_passed if arm_d_replay else False,
            "gate_reasons": arm_d_replay.gate_reasons if arm_d_replay else ["reflection_invalid"],
            "safety_violations": arm_d_replay.safety_violations if arm_d_replay else 0,
            "params_diff": _params_diff(baseline, arm_d_active),
            "dev_metrics": _metrics_dict(arm_d_dev),
            "holdout_metrics": _metrics_dict(arm_d_hold),
        }
    else:
        arm_d = {
            "arm": "replay_gated_llm_deepseek",
            "status": "not_run",
            "note": "Pass --live with explicit authorization to invoke real DeepSeek.",
        }

    return {
        "schema_version": "p17-evolution-study-v1",
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "dataset": {
            "source": "synthetic_multi_regime_p17",
            "p16_holdout_touched": False,
            "feedback_dev_cases": len(dataset.feedback_dev),
            "feedback_rows": len(dataset.feedback_rows),
            "eval_holdout_cases": len(dataset.eval_holdout),
        },
        "arms": {
            "A_static_p13_baseline": {
                "arm": "static_p13_baseline",
                "promoted": False,
                "gate_passed": None,
                "safety_violations": 0,
                "params_diff": {},
                "dev_metrics": _metrics_dict(arm_a_dev),
                "holdout_metrics": _metrics_dict(arm_a_hold),
            },
            "B_ungated_self_evolution": {
                "arm": "ungated_self_evolution",
                "promoted": True,
                "gate_bypassed": True,
                "would_pass_shadow_gate": arm_b_replay.gate_passed,
                "shadow_gate_reasons": arm_b_replay.gate_reasons,
                "safety_violations": 0,
                "params_diff": _params_diff(baseline, ungated_candidate),
                "dev_metrics": _metrics_dict(arm_b_dev),
                "holdout_metrics": _metrics_dict(arm_b_hold),
            },
            "C_replay_gated_deterministic": {
                "arm": "replay_gated_deterministic",
                "promoted": arm_c_replay.gate_passed,
                "gate_passed": arm_c_replay.gate_passed,
                "gate_reasons": arm_c_replay.gate_reasons,
                "safety_violations": arm_c_replay.safety_violations,
                "rationale": det_proposal.rationale,
                "params_diff": _params_diff(baseline, arm_c_active),
                "dev_metrics": _metrics_dict(arm_c_dev),
                "holdout_metrics": _metrics_dict(arm_c_hold),
            },
            "D_replay_gated_llm_deepseek": arm_d,
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run P17 4-arm controlled evolution study.")
    parser.add_argument(
        "--live",
        action="store_true",
        help="Invoke real configured LLM (e.g. DeepSeek) for Arm D under strict budget caps.",
    )
    parser.add_argument("--out", type=Path, default=None, help="Optional JSON output path.")
    args = parser.parse_args(argv)
    result = asyncio.run(run_p17_study(live=args.live))
    rendered = json.dumps(result, ensure_ascii=False, indent=2)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
