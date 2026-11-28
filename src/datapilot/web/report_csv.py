"""Spreadsheet export of the same authorized numeric report projection."""

import csv
from io import StringIO

from datapilot.reporting.billing import BILLING_NET_GOAL

COLUMNS = (
    "record_type",
    "run_id",
    "business_status",
    "goal_id",
    "metric_id",
    "value",
    "unit",
    "window_start",
    "window_end_exclusive",
    "as_of",
    "dataset_id",
    "dataset_version",
    "semantic_version",
    "metric_version",
    "source_sha256",
    "evidence_id",
    "verification_id",
    "related_evidence_id",
    "related_verification_id",
    "missing_code",
)


def report_csv(view):
    file = StringIO(newline="")
    writer = csv.DictWriter(file, fieldnames=COLUMNS)
    writer.writeheader()
    completion = view.business_completion

    def row(record_type, **fields):
        # Text cells may be opened in a spreadsheet; exact decimal values are typed by P3.
        for key, value in fields.items():
            if (
                key != "value"
                and isinstance(value, str)
                and value.lstrip().startswith(("=", "+", "-", "@"))
            ):
                fields[key] = "'" + value
        writer.writerow(
            {
                "record_type": record_type,
                "run_id": view.run_id,
                "business_status": completion.status,
                **fields,
            }
        )

    row("summary")
    for fact in view.facts:
        request = fact.request
        row(
            "metric",
            goal_id=fact.goal_id,
            metric_id=request.metric_id,
            value=fact.value.value,
            unit=fact.value.unit,
            window_start=request.window.start if request.window else None,
            window_end_exclusive=request.window.end_exclusive if request.window else None,
            as_of=request.as_of,
            dataset_id=request.dataset_id,
            dataset_version=request.dataset_version,
            semantic_version=request.semantic_version,
            metric_version=request.metric_version,
            source_sha256=fact.source_sha256,
            evidence_id=fact.evidence_id,
            verification_id=fact.verification_id,
        )
    if net := view.billing_net:
        row(
            "derived",
            goal_id=BILLING_NET_GOAL,
            metric_id=net.formula,
            value=net.value,
            unit=net.currency,
            window_start=net.window.start,
            window_end_exclusive=net.window.end_exclusive,
            evidence_id=net.collection_evidence_id,
            verification_id=net.collection_verification_id,
            related_evidence_id=net.refund_evidence_id,
            related_verification_id=net.refund_verification_id,
        )
    for goal_id, codes in completion.missing_evidence.items():
        for code in codes:
            row("missing", goal_id=goal_id, missing_code=code)
    return file.getvalue().encode("utf-8-sig")
