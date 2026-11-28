"""HTTP Mock verifies generic Web approvals before any model or health request."""

import json
from copy import deepcopy
from decimal import Decimal
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage, HumanMessage, ToolMessage
from pydantic import SecretStr
from test_model_routing import routing_input
from test_web_postgres import import_sample, post

from datapilot.config import Settings
from datapilot.contracts import AgentFailure
from datapilot.llm import provider
from datapilot.llm.egress import ModelEgress, ModelEgressReview, destination_sha256, scope_sha256
from datapilot.llm.routing import RouteRequest
from datapilot.orchestration import model
from datapilot.orchestration.budget import BudgetLedger
from datapilot.orchestration.contracts import BudgetLimits
from datapilot.orchestration.runtime import Cancellation
from datapilot.persistence.session import run_async
from datapilot.web.app import create_app
from datapilot.web.config import HostPolicy
from datapilot.web.contracts import CreateTask
from datapilot.web.service import ProductService
from datapilot.web.store import WebStore
from datapilot.web.worker import execute_one

ENDPOINT = "https://reviewed-provider.example/v1"
MODEL = "deepseek-fixture"


def payload():
    return {
        "question": "Question with CUSTOMER-MARKER",
        "report_scope": {
            "datasets": {"bindings": [{"dataset_id": "billing", "version": 2}]},
            "document_goal": {"question": "Reviewed document question"},
        },
        "rag_scope": {
            "corpora": [
                {"corpus_id": "policy", "index_version": "b" * 64, "document_ids": ["c" * 64]}
            ]
        },
        "sources": {"billing": "a" * 64},
    }


def runtime(tmp_path, candidate, *, reviewed=True, endpoint=ENDPOINT):
    settings = Settings(
        _env_file=None,
        llm_mode="live",
        model_provider="deepseek",
        model=MODEL,
        base_url=endpoint,
        api_key="test-key",
    )
    review = {
        "scope_sha256": scope_sha256(payload()),
        "destination_sha256s": [destination_sha256("deepseek", MODEL, ENDPOINT)],
    }
    policy = HostPolicy(
        secret="local-host", data_dir=tmp_path, model_egress_reviews=[review] if reviewed else []
    )
    product = SimpleNamespace(
        settings=settings, policy=policy, admission=SimpleNamespace(enabled=False)
    )
    return ProductService.run_settings(product, candidate), settings, policy


@pytest.fixture
def http_capture(monkeypatch):
    captured = []
    original = httpx.AsyncClient

    def respond(request):
        raw = json.loads(request.content)
        captured.append((request.url, raw))
        content = "OK"
        prompt = raw["messages"][0]["content"]
        if prompt.startswith("REPORT_PLAN_JSON"):
            goals = json.loads(prompt.split("HOST_APPROVED_GOALS: ", 1)[1])
            content = json.dumps(
                {
                    "tasks": [
                        *goals,
                        {
                            "task_id": "report",
                            "worker": "report",
                            "instruction": "Publish verified results",
                            "dependencies": [goal["task_id"] for goal in goals],
                        },
                    ]
                }
            )
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-fixture",
                "object": "chat.completion",
                "created": 1,
                "model": raw["model"],
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": content},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 3, "completion_tokens": 1, "total_tokens": 4},
            },
        )

    class MockClient(original):
        def __init__(self, *args, **kwargs):
            assert kwargs.get("follow_redirects") is False
            assert kwargs.get("trust_env") is False
            super().__init__(*args, **kwargs, transport=httpx.MockTransport(respond))

    monkeypatch.setattr(provider.httpx, "AsyncClient", MockClient)
    return captured


def new_gateway(transport, settings):
    return model.Gateway(transport, settings, BudgetLedger(BudgetLimits()), Cancellation())


@pytest.mark.parametrize("changed", [None, "no_review", "question", "source", "corpus", "endpoint"])
async def test_web_egress_matches_full_review_before_issuing(tmp_path, http_capture, changed):
    candidate = deepcopy(payload())
    if changed == "question":
        candidate["question"] += " Extra customer details."
    if changed == "source":
        candidate["sources"]["billing"] = "d" * 64
    if changed == "corpus":
        candidate["rag_scope"]["corpora"][0]["document_ids"].append("d" * 64)
    cfg, _, _ = runtime(
        tmp_path,
        candidate,
        reviewed=changed != "no_review",
        endpoint="https://unexpected.example/v1" if changed == "endpoint" else ENDPOINT,
    )
    messages = [
        HumanMessage(content=candidate["question"]),
        AIMessage(content="", tool_calls=[{"name": "read", "args": {}, "id": "tool-1"}]),
        ToolMessage(content="Private row marker TOOL-MARKER", tool_call_id="tool-1"),
    ]
    async with provider.provider_http_client(cfg) as client:
        gateway = new_gateway(model.live_transport(cfg, http_async_client=client), cfg)
        available = gateway.ledger.remaining("root")
        if changed:
            with pytest.raises(AgentFailure) as error:
                await gateway.invoke(messages, [], "root")
            assert error.value.error.code == "MODEL_EGRESS_DENIED"
            assert "CUSTOMER-MARKER" not in str(error.value)
            assert gateway.ledger.remaining("root") == available
            assert http_capture == []
        else:
            assert (await gateway.invoke(messages, [], "root")).content == "OK"
            assert len(http_capture) == 1
            target, body = http_capture[0]
            assert target == httpx.URL(ENDPOINT + "/chat/completions")
            assert "CUSTOMER-MARKER" in body["messages"][0]["content"]
            assert body["messages"][-1]["content"] == "Private row marker TOOL-MARKER"


async def test_legacy_loopback_client_checks_actual_target_and_model_before_io(
    tmp_path, http_capture
):
    cfg, _, _ = runtime(tmp_path, payload(), reviewed=False, endpoint="http://127.0.0.1:18001/v1")
    async with provider.provider_http_client(cfg) as client:
        for endpoint, model_name in ((ENDPOINT, MODEL), (cfg.base_url, "changed-model")):
            with pytest.raises(AgentFailure) as error:
                await client.post(endpoint + "/chat/completions", json={"model": model_name})
            assert error.value.error.code == "MODEL_EGRESS_DENIED"
        assert http_capture == []
        gateway = new_gateway(model.live_transport(cfg, http_async_client=client), cfg)
        assert (await gateway.invoke([HumanMessage(content="local")], [], "root")).content == "OK"
    assert len(http_capture) == 1


async def test_committed_replay_does_not_reissue_an_unreviewed_external_request(
    tmp_path, http_capture
):
    cfg, _, _ = runtime(tmp_path, payload(), reviewed=False)
    async with provider.provider_http_client(cfg) as client:
        gateway = new_gateway(model.live_transport(cfg, http_async_client=client), cfg)
        gateway.durability = SimpleNamespace(
            model_identity=lambda *_: ("logical", "digest"),
            cached_model=lambda *_: AIMessage(content="committed"),
        )
        replayed = await gateway.invoke([HumanMessage(content="old question")], [], "root")
    assert replayed.content == "committed"
    assert http_capture == []


def test_review_changes_host_and_runtime_policy_without_changing_default_fingerprint(tmp_path):
    allowed, settings, approved_policy = runtime(tmp_path, payload())
    denied, _, default_policy = runtime(tmp_path, payload(), reviewed=False)
    assert settings.execution_policy() == denied.execution_policy()
    assert allowed.execution_policy()["model_egress"]["review"]["scope_sha256"] == scope_sha256(
        payload()
    )
    unreviewed = SimpleNamespace(policy=default_policy)
    reviewed_host = SimpleNamespace(policy=approved_policy)
    assert WebStore.host_settings_hash(unreviewed, settings) != WebStore.host_settings_hash(
        reviewed_host, settings
    )
    assert "model_egress_reviews" not in CreateTask.model_json_schema()["properties"]


async def test_routed_external_candidate_never_reaches_health_or_provider(
    http_capture, monkeypatch
):
    routing = routing_input(compatible=ENDPOINT)
    routing["failover"] = {"account_scope": "fixture-account"}
    cfg = Settings(
        _env_file=None, llm_mode="live", model_routing=routing, model_egress=ModelEgress()
    )
    checked_profiles = []
    persisted_routes = []

    class HealthDouble:
        def __init__(self, *_):
            pass

        def claim(self, profile, *_):
            checked_profiles.append(profile.profile_id)
            return SimpleNamespace(probe=False), None

        def finish(self, *_):
            pass

    class JournalDouble:
        backend = SimpleNamespace(run_id="run", hit=lambda _: None)

        def model_identity(self, *_):
            return "logical", "digest"

        def cached_model(self, *_):
            return None

        def begin_model(self, *_, route, **__):
            persisted_routes.append(route)
            return "call", "ticket", None

        def finish_model(self, *_):
            pass

    monkeypatch.setattr(model, "ProviderHealth", HealthDouble)
    async with provider.provider_adapters(cfg) as adapters:
        gateway = new_gateway(adapters, cfg)
        gateway.durability = JournalDouble()
        response = await gateway.invoke([HumanMessage(content="source")], [], "root")
    assert response.content == "OK"
    assert checked_profiles == ["deepseek-local"]
    assert [target.host for target, _ in http_capture] == ["127.0.0.1"]
    record = persisted_routes[0]
    assert record["request"]["egress_profile_ids"] == ["deepseek-local"]
    request = RouteRequest.model_validate(record["request"])
    assert cfg.model_routing.decision(request, "run", "logical")[1] == record


@pytest.mark.integration
def test_generic_web_model_egress_pg(pg_settings, tmp_path, http_capture):
    settings = pg_settings.model_copy(
        update={
            "llm_mode": "live",
            "model_provider": "deepseek",
            "model": MODEL,
            "base_url": ENDPOINT,
            "api_key": SecretStr("mock-key"),
        }
    )
    policy = HostPolicy(
        secret="mock-web-host-key",
        data_dir=tmp_path,
        api_host="testserver",
        ui_origin="http://localhost:8501",
        owner="egress-test-" + uuid4().hex[:12],
    )

    def authorize_browser(client):
        client.headers["Origin"] = policy.ui_origin
        login = client.post(
            "/api/v1/session", headers={"X-DataPilot-Host-Key": policy.secret.get_secret_value()}
        )
        assert login.status_code == 200, login.text
        client.headers["X-CSRF-Token"] = login.json()["csrf_token"]

    def execute_report(client, app, request):
        client.headers["Idempotency-Key"] = uuid4().hex
        run_id = post(client, "/api/v1/tasks", request)["run_id"]
        assert run_async(execute_one(settings, app.state.store, run_id))
        pending = client.get(f"/api/v1/tasks/{run_id}")
        assert pending.status_code == 200 and pending.json()["status"] == "awaiting_review"
        client.headers["Idempotency-Key"] = uuid4().hex
        post(client, f"/api/v1/tasks/{run_id}/approve", {"confirmed": True})
        assert run_async(execute_one(settings, app.state.store, run_id))
        outcome = client.get(f"/api/v1/tasks/{run_id}")
        assert outcome.status_code == 200, outcome.text
        return run_id, outcome.json()

    app = create_app(policy=policy, settings=settings, dispatch=False)
    with TestClient(app) as client:
        authorize_browser(client)
        request = import_sample(client)
        request["question"] += "（合成备注 CUSTOMER-MARKER）"
        denied_id, denied = execute_report(client, app, request)
        assert denied["error"]["code"] == "MODEL_EGRESS_DENIED", denied
        assert denied["status"] == "blocked" and denied["error"]["manual_action_required"]
        assert "本机模型" in denied["error"]["message"]
        assert http_capture == []
        trace = client.get(f"/api/v1/tasks/{denied_id}/trace")
        assert trace.status_code == 200 and trace.json()["calls"] == []
        denied_payload = app.state.store.run(denied_id)["payload"]

    review = ModelEgressReview(
        scope_sha256=scope_sha256(denied_payload),
        destination_sha256s=(destination_sha256("deepseek", MODEL, ENDPOINT),),
    )
    approved_policy = policy.model_copy(update={"model_egress_reviews": (review,)})
    app = create_app(policy=approved_policy, settings=settings, dispatch=False)
    with TestClient(app) as client:
        authorize_browser(client)
        approved_id, approved = execute_report(client, app, request)
        assert approved["status"] == "completed", approved
        assert len(http_capture) == 1 and http_capture[0][0].host == "reviewed-provider.example"
        assert "CUSTOMER-MARKER" in http_capture[0][1]["messages"][1]["content"]
        report = client.get(f"/api/v1/tasks/{approved_id}/report")
        assert report.status_code == 200, report.text
        assert Decimal(report.json()["facts"][0]["value"]["value"]) == Decimal(300)
        assert len(http_capture) == 1
