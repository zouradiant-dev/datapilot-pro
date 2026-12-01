"""Run P17 Dev-only evolution and Shadow Replay on DataPilot-DQ-RAG-Dev-v1.zip (48 cases).

Strictly reads ONLY the Dev archive (`use == "development"`). Never reads external Holdout.
Locks baseline and Dev-evolved candidate policies with SHA-256 hashes for downstream Holdout.
"""

import argparse
import json
import zipfile
from datetime import UTC, datetime
from pathlib import Path

from datapilot.ingestion.common import digest
from datapilot.operations.dq_rag_evolution import (
    DEFAULT_DQ_POLICY,
    DEFAULT_RETRIEVAL_STRATEGY,
    reflect_dq_policy,
    reflect_retrieval_strategy,
    shadow_replay_dq,
    shadow_replay_retrieval,
)


def run_dev_pack_study(zip_path: Path) -> dict:
    with zipfile.ZipFile(zip_path) as zf:
        manifest = json.loads(zf.read("manifest.json").decode("utf-8"))
        if manifest.get("use") != "development":
            raise ValueError("Refusing non-development archive in Dev evolution runner")
        dq_cases = [
            json.loads(line)
            for line in zf.read("data-quality-cases.jsonl").decode("utf-8").splitlines()
            if line.strip()
        ]
        rag_cases = [
            json.loads(line)
            for line in zf.read("rag-cases.jsonl").decode("utf-8").splitlines()
            if line.strip()
        ]
        rag_obs = json.loads(zf.read("rag-bge-observation.json").decode("utf-8"))["observations"]

    # 1. Data Quality Policy evolution on 24 Dev cases (+ 12 matched clean controls)
    dq_base = DEFAULT_DQ_POLICY
    dq_cand, dq_rationale = reflect_dq_policy(dq_cases, dq_base)
    dq_replay = shadow_replay_dq(dq_cases, dq_base, dq_cand)

    # 2. Retrieval Strategy evolution on 24 Dev RAG cases (26 required quotes, real BGE scores)
    rag_base = DEFAULT_RETRIEVAL_STRATEGY
    rag_cand, rag_rationale = reflect_retrieval_strategy(rag_cases, rag_obs, rag_base)
    rag_replay = shadow_replay_retrieval(rag_cases, rag_obs, rag_base, rag_cand)

    return {
        "schema_version": "p17-dq-rag-dev-eval-v1",
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "dev_archive_schema": manifest["schema"],
        "dev_archive_use": manifest["use"],
        "external_holdout_touched": False,
        "external_llm_calls": 0,
        "data_quality_policy": {
            "baseline_policy": dq_base.model_dump(mode="json"),
            "baseline_sha256": digest(dq_base),
            "candidate_policy": dq_cand.model_dump(mode="json"),
            "candidate_sha256": digest(dq_cand),
            "rationale": dq_rationale,
            "replay": dq_replay,
        },
        "retrieval_strategy": {
            "baseline_policy": rag_base.model_dump(mode="json"),
            "baseline_sha256": digest(rag_base),
            "candidate_policy": rag_cand.model_dump(mode="json"),
            "candidate_sha256": digest(rag_cand),
            "rationale": rag_rationale,
            "replay": rag_replay,
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run P17 DQ+RAG Dev evolution study.")
    parser.add_argument("--zip", dest="zip_path", type=Path, required=True)
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)
    result = run_dev_pack_study(args.zip_path)
    rendered = json.dumps(result, ensure_ascii=False, indent=2)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    print(rendered)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
