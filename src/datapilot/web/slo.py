"""Local, allowlisted SLI evidence and internal SLO evaluation."""

import argparse
import json
import logging
import math
import os
import stat
from collections import Counter, defaultdict
from decimal import Decimal
from pathlib import Path
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, TypeAdapter, model_validator

from datapilot.evaluation import percentile, wilson

SCHEMA_VERSION = "p11d-slo-v1"
Label = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")]
Digest = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
TimeMs = Annotated[float, Field(ge=0, allow_inf_nan=False)]
Count = Annotated[int, Field(ge=0)]
RunOutcome = Literal[
    "completed",
    "partial",
    "unavailable",
    "failed",
    "blocked",
    "uncertain",
    "queue_timeout",
    "cancelled",
    "unsupported",
    "pending",
]
Context = Literal["local_mock", "offline_replay", "provider_opt_in"]
RateMetric = Literal[
    "admission_available",
    "verified_business_completion",
    "correct_security_denial",
    "lawful_unavailable",
    "recovery_proven",
    "failover_eligible",
    "failover_success",
    "cache_false_hit",
    "cache_freshness",
    "manual_intervention",
]
LatencyMetric = Literal[
    "api_admission", "task_end_to_end", "verified_end_to_end", "queue_wait", "processing"
]
LATENCY_METRICS = frozenset(LatencyMetric.__args__)
EXCLUDED_RUNS = frozenset({"cancelled", "unsupported"})
MAX_RECORD_BYTES = 4096
MAX_STREAM_BYTES = 64 * 1024 * 1024
logger = logging.getLogger(__name__)


class Input(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, hide_input_in_errors=True)


class Observation(Input):
    timestamp: AwareDatetime
    tier: Label
    policy_version: Label
    sample_id: Label | None = None


class AdmissionSample(Observation):
    outcome: Literal[
        "accepted", "rate_limited", "queue_full", "forbidden", "unsupported", "cancelled", "error"
    ]
    latency_ms: TimeMs | None = None
    expected_denial: bool | None = None
    denied_without_side_effects: bool | None = None


class TaskSample(Observation):
    outcome: RunOutcome
    revision: Annotated[int, Field(ge=1)] | None = None
    verified: bool | None = None
    lawful_unavailable: bool | None = None
    end_to_end_ms: TimeMs | None = None
    queue_ms: TimeMs | None = None
    processing_ms: TimeMs | None = None
    recovery_attempted: bool | None = None
    recovery_proven: bool | None = None
    failover_eligible: bool | None = None
    failover_succeeded: bool | None = None
    cache_hit: bool | None = None
    cache_false_hit: bool | None = None
    cache_fresh: bool | None = None
    cache_proof_sha256: Digest | None = None
    recovery_proof_sha256: Digest | None = None
    manual_intervention: bool | None = None
    usage_source: Literal["provider", "mock"] | None = None
    tokens: Count | None = None
    estimated_cost_microusd: Count | None = None
    estimate_price_ref: Label | None = None
    route_versions: list[Label] = Field(default_factory=list, max_length=20)
    provider_attempts: list[Digest] = Field(default_factory=list, max_length=20)
    cache_decision: Label | None = None
    queue_deadline: AwareDatetime | None = None
    budget_token_limit: Count | None = None
    budget_calls_limit: Count | None = None
    charged_tokens: Count | None = None

    @model_validator(mode="after")
    def consistent(self):
        if self.revision is not None and self.sample_id is None:
            raise ValueError("Revision requires a stable task sample ID")
        if self.verified is True and self.outcome != "completed":
            raise ValueError("Only completed business reports qualify as verified completion")
        if self.lawful_unavailable is True and self.outcome != "unavailable":
            raise ValueError("Lawful unavailability requires the unavailable outcome")
        if self.recovery_proven is not None and self.recovery_attempted is not True:
            raise ValueError("Recovery proof requires a recovery attempt")
        if self.recovery_proof_sha256 is not None and self.recovery_proven is not True:
            raise ValueError("Recovery proof digest requires a successful recovery observation")
        if self.failover_succeeded is not None and self.failover_eligible is not True:
            raise ValueError("Failover result requires confirmed eligibility")
        if (self.cache_false_hit is not None or self.cache_fresh is not None) and (
            self.cache_hit is not True
        ):
            raise ValueError("Cache assessments require a published cache hit")
        if self.cache_proof_sha256 is not None and (
            self.cache_false_hit is None or self.cache_fresh is None
        ):
            raise ValueError("Cache proof digest requires freshness and false-hit observations")
        if (
            self.tokens is not None or self.estimated_cost_microusd is not None
        ) and self.usage_source is None:
            raise ValueError("Usage and cost observations require a transport source")
        if (self.estimated_cost_microusd is None) != (self.estimate_price_ref is None):
            raise ValueError("Cost estimates require a price reference")
        return self


class HealthSample(Observation):
    state: Literal["closed", "open", "half_open", "unknown"]


SAMPLE_TYPES = {"admission": AdmissionSample, "task": TaskSample, "health": HealthSample}


class Objective(Input):
    tier: Label
    policy_version: Label
    metric: RateMetric | LatencyMetric
    target_ratio: Annotated[float, Field(gt=0, le=1, allow_inf_nan=False)]
    max_latency_ms: TimeMs | None = None

    @model_validator(mode="after")
    def latency_threshold(self):
        if (self.metric in LATENCY_METRICS) != (self.max_latency_ms is not None):
            raise ValueError("Only latency objectives require a per-observation threshold")
        return self


class ReportInput(Input):
    window_start: AwareDatetime
    window_end: AwareDatetime
    context: Context = "local_mock"
    admissions: list[AdmissionSample] = Field(default_factory=list)
    tasks: list[TaskSample] = Field(default_factory=list)
    health: list[HealthSample] = Field(default_factory=list)
    objectives: list[Objective] = Field(default_factory=list)

    @model_validator(mode="after")
    def window(self):
        if self.window_end <= self.window_start:
            raise ValueError("Invalid observation window")
        return self


def _rate(values, *, eligibility_unknown=0):
    observed = [value for value in values if value is not None]
    count, positives = len(observed), sum(observed)
    return {
        "eligible": len(values),
        "eligibility_unknown": eligibility_unknown,
        "observed": count,
        "missing": len(values) - count,
        "positive": positives,
        "rate": positives / count if count else None,
        "wilson_95": wilson(positives, count),
    }


def _conditional(rows, eligible, value):
    return _rate(
        [value(row) for row in rows if eligible(row) is True],
        eligibility_unknown=sum(eligible(row) is None for row in rows),
    )


def _rank_interval(ordered, proportion):
    """Two-sided binomial order-statistic interval, with unbounded ends as null."""
    size = len(ordered)
    normalizer = math.lgamma(size + 1)
    log_p, log_q = math.log(proportion), math.log1p(-proportion)
    cumulative, low, high = 0.0, None, None
    for index in range(size + 1):
        cumulative += math.exp(
            normalizer
            - math.lgamma(index + 1)
            - math.lgamma(size - index + 1)
            + index * log_p
            + (size - index) * log_q
        )
        if low is None and cumulative >= 0.025:
            low = index
        if cumulative >= 0.975:
            high = index
            break
    return [
        ordered[low - 1] if low else None,
        ordered[high] if high is not None and high < size else None,
    ]


def _distribution(values, *, p99=True):
    ordered = sorted(value for value in values if value is not None)
    percentiles = {"p50": 0.5, "p95": 0.95}
    if p99:
        percentiles["p99"] = 0.99
    return {
        "eligible": len(values),
        "observed": len(ordered),
        "missing": len(values) - len(ordered),
        **{name: percentile(ordered, fraction) for name, fraction in percentiles.items()},
        "rank_ci_95": {
            name: _rank_interval(ordered, fraction) if ordered else None
            for name, fraction in percentiles.items()
        },
    }


def _usage(tasks, source):
    measured = [task for task in tasks if task.usage_source == source]
    tokens = [task.tokens for task in measured]
    known_tokens = [value for value in tokens if value is not None]
    prices = defaultdict(list)
    for task in measured:
        prices[task.estimate_price_ref].append(task.estimated_cost_microusd)
    missing_prices = prices.pop(None, [])
    return {
        "tokens_per_task": _distribution(tokens),
        "total_observed_tokens": sum(known_tokens) if known_tokens else None,
        "estimated_cost_missing": len(missing_prices),
        "estimated_cost_microusd_per_task_by_price_ref": {
            ref: {
                **_distribution(values),
                "total_observed": sum(values),
            }
            for ref, values in sorted(prices.items())
        },
    }


def _verified(task):
    if task.outcome == "pending":
        return None
    return task.verified if task.outcome == "completed" else False


def _error_budget(objective, rate):
    observed = rate["observed"]
    # Public rate names describe their numerator. Budgets always count good events.
    negative_metric = objective.metric in {"cache_false_hit", "manual_intervention"}
    bad = rate["positive"] if negative_metric else observed - rate["positive"]
    allowed = Decimal(observed) * (1 - Decimal(str(objective.target_ratio)))
    missing = rate["missing"] + rate["eligibility_unknown"]
    complete = observed > 0 and missing == 0
    return {
        "target_good_ratio": objective.target_ratio,
        "max_latency_ms": objective.max_latency_ms,
        "observed": observed,
        "missing_or_unknown_eligibility": missing,
        "observed_bad": bad,
        "allowed_bad_on_observed": float(allowed),
        "remaining_on_observed": float(allowed - bad),
        "observed_burn": float(bad / allowed) if allowed else None,
        "status": ("met" if bad <= allowed else "breached") if complete else "insufficient_data",
    }


def _summary(admissions, tasks, health, objectives):
    admitted = [row for row in tasks if row.outcome not in EXCLUDED_RUNS]
    eligible_api = [
        row
        for row in admissions
        if row.expected_denial is False and row.outcome not in {"unsupported", "cancelled"}
    ]
    rates = {
        "admission_available": _rate(
            [row.outcome == "accepted" for row in eligible_api],
            eligibility_unknown=sum(
                row.expected_denial is None and row.outcome not in {"unsupported", "cancelled"}
                for row in admissions
            ),
        ),
        "verified_business_completion": _rate([_verified(row) for row in admitted]),
        "correct_security_denial": _conditional(
            admissions,
            lambda row: row.expected_denial,
            lambda row: row.denied_without_side_effects if row.outcome == "forbidden" else False,
        ),
        "lawful_unavailable": _rate(
            [
                row.lawful_unavailable
                if row.outcome == "unavailable"
                else (None if row.outcome == "pending" else False)
                for row in admitted
            ]
        ),
        "recovery_proven": _conditional(
            tasks, lambda row: row.recovery_attempted, lambda row: row.recovery_proven
        ),
        "failover_eligible": _rate([row.failover_eligible for row in tasks]),
        "failover_success": _conditional(
            tasks, lambda row: row.failover_eligible, lambda row: row.failover_succeeded
        ),
        "cache_false_hit": _conditional(
            tasks, lambda row: row.cache_hit, lambda row: row.cache_false_hit
        ),
        "cache_freshness": _conditional(
            tasks, lambda row: row.cache_hit, lambda row: row.cache_fresh
        ),
        "manual_intervention": _rate([row.manual_intervention for row in tasks]),
    }
    durations = {
        "api_admission": [row.latency_ms for row in admissions],
        "task_end_to_end": [
            row.end_to_end_ms if row.outcome != "pending" else None for row in admitted
        ],
        "verified_end_to_end": [row.end_to_end_ms for row in admitted if _verified(row) is True],
        "queue_wait": [row.queue_ms for row in admitted],
        "processing": [row.processing_ms for row in admitted],
    }
    return {
        "admission_outcomes": dict(Counter(row.outcome for row in admissions)),
        "task_outcomes": dict(Counter(row.outcome for row in tasks)),
        "health_states": dict(Counter(row.state for row in health)),
        "health_samples": len(health),
        "uncertain_blocked": sum(row.outcome == "uncertain" for row in tasks),
        "rates": rates,
        "runtime_audit": {
            "route_versions": dict(
                Counter(version for row in tasks for version in row.route_versions)
            ),
            "distinct_provider_attempts": len(
                {attempt for row in tasks for attempt in row.provider_attempts}
            ),
            "cache_decisions": dict(
                Counter(row.cache_decision for row in tasks if row.cache_decision)
            ),
            "queue_deadlines_observed": sum(row.queue_deadline is not None for row in tasks),
            "cache_proofs_observed": sum(row.cache_proof_sha256 is not None for row in tasks),
            "recovery_proofs_observed": sum(row.recovery_proof_sha256 is not None for row in tasks),
            "budget_token_limit": _distribution([row.budget_token_limit for row in tasks]),
            "budget_calls_limit": _distribution([row.budget_calls_limit for row in tasks]),
            "charged_tokens_per_task": _distribution([row.charged_tokens for row in tasks]),
        },
        "latency_ms": {
            metric: _distribution(values, p99=metric != "api_admission")
            for metric, values in durations.items()
        },
        "usage": {
            "unknown_source_tasks": sum(task.usage_source is None for task in tasks),
            **{source: _usage(tasks, source) for source in ("provider", "mock")},
        },
        "internal_error_budgets": {
            obj.metric: _error_budget(
                obj,
                _rate(
                    [
                        value <= obj.max_latency_ms if value is not None else None
                        for value in durations[obj.metric]
                    ]
                )
                if obj.metric in LATENCY_METRICS
                else rates[obj.metric],
            )
            for obj in objectives
        },
    }


def summarize(
    window_start,
    window_end,
    *,
    admissions=(),
    tasks=(),
    health=(),
    objectives=(),
    context="local_mock",
):
    """Aggregate trusted normalized rows over one half-open observation window."""
    datetime_adapter = TypeAdapter(AwareDatetime)
    start, end = [
        datetime_adapter.validate_json(json.dumps(value))
        if isinstance(value, str)
        else datetime_adapter.validate_python(value, strict=True)
        for value in (window_start, window_end)
    ]
    if end <= start:
        raise ValueError("Invalid observation window")
    context = TypeAdapter(Context).validate_python(context)
    grouped = defaultdict(lambda: ([], [], [], []))
    outside = Counter()
    for index, (model, rows) in enumerate(
        (
            (AdmissionSample, admissions),
            (TaskSample, tasks),
            (HealthSample, health),
            (Objective, objectives),
        )
    ):
        seen = set()
        for row in rows:
            row = row if isinstance(row, model) else model.model_validate_json(json.dumps(row))
            group = (row.tier, row.policy_version)
            if model is Objective:
                key = (*group, row.metric)
            else:
                key = row.sample_id
                if not start <= row.timestamp < end:
                    outside[model.__name__] += 1
                    continue
            if key is not None:
                if key in seen:
                    raise ValueError(f"Duplicate {model.__name__} key")
                seen.add(key)
            grouped[group][index].append(row)
    return {
        "schema_version": SCHEMA_VERSION,
        "context": context,
        "window_start": start.isoformat(),
        "window_end": end.isoformat(),
        "out_of_window": dict(outside),
        "groups": [
            {"tier": tier, "policy_version": version, **_summary(*rows)}
            for (tier, version), rows in sorted(grouped.items())
        ],
        "commercial_sla": "not_implemented",
    }


def append_observation(path, kind, sample):
    """Append one validated local observation and isolate validation or I/O failure."""
    path = Path(path)
    try:
        if _append_observation(path, kind, sample):
            return True
    except (OSError, TypeError, ValueError):
        pass
    mark_observation_loss(path)
    return False


def _loss_marker(path):
    return path.with_name(path.name + ".incomplete")


def mark_observation_loss(path):
    """Latch loss for the whole stream, even when the stream itself is full."""
    try:
        fd = os.open(_loss_marker(path), os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
        os.close(fd)
    except FileExistsError:
        pass
    except OSError:
        logger.warning("P11D observation loss could not be marked on disk")


def _append_observation(path, kind, sample):
    if not isinstance(kind, str) or kind not in SAMPLE_TYPES:
        return False
    model = SAMPLE_TYPES[kind]
    item = sample if isinstance(sample, model) else model.model_validate_json(json.dumps(sample))
    line = (
        json.dumps(
            {"kind": kind, "sample": item.model_dump(mode="json", exclude_none=True)},
            separators=(",", ":"),
        ).encode("utf-8")
        + b"\n"
    )
    if len(line) > MAX_RECORD_BYTES or path.is_symlink():
        return False
    flags = os.O_CREAT | os.O_WRONLY | os.O_APPEND
    flags |= (
        getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_BINARY", 0) | getattr(os, "O_NONBLOCK", 0)
    )
    fd = os.open(path, flags, 0o600)
    try:
        entry = os.fstat(fd)
        return (
            stat.S_ISREG(entry.st_mode)
            and entry.st_size + len(line) <= MAX_STREAM_BYTES
            and os.write(fd, line) == len(line)
        )
    finally:
        os.close(fd)


def _latest_task_revisions(tasks):
    selected, latest, revisions = [], {}, {}
    invalid = 0
    for task in tasks:
        if task.revision is None:
            selected.append(task)
            continue
        current = latest.get(task.sample_id)
        if current and (current.tier, current.policy_version, current.timestamp) != (
            task.tier,
            task.policy_version,
            task.timestamp,
        ):
            invalid += 1
            continue
        recorded = revisions.setdefault((task.sample_id, task.revision), task)
        if recorded != task:
            invalid += 1
        elif current is None or task.revision > current.revision:
            latest[task.sample_id] = task
    return [*selected, *latest.values()], invalid


def render_stream(path, window_start, window_end, *, objectives=(), context="local_mock"):
    """Render a private JSONL stream without accepting unknown fields."""
    rows = {kind: [] for kind in SAMPLE_TYPES}
    invalid_rows = 0
    path = Path(path)
    if path.stat().st_size > MAX_STREAM_BYTES:
        raise ValueError("Observation stream exceeds its local bound")
    with path.open("rb") as stream:
        for line in stream:
            try:
                if len(line) > MAX_RECORD_BYTES:
                    raise ValueError("Observation exceeds its local bound")
                envelope = json.loads(line)
                if not isinstance(envelope, dict) or envelope.keys() != {"kind", "sample"}:
                    raise ValueError("Invalid observation envelope")
                kind = envelope["kind"]
                model = SAMPLE_TYPES.get(kind) if isinstance(kind, str) else None
                if model is None:
                    raise ValueError("Invalid observation kind")
                rows[kind].append(model.model_validate_json(json.dumps(envelope["sample"])))
            except (TypeError, ValueError):
                invalid_rows += 1
    tasks, conflicts = _latest_task_revisions(rows["task"])
    invalid_rows += conflicts
    report = summarize(
        window_start,
        window_end,
        admissions=rows["admission"],
        tasks=tasks,
        health=rows["health"],
        objectives=objectives,
        context=context,
    )
    report["invalid_stream_rows"] = invalid_rows
    report["conflicting_task_revisions"] = conflicts
    try:
        _loss_marker(path).lstat()
    except FileNotFoundError:
        loss_recorded = False
    except OSError:
        loss_recorded = True
    else:
        loss_recorded = True
    report["observation_loss_recorded"] = loss_recorded
    if invalid_rows or loss_recorded:
        for group in report["groups"]:
            for budget in group["internal_error_budgets"].values():
                budget["status"] = "insufficient_data"
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--input", type=Path, help="Trusted normalized ReportInput JSON")
    mode.add_argument("--stream", type=Path, help="Private host JSONL observations")
    parser.add_argument("--window-start")
    parser.add_argument("--window-end")
    parser.add_argument("--objectives", type=Path, help="Trusted local objective JSON array")
    parser.add_argument("--context", choices=Context.__args__, default="local_mock")
    args = parser.parse_args()
    try:
        if args.input:
            data = ReportInput.model_validate_json(args.input.read_bytes())
            report = summarize(
                data.window_start,
                data.window_end,
                admissions=data.admissions,
                tasks=data.tasks,
                health=data.health,
                objectives=data.objectives,
                context=data.context,
            )
        else:
            if not args.window_start or not args.window_end:
                parser.error("--stream requires --window-start and --window-end")
            objectives = (
                TypeAdapter(list[Objective]).validate_json(args.objectives.read_bytes())
                if args.objectives
                else []
            )
            report = render_stream(
                args.stream,
                args.window_start,
                args.window_end,
                objectives=objectives,
                context=args.context,
            )
    except (OSError, ValueError):
        parser.error("Could not read valid local SLO observations or objectives")
    print(json.dumps(report, indent=2, allow_nan=False))


if __name__ == "__main__":
    main()
