from datetime import date

import pytest

from datapilot.semantics.contracts import MetricWindow
from evaluation.p9 import domain_pack
from evaluation.p9.replay import replay


def test_independent_synthetic_gold():
    cases = replay()["cases"]
    assert cases
    assert not [case["id"] for case in cases if not case["passed"]]


def test_repeated_file_uses_one_source_receipt():
    name = "synthetic_orders.csv"
    one = domain_pack.load_synthetic([name], reviewed=True)
    repeated = domain_pack.load_synthetic([name, name], reviewed=True)
    assert repeated == one
    assert len(repeated.sources) == 1


def test_review_and_allowlist_gate_before_reading(monkeypatch):
    def unexpected_read(*_args):
        pytest.fail("unreviewed or unauthorized input must not be read")

    monkeypatch.setattr(domain_pack, "read_file", unexpected_read)
    with pytest.raises(ValueError, match="fixture_review_required"):
        domain_pack.load_synthetic(["synthetic_orders.csv"], reviewed=False)
    with pytest.raises(ValueError, match="unapproved_synthetic_source"):
        domain_pack.load_synthetic(["../actual-export.csv"], reviewed=True)


def test_source_tampering_cannot_be_confirmed(monkeypatch):
    monkeypatch.setattr(domain_pack, "read_file", lambda *_args: b"changed source")
    with pytest.raises(ValueError, match="synthetic_source_hash_mismatch"):
        domain_pack.load_synthetic(["synthetic_orders.csv"], reviewed=True)


def test_no_value_outside_confirmed_coverage():
    batch = domain_pack.load_synthetic(["synthetic_orders.csv"], reviewed=True)
    window = MetricWindow(start=date(2026, 3, 1), end_exclusive=date(2026, 4, 1))
    assert domain_pack.evaluate_metric("order_amount", batch, window) == {
        "status": "unavailable",
        "reason": "outside_confirmed_coverage",
    }


def test_independent_scenarios_cannot_be_merged():
    with pytest.raises(ValueError, match="fixture_scenario_mismatch"):
        domain_pack.load_synthetic(
            ["synthetic_store.xlsx", "synthetic_conflict.csv"], reviewed=True
        )
