"""Trusted dry-cleaning rules for a fixed set of local synthetic fixtures."""

import re
from collections import defaultdict
from dataclasses import dataclass
from datetime import date, datetime
from hashlib import sha256
from pathlib import Path
from zoneinfo import ZoneInfo

from datapilot.ingestion.common import read_file
from datapilot.ingestion.confirmation import confirm_schema
from datapilot.ingestion.contracts import ColumnOverride, ConfirmationOverrides, ParseOptions
from datapilot.ingestion.parser import parse_bytes
from datapilot.ingestion.profiling import propose_schema
from datapilot.semantics.contracts import MetricWindow

PACK_VERSION = "drycleaning-synthetic-1"
CURRENCY = "CNY"
BUSINESS_TIMEZONE = ZoneInfo("Asia/Singapore")
FIXTURES = Path(__file__).with_name("fixtures")
FIXTURE_SHA256 = {
    "synthetic_conflict.csv": "a3dca21460cfb88138d075752a9a9eed292f3f0a544dc7529576915529dc1f87",
    "synthetic_missing_offset.csv": (
        "66d3dfbfbe48bd589aa1b0ab5f3f5343bfe61a79c1c96bb7de1bf4cbd87cc591"
    ),
    "synthetic_mixed_currency.csv": (
        "02a1c20fa880e8fbf7465fe66b129990cd5728b88dcae6688f9104da6a528a95"
    ),
    "synthetic_orders.csv": "ade51e072301b4bc5ce94abf5df62e350d5928d1a693efe549bafa4d03a1ca20",
    "synthetic_store.xlsx": "aaa2782bacb2921548a98f384599f775d8793e72148a2803e059f7e88310ba8b",
}
BASELINE_SOURCES = {"synthetic_store.xlsx", "synthetic_orders.csv"}
COVERAGE_END = date(2026, 3, 1)
ENTITIES = {
    "orders": ("order_id", "accepted_at", "amount_minor", "currency", "customer_id"),
    "order_items": ("item_id", "order_id"),
    "payments": (
        "payment_id",
        "order_id",
        "posted_at",
        "amount_minor",
        "currency",
        "method",
        "kind",
        "related_payment_id",
    ),
    "customers": ("customer_id",),
    "member_transactions": (
        "transaction_id",
        "order_id",
        "posted_at",
        "amount_minor",
        "currency",
        "kind",
    ),
    "pickup_records": ("pickup_id", "order_id", "received_at", "picked_up_at"),
}
EXTERNAL_METHODS = {"cash", "card", "mobile"}
MONEY_METRICS = {
    "order_amount",
    "cash_received",
    "refund_amount",
    "net_cash_received",
    "member_top_up",
    "member_consumption",
}
METRICS = MONEY_METRICS | {
    "received_orders",
    "picked_up_orders",
    "unique_customers",
    "accurate_profit",
    "late_pickup_rate",
}


class Unavailable(ValueError):
    """A required input or business condition failed validation."""


@dataclass(frozen=True)
class SourceReceipt:
    filename: str
    source_sha256: str
    confirmation_sha256: str


@dataclass(frozen=True)
class SyntheticBatch:
    sources: tuple[SourceReceipt, ...]
    tables: dict[str, list[dict[str, str | None]]]
    coverage_start: date

    def by_key(self, entity: str) -> dict[str, dict[str, str | None]]:
        if entity not in self.tables:
            raise Unavailable("missing_entity")
        index = {}
        key_field = ENTITIES[entity][0]
        for row in self.tables[entity]:
            key = row[key_field]
            if not key:
                raise Unavailable("missing_key")
            if key in index and index[key] != row:
                raise Unavailable("conflicting_key")
            index[key] = row
        return index


def load_synthetic(filenames: list[str], *, reviewed: bool) -> SyntheticBatch:
    """Use only explicitly reviewed, hash-bound synthetic fixture bytes."""
    if reviewed is not True:
        raise ValueError("fixture_review_required")
    if not filenames or not set(filenames) <= FIXTURE_SHA256.keys():
        raise ValueError("unapproved_synthetic_source")
    distinct = set(filenames)
    baseline = distinct <= BASELINE_SOURCES
    if len(distinct) > 1 and not baseline:
        raise ValueError("fixture_scenario_mismatch")
    sources = []
    tables = defaultdict(list)
    for filename in dict.fromkeys(filenames):
        path = FIXTURES / filename
        if path.resolve() != FIXTURES.resolve() / filename:
            raise ValueError("unapproved_synthetic_source")
        data = read_file(path, 1024**2)
        if sha256(data).hexdigest() != FIXTURE_SHA256[filename]:
            raise ValueError("synthetic_source_hash_mismatch")
        workbook = path.suffix == ".xlsx"
        options = ParseOptions(header="present", delimiter=None if workbook else ",")
        parsed = parse_bytes(data, filename, options=options)
        layout = tuple(ENTITIES) if workbook else ("orders",)
        if len(parsed.tables) != len(layout):
            raise ValueError("fixture_mapping_mismatch")
        overrides = []
        for entity, table in zip(layout, parsed.tables, strict=True):
            if workbook and table.source_name != entity:
                raise ValueError("fixture_mapping_mismatch")
            if tuple(c.original_name for c in table.columns) != ENTITIES[entity]:
                raise ValueError("fixture_mapping_mismatch")
            overrides.extend(
                ColumnOverride(
                    table_id=table.table_id, column=c.normalized_name, logical_type="TEXT"
                )
                for c in table.columns
            )
        confirmation = confirm_schema(
            parsed,
            propose_schema(parsed),
            reviewed=reviewed,
            overrides=ConfirmationOverrides(columns=overrides),
        )
        sources.append(
            SourceReceipt(filename, parsed.upload.sha256, confirmation.confirmation_sha256)
        )
        for entity, table in zip(layout, parsed.tables, strict=True):
            tables[entity].extend(
                dict(zip(ENTITIES[entity], (cell or None for cell in row), strict=True))
                for row in table.rows
            )
    return SyntheticBatch(tuple(sources), dict(tables), date(2026, 1 if baseline else 2, 1))


def _timestamp(value: str | None) -> datetime:
    if not value:
        raise Unavailable("missing_timestamp")
    if not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?", value
    ):
        raise Unavailable("invalid_timestamp")
    try:
        instant = datetime.fromisoformat(value)
    except ValueError as exc:
        raise Unavailable("invalid_timestamp") from exc
    if instant.utcoffset() is None:
        raise Unavailable("missing_timezone")
    return instant


def _in_window(instant: datetime, window: MetricWindow) -> bool:
    return window.start <= instant.astimezone(BUSINESS_TIMEZONE).date() < window.end_exclusive


def _minor(value: str | None) -> int:
    if value is None or not re.fullmatch(r"[0-9]{1,15}", value):
        raise Unavailable("invalid_minor_amount")
    return int(value)


def _total(rows) -> int:
    currencies = {row["currency"] for row in rows}
    if None in currencies:
        raise Unavailable("missing_currency")
    if len(currencies) > 1:
        raise Unavailable("mixed_currency")
    if currencies - {CURRENCY}:
        raise Unavailable("unsupported_currency")
    return sum(_minor(row["amount_minor"]) for row in rows)


def _payment_total(metric: str, batch: SyntheticBatch, window: MetricWindow) -> int:
    payments = batch.by_key("payments")
    orders = batch.by_key("orders")
    external = defaultdict(list)
    returned = defaultdict(int)
    for row in payments.values():
        if row["order_id"] not in orders:
            raise Unavailable("invalid_reference")
        kind, method = row["kind"], row["method"]
        if kind not in {"payment", "refund"} or method not in EXTERNAL_METHODS | {"member_balance"}:
            raise Unavailable("unrecognized_payment")
        instant = _timestamp(row["posted_at"])
        related = row["related_payment_id"]
        if kind == "refund":
            original = payments.get(related)
            if (
                original is None
                or original["kind"] != "payment"
                or any(
                    row[field] != original[field] for field in ("order_id", "method", "currency")
                )
                or _timestamp(original["posted_at"]) > instant
            ):
                raise Unavailable("invalid_refund_reference")
            returned[related] += _minor(row["amount_minor"])
            if returned[related] > _minor(original["amount_minor"]):
                raise Unavailable("refund_exceeds_payment")
        elif related is not None:
            raise Unavailable("invalid_payment_reference")
        if method in EXTERNAL_METHODS and _in_window(instant, window):
            external[kind].append(row)
    if metric == "cash_received":
        return _total(external["payment"])
    if metric == "refund_amount":
        return _total(external["refund"])
    _total(external["payment"] + external["refund"])
    return _total(external["payment"]) - _total(external["refund"])


def _member_total(metric: str, batch: SyntheticBatch, window: MetricWindow) -> int:
    transactions = batch.by_key("member_transactions")
    kind = "top_up" if metric == "member_top_up" else "consume"
    orders = batch.by_key("orders") if kind == "consume" else {}
    relevant = []
    for row in transactions.values():
        if row["kind"] not in {"top_up", "consume"}:
            raise Unavailable("unrecognized_member_transaction")
        if row["kind"] != kind:
            continue
        if kind == "consume" and row["order_id"] not in orders:
            raise Unavailable("invalid_reference")
        if _in_window(_timestamp(row["posted_at"]), window):
            relevant.append(row)
    return _total(relevant)


def _pickup_count(metric: str, batch: SyntheticBatch, window: MetricWindow) -> int:
    rows = batch.by_key("pickup_records").values()
    orders = batch.by_key("orders")
    counted = set()
    for row in rows:
        order_id = row["order_id"]
        if order_id not in orders:
            raise Unavailable("invalid_reference")
        received = _timestamp(row["received_at"])
        picked = _timestamp(row["picked_up_at"]) if row["picked_up_at"] else None
        if picked is not None and picked < received:
            raise Unavailable("invalid_pickup_sequence")
        event = received if metric == "received_orders" else picked
        if event is not None and _in_window(event, window):
            counted.add(order_id)
    return len(counted)


def evaluate_metric(metric: str, batch: SyntheticBatch, window: MetricWindow) -> dict:
    if metric not in METRICS:
        raise ValueError("unknown_metric")
    try:
        if not (batch.coverage_start <= window.start and window.end_exclusive <= COVERAGE_END):
            raise Unavailable("outside_confirmed_coverage")
        if metric == "accurate_profit":
            raise Unavailable("missing_cost_data")
        if metric == "late_pickup_rate":
            raise Unavailable("missing_delivery_deadline")
        if metric in {"cash_received", "refund_amount", "net_cash_received"}:
            value = _payment_total(metric, batch, window)
        elif metric in {"member_top_up", "member_consumption"}:
            value = _member_total(metric, batch, window)
        elif metric in {"received_orders", "picked_up_orders"}:
            value = _pickup_count(metric, batch, window)
        else:
            rows = [
                row
                for row in batch.by_key("orders").values()
                if _in_window(_timestamp(row["accepted_at"]), window)
            ]
            if metric == "order_amount":
                value = _total(rows)
            else:
                ids = {row["customer_id"] for row in rows}
                if None in ids:
                    raise Unavailable("missing_customer_id")
                if "customers" in batch.tables and ids - batch.by_key("customers").keys():
                    raise Unavailable("invalid_reference")
                value = len(ids)
    except Unavailable as exc:
        return {"status": "unavailable", "reason": str(exc)}
    return {
        "status": "computed",
        "value": value,
        "unit": "CNY_minor" if metric in MONEY_METRICS else "count",
    }
