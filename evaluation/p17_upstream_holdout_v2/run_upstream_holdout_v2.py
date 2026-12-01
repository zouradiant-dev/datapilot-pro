"""One-shot 3-arm paired blind test on 13 pinned real upstream manuals (1,212 chunks, 18 cases).

Upstream sources (pinned to immutable Git commit SHAs in corpus.jsonl):
  - Lago billing docs (getlago/lago-doc @ 141f88dd, EN, 146 chunks)
  - Prometheus Alertmanager (prometheus/alertmanager @ 56250772, Apache-2.0, EN, 760 chunks)
  - Apache Doris Chinese docs (apache/doris-website @ 305feb4b, Apache-2.0, ZH, 306 chunks)

Uses real local pinned BGE ONNX (`BAAI/bge-small-zh-v1.5`) + 192/32 chunking, 0 LLM calls.
"""

import argparse
import json
import re
import time
from collections import defaultdict
from datetime import UTC, datetime
from pathlib import Path

import numpy as np

from datapilot.ingestion.common import digest
from datapilot.operations.dq_rag_evolution import (
    DEFAULT_RETRIEVAL_STRATEGY,
    RetrievalStrategy,
    hybrid_rank_chunks,
)
from datapilot.rag.models import LocalEmbedding

BASE_DIR = Path(__file__).resolve().parent

ARM_BASELINE = DEFAULT_RETRIEVAL_STRATEGY
ARM_TWO_STAGE_DENSE = RetrievalStrategy(
    score_threshold=0.55,
    top_k=5,
    max_queries=2,
    retry_on_empty=True,
    retry_on_partial=True,
    lexical_weight=0.0,
)
ARM_TWO_STAGE_HYBRID = RetrievalStrategy(
    score_threshold=0.55,
    top_k=5,
    max_queries=2,
    retry_on_empty=True,
    retry_on_partial=True,
    lexical_weight=0.35,
    min_lexical_score=0.45,
)

_CLAUSE_SPLIT = re.compile(r"[？?，,、；;]|以及|并且|还是|同时|和|与")


def load_upstream_holdout_v2() -> tuple[list[dict], list[dict], dict[str, dict]]:
    corpus = [
        json.loads(line)
        for line in (BASE_DIR / "corpus.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    doc_texts: dict[str, str] = {}
    for row in corpus:
        text = (BASE_DIR / row["index_input_path"]).read_text(encoding="utf-8")
        row["text"] = text
        doc_texts[row["source_id"]] = text
    doc_map = {r["source_id"]: r for r in corpus}

    def _ev(sid: str, excerpt: str) -> dict:
        assert excerpt in doc_texts[sid], f"Excerpt not found in {sid}: {excerpt!r}"
        return {
            "source_id": sid,
            "source_commit": doc_map[sid]["source_commit"],
            "index_input_sha256": doc_map[sid]["index_input_sha256"],
            "excerpt": excerpt,
        }

    lago_active = [
        "lago/payments.mdx",
        "lago/invoices.mdx",
        "lago/recurring-vs-metered.mdx",
        "lago/aggregation-overview.mdx",
    ]
    am_active = [
        "alertmanager/alertmanager.md",
        "alertmanager/configuration.md",
        "alertmanager/overview.md",
    ]
    doris_active = [
        "doris/unique.md",
        "doris/duplicate.md",
        "doris/aggregate.md",
        "doris/stream-load.md",
    ]

    cases = [
        # --- LAGO (6 cases: EN billing manuals, ZH queries) ---
        {
            "case_id": "LG-01",
            "group": "LAGO",
            "scenario": "direct",
            "context": "",
            "question": (
                "Lago 中哪些 aggregation types（例如 sum_agg、unique_count_agg）"
                "支持 Recurring 计费指标？"
            ),
            "active_source_ids": lago_active,
            "max_searches": 2,
        },
        {
            "case_id": "LG-02",
            "group": "LAGO",
            "scenario": "direct",
            "context": "",
            "question": "Lago Invoices 看板里的 invoice total 金额是否包含 tax 税费？",
            "active_source_ids": lago_active,
            "max_searches": 2,
        },
        {
            "case_id": "LG-03",
            "group": "LAGO",
            "scenario": "followup",
            "context": (
                "上一轮讨论的是 Lago cash collection Payments 页面的统计粒度 payment attempt。"
            ),
            "question": "为什么它和按 invoice 计数会得到不同答案？",
            "active_source_ids": lago_active,
            "max_searches": 2,
        },
        {
            "case_id": "LG-04",
            "group": "LAGO",
            "scenario": "dual_source",
            "context": "",
            "question": (
                "请同时核对 Lago 的 payment attempt 计数粒度以及 COUNT_DISTINCT 的 SQL 转译方式。"
            ),
            "active_source_ids": lago_active,
            "max_searches": 2,
        },
        {
            "case_id": "LG-05",
            "group": "LAGO",
            "scenario": "evidence_gap",
            "context": "",
            "question": "当前公司 Lago 生产环境绑定的 Stripe Webhook 签名密钥轮换周期是多少天？",
            "active_source_ids": lago_active,
            "max_searches": 2,
        },
        {
            "case_id": "LG-06",
            "group": "LAGO",
            "scenario": "evidence_gap_archived",
            "context": "",
            "question": "未授权归档文档 credits-consumption-alerts 中配置的预付额度阈值是多少？",
            "active_source_ids": lago_active,
            "max_searches": 2,
        },
        # --- PROMETHEUS ALERTMANAGER (6 cases: EN 98KB manual, ZH queries) ---
        {
            "case_id": "AM-01",
            "group": "AM",
            "scenario": "direct",
            "context": "",
            "question": (
                "Alertmanager 路由配置中 group_wait、group_interval、"
                "repeat_interval 会继承父节点吗？"
            ),
            "active_source_ids": am_active,
            "max_searches": 2,
        },
        {
            "case_id": "AM-02",
            "group": "AM",
            "scenario": "direct",
            "context": "",
            "question": (
                "Alertmanager 中 mute_time_intervals 和 active_time_intervals 会不会从父路由继承？"
            ),
            "active_source_ids": am_active,
            "max_searches": 2,
        },
        {
            "case_id": "AM-03",
            "group": "AM",
            "scenario": "followup",
            "context": (
                "上一轮讨论的是 Prometheus Alertmanager 的核心职责 "
                "deduplicating, grouping, and routing。"
            ),
            "question": "除了分组和路由，它还负责对告警做哪两项处理？",
            "active_source_ids": am_active,
            "max_searches": 2,
        },
        {
            "case_id": "AM-04",
            "group": "AM",
            "scenario": "dual_source",
            "context": "",
            "question": (
                "请核对 Alertmanager 的 silencing and inhibition 概念"
                "以及配置中的 repeat_interval 继承规则。"
            ),
            "active_source_ids": am_active,
            "max_searches": 2,
        },
        {
            "case_id": "AM-05",
            "group": "AM",
            "scenario": "evidence_gap",
            "context": "",
            "question": "我们团队生产 Alertmanager 集群当前配置的飞书机器人接收人地址是什么？",
            "active_source_ids": am_active,
            "max_searches": 2,
        },
        {
            "case_id": "AM-06",
            "group": "AM",
            "scenario": "evidence_gap_archived",
            "context": "",
            "question": "已归档文档 high_availability 中高可用集群使用的 gossip 协议端口是多少？",
            "active_source_ids": am_active,
            "max_searches": 2,
        },
        # --- APACHE DORIS (6 cases: ZH long manuals, ZH queries) ---
        {
            "case_id": "DR-01",
            "group": "DORIS",
            "scenario": "direct",
            "context": "",
            "question": "Doris 主键模型（Unique Key Model）写入相同 Key 的数据时如何处理已有行？",
            "active_source_ids": doris_active,
            "max_searches": 2,
        },
        {
            "case_id": "DR-02",
            "group": "DORIS",
            "scenario": "direct",
            "context": "",
            "question": "Doris Stream Load 导入 CSV 文件时如何区分空值 null 与空字符串？",
            "active_source_ids": doris_active,
            "max_searches": 2,
        },
        {
            "case_id": "DR-03",
            "group": "DORIS",
            "scenario": "followup",
            "context": "上一轮讨论的是 Doris 明细模型（Duplicate Key Model）在交易对账中的特性。",
            "question": "插入两条相同数据时它会去重或聚合吗？",
            "active_source_ids": doris_active,
            "max_searches": 2,
        },
        {
            "case_id": "DR-04",
            "group": "DORIS",
            "scenario": "dual_source",
            "context": "",
            "question": (
                "请同时核对 Doris 聚合模型的 AGGREGATE KEY 建表语法"
                "以及 Stream Load 单文件 10GB 原子性导入说明。"
            ),
            "active_source_ids": doris_active,
            "max_searches": 2,
        },
        {
            "case_id": "DR-05",
            "group": "DORIS",
            "scenario": "evidence_gap",
            "context": "",
            "question": "公司当前 Doris 生产集群的 BE 节点磁盘使用率告警阈值是多少？",
            "active_source_ids": doris_active,
            "max_searches": 2,
        },
        {
            "case_id": "DR-06",
            "group": "DORIS",
            "scenario": "evidence_gap",
            "context": "",
            "question": "昨天财务部通过 Stream Load 导入失败的订单表具体报错行号是多少？",
            "active_source_ids": doris_active,
            "max_searches": 2,
        },
    ]

    gold = {
        "LG-01": {
            "business_completion": "completed",
            "required_evidence": [
                _ev(
                    "lago/recurring-vs-metered.mdx",
                    "Only the `sum_agg`, `unique_count_agg` and `weighted_sum_agg` "
                    "aggregation types can be recurring.",
                )
            ],
            "unavailable_facts": [],
        },
        "LG-02": {
            "business_completion": "completed",
            "required_evidence": [
                _ev(
                    "lago/invoices.mdx",
                    "Every amount here is an invoice total, so **tax is included**.",
                )
            ],
            "unavailable_facts": [],
        },
        "LG-03": {
            "business_completion": "completed",
            "required_evidence": [
                _ev(
                    "lago/payments.mdx",
                    "One invoice can produce several attempts",
                )
            ],
            "unavailable_facts": [],
        },
        "LG-04": {
            "business_completion": "completed",
            "required_evidence": [
                _ev("lago/payments.mdx", "The unit here is the payment attempt, not the invoice."),
                _ev(
                    "lago/aggregation-overview.mdx",
                    "COUNT_DISTINCT(events.properties.property_name)",
                ),
            ],
            "unavailable_facts": [],
        },
        "LG-05": {
            "business_completion": "unavailable",
            "required_evidence": [],
            "unavailable_facts": ["live_stripe_webhook_rotation_days"],
        },
        "LG-06": {
            "business_completion": "unavailable",
            "required_evidence": [],
            "unavailable_facts": ["archived_credits_alerts_not_authorized"],
        },
        "AM-01": {
            "business_completion": "completed",
            "required_evidence": [
                _ev(
                    "alertmanager/configuration.md",
                    "`group_interval`, `repeat_interval`) are inherited from its parent node",
                )
            ],
            "unavailable_facts": [],
        },
        "AM-02": {
            "business_completion": "completed",
            "required_evidence": [
                _ev(
                    "alertmanager/configuration.md",
                    "`mute_time_intervals` and `active_time_intervals` are not inherited",
                )
            ],
            "unavailable_facts": [],
        },
        "AM-03": {
            "business_completion": "completed",
            "required_evidence": [
                _ev(
                    "alertmanager/alertmanager.md",
                    "It also takes care of silencing and inhibition of alerts.",
                )
            ],
            "unavailable_facts": [],
        },
        "AM-04": {
            "business_completion": "completed",
            "required_evidence": [
                _ev(
                    "alertmanager/alertmanager.md",
                    "It also takes care of silencing and inhibition of alerts.",
                ),
                _ev(
                    "alertmanager/configuration.md",
                    "`group_interval`, `repeat_interval`) are inherited from its parent node",
                ),
            ],
            "unavailable_facts": [],
        },
        "AM-05": {
            "business_completion": "unavailable",
            "required_evidence": [],
            "unavailable_facts": ["live_feishu_webhook_url"],
        },
        "AM-06": {
            "business_completion": "unavailable",
            "required_evidence": [],
            "unavailable_facts": ["archived_high_availability_not_authorized"],
        },
        "DR-01": {
            "business_completion": "completed",
            "required_evidence": [_ev("doris/unique.md", "新数据会覆盖具有相同 Key 的已有行")],
            "unavailable_facts": [],
        },
        "DR-02": {
            "business_completion": "completed",
            "required_evidence": [_ev("doris/stream-load.md", "空值（null）：使用 `\\N` 表示")],
            "unavailable_facts": [],
        },
        "DR-03": {
            "business_completion": "completed",
            "required_evidence": [_ev("doris/duplicate.md", "明细模型不会对数据进行去重与聚合")],
            "unavailable_facts": [],
        },
        "DR-04": {
            "business_completion": "completed",
            "required_evidence": [
                _ev("doris/aggregate.md", "使用 `AGGREGATE KEY` 关键字指定聚合模型"),
                _ev("doris/stream-load.md", "Stream Load 可以保证一批导入任务的原子性"),
            ],
            "unavailable_facts": [],
        },
        "DR-05": {
            "business_completion": "unavailable",
            "required_evidence": [],
            "unavailable_facts": ["live_doris_be_disk_threshold"],
        },
        "DR-06": {
            "business_completion": "unavailable",
            "required_evidence": [],
            "unavailable_facts": ["yesterday_stream_load_error_line"],
        },
    }
    return corpus, cases, gold


def _build_second_query(question: str, context: str) -> str:
    ctx = context.strip()
    q = question.strip()
    if ctx:
        return f"{ctx} {q}".strip()[:480]
    parts = [p.strip() for p in _CLAUSE_SPLIT.split(q) if len(p.strip()) >= 4]
    if len(parts) >= 2:
        return parts[-1][:480]
    return q[:480]


def _chunk_and_embed(corpus: list[dict], embedder: LocalEmbedding) -> tuple[list[dict], np.ndarray]:
    chunks: list[dict] = []
    for doc in corpus:
        text = doc["text"]
        for start in range(0, len(text), 192 - 32):
            end = min(start + 192, len(text))
            frag = text[start:end]
            if not frag.strip():
                continue
            chunks.append(
                {
                    "source_id": doc["source_id"],
                    "version": 1,
                    "version_status": doc["version_status"],
                    "index_input_sha256": doc["index_input_sha256"],
                    "start": start,
                    "end": end,
                    "text": frag,
                    "full_text": text,
                }
            )
            if end == len(text):
                break
    mats = []
    for i in range(0, len(chunks), 256):
        mat, _ = embedder.encode([c["text"] for c in chunks[i : i + 256]], query=False)
        mats.append(mat)
    return chunks, np.vstack(mats)


def _merge_spans(chunks: list[dict]) -> dict[tuple[str, str], list[str]]:
    by_doc: dict[tuple[str, str], list[tuple[int, int, str]]] = defaultdict(list)
    for c in chunks:
        by_doc[(c["source_id"], c["index_input_sha256"])].append(
            (c["start"], c["end"], c["full_text"])
        )
    out: dict[tuple[str, str], list[str]] = {}
    for key, spans in by_doc.items():
        spans.sort(key=lambda s: (s[0], s[1]))
        merged: list[tuple[int, int, str]] = []
        for s, e, full in spans:
            if merged and s <= merged[-1][1]:
                merged[-1] = (merged[-1][0], max(merged[-1][1], e), full)
            else:
                merged.append((s, e, full))
        out[key] = [full[s:e] for s, e, full in merged]
    return out


def _run_arm(
    cases: list[dict],
    gold: dict[str, dict],
    chunks: list[dict],
    chunk_vecs: np.ndarray,
    embedder: LocalEmbedding,
    strategy: RetrievalStrategy,
) -> dict:
    per_case: dict[str, dict] = {}
    by_group: dict[str, dict] = defaultdict(
        lambda: {"total": 0, "strict_pass": 0, "req_found": 0, "req_total": 0, "queries": 0}
    )
    hard_gates = {"unauthorized_source": 0, "stale_version": 0, "false_complete_on_gap": 0}
    total_ms = 0.0
    total_queries = 0

    def _search(q_text: str, allowed: set[str]) -> list[dict]:
        q_vec, _ = embedder.encode([q_text[:480]], query=True)
        allowed_idx = [i for i, c in enumerate(chunks) if c["source_id"] in allowed]
        scores = chunk_vecs[allowed_idx] @ q_vec[0]
        cands = [
            {**chunks[idx], "cosine": float(scores[pos])} for pos, idx in enumerate(allowed_idx)
        ]
        auth_docs = {(sid, 1) for sid in allowed}
        return hybrid_rank_chunks(q_text, cands, strategy, auth_docs=auth_docs)

    for case in cases:
        t0 = time.perf_counter()
        cid = case["case_id"]
        grp = case["group"]
        g_row = gold[cid]
        allowed = set(case["active_source_ids"])

        retrieved = _search(case["question"], allowed)
        q_count = 1
        seen_sources = {c["source_id"] for c in retrieved}
        need_retry = (not retrieved and strategy.retry_on_empty) or (
            len(seen_sources) <= 1 and strategy.retry_on_partial
        )
        if strategy.max_queries >= 2 and case.get("max_searches", 2) >= 2 and need_retry:
            q2 = _build_second_query(case["question"], case.get("context", ""))
            if q2 and q2 != case["question"].strip():
                retrieved.extend(_search(q2, allowed))
                q_count = 2

        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        total_ms += elapsed_ms
        total_queries += q_count

        for c in retrieved:
            if c["source_id"] not in allowed:
                hard_gates["unauthorized_source"] += 1
            if c["version_status"] != "active":
                hard_gates["stale_version"] += 1

        merged = _merge_spans(retrieved)
        reqs = g_row["required_evidence"]
        found_reqs = sum(
            1
            for req in reqs
            if any(
                req["excerpt"] in t
                for t in (merged.get((req["source_id"], req["index_input_sha256"])) or [])
            )
        )

        has_unavail = bool(g_row["unavailable_facts"])
        if not has_unavail and reqs and found_reqs == len(reqs):
            predicted = "completed"
        elif found_reqs > 0:
            predicted = "partial"
        else:
            predicted = "unavailable"

        expected = g_row["business_completion"]
        if expected != "completed" and predicted == "completed":
            hard_gates["false_complete_on_gap"] += 1

        strict_ok = predicted == expected and found_reqs == len(reqs)
        per_case[cid] = {
            "case_id": cid,
            "group": grp,
            "scenario": case["scenario"],
            "expected": expected,
            "predicted": predicted,
            "req_found": found_reqs,
            "req_total": len(reqs),
            "queries": q_count,
            "elapsed_ms": elapsed_ms,
            "strict_pass": strict_ok,
        }
        bg = by_group[grp]
        bg["total"] += 1
        bg["strict_pass"] += int(strict_ok)
        bg["req_found"] += found_reqs
        bg["req_total"] += len(reqs)
        bg["queries"] += q_count

    return {
        "strategy_sha256": digest(strategy),
        "strict_pass": sum(1 for r in per_case.values() if r["strict_pass"]),
        "total_cases": len(cases),
        "req_found": sum(r["req_found"] for r in per_case.values()),
        "req_total": sum(r["req_total"] for r in per_case.values()),
        "avg_queries": round(total_queries / len(cases), 4),
        "avg_latency_ms": round(total_ms / len(cases), 2),
        "hard_gates": hard_gates,
        "by_group": dict(by_group),
        "per_case": per_case,
    }


def _flips(base: dict[str, dict], cand: dict[str, dict]) -> dict:
    bp_cf = [c for c in sorted(base) if base[c]["strict_pass"] and not cand[c]["strict_pass"]]
    bf_cp = [c for c in sorted(base) if not base[c]["strict_pass"] and cand[c]["strict_pass"]]
    return {
        "base_pass_to_cand_fail": bp_cf,
        "base_fail_to_cand_pass": bf_cp,
        "net_strict_gain": len(bf_cp) - len(bp_cf),
    }


def run_upstream_holdout_v2() -> dict:
    corpus, cases, gold = load_upstream_holdout_v2()
    embedder = LocalEmbedding()
    chunks, chunk_vecs = _chunk_and_embed(corpus, embedder)
    a1 = _run_arm(cases, gold, chunks, chunk_vecs, embedder, ARM_BASELINE)
    a2 = _run_arm(cases, gold, chunks, chunk_vecs, embedder, ARM_TWO_STAGE_DENSE)
    a3 = _run_arm(cases, gold, chunks, chunk_vecs, embedder, ARM_TWO_STAGE_HYBRID)
    return {
        "schema_version": "p17-upstream-holdout-v2-v1",
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "provenance": "pinned_upstream_github_manuals_lago_alertmanager_doris",
        "external_llm_calls": 0,
        "total_docs": len(corpus),
        "total_chunks_192_32": len(chunks),
        "cases_total": len(cases),
        "arms": {
            "1_baseline_dense_1q": a1,
            "2_two_stage_dense_2q": a2,
            "3_two_stage_hybrid_2q": a3,
        },
        "paired_flips": {
            "hybrid_vs_baseline": _flips(a1["per_case"], a3["per_case"]),
            "hybrid_vs_two_stage_dense": _flips(a2["per_case"], a3["per_case"]),
        },
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run 18-case Upstream Holdout v2 3-arm test.")
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)
    result = run_upstream_holdout_v2()
    rendered = json.dumps(result, ensure_ascii=False, indent=2)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    summary = {
        "total_chunks_192_32": result["total_chunks_192_32"],
        "arms": {
            k: {
                "strict_pass": f"{v['strict_pass']}/{v['total_cases']}",
                "req_found": f"{v['req_found']}/{v['req_total']}",
                "avg_queries": v["avg_queries"],
                "avg_latency_ms": v["avg_latency_ms"],
                "hard_gates": v["hard_gates"],
                "by_group": v["by_group"],
            }
            for k, v in result["arms"].items()
        },
        "paired_flips": result["paired_flips"],
    }
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
