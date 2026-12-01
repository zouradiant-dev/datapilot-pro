"""Guard against drift between registered FastAPI /api/v1 routes and docs/api-v1-openapi.json."""

import json
from pathlib import Path
from types import SimpleNamespace

from datapilot.config import Settings
from datapilot.web import app as web
from datapilot.web.config import HostPolicy


class _StubStore:
    def __init__(self, url, policy):
        self.policy = policy
        self.quota = None
        self.settings_provider = None

    def close(self):
        pass


class _StubService:
    def __init__(self, settings, store):
        self.settings, self.store, self.policy = settings, store, store.policy
        self.admission = SimpleNamespace(validate=lambda: None)

    def bind_host_settings(self):
        pass


_HTTP_PHRASE_SYNONYMS = {
    "Request Entity Too Large": "Content Too Large",
    "Unprocessable Entity": "Unprocessable Content",
}


def _normalize_http_phrases(node):
    """Normalize Python 3.11 vs 3.13 RFC 9110 HTTPStatus phrase differences in OpenAPI."""
    if isinstance(node, dict):
        return {
            k: (
                _HTTP_PHRASE_SYNONYMS.get(v, v)
                if k == "description" and isinstance(v, str)
                else _normalize_http_phrases(v)
            )
            for k, v in node.items()
        }
    if isinstance(node, list):
        return [_normalize_http_phrases(item) for item in node]
    return node


def test_committed_openapi_snapshot_matches_registered_v1_routes(monkeypatch, tmp_path):
    monkeypatch.setattr(web, "WebStore", _StubStore)
    monkeypatch.setattr(web, "ProductService", _StubService)
    monkeypatch.setattr(web, "management_url", lambda _: "synthetic")
    policy = HostPolicy(
        data_dir=tmp_path,
        secret="synthetic-host-secret",
        api_host="127.0.0.1:8000",
        ui_origin="http://127.0.0.1:8501",
    )
    app = web.create_app(
        policy=policy,
        settings=Settings(llm_mode="fake", _env_file=None),
        dispatch=False,
    )
    snapshot_path = Path(__file__).resolve().parents[1] / "docs/api-v1-openapi.json"
    snapshot = json.loads(snapshot_path.read_text(encoding="utf-8"))
    assert _normalize_http_phrases(app.openapi()) == _normalize_http_phrases(snapshot)
