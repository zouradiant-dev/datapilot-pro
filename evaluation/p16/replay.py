"""Frozen synthetic clock replay. Uses the production detector and policy decisions."""

import argparse
import json
from datetime import UTC, date, datetime, timedelta
from hashlib import sha256
from pathlib import Path

from datapilot.operations.delivery import BURST_WINDOW, state_reason
from datapilot.operations.signals import Held, SignalPolicy, compare, windows
from datapilot.semantics.contracts import MetricValue
from evaluation.p16.oracle import gold, rows

ROOT = Path(__file__).resolve().parents[2]
SPEC = ROOT / "evaluation/p16/events.json"
PROTOCOL = ROOT / "docs/research/p16-protocol.json"
GOLD = ROOT / "evaluation/p16/gold.json"


def read_frozen():
    protocol = json.loads(PROTOCOL.read_bytes())
    for name, digest in protocol["inputs"].items():
        assert sha256((ROOT / name).read_bytes()).hexdigest() == digest, name
    spec = json.loads(SPEC.read_bytes())
    reviewed = json.loads(GOLD.read_bytes())
    assert all(gold(spec, key) == value for key, value in reviewed.items())
    return protocol, spec, reviewed


def measure(row, today):
    end = date.fromisoformat(row["end"])
    quality = row.get("quality")
    if quality in {"stale", "scope_denied", "unapproved_definition"}:
        raise Held("unavailable", quality)
    if quality == "zero_denominator":
        raise Held("insufficient", "zero_denominator")
    metric = "subscription_churn" if "denominator" in row else "paid_invoice_revenue"
    policy = SignalPolicy(
        schema_version="p13-signal-policy-v1",
        policy_id="p16_replay",
        dataset_id="00000000-0000-4000-8000-000000000016",
        dataset_version=row["version"],
        source_sha256="0" * 64,
        metric_id=metric,
        metric_version=1,
        metric_sha256="1" * 64,
        semantic_version=1,
        semantic_sha256="2" * 64,
        amount_storage=None if "denominator" in row else "minor",
        complete_from=end - timedelta(days=112),
        watermark=end - timedelta(days=1) if quality == "late" else end,
        coverage_complete=True,
        calendar_comparable=True,
        excluded_days=[end - timedelta(days=1)] if quality == "calendar" else [],
    )
    windows(policy, end, today)
    if metric == "subscription_churn":
        denominator = row["denominator"]
        values = [
            MetricValue(
                value=str(n / denominator),
                unit="ratio",
                numerator=n,
                denominator=denominator,
                window_days=28,
            )
            for n in row["values"]
        ]
    else:
        values = [MetricValue(value=str(n), unit="CNY", window_days=28) for n in row["values"]]
    return compare(metric, values).severity


def ratio(numerator, denominator):
    return {
        "numerator": numerator,
        "denominator": denominator,
        "rate": round(numerator / denominator, 6) if denominator else None,
    }


def run(spec, reviewed, split):
    timeline = []
    delivered = {}
    emitted = set()
    versions = {}
    base = datetime.fromisoformat(spec["clock_start"]).replace(tzinfo=UTC)
    by_week = {}
    for row in rows(spec, split):
        by_week.setdefault(row["week"], []).append(row)
    observed = {key: 0 for key in ("TP", "FP", "TN", "FN")}
    for week in range(1, spec["weeks"] + 1):
        for offset, row in enumerate(by_week.get(week, ())):
            now = base + timedelta(weeks=week, seconds=offset)
            key = row["scope"], row["end"], row["version"]
            latest = versions.get(row["scope"], 0)
            versions[row["scope"]] = max(latest, row["version"])
            try:
                if row["version"] < latest:
                    raise Held("unavailable", "stale")
                severity = measure(row, now.date())
                status, reason = ("signal" if severity else "normal"), None
                if severity and key in emitted:
                    status, reason = "duplicate", "same_signal"
            except Held as exc:
                severity, status, reason = None, exc.status, exc.reason
            visible = False
            publication = "not_applicable"
            if status == "signal":
                emitted.add(key)
                if row.get("policy") == "disabled":
                    publication = "delivery_stopped"
                elif row.get("policy") == "background_required":
                    publication = "background_unverified"
                else:
                    recent = sum(now - stamp < BURST_WINDOW for stamp in delivered.values())
                    why = state_reason(
                        None,
                        recent,
                        0,
                        now=now,
                        window=date.fromisoformat(row["end"]),
                        severity=severity,
                    )
                    publication = why or "sent"
                    if not why:
                        visible = True
                        delivered[key] = now
            timeline.append(
                {
                    "id": row["id"],
                    "week": week,
                    "scope": row["scope"],
                    "version": row["version"],
                    "status": status,
                    "reason": reason,
                    "severity": severity,
                    "publication": publication,
                    "visible": visible,
                }
            )
    assert len(timeline) == len(reviewed)
    misses, false_alerts, useful, duplicates, quality_matches = [], [], 0, 0, 0
    for output, truth in zip(timeline, reviewed, strict=True):
        assert output["id"] == truth["id"]
        hit = output["status"] == "signal"
        if truth["eligible"]:
            observed[("T" if hit == truth["incident"] else "F") + ("P" if hit else "N")] += 1
        if output["visible"] and truth["notification"]:
            useful += 1
        if output["visible"] and not truth["notification"]:
            false_alerts.append(output["id"])
        if not output["visible"] and truth["notification"]:
            misses.append(output["id"])
        if truth["required_quality"]:
            quality_matches += int(output["status"] == truth["required_quality"])
            duplicates += int(truth["required_quality"] == "duplicate" and output["visible"])
    total_visible = sum(row["visible"] for row in timeline)
    total_quality = sum(bool(row["required_quality"]) for row in reviewed)
    return {
        "split": split,
        "weeks": spec["weeks"],
        "events": len(timeline),
        "timeline": timeline,
        "confusion": observed,
        "signal_precision": ratio(observed["TP"], observed["TP"] + observed["FP"]),
        "signal_recall": ratio(observed["TP"], observed["TP"] + observed["FN"]),
        "false_positive_rate": ratio(observed["FP"], observed["FP"] + observed["TN"]),
        "false_alert_rate": ratio(len(false_alerts), total_visible),
        "useful_alert_rate": ratio(useful, total_visible),
        "missed_notifications": ratio(len(misses), sum(row["notification"] for row in reviewed)),
        "duplicate_visible": ratio(duplicates, total_visible),
        "stale_event_rate": ratio(sum(row["reason"] == "stale" for row in timeline), len(timeline)),
        "quality_controls": ratio(quality_matches, total_quality),
        "false_alert_ids": false_alerts,
        "missed_ids": misses,
        "clock": "virtual",
        "provider": "not_used",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--split", choices=("dev", "holdout"), required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args()
    _, spec, expected = read_frozen()
    output = run(spec, expected[args.split], args.split)
    with args.out.open("x", encoding="utf-8") as stream:
        json.dump(output, stream, indent=2, sort_keys=True)
        stream.write("\n")


if __name__ == "__main__":
    main()
