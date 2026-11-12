from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from openai import AuthenticationError
from sqlalchemy.engine import URL
from test_model_routing import routing_input

from datapilot.config import Settings
from datapilot.contracts import AgentFailure
from datapilot.llm.provider import ProviderAdapter
from datapilot.operations.deployment import (
    check_port_exposure,
    checked_tls_options,
    probe_pg_transport,
)
from datapilot.web import app as web
from datapilot.web.config import HostPolicy
from datapilot.web.request_limit import RequestLimiter, RequestRatePolicy
from datapilot.web.tenant_access import ROLES, TenantPolicy


@pytest.mark.parametrize(
    "spec",
    [
        {"ports": [{"target": 5432, "published": "5432", "host_ip": "0.0.0.0"}]},
        {"ports": [{"target": 5432, "published": "5432"}]},
        {"ports": [{"target": 5432, "published": "5432", "host_ip": "::"}]},
        {"network_mode": "host"},
        {"privileged": True},
        {"cap_add": ["SYS_ADMIN"]},
        {"volumes": [{"source": "/var/run/docker.sock", "target": "/socket"}]},
    ],
)
def test_private_pg_publication_and_host_capabilities_are_rejected(spec):
    with pytest.raises(ValueError):
        check_port_exposure({"services": {"postgres": spec}})


def test_normalized_loopback_and_reviewed_edge_deployments():
    loopback = {"ports": [{"target": 5432, "published": "55432", "host_ip": "127.0.0.1"}]}
    assert check_port_exposure({"services": {"pg": loopback}})["published_ports"] == 1
    edge = {"ports": [{"target": 443, "published": "443"}]}
    assert check_port_exposure({"services": {"edge": edge, "pg": {}}}, edge="edge") == {
        "services": 2,
        "published_ports": 1,
        "edge_443_publication": True,
    }
    with pytest.raises(ValueError):
        check_port_exposure({"services": {"edge": edge, "pg": loopback}}, edge="edge")


def test_tenant_cell_tls_rejects_connection_overrides_and_mixed_transport(tmp_path):
    query = {"sslmode": "verify-full", "sslrootcert": str(tmp_path / "synthetic-ca.pem")}
    urls = {
        role: URL.create(
            "postgresql+psycopg",
            username=f"datapilot_{role}",
            password=f"test-{role}-only",
            host="cell",
            database="synthetic",
            query=query,
        )
        for role in ROLES
    }

    def cell(mapping):
        return TenantPolicy(
            tenant_id=uuid4(),
            issuer="synthetic",
            audience="loopback",
            token_key="synthetic-signing-key-only-for-tests",
            urls={k: v.render_as_string(hide_password=False) for k, v in mapping.items()},
        )

    policy = cell(urls)
    assert (
        policy.settings(Settings(llm_mode="fake", _env_file=None)).reader_database_url
        == policy.urls["reader"]
    )
    for invalid in (
        urls["reader"].set(query={}),
        urls["reader"].update_query_dict({"sslmode": "require"}),
        urls["reader"].update_query_dict({"hostaddr": "127.0.0.1"}),
        urls["reader"].update_query_dict({"sslrootcert": "relative.pem"}),
        urls["reader"].update_query_dict({"ssl_min_protocol_version": "TLSv1.1"}),
    ):
        with pytest.raises(ValueError):
            cell(urls | {"reader": invalid})
    assert checked_tls_options(urls["reader"]) == query
    with pytest.raises(ValueError, match="unprivileged"):
        probe_pg_transport(
            urls["reader"].set(username="postgres").render_as_string(hide_password=False)
        )


def rate_policy(**overrides):
    return RequestRatePolicy(
        **{
            "window_seconds": 60,
            "ingress_per_window": 6,
            "bootstrap_per_window": 1,
            "subject_per_window": 2,
            "max_subjects": 2,
            **overrides,
        }
    )


def test_rate_limiter_keeps_active_subjects_bounded_until_next_window():
    now = [0]
    limiter = RequestLimiter(rate_policy(ingress_per_window=2), clock=lambda: now[0])
    assert limiter.allow_ingress(bootstrap=True)
    assert not limiter.allow_ingress(bootstrap=True)
    assert limiter.allow_ingress(bootstrap=False)
    assert not limiter.allow_ingress(bootstrap=False)
    assert all(limiter.allow_subject(subject) for subject in ("a", "b", "a"))
    assert not limiter.allow_subject("a") and not limiter.allow_subject("c")
    now[0] = 60
    assert limiter.allow_subject("c") and limiter.allow_ingress(bootstrap=True)


class HostStore:
    quota = None

    def __init__(self, _url, policy):
        self.policy = policy
        self.bootstraps = 0

    def authenticate(self, cookie, _csrf, *, with_principal):
        assert with_principal
        if cookie not in {"session-a", "session-b"}:
            raise AgentFailure("WEB_FORBIDDEN", "Synthetic login required")
        return "session-hash", None

    def session(self, authority):
        assert authority is None
        self.bootstraps += 1
        return "session-a", "csrf"

    def close(self):
        pass


class HostService:
    def __init__(self, settings, store):
        self.settings, self.store = settings, store
        self.admission = SimpleNamespace(validate=lambda: None)

    def bind_host_settings(self):
        pass


def host_client(monkeypatch, tmp_path, *, rate=None):
    monkeypatch.setattr(web, "WebStore", HostStore)
    monkeypatch.setattr(web, "ProductService", HostService)
    monkeypatch.setattr(web, "management_url", lambda _: "synthetic")
    policy = HostPolicy(
        data_dir=tmp_path,
        secret="synthetic-host-secret",
        api_host="testserver",
        ui_origin="http://localhost:8501",
        request_rate=rate,
    )
    settings = Settings(llm_mode="fake", _env_file=None)
    return TestClient(web.create_app(policy=policy, settings=settings, dispatch=False))


def test_actual_api_guard_ignores_forwarded_identity_and_cookie_refresh(monkeypatch, tmp_path):
    with host_client(monkeypatch, tmp_path, rate=rate_policy()) as client:
        headers = {
            "Origin": "http://localhost:8501",
            "X-DataPilot-Host-Key": "synthetic-host-secret",
        }
        assert client.post("/api/v1/session", headers=headers).status_code == 200
        assert client.post("/api/v1/session", headers=headers).status_code == 429
        assert client.app.state.store.bootstraps == 1
        assert client.get("/api/v1/openapi.json").status_code == 200
        client.cookies.set("datapilot_session", "session-b")
        assert (
            client.get("/api/v1/openapi.json", headers={"X-Forwarded-For": "192.0.2.6"}).status_code
            == 200
        )
        limited = client.get(
            "/api/v1/openapi.json",
            headers={"X-Forwarded-For": "192.0.2.7", "X-DataPilot-Owner": "another"},
        )
        assert limited.status_code == 429
        assert limited.json()["error"]["code"] == "WEB_RATE_LIMIT"


def test_actual_api_receive_limit_blocks_chunked_body_before_session(monkeypatch, tmp_path):
    with host_client(monkeypatch, tmp_path) as client:
        reply = client.post(
            "/api/v1/session",
            content=iter([b"x" * (256 * 1024), b"y" * (256 * 1024)]),
            headers={
                "Origin": "http://localhost:8501",
                "X-DataPilot-Host-Key": "synthetic-host-secret",
            },
        )
        assert reply.status_code == 413
        assert reply.json()["error"]["code"] == "WEB_BODY_LIMIT"
        assert client.app.state.store.bootstraps == 0


@pytest.mark.asyncio
async def test_model_key_rollover_against_http_mock_preserves_route_and_revokes_old_key():
    previous = routing_input()
    rotated = routing_input()
    rotated["profiles"][0]["api_key"] = "synthetic-replacement-key"
    before, after = (
        Settings(_env_file=None, llm_mode="live", model_routing=config)
        for config in (previous, rotated)
    )
    assert before.execution_policy() == after.execution_policy()
    assert "synthetic-replacement-key" not in repr(after)

    def provider(request):
        if request.headers["Authorization"] != "Bearer synthetic-replacement-key":
            return httpx.Response(401, json={"error": {"message": "Mock key revoked"}})
        return httpx.Response(
            200,
            json={
                "id": "synthetic-rollover",
                "object": "chat.completion",
                "model": "deepseek-fixture",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": "accepted"}}],
            },
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        for settings, valid in ((before, False), (after, True)):
            chat = ProviderAdapter(settings, client).chat(settings.model_routing.profiles[0], 1200)
            if valid:
                assert (await chat.ainvoke("synthetic control")).content == "accepted"
            else:
                with pytest.raises(AuthenticationError):
                    await chat.ainvoke("synthetic control")
