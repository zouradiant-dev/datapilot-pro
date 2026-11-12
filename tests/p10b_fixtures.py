"""Explicit synthetic cells for the P10B native rehearsal."""

import re
from uuid import UUID

import pytest
from p10a_fixtures import Cell, rehearsal_profiles
from pydantic import SecretStr
from reporting_fixtures import ROLES, validate_environment
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

TEST_PREFIX = "datapilot-p10b-rehearsal-20261110"
TEST_CELLS = {
    "source": str(UUID(int=0xB101)),
    "target": str(UUID(int=0xB101)),
    "foreign": str(UUID(int=0xB102)),
}
TLS_ROOT = "/run/p10b-trust/ca.pem"


@pytest.fixture(scope="module")
def p10b_cells():
    profiles = rehearsal_profiles("P10B")
    try:
        return load_cells(profiles)
    except (AssertionError, AttributeError, ArgumentError, KeyError, TypeError, ValueError):
        pytest.fail("P10B rehearsal has an invalid synthetic cell profile", pytrace=False)


def load_cells(values):
    assert values.keys() == TEST_CELLS.keys()
    cells = {}
    credentials = set()
    for name, tenant_id in TEST_CELLS.items():
        spec = values[name]
        assert spec["tenant_id"] == tenant_id
        urls = {
            role: make_url(spec["env"][f"DATAPILOT_{role.upper()}_DATABASE_URL"]) for role in ROLES
        }
        database = "datapilot_test_p10b_" + ("foreign" if name == "foreign" else "cell")
        assert all(
            re.fullmatch(rf"{TEST_PREFIX}-r[1-9]-{name}", url.host or "")
            and url.database == database
            and url.password
            and url.password not in credentials
            for url in urls.values()
        )
        credentials.update(url.password for url in urls.values())
        settings = validate_environment(
            spec["env"] | {"DATAPILOT_RUN_DB_TESTS": "1", "DATAPILOT_TEST_ISOLATED": "1"}
        )
        protected = {
            f"DATAPILOT_{role.upper()}_DATABASE_URL": with_tls(url) for role, url in urls.items()
        }
        settings = settings.model_copy(
            update={
                f"{role}_database_url": SecretStr(
                    protected[f"DATAPILOT_{role.upper()}_DATABASE_URL"]
                )
                for role in ("reader", "upload_reader", "runtime", "rag_reader")
            }
        )
        cells[name] = Cell(name, tenant_id, spec["env"] | protected, settings)
    assert len(credentials) == len(TEST_CELLS) * len(ROLES)
    return cells


def with_tls(url):
    return url.set(query={"sslmode": "verify-full", "sslrootcert": TLS_ROOT}).render_as_string(
        hide_password=False
    )
