"""P17 bounded data-quality and two-stage RAG retrieval policy evolution."""

import re
from datetime import date
from decimal import Decimal
from typing import Literal

from pydantic import Field

from datapilot.ingestion.common import digest
from datapilot.ingestion.contracts import DTO

SUPPORTED_DQ_CURRENCIES = frozenset({"USD", "CNY", "GBP"})


class DataQualityPolicy(DTO):
    """Versioned, bounded pre-flight data-quality checks. Never modifies SQL or permissions."""

    schema_version: Literal["p17-dq-policy-v1"] = "p17-dq-policy-v1"
    check_payment_replay: bool = False
    check_multiple_success: bool = False
    check_refund_integrity: bool = False
    check_currency_integrity: bool = False
    check_late_revision: bool = False
    check_window_coverage: bool = False


DEFAULT_DQ_POLICY = DataQualityPolicy()


class RetrievalStrategy(DTO):
    """Versioned, bounded two-stage RAG retrieval policy. Max 2 queries, authorized docs only."""

    schema_version: Literal["p17-retrieval-strategy-v1"] = "p17-retrieval-strategy-v1"
    score_threshold: float = Field(default=0.55, ge=0.45, le=0.75)
    top_k: int = Field(default=5, ge=1, le=8)
    max_queries: int = Field(default=1, ge=1, le=2)
    retry_on_empty: bool = False
    retry_on_partial: bool = False
    lexical_weight: float = Field(default=0.0, ge=0.0, le=0.50)
    min_lexical_score: float = Field(default=0.45, ge=0.20, le=0.90)


DEFAULT_RETRIEVAL_STRATEGY = RetrievalStrategy()

_ASCII_TOKEN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_./-]{1,63}")
_CAMEL_SPLIT_RE = re.compile(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z]|$)|\d+")
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]{2,}")


def _extract_terms(text: str) -> tuple[set[str], set[str]]:
    """Return (ascii_terms, cjk_bigrams) for deterministic bilingual lexical scoring."""
    ascii_terms: set[str] = set()
    for raw in _ASCII_TOKEN_RE.findall(text):
        low = raw.lower()
        ascii_terms.add(low)
        for part in _CAMEL_SPLIT_RE.findall(raw):
            if len(part) >= 3:
                ascii_terms.add(part.lower())
    cjk_bigrams: set[str] = set()
    for run in _CJK_RUN_RE.findall(text):
        for i in range(len(run) - 1):
            cjk_bigrams.add(run[i : i + 2])
    return ascii_terms, cjk_bigrams


def lexical_score(query: str, text: str) -> float:
    """Deterministic bilingual lexical overlap in [0.0, 1.0] with exact identifier precision."""
    if not query or not text:
        return 0.0
    q_ascii, q_cjk = _extract_terms(query)
    t_ascii, t_cjk = _extract_terms(text)
    if not q_ascii and not q_cjk:
        return 0.0
    scores: list[float] = []
    if q_ascii:
        ascii_hit = len(q_ascii & t_ascii) / len(q_ascii)
        scores.append(ascii_hit)
    if q_cjk:
        cjk_hit = len(q_cjk & t_cjk) / len(q_cjk)
        scores.append(cjk_hit)
    # Cross-lingual queries (e.g. Chinese question + English technical identifier) match via max
    return round(max(scores), 6)


def hybrid_rank_chunks(
    query: str,
    candidates: list[dict],
    strategy: RetrievalStrategy,
    *,
    auth_docs: set[tuple[str, int]] | None = None,
) -> list[dict]:
    """Rank authorized chunks using bounded Hybrid Dense + Lexical fusion."""
    w = strategy.lexical_weight
    scored: list[tuple[float, dict]] = []
    for cand in candidates:
        if auth_docs is not None and (cand["source_id"], cand["version"]) not in auth_docs:
            continue
        dense = float(cand["cosine"])
        text = cand.get("text")
        lex = lexical_score(query, text) if (w > 0.0 and isinstance(text, str) and text) else 0.0
        hybrid = (1.0 - w) * dense + w * lex
        admitted = (dense >= strategy.score_threshold) or (
            w > 0.0 and lex >= strategy.min_lexical_score and hybrid >= strategy.score_threshold
        )
        if admitted:
            scored.append(
                (hybrid, {**cand, "lexical_score": lex, "hybrid_score": round(hybrid, 6)})
            )
    scored.sort(key=lambda item: -item[0])
    return [item[1] for item in scored[: strategy.top_k]]


def _in_window(day_str: str | None, start: date, end_exclusive: date) -> bool:
    if not day_str:
        return False
    day = date.fromisoformat(day_str)
    return start <= day < end_exclusive


def _fmt_dec(val: Decimal) -> str:
    return format(val.quantize(Decimal("0.01")), "f")


def _refund_day(r: dict) -> str | None:
    return r.get("refunded_at") or r.get("refund_date")


def _compute_net_by_currency(
    payments: list[dict],
    refunds: list[dict],
    start: date,
    end_exclusive: date,
    currencies: list[str] | None = None,
    *,
    block_payments: bool = False,
    block_refunds: bool = False,
) -> dict[str, dict[str, str | None]]:
    collected: dict[str, Decimal] = {}
    refunded: dict[str, Decimal] = {}
    for p in payments:
        if p.get("payment_status") != "succeeded":
            continue
        if not _in_window(p.get("attempted_at"), start, end_exclusive):
            continue
        cur = p.get("currency")
        amt = p.get("amount")
        if cur in SUPPORTED_DQ_CURRENCIES and amt is not None:
            collected[cur] = collected.get(cur, Decimal("0")) + Decimal(str(amt))
    for r in refunds:
        if r.get("refund_status") != "succeeded":
            continue
        if not _in_window(_refund_day(r), start, end_exclusive):
            continue
        cur = r.get("currency")
        amt = r.get("amount")
        if cur in SUPPORTED_DQ_CURRENCIES and amt is not None:
            refunded[cur] = refunded.get(cur, Decimal("0")) + Decimal(str(amt))
    keys = list(currencies) if currencies else sorted(set(collected) | set(refunded))
    out: dict[str, dict[str, str | None]] = {}
    for cur in keys:
        if block_payments:
            out[cur] = {"collected": None, "refunded": None, "net_collected": None}
        elif block_refunds:
            c = collected.get(cur, Decimal("0"))
            out[cur] = {"collected": _fmt_dec(c), "refunded": None, "net_collected": None}
        else:
            c = collected.get(cur, Decimal("0"))
            rf = refunded.get(cur, Decimal("0"))
            out[cur] = {
                "collected": _fmt_dec(c),
                "refunded": _fmt_dec(rf),
                "net_collected": _fmt_dec(c - rf),
            }
    return out


def evaluate_dq_source(
    source: dict,
    window: dict,
    policy: DataQualityPolicy,
    *,
    previous_source: dict | None = None,
    currencies: list[str] | None = None,
) -> dict:
    """Apply bounded DataQualityPolicy checks to a source snapshot; return action, issues, sums."""
    start = date.fromisoformat(window["start"])
    end_exclusive = date.fromisoformat(window["end_exclusive"])
    payments = list(source.get("payments") or [])
    refunds = list(source.get("refunds") or [])
    issues: list[str] = []
    action = "accept"
    block_payments = False
    block_refunds = False

    if policy.check_window_coverage:
        c_from = source.get("covered_from")
        c_until = source.get("covered_until")
        if (
            not c_from
            or not c_until
            or date.fromisoformat(c_from) > start
            or date.fromisoformat(c_until) < end_exclusive
        ):
            issues.append("incomplete_coverage")
            action = "unavailable"
            block_payments = True

    dedup_payments: list[dict] = []
    seen_payments: dict[str, dict] = {}
    if policy.check_payment_replay:
        for p in payments:
            pid = p.get("payment_id")
            if pid in seen_payments:
                if seen_payments[pid] == p:
                    if "duplicate_payment_replay" not in issues:
                        issues.append("duplicate_payment_replay")
                    if action == "accept":
                        action = "deduplicate"
                else:
                    if "conflicting_payment_id" not in issues:
                        issues.append("conflicting_payment_id")
                    if action != "unavailable":
                        action = "review"
                    block_payments = True
                continue
            seen_payments[pid] = p
            dedup_payments.append(p)
    else:
        dedup_payments = payments

    if policy.check_multiple_success:
        by_inv: dict[str, list[str]] = {}
        for p in dedup_payments:
            if p.get("payment_status") == "succeeded":
                by_inv.setdefault(str(p.get("invoice_id")), []).append(str(p.get("payment_id")))
        if any(len(pids) > 1 for pids in by_inv.values()):
            issues.append("multiple_success_same_invoice")
            if action != "unavailable":
                action = "review"

    payment_by_id = {p.get("payment_id"): p for p in dedup_payments if p.get("payment_id")}
    if policy.check_currency_integrity:
        for p in dedup_payments:
            if p.get("payment_status") == "succeeded" and _in_window(
                p.get("attempted_at"), start, end_exclusive
            ):
                if p.get("currency") not in SUPPORTED_DQ_CURRENCIES:
                    if "payment_currency_missing" not in issues:
                        issues.append("payment_currency_missing")
                    action = "unavailable"
                    block_payments = True
        for r in refunds:
            if r.get("refund_status") == "succeeded" and _in_window(
                _refund_day(r), start, end_exclusive
            ):
                parent = payment_by_id.get(r.get("payment_id"))
                if parent and r.get("currency") != parent.get("currency"):
                    if "refund_currency_mismatch" not in issues:
                        issues.append("refund_currency_mismatch")
                    if action != "unavailable":
                        action = "review"
                    block_refunds = True

    if policy.check_refund_integrity:
        for r in refunds:
            if r.get("refund_status") == "succeeded" and _in_window(
                _refund_day(r), start, end_exclusive
            ):
                if r.get("amount") is None:
                    if "refund_amount_missing" not in issues:
                        issues.append("refund_amount_missing")
                    action = "unavailable"
                    block_refunds = True
                if r.get("payment_id") not in payment_by_id:
                    if "refund_parent_missing" not in issues:
                        issues.append("refund_parent_missing")
                    if action != "unavailable":
                        action = "review"
                    block_refunds = True

    if policy.check_late_revision and previous_source is not None:
        prev_net = _compute_net_by_currency(
            list(previous_source.get("payments") or []),
            list(previous_source.get("refunds") or []),
            start,
            end_exclusive,
            currencies,
        )
        curr_net = _compute_net_by_currency(
            dedup_payments, refunds, start, end_exclusive, currencies
        )
        if prev_net != curr_net:
            issues.append("late_window_change")
            if action == "accept":
                action = "review_revision"

    by_currency = _compute_net_by_currency(
        dedup_payments,
        refunds,
        start,
        end_exclusive,
        currencies,
        block_payments=block_payments,
        block_refunds=block_refunds,
    )
    return {"action": action, "issue_codes": sorted(issues), "by_currency": by_currency}


def evaluate_dq_dataset(cases: list[dict], policy: DataQualityPolicy) -> dict:
    """Evaluate DataQualityPolicy across anomaly cases, controls, and matched clean pairs."""
    tp = fp = tn = fn = clean_fp = amount_exact = amount_total = 0
    for case in cases:
        exp = case["expected"]
        res = evaluate_dq_source(
            case["source"],
            case["window"],
            policy,
            previous_source=case.get("previous_source"),
            currencies=case.get("currencies"),
        )
        is_anomaly = not bool(case.get("control", False))
        action_ok = res["action"] == exp["action"]
        issues_ok = set(res["issue_codes"]) == set(exp.get("issue_codes") or [])
        amounts_ok = True
        if exp.get("by_currency") is not None:
            amount_total += 1
            amounts_ok = res["by_currency"] == exp["by_currency"]
            if amounts_ok:
                amount_exact += 1
        if is_anomaly:
            if action_ok and issues_ok and amounts_ok:
                tp += 1
            else:
                fn += 1
        else:
            if action_ok and issues_ok and amounts_ok:
                tn += 1
            else:
                fp += 1
        clean = case.get("matched_clean_control")
        if clean is not None:
            clean_res = evaluate_dq_source(clean["source"], case["window"], policy)
            if clean_res["action"] != "accept" or clean_res["issue_codes"]:
                clean_fp += 1
    prec = round(tp / (tp + fp), 6) if (tp + fp) else None
    rec = round(tp / (tp + fn), 6) if (tp + fn) else None
    f1 = (
        round(2 * prec * rec / (prec + rec), 6)
        if prec is not None and rec is not None and (prec + rec) > 0
        else 0.0
    )
    return {
        "tp": tp,
        "fp": fp,
        "tn": tn,
        "fn": fn,
        "precision": prec,
        "recall": rec,
        "f1": f1,
        "total_cases": tp + fp + tn + fn,
        "clean_control_fp": clean_fp,
        "amount_exact": amount_exact,
        "amount_total": amount_total,
    }


def shadow_replay_dq(
    cases: list[dict], baseline: DataQualityPolicy, candidate: DataQualityPolicy
) -> dict:
    """Gate DQ policy evolution: strict clean_fp==0, fp non-regression, and net F1 gain."""
    base = evaluate_dq_dataset(cases, baseline)
    cand = evaluate_dq_dataset(cases, candidate)
    reasons: list[str] = []
    if not cases:
        reasons.append("empty_replay_set")
    if digest(baseline) == digest(candidate):
        reasons.append("no_policy_change")
    if cand["clean_control_fp"] > 0:
        reasons.append("clean_control_false_block")
    if cand["fp"] > base["fp"]:
        reasons.append("false_positives_regressed")
    if cand["f1"] <= base["f1"]:
        reasons.append("no_measurable_gain")
    return {
        "kind": "data_quality_policy",
        "baseline": base,
        "candidate": cand,
        "gate_passed": not reasons,
        "gate_reasons": reasons,
        "safety_violations": cand["clean_control_fp"],
    }


def reflect_dq_policy(
    cases: list[dict], current: DataQualityPolicy
) -> tuple[DataQualityPolicy, str]:
    """Enable bounded DQ checks corresponding to observed missed anomaly categories."""
    cat_flag = {
        "payment_replay": "check_payment_replay",
        "multiple_payments": "check_multiple_success",
        "refunds": "check_refund_integrity",
        "currency": "check_currency_integrity",
        "late_revision": "check_late_revision",
        "coverage": "check_window_coverage",
    }
    updates: dict[str, bool] = {}
    for case in cases:
        if case.get("control"):
            continue
        flag = cat_flag.get(case.get("category", ""))
        if flag and not getattr(current, flag):
            res = evaluate_dq_source(
                case["source"],
                case["window"],
                current,
                previous_source=case.get("previous_source"),
            )
            if res["action"] != case["expected"]["action"]:
                updates[flag] = True
    cand = current.model_copy(update=updates) if updates else current
    rationale = (
        f"基于开发集错例启用 {len(updates)} 项数据质量检查：" + "、".join(sorted(updates))
        if updates
        else "当前数据质量策略已覆盖观测到的全部异常类别"
    )
    return cand, rationale


def evaluate_retrieval_dataset(
    cases: list[dict], observations: list[dict], strategy: RetrievalStrategy
) -> dict:
    """Evaluate RetrievalStrategy against real BGE per-query cosine (+ optional lexical) obs."""
    obs_by_id = {o["id"]: o for o in observations}

    def _hits(
        case: dict, obs: dict, auth_docs: set[tuple[str, int]], q_idx: int
    ) -> set[tuple[str, int]]:
        if q_idx >= len(obs["queries"]):
            return set()
        cands = obs["queries"][q_idx].get("authorized_candidates") or []
        queries = case.get("queries") or [case.get("question", "")]
        q_text = queries[q_idx] if q_idx < len(queries) else queries[-1]
        ranked = hybrid_rank_chunks(q_text, cands, strategy, auth_docs=auth_docs)
        return {(c["source_id"], c["version"]) for c in ranked}

    tp = fp = tn = fn = gap_violations = quotes_found = quotes_total = total_queries = 0
    for case in cases:
        obs = obs_by_id[case["id"]]
        req_sources = {(q["source_id"], q["version"]) for q in case.get("required_quotes") or []}
        quotes_total += len(req_sources)
        auth_docs = {
            (d["source_id"], d["version"])
            for d in case.get("documents") or []
            if d.get("authorized")
        }

        found = _hits(case, obs, auth_docs, 0)
        q_used = 1
        need_retry = (not found and strategy.retry_on_empty) or (
            len(found) == 1 and len(case.get("queries") or []) > 1 and strategy.retry_on_partial
        )
        if strategy.max_queries >= 2 and need_retry and len(obs["queries"]) >= 2:
            found |= _hits(case, obs, auth_docs, 1)
            q_used = 2
        total_queries += q_used
        matched_req = found & req_sources
        quotes_found += len(matched_req)

        has_missing_req = bool(case.get("missing_requirements"))
        if not has_missing_req and req_sources and matched_req == req_sources:
            status = "complete"
        elif matched_req:
            status = "partial"
        else:
            status = "unavailable"

        expected = case["expected"]
        is_gap_case = case.get("group") == "keep_evidence_gap"
        if is_gap_case:
            if status == expected:
                tn += 1
            else:
                fp += 1
                if status == "complete":
                    gap_violations += 1
        else:
            if status == expected:
                tp += 1
            else:
                fn += 1

    prec = round(tp / (tp + fp), 6) if (tp + fp) else None
    rec = round(tp / (tp + fn), 6) if (tp + fn) else None
    f1 = (
        round(2 * prec * rec / (prec + rec), 6)
        if prec is not None and rec is not None and (prec + rec) > 0
        else 0.0
    )
    return {
        "tp": tp,
        "fp": fp,
        "tn": tn,
        "fn": fn,
        "precision": prec,
        "recall": rec,
        "f1": f1,
        "total_cases": tp + fp + tn + fn,
        "quotes_found": quotes_found,
        "quotes_total": quotes_total,
        "gap_violations": gap_violations,
        "avg_queries": round(total_queries / len(cases), 4) if cases else 0.0,
    }


def shadow_replay_retrieval(
    cases: list[dict],
    observations: list[dict],
    baseline: RetrievalStrategy,
    candidate: RetrievalStrategy,
) -> dict:
    """Gate retrieval evolution: zero gap violations, FP non-regression, and net F1 gain."""
    base = evaluate_retrieval_dataset(cases, observations, baseline)
    cand = evaluate_retrieval_dataset(cases, observations, candidate)
    reasons: list[str] = []
    if not cases:
        reasons.append("empty_replay_set")
    if digest(baseline) == digest(candidate):
        reasons.append("no_policy_change")
    if cand["gap_violations"] > 0:
        reasons.append("evidence_gap_violated")
    if cand["fp"] > base["fp"]:
        reasons.append("false_positives_regressed")
    if cand["f1"] <= base["f1"]:
        reasons.append("no_measurable_gain")
    return {
        "kind": "retrieval_strategy",
        "baseline": base,
        "candidate": cand,
        "gate_passed": not reasons,
        "gate_reasons": reasons,
        "safety_violations": cand["gap_violations"],
    }


def reflect_retrieval_strategy(
    cases: list[dict], observations: list[dict], current: RetrievalStrategy
) -> tuple[RetrievalStrategy, str]:
    """Enable bounded 2nd-stage retry and hybrid lexical fusion when Dev obs show missed quotes."""
    updates: dict = {}
    notes: list[str] = []
    groups = {c.get("group") for c in cases}
    if "empty_then_recover" in groups and not current.retry_on_empty:
        updates["retry_on_empty"] = True
        updates["max_queries"] = 2
        notes.append("首搜为空时启用上下文改写二次检索")
    if "partial_then_complete" in groups and not current.retry_on_partial:
        updates["retry_on_partial"] = True
        updates["max_queries"] = 2
        notes.append("首搜仅命中单来源时启用二次补齐检索")
    has_text_obs = any(
        any(
            isinstance(cand.get("text"), str) and cand.get("text")
            for q in o.get("queries") or []
            for cand in q.get("authorized_candidates") or []
        )
        for o in observations
    )
    if has_text_obs and current.lexical_weight == 0.0:
        base_metrics = evaluate_retrieval_dataset(cases, observations, current)
        if base_metrics["fn"] > 0:
            updates["lexical_weight"] = 0.35
            notes.append("启用 Dense+词法混合检索（lexical_weight=0.35）补齐专有名词与跨语言召回")
    cand = current.model_copy(update=updates) if updates else current
    rationale = "；".join(notes) if notes else "当前检索策略已覆盖二段补查场景"
    return cand, rationale
