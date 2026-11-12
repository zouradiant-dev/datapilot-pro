"""Current-candidate P11/P5B loopback fault controls, independent of A/B/C outcomes."""

import os

import pytest
from test_model_routing_postgres import mock_routes as mock_routes
from test_model_routing_postgres import (
    test_routed_pg_mcp_committed_response_replays_across_processes as check_model_policy,
)
from test_provider_failover_postgres import endpoints as endpoints
from test_provider_failover_postgres import (
    test_crash_after_issue_does_not_switch_in_a_fresh_process as crash_after_issue,
)
from test_provider_failover_postgres import (
    test_persisted_circuit_bypasses_pre_issue_then_recovers_with_separate_probe as check_breaker,
)
from test_provider_failover_postgres import (
    test_signed_rejection_respects_backoff_and_original_call_budget as signed_rejection_limits,
)
from test_provider_failover_postgres import (
    test_signed_rejection_switches_once_and_committed_backup_replays as check_verified_failover,
)
from test_provider_failover_postgres import (
    test_unproven_or_unauthorized_http_result_never_switches as unproven_http,
)

from datapilot.data.generator import generate_dataset, seed_database
from datapilot.db.management import grant_business_access, management_url, migrate
from datapilot.persistence.management import runtime_init

pytestmark = [
    pytest.mark.integration,
    pytest.mark.p16,
    pytest.mark.skipif(
        os.getenv("DATAPILOT_P16_REHEARSAL") != "provider",
        reason="Run the P16 provider suite with the isolated native gate",
    ),
]


@pytest.fixture(scope="module", autouse=True)
def prepare_provider_cell(portable_pg):
    migrate()
    grant_business_access()
    seed_database(management_url("seed"), generate_dataset(seed=42, customers=240))
    runtime_init()


def test_unknown_after_issue(endpoints):
    crash_after_issue(endpoints, "model_response", 1)


@pytest.mark.parametrize("mode", ["timeout", "forged"])
def test_unproven_attempt_is_held(endpoints, mode):
    unproven_http(endpoints, mode)


def test_failover_respects_original_budget(endpoints):
    signed_rejection_limits(endpoints, "budget")


def test_bound_model_and_policy(mock_routes):
    check_model_policy(mock_routes)


def test_breaker(endpoints):
    check_breaker(endpoints)


def test_verified_failover(endpoints):
    check_verified_failover(endpoints)
