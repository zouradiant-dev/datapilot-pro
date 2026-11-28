from pathlib import Path

import httpx
import pytest
import streamlit as st
from streamlit.testing.v1 import AppTest

from datapilot.web import client, ui_chat
from datapilot.web.cli import streamlit_environment

ROOT = Path(__file__).resolve().parents[1]
ORIGIN = "http://127.0.0.1:8501"
TOKEN = "synthetic." + "c" * 64


def test_tenant_launcher_provides_connection_without_host_credentials():
    environment = {
        "PATH": "local",
        "DATAPILOT_WEB_HOST_FILE": "host-private.json",
        "DATAPILOT_WEB_API_URL": "https://outside.invalid",
        "DATAPILOT_P10A_TEST_TOKEN_KEY": "signer-private",
        "DATAPILOT_READER_DATABASE_URL": "database-private",
        "OPENAI_API_KEY": "provider-private",
        "LANGSMITH_TRACING": "true",
        "UNRELATED_TOKEN": "private",
        "UNRELATED_SECRET": "private",
    }
    assert streamlit_environment(environment, ORIGIN) == {
        "PATH": "local",
        client.TENANT_UI_ORIGIN: ORIGIN,
    }
    assert "DATAPILOT_WEB_HOST_FILE" in streamlit_environment(environment)
    with pytest.raises(ValueError):
        streamlit_environment(environment, "https://outside.invalid")


def test_tenant_client_exchanges_bearer_only_at_fixed_loopback(monkeypatch):
    monkeypatch.setenv(client.TENANT_UI_ORIGIN, ORIGIN)
    monkeypatch.setenv("DATAPILOT_WEB_API_URL", "https://outside.invalid")
    monkeypatch.setenv("DATAPILOT_WEB_HOST_FILE", "must-not-be-read.json")
    requests = []

    def route(request):
        requests.append(request.url.path)
        assert request.url.host == "127.0.0.1" and request.url.port == 8000
        assert request.headers["Origin"] == ORIGIN and "X-DataPilot-Host-Key" not in request.headers
        if request.url.path == "/api/v1/session":
            assert request.headers["Authorization"] == f"Bearer {TOKEN}"
            return httpx.Response(
                200,
                headers={"Set-Cookie": "datapilot_session=actor-cookie; Path=/api/v1"},
                json={"csrf_token": "own-csrf", "deployment": "isolated-tenant-pilot"},
            )
        assert "Authorization" not in request.headers
        assert request.headers["Cookie"] == "datapilot_session=actor-cookie"
        assert request.headers["X-CSRF-Token"] == "own-csrf"
        if request.url.path == "/api/v1/session/current":
            return httpx.Response(200, json={"subject": "bob", "role": "analyst"})
        assert request.url.path == "/api/v1/session/logout" and request.method == "POST"
        return httpx.Response(204)

    real_client = httpx.Client

    def fake_client(**options):
        assert options["trust_env"] is False and options["follow_redirects"] is False
        return real_client(transport=httpx.MockTransport(route), **options)

    monkeypatch.setattr(client.httpx, "Client", fake_client)
    with pytest.raises(client.ClientError):
        client.APIClient(tenant_bearer="bad\nheader")
    assert not requests
    api = client.APIClient(tenant_bearer=TOKEN)
    assert api.identity()["subject"] == "bob" and api.tenant_role == "analyst"
    api.logout()
    api.close()
    assert not api.http.cookies and "X-CSRF-Token" not in api.http.headers
    assert requests == ["/api/v1/session", "/api/v1/session/current", "/api/v1/session/logout"]


def test_browser_logins_scope_display_and_clear_stale_state(monkeypatch):
    monkeypatch.setenv(client.TENANT_UI_ORIGIN, ORIGIN)
    instances = []
    revoked = set()

    class API:
        def __init__(self, *, tenant_bearer):
            if tenant_bearer not in {"alice", "bob"}:
                raise client.ClientError({"code": "WEB_FORBIDDEN", "message": "凭据不可用"})
            self.identity_name = tenant_bearer
            self.tenant_role = {"alice": "analyst", "bob": "reviewer"}[tenant_bearer]
            self.closed = self.logged_out = False
            instances.append(self)

        def identity(self):
            if self.identity_name in revoked:
                raise client.ClientError({"code": "WEB_FORBIDDEN", "message": "会话已失效"})
            return {"subject": self.identity_name, "role": self.tenant_role}

        def get(self, path):
            if path == "/health":
                return {"mode": "fake"}
            if path == "/conversations":
                return {"conversations": []}
            if path.startswith("/datasets"):
                return {"datasets": []}
            assert path == "/tasks"
            return {"run_ids": []}

        def logout(self):
            self.logged_out = True

        def close(self):
            self.closed = True

    def render_current(api, _datasets, **_):
        st.text("当前报告范围 " + api.identity_name)

    monkeypatch.setattr(client, "APIClient", API)
    monkeypatch.setattr(ui_chat, "render_chat", render_current)
    left = AppTest.from_file(str(ROOT / "src/datapilot/web/ui.py")).run()
    right = AppTest.from_file(str(ROOT / "src/datapilot/web/ui.py")).run()

    def login(page, value):
        page.text_input[0].set_value(value)
        next(button for button in page.button if button.label == "登录").click().run()
        assert not page.exception

    assert not instances and not left.sidebar.text and not right.sidebar.text
    login(left, "invalid")
    assert left.error and not instances
    left.query_params["conversation"] = "old-link"
    login(left, "alice")
    login(right, "bob")
    assert left.session_state["api"] is not right.session_state["api"]
    assert "conversation" not in left.query_params
    assert "数据管理" not in left.sidebar.radio[0].options
    assert "数据管理" in right.sidebar.radio[0].options
    assert "干洗店问答" not in right.sidebar.radio[0].options
    assert [item.value for item in left.sidebar.text] == ["alice · 分析员"]
    assert [item.value for item in right.sidebar.text] == ["bob · 审阅员"]

    left.session_state["message_intent"] = {"old": "alice-private"}
    left.session_state["upload"] = {"old": "alice-private"}
    left.query_params["conversation"] = "alice-prior"
    revoked.add("alice")
    left.run()
    assert left.error and instances[0].closed and not left.exception
    assert all(key not in left.session_state for key in ("api", "message_intent", "upload"))
    assert "conversation" not in left.query_params and not left.sidebar.text
    assert not instances[1].closed

    next(button for button in right.sidebar.button if button.label == "退出登录").click().run()
    assert not right.exception and instances[1].logged_out and instances[1].closed
    assert "api" not in right.session_state and right.text_input[0].label == "试点登录凭据"


def test_analyst_report_view_has_no_approval_or_shared_media_download(monkeypatch):
    state = {"status": "awaiting_review"}

    class API:
        tenant_pilot = True
        tenant_role = "analyst"

        def get(self, path):
            if path.endswith("/review"):
                return {
                    "request": {"question": "已审核的问题", "metrics": []},
                    "definitions": [],
                    "model_mode": "fake",
                    "max_model_calls": 4,
                    "max_tokens": 8000,
                    "cost": "本机测试",
                    "document_scope": [],
                }
            if path.endswith("/report"):
                return {
                    "business_completion": {"status": "partial", "missing_evidence": {"x": ["y"]}},
                    "facts": [],
                    "citations": [],
                    "charts": [],
                    "missing_requirements": [],
                    "markdown": "报告可用",
                }
            return {
                "status": state["status"],
                "tasks": [],
                "report_available": state["status"] == "partial",
            }

    monkeypatch.setattr(client, "APIClient", API)
    app = AppTest.from_string(
        "from datapilot.web.client import APIClient\n"
        "from datapilot.web.ui_components import render_run\n"
        "render_run(APIClient(), 'scoped-test', prefix='scoped-test')\n"
    ).run()
    assert not app.exception and all(button.label != "批准执行" for button in app.button)
    assert any("租户审阅员" in item.value for item in app.caption)
    state["status"] = "partial"
    app.run()
    assert not app.exception and not app.get("download_button")
    assert any("具备访问权限的 API 会话导出" in item.value for item in app.caption)
