"""Replay the independent Gold for the synthetic dry-cleaning DomainPack."""

import json
from dataclasses import asdict
from datetime import date
from pathlib import Path

from datapilot.semantics.contracts import MetricWindow
from evaluation.p9.domain_pack import PACK_VERSION, evaluate_metric, load_synthetic

GOLD = Path(__file__).with_name("gold.json")


def replay() -> dict:
    gold = json.loads(GOLD.read_text(encoding="utf-8"))
    if gold["pack_version"] != PACK_VERSION:
        raise ValueError("gold_version_mismatch")
    cases = []
    for case in gold["cases"]:
        batch = load_synthetic(case["files"], reviewed=True)
        window = MetricWindow(
            start=date.fromisoformat(case["start"]),
            end_exclusive=date.fromisoformat(case["end_exclusive"]),
        )
        actual = {metric: evaluate_metric(metric, batch, window) for metric in case["expected"]}
        cases.append(
            {
                "id": case["id"],
                "passed": actual == case["expected"],
                "sources": [asdict(source) for source in batch.sources],
                "actual": actual,
            }
        )
    return {"data": "synthetic", "pack_version": PACK_VERSION, "cases": cases}


if __name__ == "__main__":
    result = replay()
    print(json.dumps(result, ensure_ascii=False, indent=2))
    raise SystemExit(
        0 if result["cases"] and all(case["passed"] for case in result["cases"]) else 1
    )
