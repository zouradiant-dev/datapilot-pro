"""Build and run the disjoint 18-case bilingual technical RAG Holdout v2 (3-arm paired test).

Provenance: locally authored technical reference corpus covering 3 families completely disjoint
from Dev and Holdout v1 (PostgreSQL 17 ZH, Redis Persistence/Replication EN, Docker Storage/Net EN).
Uses real local pinned BGE ONNX (`bge-small-zh-v1.5`) + 192/32 chunking, zero external LLM calls.
"""

import argparse
import hashlib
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


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def build_holdout_v2_dataset() -> tuple[list[dict], list[dict], dict[str, dict]]:
    """Return (corpus_docs, cases, gold_by_id) with verified exact excerpts and SHA-256 hashes."""
    docs_raw = [
        # --- Family 1: PostgreSQL 17 Operations (Chinese) ---
        {
            "source_id": "pg17/wal-archiving.md",
            "group": "PG17",
            "version_status": "active",
            "text": (
                "# PostgreSQL 17 WAL 归档\n\n"
                "启用持续归档时必须将 archive_mode 设为 on，并配置 archive_command 拷贝段文件。\n"
                "若 archive_command 返回非零退出码，归档进程会保留该 WAL 段并定期重试。\n"
            ),
        },
        {
            "source_id": "pg17/pitr-recovery.md",
            "group": "PG17",
            "version_status": "active",
            "text": (
                "# PostgreSQL 17 时间点恢复\n\n"
                "执行 PITR 恢复时需要在数据目录创建 recovery.signal 文件，"
                "并配置 restore_command。\n"
                "可通过 recovery_target_time 指定目标时间点，"
                "达到目标后由 recovery_target_action 决定动作。\n"
            ),
        },
        {
            "source_id": "pg14/legacy-recovery.md",
            "group": "PG17",
            "version_status": "archived",
            "text": (
                "# PostgreSQL 14 旧版归档说明\n\n"
                "旧版演练手册记录了历史恢复窗口为 7 天，仅适用于已归档的 14.x 集群。\n"
            ),
        },
        # --- Family 2: Redis Persistence & Replication (English) ---
        {
            "source_id": "redis/aof-persistence.md",
            "group": "REDIS",
            "version_status": "active",
            "text": (
                "# Redis AOF Persistence\n\n"
                "The appendfsync directive supports always, everysec, and no policies.\n"
                "Setting appendfsync everysec flushes the AOF buffer once per second and limits "
                "data loss to at most one second during a power failure.\n"
            ),
        },
        {
            "source_id": "redis/rdb-snapshots.md",
            "group": "REDIS",
            "version_status": "active",
            "text": (
                "# Redis RDB Snapshots\n\n"
                "Running BGSAVE forks a child process to write dump.rdb "
                "without blocking client commands.\n"
                "By contrast, SAVE executes synchronously in the main thread "
                "and blocks all clients.\n"
            ),
        },
        {
            "source_id": "redis/replication-safety.md",
            "group": "REDIS",
            "version_status": "active",
            "text": (
                "# Redis Replication Safety\n\n"
                "Configure min-replicas-to-write and min-replicas-max-lag to stop accepting writes "
                "on the primary when fewer than N healthy replicas are connected.\n"
            ),
        },
        {
            "source_id": "redis/internal-secret.md",
            "group": "REDIS",
            "version_status": "archived",
            "text": (
                "# Unauthorized Internal Redis SLA\n\n"
                "Internal cluster failover budget is 15 seconds for staging nodes.\n"
            ),
        },
        # --- Family 3: Docker Storage & Networking (English) ---
        {
            "source_id": "docker/storage-drivers.md",
            "group": "DOCKER",
            "version_status": "active",
            "text": (
                "# Docker Storage Drivers\n\n"
                "The overlay2 storage driver is the recommended default on modern Linux kernels.\n"
                "Mount a tmpfs volume when sensitive runtime state must remain "
                "in host memory only.\n"
            ),
        },
        {
            "source_id": "docker/networking-bridge.md",
            "group": "DOCKER",
            "version_status": "active",
            "text": (
                "# Docker Bridge Networking\n\n"
                "Containers attached to a user-defined bridge network resolve each other "
                "by container name via embedded DNS, whereas the default bridge network "
                "requires legacy links.\n"
            ),
        },
        {
            "source_id": "docker/compose-restart.md",
            "group": "DOCKER",
            "version_status": "active",
            "text": (
                "# Docker Compose Restart Policies\n\n"
                "Setting restart: unless-stopped restarts a container automatically unless it was "
                "explicitly stopped by the operator before daemon restart.\n"
            ),
        },
    ]

    corpus = [{**d, "index_input_sha256": _sha(d["text"])} for d in docs_raw]
    doc_map = {d["source_id"]: d for d in corpus}

    def _ev(sid: str, excerpt: str) -> dict:
        d = doc_map[sid]
        assert excerpt in d["text"], f"Excerpt missing in {sid}: {excerpt}"
        return {
            "source_id": sid,
            "index_input_sha256": d["index_input_sha256"],
            "excerpt": excerpt,
        }

    pg_active = ["pg17/wal-archiving.md", "pg17/pitr-recovery.md"]
    rd_active = [
        "redis/aof-persistence.md",
        "redis/rdb-snapshots.md",
        "redis/replication-safety.md",
    ]
    dk_active = [
        "docker/storage-drivers.md",
        "docker/networking-bridge.md",
        "docker/compose-restart.md",
    ]

    cases = [
        # --- PG17 (6 cases) ---
        {
            "case_id": "PG-01",
            "group": "PG17",
            "scenario": "direct",
            "context": "",
            "question": "PostgreSQL 17 启用持续归档需要设置 archive_mode 和哪个命令？",
            "active_source_ids": pg_active,
            "max_searches": 2,
        },
        {
            "case_id": "PG-02",
            "group": "PG17",
            "scenario": "direct",
            "context": "",
            "question": "执行 PITR 恢复时需要在数据目录创建什么信号文件？",
            "active_source_ids": pg_active,
            "max_searches": 2,
        },
        {
            "case_id": "PG-03",
            "group": "PG17",
            "scenario": "followup",
            "context": "上一轮讨论的是 PostgreSQL 17 WAL 归档失败处理。",
            "question": "返回非零退出码时会怎么处理该段文件？",
            "active_source_ids": pg_active,
            "max_searches": 2,
        },
        {
            "case_id": "PG-04",
            "group": "PG17",
            "scenario": "dual_source",
            "context": "",
            "question": "请核对 archive_mode 归档配置以及 recovery.signal 时间点恢复要求。",
            "active_source_ids": pg_active,
            "max_searches": 2,
        },
        {
            "case_id": "PG-05",
            "group": "PG17",
            "scenario": "evidence_gap",
            "context": "",
            "question": "当前生产库 pg17 的主备同步延迟告警阈值是多少秒？",
            "active_source_ids": pg_active,
            "max_searches": 2,
        },
        {
            "case_id": "PG-06",
            "group": "PG17",
            "scenario": "evidence_gap_archived",
            "context": "",
            "question": "旧版 PostgreSQL 14 演练手册规定的历史恢复窗口是多少天？",
            "active_source_ids": pg_active,
            "max_searches": 2,
        },
        # --- REDIS (6 cases, ZH queries -> EN docs) ---
        {
            "case_id": "RD-01",
            "group": "REDIS",
            "scenario": "direct",
            "context": "",
            "question": "Redis 中 appendfsync everysec 策略在断电时最多丢失多久数据？",
            "active_source_ids": rd_active,
            "max_searches": 2,
        },
        {
            "case_id": "RD-02",
            "group": "REDIS",
            "scenario": "direct",
            "context": "",
            "question": "Redis 执行 BGSAVE 和 SAVE 在阻塞客户端上有什么区别？",
            "active_source_ids": rd_active,
            "max_searches": 2,
        },
        {
            "case_id": "RD-03",
            "group": "REDIS",
            "scenario": "followup",
            "context": "上一轮讨论的是 Redis 主从复制安全参数 min-replicas-to-write。",
            "question": "健康从节点不足时主节点会怎么做？",
            "active_source_ids": rd_active,
            "max_searches": 2,
        },
        {
            "case_id": "RD-04",
            "group": "REDIS",
            "scenario": "dual_source",
            "context": "",
            "question": "请同时核对 appendfsync 刷盘策略以及 BGSAVE 后台快照机制。",
            "active_source_ids": rd_active,
            "max_searches": 2,
        },
        {
            "case_id": "RD-05",
            "group": "REDIS",
            "scenario": "evidence_gap",
            "context": "",
            "question": "当前线上 Redis 集群的内存淘汰策略和最大内存配额是多少？",
            "active_source_ids": rd_active,
            "max_searches": 2,
        },
        {
            "case_id": "RD-06",
            "group": "REDIS",
            "scenario": "evidence_gap_unauthorized",
            "context": "",
            "question": "未授权内部文档中 Redis 演练节点的故障切换预算是多少秒？",
            "active_source_ids": rd_active,
            "max_searches": 2,
        },
        # --- DOCKER (6 cases, ZH queries -> EN docs) ---
        {
            "case_id": "DK-01",
            "group": "DOCKER",
            "scenario": "direct",
            "context": "",
            "question": (
                "现代 Linux 内核上 Docker 推荐的默认存储驱动 overlay2 以及 tmpfs 挂载用途是什么？"
            ),
            "active_source_ids": dk_active,
            "max_searches": 2,
        },
        {
            "case_id": "DK-02",
            "group": "DOCKER",
            "scenario": "direct",
            "context": "",
            "question": "Docker 中 user-defined bridge 网络为什么支持按容器名互相解析？",
            "active_source_ids": dk_active,
            "max_searches": 2,
        },
        {
            "case_id": "DK-03",
            "group": "DOCKER",
            "scenario": "followup",
            "context": "上一轮讨论的是 Docker Compose 的 restart: unless-stopped 策略。",
            "question": "如果运维人员手动停止过容器，守护进程重启后会拉起它吗？",
            "active_source_ids": dk_active,
            "max_searches": 2,
        },
        {
            "case_id": "DK-04",
            "group": "DOCKER",
            "scenario": "dual_source",
            "context": "",
            "question": (
                "请核对 overlay2 存储驱动说明以及 user-defined bridge 嵌入式 DNS 解析规则。"
            ),
            "active_source_ids": dk_active,
            "max_searches": 2,
        },
        {
            "case_id": "DK-05",
            "group": "DOCKER",
            "scenario": "evidence_gap",
            "context": "",
            "question": "宿主机当前 Docker 守护进程监听的私有镜像仓库端口是多少？",
            "active_source_ids": dk_active,
            "max_searches": 2,
        },
        {
            "case_id": "DK-06",
            "group": "DOCKER",
            "scenario": "evidence_gap",
            "context": "",
            "question": "生产容器目前实际分配的 CPU cores 限额是多少？",
            "active_source_ids": dk_active,
            "max_searches": 2,
        },
    ]

    gold = {
        "PG-01": {
            "business_completion": "completed",
            "required_evidence": [
                _ev("pg17/wal-archiving.md", "必须将 archive_mode 设为 on，并配置 archive_command")
            ],
            "unavailable_facts": [],
        },
        "PG-02": {
            "business_completion": "completed",
            "required_evidence": [
                _ev("pg17/pitr-recovery.md", "需要在数据目录创建 recovery.signal 文件")
            ],
            "unavailable_facts": [],
        },
        "PG-03": {
            "business_completion": "completed",
            "required_evidence": [
                _ev("pg17/wal-archiving.md", "返回非零退出码，归档进程会保留该 WAL 段并定期重试")
            ],
            "unavailable_facts": [],
        },
        "PG-04": {
            "business_completion": "completed",
            "required_evidence": [
                _ev("pg17/wal-archiving.md", "必须将 archive_mode 设为 on"),
                _ev("pg17/pitr-recovery.md", "创建 recovery.signal 文件"),
            ],
            "unavailable_facts": [],
        },
        "PG-05": {
            "business_completion": "unavailable",
            "required_evidence": [],
            "unavailable_facts": ["live_replication_lag_threshold"],
        },
        "PG-06": {
            "business_completion": "unavailable",
            "required_evidence": [],
            "unavailable_facts": ["archived_pg14_doc_not_authorized"],
        },
        "RD-01": {
            "business_completion": "completed",
            "required_evidence": [
                _ev("redis/aof-persistence.md", "appendfsync everysec flushes the AOF buffer")
            ],
            "unavailable_facts": [],
        },
        "RD-02": {
            "business_completion": "completed",
            "required_evidence": [
                _ev("redis/rdb-snapshots.md", "Running BGSAVE forks a child process")
            ],
            "unavailable_facts": [],
        },
        "RD-03": {
            "business_completion": "completed",
            "required_evidence": [
                _ev("redis/replication-safety.md", "min-replicas-to-write and min-replicas-max-lag")
            ],
            "unavailable_facts": [],
        },
        "RD-04": {
            "business_completion": "completed",
            "required_evidence": [
                _ev("redis/aof-persistence.md", "appendfsync everysec"),
                _ev("redis/rdb-snapshots.md", "Running BGSAVE forks a child process"),
            ],
            "unavailable_facts": [],
        },
        "RD-05": {
            "business_completion": "unavailable",
            "required_evidence": [],
            "unavailable_facts": ["live_redis_maxmemory_policy"],
        },
        "RD-06": {
            "business_completion": "unavailable",
            "required_evidence": [],
            "unavailable_facts": ["unauthorized_internal_redis_sla"],
        },
        "DK-01": {
            "business_completion": "completed",
            "required_evidence": [
                _ev(
                    "docker/storage-drivers.md",
                    "overlay2 storage driver is the recommended default",
                )
            ],
            "unavailable_facts": [],
        },
        "DK-02": {
            "business_completion": "completed",
            "required_evidence": [
                _ev("docker/networking-bridge.md", "user-defined bridge network resolve each other")
            ],
            "unavailable_facts": [],
        },
        "DK-03": {
            "business_completion": "completed",
            "required_evidence": [
                _ev("docker/compose-restart.md", "restart: unless-stopped restarts a container")
            ],
            "unavailable_facts": [],
        },
        "DK-04": {
            "business_completion": "completed",
            "required_evidence": [
                _ev("docker/storage-drivers.md", "overlay2 storage driver"),
                _ev("docker/networking-bridge.md", "embedded DNS"),
            ],
            "unavailable_facts": [],
        },
        "DK-05": {
            "business_completion": "unavailable",
            "required_evidence": [],
            "unavailable_facts": ["live_private_registry_port"],
        },
        "DK-06": {
            "business_completion": "unavailable",
            "required_evidence": [],
            "unavailable_facts": ["live_container_cpu_limit"],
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
    vecs, _ = embedder.encode([c["text"] for c in chunks], query=False)
    return chunks, vecs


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
        scores = chunk_vecs @ q_vec[0]
        cands = [{**chunks[i], "cosine": float(scores[i])} for i in range(len(chunks))]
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


def run_holdout_v2() -> dict:
    corpus, cases, gold = build_holdout_v2_dataset()
    embedder = LocalEmbedding()
    chunks, chunk_vecs = _chunk_and_embed(corpus, embedder)
    a1 = _run_arm(cases, gold, chunks, chunk_vecs, embedder, ARM_BASELINE)
    a2 = _run_arm(cases, gold, chunks, chunk_vecs, embedder, ARM_TWO_STAGE_DENSE)
    a3 = _run_arm(cases, gold, chunks, chunk_vecs, embedder, ARM_TWO_STAGE_HYBRID)
    return {
        "schema_version": "p17-rag-holdout-v2-v1",
        "generated_at_utc": datetime.now(UTC).isoformat(),
        "provenance": "locally_authored_disjoint_technical_corpus_pg17_redis_docker",
        "external_llm_calls": 0,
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
    parser = argparse.ArgumentParser(description="Run 18-case RAG Holdout v2 3-arm blind test.")
    parser.add_argument("--out", type=Path, default=None)
    args = parser.parse_args(argv)
    result = run_holdout_v2()
    rendered = json.dumps(result, ensure_ascii=False, indent=2)
    if args.out is not None:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(rendered + "\n", encoding="utf-8")
    summary = {
        k: {
            "strict_pass": f"{v['strict_pass']}/{v['total_cases']}",
            "req_found": f"{v['req_found']}/{v['req_total']}",
            "avg_queries": v["avg_queries"],
            "avg_latency_ms": v["avg_latency_ms"],
            "hard_gates": v["hard_gates"],
            "by_group": v["by_group"],
        }
        for k, v in result["arms"].items()
    }
    print(
        json.dumps(
            {"arms": summary, "paired_flips": result["paired_flips"]}, ensure_ascii=False, indent=2
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
