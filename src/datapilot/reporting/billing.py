"""Reviewed billing sources and the verified two-source net-collections projection."""

from datetime import date, timedelta
from typing import Literal

from pydantic import Field, field_validator, model_serializer, model_validator

from datapilot.datasets.contracts import DatasetId, Version
from datapilot.ingestion.contracts import DTO
from datapilot.semantics.contracts import (
    BILLING_INVOICE_IDS,
    BILLING_NATIVE_POLICY,
    BILLING_POLICY,
    BillingCurrency,
    MetricWindow,
)

BILLING_NET_GOAL = "billing_net_collected"
BILLING_NET_POLICY = "billing_collected_minus_refunded_v1"
BILLING_REFUND_DETAIL_GOAL = "prior_payment_month_refunds"


class BillingPin(DTO):
    dataset_id: DatasetId
    dataset_version: Version
    semantic_version: Version


class BillingPair(DTO):
    invoices: BillingPin
    payments: BillingPin
    reviewed_same_ledger: Literal[True]
    refunds: BillingPin | None = None
    currency: BillingCurrency | None = None

    @model_serializer(mode="wrap")
    def preserve_pair_projection(self, handler):
        value = handler(self)
        if self.refunds is None:
            value.pop("refunds", None)
        if self.currency is None:
            value.pop("currency", None)
        return value

    @field_validator("reviewed_same_ledger", mode="before")
    @classmethod
    def explicit_review(cls, value):
        if value is not True:
            raise ValueError("Confirm the selected sources belong to the same billing ledger")
        return value

    @model_validator(mode="after")
    def coherent_versions(self):
        seen = {}
        for pin, _ in self.roles():
            if seen.setdefault(pin.dataset_id, pin) != pin:
                raise ValueError("Sheets of one Dataset must use the same reviewed version")
        return self

    def roles(self):
        pair = ((self.invoices, "invoices"), (self.payments, "payment_attempts"))
        return (*pair, (self.refunds, "refund_events")) if self.refunds else pair

    def allows_metric(self, policy, currency):
        if self.currency is None:
            return policy == BILLING_POLICY
        return policy == BILLING_NATIVE_POLICY and currency == self.currency

    def metric_source(self, metric_id):
        if metric_id in BILLING_INVOICE_IDS:
            return self.invoices, "invoices"
        if metric_id == "billing_refunded":
            return self.refunds, "refund_events"
        return self.payments, "payment_attempts"


class BillingRefundDetail(DTO):
    """A host-reviewed calendar filter for the separately checked row projection."""

    goal: Literal["prior_payment_month_refunds"] = BILLING_REFUND_DETAIL_GOAL
    currency: Literal["CNY", "USD"]
    refund_window: MetricWindow
    payment_window: MetricWindow

    @classmethod
    def preceding_month(cls, currency, window):
        if window.start == date.min:
            raise ValueError("Payment month is outside the supported calendar")
        prior = (window.start - timedelta(days=1)).replace(day=1)
        return cls(
            currency=currency,
            refund_window=window,
            payment_window=MetricWindow(start=prior, end_exclusive=window.start),
        )

    @model_validator(mode="after")
    def check_calendar(self):
        start = self.refund_window.start
        if start == date.min:
            raise ValueError("Payment month is outside the supported calendar")
        end = date(start.year + start.month // 12, start.month % 12 + 1, 1)
        prior = (start - timedelta(days=1)).replace(day=1)
        if (
            start.day != 1
            or self.refund_window.end_exclusive != end
            or self.payment_window.start != prior
            or self.payment_window.end_exclusive != start
        ):
            raise ValueError("Review the refund month and its immediately preceding payment month")
        return self

    def require_net_sources(self, pair, metrics):
        if (
            pair is None
            or pair.refunds is None
            or len(metrics) != 2
            or {m.metric_id for m in metrics} != {"billing_collected", "billing_refunded"}
            or any(m.window != self.refund_window for m in metrics)
        ):
            raise ValueError(
                "Refund detail requires the same reviewed monthly collections and refund totals"
            )


class BillingNetFact(DTO):
    formula: Literal["billing_collected_minus_refunded_v1"] = BILLING_NET_POLICY
    value: str = Field(pattern=r"^-?[0-9]{1,84}\.[0-9]{2}$")
    currency: Literal["CNY", "USD"]
    window: MetricWindow
    collection_evidence_id: DatasetId
    refund_evidence_id: DatasetId
    collection_verification_id: DatasetId
    refund_verification_id: DatasetId
