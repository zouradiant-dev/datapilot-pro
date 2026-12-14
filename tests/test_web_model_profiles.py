"""Host model profiles use synthetic credentials and never contact a Live model."""

import json
import os
import subprocess
import sys
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from pydantic import SecretStr, ValidationError
from test_web_postgres import import_sample

from datapilot.config import Settings
from datapilot.contracts import AgentFailure
from datapilot.persistence.session import run_async
from datapilot.web.app import create_app
from datapilot.web.config import HostPolicy
from datapilot.web.contracts import ModelProfileSelect
from datapilot.web.profiles import ModelProfileCatalog
from datapilot.web.worker import execute_one

KEY_NAME = "DATAPILOT_PROFILE_TEST_CREDENTIAL"
TEST_KEY = "synthetic-profile-fixture-value"
LIVE = {
    "id": "local-live",
    "label": "本地 Live 测试",
    "llm_mode": "live",
    "model_provider": "deepseek",
    "model": "profile-model-fixture",
    "base_url": "http://127.0.0.1:1/private-fixture-path/v1",
    "api_key_env": KEY_NAME,
}


@pytest.fixture
def host_file(tmp_path, monkeypatch):
    monkeypatch.delenv("DATAPILOT_WEB_PROFILES_FILE", raising=False)
    monkeypatch.delenv(KEY_NAME, raising=False)
    return tmp_path / "host.json"


def profile_file(host_file, *profiles):
    path = host_file.with_name("model_profiles.json")
    path.write_text(json.dumps({"profiles": profiles}), encoding="utf-8")
    return path


def fake_settings(**updates):
    return Settings(
        _env_file=None,
        **({"llm_mode": "fake", "model": "", "api_key": None} | updates),
    )


def test_catalog_projects_host_metadata_and_preserves_database_scope(host_file, monkeypatch):
    monkeypatch.setenv(KEY_NAME, TEST_KEY)
    path = profile_file(host_file, LIVE)
    base = fake_settings(
        model="env-default-fixture",
        base_url="https://env.invalid/v1",
        api_key=SecretStr("synthetic-env-key-value"),
        reader_database_url=SecretStr("postgresql+psycopg://datapilot_reader@localhost/database"),
        max_model_calls=3,
        max_total_tokens=900,
        max_steps=9,
        model_timeout_seconds=5,
    )
    catalog = ModelProfileCatalog.load(host_file, base)
    view = catalog.view("fake")
    assert view.active_profile_id == "fake"
    assert [p.id for p in view.profiles] == ["fake", "env-live", "local-live"]
    assert all(p.configured for p in view.profiles)
    assert view.profiles[0].endpoint_host == ""
    assert view.profiles[2].endpoint_host == "127.0.0.1:1"
    serialized = view.model_dump_json()
    for value in (
        str(path),
        "api_key",
        KEY_NAME,
        TEST_KEY,
        "synthetic-env-key-value",
        "private-fixture-path",
    ):
        assert value not in serialized
    live = catalog.settings_for("local-live")
    changed = {"llm_mode", "model_provider", "model", "base_url", "api_key"}
    assert live.model_dump(exclude=changed) == base.model_dump(exclude=changed)
    assert live.model_provider == "deepseek"
    assert live.api_key == SecretStr(TEST_KEY)
    assert catalog.settings_for("fake") == base


def test_env_file_fallback_and_explicit_blank_environment(host_file, monkeypatch):
    monkeypatch.chdir(host_file.parent)
    (host_file.parent / ".env").write_text(f"{KEY_NAME}={TEST_KEY}\n", encoding="utf-8")
    catalog_path = profile_file(host_file, LIVE).rename(host_file.with_name("custom.json"))
    monkeypatch.setenv("DATAPILOT_WEB_PROFILES_FILE", str(catalog_path))
    base = fake_settings(model="env-profile-no-key", base_url="https://env.invalid")
    assert ModelProfileCatalog.load(host_file, base).settings_for(
        "local-live"
    ).api_key == SecretStr(TEST_KEY)
    monkeypatch.setenv(KEY_NAME, "   ")
    catalog = ModelProfileCatalog.load(host_file, base)
    assert not catalog.configured("local-live") and not catalog.configured("env-live")
    with pytest.raises(ValueError, match="unavailable"):
        catalog.settings_for("local-live")
    monkeypatch.setenv("DATAPILOT_WEB_PROFILES_FILE", str(host_file))
    with pytest.raises(ValueError, match="absent"):
        ModelProfileCatalog.load(host_file, base)


@pytest.mark.parametrize(
    "update",
    [
        {"id": "fake"},
        {"id": "env-live"},
        {"id": "bad/id"},
        {"model": " "},
        {"api_key": "do-not-echo"},
        {"api_key_env": "lowercase"},
        {"model_provider": "other"},
        {"base_url": "http://models.invalid/v1"},
        {"base_url": "http://127.0.0.1.attacker.invalid:80/v1"},
        {"base_url": "https://user:password@models.invalid/v1"},
        {"base_url": "https://models.invalid/v1?key=private-query"},
        {"base_url": "https://models.invalid/v1#private-fragment"},
        {"base_url": "http://127.0.0.1:80\\@models.invalid"},
    ],
)
def test_invalid_local_profile_fails_closed(host_file, update):
    path = profile_file(host_file, {**LIVE, **update})
    with pytest.raises(ValueError) as caught:
        ModelProfileCatalog.load(host_file, fake_settings())
    for private in (str(path), "do-not-echo", "user:password"):
        assert private not in str(caught.value)


def test_duplicate_ids_json_keys_file_quota_and_links(host_file):
    path = profile_file(host_file, LIVE, LIVE)
    with pytest.raises(ValueError, match="Duplicate"):
        ModelProfileCatalog.load(host_file, fake_settings())
    for raw in (b'{"profiles": [], "profiles": []}', b" " * (32 * 1024 + 1)):
        path.write_bytes(raw)
        with pytest.raises(ValueError, match="Invalid local"):
            ModelProfileCatalog.load(host_file, fake_settings())

    target = path.rename(host_file.with_name("target.json"))
    target.write_text('{"profiles": []}', encoding="utf-8")
    try:
        path.symlink_to(target)
    except OSError:
        pytest.skip("Creating a symlink requires privileges on this host")
    with pytest.raises(ValueError, match="Invalid local"):
        ModelProfileCatalog.load(host_file, fake_settings())


@pytest.mark.parametrize(
    "body",
    [
        {"profile_id": "./bad", "confirmed": True},
        {"profile_id": "fake", "confirmed": "true"},
        {"profile_id": "fake", "confirmed": True, "api_key": "fixture"},
        {"profile_id": "fake", "confirmed": True, "base_url": "https://fixture.invalid"},
        {"profile_id": "fake", "confirmed": True, "model": "fixture"},
    ],
)
def test_profile_selection_dto_rejects_extra_or_invalid_fields(body):
    with pytest.raises(ValidationError):
        ModelProfileSelect.model_validate(body)


@pytest.fixture
def models_api(pg_settings, host_file, monkeypatch):
    monkeypatch.setenv(KEY_NAME, TEST_KEY)
    profile_file(
        host_file,
        LIVE,
        {**LIVE, "id": "no-key", "api_key_env": None},
        {"id": "second-fake", "label": "第二演示配置", "llm_mode": "fake", "model": ""},
    )
    policy = HostPolicy(
        secret="synthetic-profile-host-secret",
        api_host="testserver",
        ui_origin="http://localhost:8501",
        data_dir=host_file.parent,
        owner="web-profile-test-" + uuid4().hex[:10],
    )
    host_file.write_text(policy.model_dump_json(), encoding="utf-8")
    app = create_app(policy=policy, policy_file=host_file, settings=pg_settings, dispatch=False)
    with TestClient(app) as client:
        client.headers["Origin"] = policy.ui_origin
        response = client.post(
            "/api/v1/session", headers={"X-DataPilot-Host-Key": policy.secret.get_secret_value()}
        )
        assert response.status_code == 200, response.text
        client.headers["X-CSRF-Token"] = response.json()["csrf_token"]
        yield client, app, pg_settings


def apply(client, profile_id, confirmed=False, key=None):
    return client.post(
        "/api/v1/models/select",
        json={"profile_id": profile_id, "confirmed": confirmed},
        headers={"Idempotency-Key": key or uuid4().hex},
    )


def create_task(client, body):
    response = client.post("/api/v1/tasks", json=body, headers={"Idempotency-Key": uuid4().hex})
    assert response.status_code == 200, response.text
    return response.json()["run_id"]


@pytest.mark.integration
def test_profile_api_selection_guard_policy_and_restart(models_api, host_file, monkeypatch):
    client, app, settings = models_api
    store = app.state.store
    path = "/api/v1/models"
    assert TestClient(app).get(path).status_code == 403
    original = client.get(path)
    assert original.status_code == 200 and original.json()["active_profile_id"] == "fake"
    body = {"profile_id": "local-live", "confirmed": True}
    assert client.post(path + "/select", json=body).status_code == 422
    assert (
        client.post(
            path + "/select",
            json={**body, "base_url": LIVE["base_url"]},
            headers={"Idempotency-Key": uuid4().hex},
        ).status_code
        == 422
    )
    assert (
        client.post(
            path + "/select",
            json=body,
            headers={"Idempotency-Key": uuid4().hex, "X-CSRF-Token": "invalid"},
        ).status_code
        == 403
    )
    assert apply(client, "local-live", key="invalid!").status_code == 422
    assert (
        apply(client, "local-live", key="host_model_profile").json()["error"]["code"]
        == "WEB_IDEMPOTENCY"
    )
    assert apply(client, "unknown").json()["error"]["code"] == "WEB_MODEL_PROFILE"
    assert apply(client, "no-key", True).json()["error"]["code"] == "WEB_MODEL_PROFILE_UNCONFIGURED"
    result = apply(client, "local-live")
    assert (
        result.status_code == 422 and result.json()["error"]["code"] == "WEB_CONFIRMATION_REQUIRED"
    )

    key = uuid4().hex
    result = apply(client, "local-live", True, key)
    assert result.status_code == 200 and result.json()["active_profile_id"] == "local-live"
    assert all(
        private not in result.text
        for private in (TEST_KEY, KEY_NAME, "private-fixture-path", str(host_file))
    )
    assert store.active_profile_id() == "local-live"
    store.check_host_settings(app.state.service.settings)
    with pytest.raises(AgentFailure, match="Current host policy differs"):
        store.check_host_settings(settings)
    assert client.get("/api/v1/health").json()["mode"] == "live"

    monkeypatch.setenv("DATAPILOT_LLM_MODE", "fake")
    restarted = create_app(policy=store.policy, policy_file=host_file, dispatch=False)
    with TestClient(restarted):
        assert restarted.state.service.active_profile_id == "local-live"
        assert restarted.state.service.settings.llm_mode == "live"

    assert apply(client, "fake", key=key).status_code == 409
    assert apply(client, "fake").status_code == 200
    assert apply(client, "local-live", True, key).json()["active_profile_id"] == "fake"
    assert client.get("/api/v1/health").json()["mode"] == "fake"


@pytest.mark.integration
def test_switch_blocks_execution_but_preserves_registered_historical_reads(models_api, host_file):
    client, app, settings = models_api
    store = app.state.store
    body = import_sample(client)
    review_id = create_task(client, body)
    blocked = apply(client, "local-live", True)
    assert blocked.status_code == 409 and blocked.json()["error"]["code"] == "WEB_BUSY"
    assert run_async(execute_one(settings, store, review_id))
    completed_id = create_task(client, {**body, "require_review": False})
    assert run_async(execute_one(settings, store, completed_id))
    completed = f"/api/v1/tasks/{completed_id}"
    report = client.get(completed + "/report").json()
    evidence_id = report["facts"][0]["evidence_id"]

    unregistered = create_task(client, body)
    original = store.run(unregistered)
    store.mark(unregistered, original["command_seq"], "blocked")
    assert apply(client, "second-fake").status_code == 200
    # An already prepared payload cannot enter the outbox after the owner lock
    # publishes a new profile, even when the two Fake settings hashes match.
    payload = original["payload"]
    with pytest.raises(AgentFailure) as stale:
        store.command(uuid4().hex, "create", payload, payload=payload)
    assert stale.value.error.code == "RECOVERY_VERSION"
    assert client.get(completed + "/report").json() == report
    assert apply(client, "local-live", True).status_code == 200
    assert client.get(completed).json()["status"] == "completed"
    assert client.get(completed + "/report").json() == report
    assert client.get(completed + f"/evidence/{evidence_id}").status_code == 200
    assert client.get(completed + "/trace").json()["usage_source"] == "mock"
    pending = client.get(f"/api/v1/tasks/{unregistered}")
    assert pending.status_code == 403 and pending.json()["error"]["code"] == "RECOVERY_VERSION"
    review = f"/api/v1/tasks/{review_id}"
    assert client.get(review).json()["status"] == "awaiting_review"
    assert (
        client.post(
            review + "/approve", json={"confirmed": True}, headers={"Idempotency-Key": uuid4().hex}
        ).json()["error"]["code"]
        == "RECOVERY_VERSION"
    )
    assert (
        client.post(
            review + "/cancel", json={}, headers={"Idempotency-Key": uuid4().hex}
        ).status_code
        == 200
    )
    assert run_async(execute_one(app.state.service.settings, store, review_id))
    assert client.get(review).json()["status"] == "cancelled"

    started = create_task(client, body)
    worker = subprocess.run(
        [sys.executable, "-m", "datapilot.web.worker", started, "--host-file", str(host_file)],
        env={**os.environ, "DATAPILOT_LLM_MODE": "fake"},
        capture_output=True,
        timeout=90,
    )
    assert worker.returncode == 0
    view = client.get(f"/api/v1/tasks/{started}").json()
    assert view["status"] == "awaiting_review" and view["usage"]["calls"] == 0

    app.state.service.settings = app.state.service.settings.model_copy(
        update={"max_model_calls": 1}
    )
    assert client.get(completed).json()["error"]["code"] == "RECOVERY_VERSION"
