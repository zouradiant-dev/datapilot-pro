"""Public P10A fixture for separately provisioned synthetic PostgreSQL cells."""

import json
import os
import re
from contextlib import contextmanager
from dataclasses import dataclass, field
from uuid import UUID

import pytest
import sqlalchemy as sa
from reporting_fixtures import ROLES, validate_environment
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from datapilot.config import Settings


@dataclass(frozen=True)
class Cell:
    name: str
    tenant_id: str | None
    env: dict[str, str] = field(repr=False)
    settings: Settings = field(repr=False)

    def url(self, role):
        assert role in ROLES
        return self.env[f"DATAPILOT_{role.upper()}_DATABASE_URL"]

    @contextmanager
    def engine(self, role):
        engine = sa.create_engine(
            self.url(role), hide_parameters=True, connect_args={"connect_timeout": 5}
        )
        try:
            yield engine
        finally:
            engine.dispose()


def load_cell(name, raw):
    assert name in {"alpha", "beta", "capacity"}
    values = raw["env"]
    assert set(values) == {
        f"DATAPILOT_{role.upper()}_{suffix}"
        for role in ROLES
        for suffix in ("PASSWORD", "DATABASE_URL")
    }
    expected_db = f"datapilot_test_p10a_{name}"
    url = make_url(values["DATAPILOT_READER_DATABASE_URL"])
    assert re.fullmatch(rf"datapilot-p10a-tenant-20261109-r[1-9][0-9]?-{name}", url.host or "")
    assert raw["database"] == url.database == expected_db
    tenant_id = raw["tenant_id"]
    if name == "capacity":
        assert tenant_id is None
    else:
        assert str(UUID(tenant_id)) == tenant_id
    settings = validate_environment(
        values | {"DATAPILOT_RUN_DB_TESTS": "1", "DATAPILOT_TEST_ISOLATED": "1"}
    )
    return Cell(name, tenant_id, values, settings)


def rehearsal_profiles(phase):
    opt_in = f"DATAPILOT_RUN_{phase}_TESTS"
    enabled = os.environ.get(opt_in, "0")
    if enabled == "0":
        pytest.skip(f"{phase} rehearsal requires {opt_in}=1")
    if enabled != "1":
        pytest.fail(f"{opt_in} must be 0 or 1", pytrace=False)
    if (
        os.environ.get("DATAPILOT_RUN_DB_TESTS") != "1"
        or os.environ.get("DATAPILOT_TEST_ISOLATED") != "1"
        or os.environ.get("DATAPILOT_RUN_LIVE_TESTS", "0") != "0"
    ):
        pytest.fail(f"{phase} requires isolated PostgreSQL and disabled Live tests", pytrace=False)
    profile_key = f"DATAPILOT_{phase}_CELLS"
    raw = os.environ.get(profile_key)
    if not raw:
        pytest.fail(f"{phase} rehearsal requires {profile_key}", pytrace=False)
    try:
        return json.loads(raw)
    except ValueError:
        pytest.fail(f"{phase} rehearsal has an invalid synthetic cell profile", pytrace=False)


@pytest.fixture(scope="module")
def p10a_cells():
    profiles = rehearsal_profiles("P10A")
    try:
        assert profiles.keys() == {"alpha", "beta", "capacity"}
        cells = {name: load_cell(name, raw) for name, raw in profiles.items()}
        assert cells["alpha"].tenant_id != cells["beta"].tenant_id
        credentials = [
            make_url(cell.url(role)).password for cell in cells.values() for role in ROLES
        ]
        assert len(set(credentials)) == len(credentials)
    except (AssertionError, AttributeError, ArgumentError, KeyError, TypeError, ValueError):
        pytest.fail("P10A rehearsal has an invalid synthetic cell profile", pytrace=False)
    return cells
