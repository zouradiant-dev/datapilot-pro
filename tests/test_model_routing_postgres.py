"""Two loopback HTTP mocks, real MCP/PG and fresh-process durable recovery."""

import json
import os
import subprocess
import sys
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from uuid import uuid4

import pytest
from test_model_routing import routing_input

from datapilot.ingestion.common import digest
from datapilot.persistence.backend import Backend, execute

pytestmark = pytest.mark.integration
QUESTION = "核对 SaaS 客户表中的客户记录总数"
PROBE = """
import json, os, sys
from datapilot.config import Settings
from datapilot.contracts import AgentFailure
from datapilot.persistence.inspection import inspect_run
from datapilot.persistence.session import encode, run_async, run_durable

data = json.load(sys.stdin)
settings = Settings(_env_file=None, llm_mode="live", model_routing=data["routing"],
                    **data.get("settings", {}))
seen = 0
def fault(point):
    global seen
    if point == data.get("cut"):
        seen += 1
        if seen == data["cut_count"]:
            os._exit(91)

try:
    if data["action"] == "inspect":
        result = run_async(inspect_run(settings, data["id"], "local-user", data["question"]))
        answer = {"unknown": result["unknown"], "usage": result["usage"]}
    else:
        resume = data["action"] == "resume"
        result = run_async(run_durable(settings, data["id"], None if resume else data["question"],
                                      resume=resume, fault=fault))
        fields = ("status", "error", "result", "results", "usage", "trace")
        answer = {k: result.get(k) for k in fields}
    print(json.dumps(encode(answer), ensure_ascii=True))
except AgentFailure as exc:
    print(json.dumps({"error": exc.error.code}))
    raise SystemExit(2) from None
"""


@contextmanager
def mock_endpoint(model, intercept=None):
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def respond(self, status, payload, headers):
            raw = json.dumps(payload).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            for name, value in headers.items():
                self.send_header(name, value)
            self.end_headers()
            try:
                self.wfile.write(raw)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            requests.append((self.path, body))
            if self.path != "/v1/chat/completions" or body["model"] != model:
                self.send_error(400)
                return
            injected = intercept(body, self.headers) if intercept else None
            if injected == "disconnect":
                self.close_connection = True
                return
            if injected is not None:
                self.respond(*injected)
                return
            message = {"role": "assistant", "content": None}
            if body["messages"][0]["content"].startswith("PLAN_JSON:"):
                message["content"] = json.dumps(
                    {"tasks": [{"task_id": "sql", "worker": "sql", "instruction": QUESTION}]}
                )
            else:
                observations = [m for m in body["messages"] if m["role"] == "tool"]
                if observations:
                    ref = json.loads(observations[-1]["content"])["artifact_refs"][0]["artifact_id"]
                    message["content"] = json.dumps({"artifact_ids": [ref]})
                else:
                    message["tool_calls"] = [
                        {
                            "id": "query-local",
                            "type": "function",
                            "function": {
                                "name": "query_database",
                                "arguments": json.dumps(
                                    {"sql": "SELECT COUNT(*) AS n FROM customers"}
                                ),
                            },
                        }
                    ]
            self.respond(
                200,
                {
                    "id": "mock-" + str(len(requests)),
                    "object": "chat.completion",
                    "created": 1,
                    "model": model,
                    "choices": [
                        {
                            "index": 0,
                            "message": message,
                            "finish_reason": "tool_calls" if "tool_calls" in message else "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
                },
                {},
            )

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            yield f"http://127.0.0.1:{server.server_port}/v1", requests
        finally:
            server.shutdown()
            thread.join()


@pytest.fixture
def mock_routes(portable_pg):
    with (
        mock_endpoint("deepseek-fixture") as deepseek,
        mock_endpoint("compatible-fixture") as other,
    ):
        yield routing_input(deepseek[0], other[0]), deepseek[1], other[1], portable_pg


def probe(action, id_, routing, *, expected=0, cut=None, cut_count=2, settings=None):
    result = subprocess.run(
        [sys.executable, "-B", "-c", PROBE],
        input=json.dumps(
            {
                "action": action,
                "id": id_,
                "routing": routing,
                "cut": cut,
                "cut_count": cut_count,
                "question": QUESTION,
                "settings": settings or {},
            }
        ),
        text=True,
        encoding="utf-8",
        capture_output=True,
        env={**os.environ, "PYTHONUTF8": "1", "LANGSMITH_TRACING": "false"},
        timeout=90,
    )
    assert result.returncode == expected, result.stdout[-2200:] + result.stderr[-1800:]
    return json.loads(result.stdout) if result.stdout.strip() else None


def records(settings, id_):
    backend = Backend(settings.runtime_database_url.get_secret_value(), id_, "local-user")
    try:
        with backend.transaction() as conn:
            manifest = backend.authorize(conn)["manifest"]
            rows = [
                dict(row)
                for row in execute(
                    conn, "SELECT * FROM execution.calls WHERE run_id=:r ORDER BY call_key", r=id_
                ).mappings()
            ]
            ledger = execute(
                conn, "SELECT payload FROM execution.ledger WHERE run_id=:r", r=id_
            ).scalar_one()
        for row in rows:
            route = row["model_route"]
            if row["kind"] == "tool":
                assert route is None
            else:
                assert row["model_route_sha256"] == digest(route)
                assert route["policy_sha256"] == digest(manifest["policy"]["model_routing"])
                assert "127.0.0.1" not in json.dumps(route) and "synthetic-" not in json.dumps(
                    route
                )
                if row["status"] == "complete":
                    assert (
                        row["payload"]["data"]["response_metadata"]["model_name"] == route["model"]
                    )
                    assert row["payload_hash"] == digest(row["payload"])
                    assert ledger["state"]["receipts"][row["ticket"]][:2] == ["settled", 30]
        return rows, ledger
    finally:
        backend.close()


def test_routed_pg_mcp_committed_response_replays_across_processes(mock_routes):
    routing, deepseek, other, settings = mock_routes
    id_ = str(uuid4())
    probe("start", id_, routing, cut="model_committed", expected=91)
    before, _ = records(settings, id_)
    assert [len(deepseek), len(other)] == [1, 1]
    assert deepseek[0][1]["thinking"] == {"type": "disabled"}
    assert deepseek[0][1]["max_tokens"] == 1200 and deepseek[0][1]["tools"]
    assert not other[0][1].get("tools")

    changed = {**routing, "version": "changed"}
    assert probe("resume", id_, changed, expected=2) == {"error": "RECOVERY_IDENTITY"}
    assert [len(deepseek), len(other)] == [1, 1]

    result = probe("resume", id_, routing)
    assert result["status"] == "succeeded", result
    assert result["result"]["result"]["rows"] == [[240]]
    assert result["usage"]["calls"] == 3 and result["usage"]["reported_tokens"] == 90
    assert [len(deepseek), len(other)] == [2, 1]
    after, ledger = records(settings, id_)
    assert {r["call_key"]: r for r in after} | {r["call_key"]: r for r in before} == {
        r["call_key"]: r for r in after
    }
    model_rows = [r for r in after if r["kind"] == "model"]
    assert {r["model_route"]["request"]["task_kind"] for r in model_rows} == {"planner", "sql"}
    assert {r["model_route"]["provider"] for r in model_rows} == {"deepseek", "openai_compatible"}
    assert len({r["model_route"]["attempt_id"] for r in model_rows}) == 3
    assert any(e["node"] == "model_route" and e["elapsed_ms"] >= 0 for e in result["trace"])
    again = probe("resume", id_, routing)
    assert again["usage"] == result["usage"] and again["results"] == result["results"]
    assert records(settings, id_) == (after, ledger)
    assert probe("inspect", id_, routing)["unknown"] is False
    assert [len(deepseek), len(other)] == [2, 1]


def test_routed_pg_unknown_response_keeps_attempt_and_blocks_redispatch(mock_routes):
    routing, deepseek, other, settings = mock_routes
    id_ = str(uuid4())
    probe("start", id_, routing, cut="model_response", expected=91)
    rows, _ = records(settings, id_)
    issued = next(r for r in rows if r["status"] == "issued")
    assert issued["model_route"]["provider"] == "deepseek"
    assert probe("resume", id_, routing, expected=2) == {"error": "RECOVERY_UNCERTAIN"}
    after, ledger = records(settings, id_)
    uncertain = next(r for r in after if r["status"] == "uncertain")
    assert (
        uncertain["model_route"] == issued["model_route"]
        and uncertain["ticket"] == issued["ticket"]
    )
    receipt = ledger["state"]["receipts"][uncertain["ticket"]]
    assert receipt[0] == "settled" and receipt[1] is None and receipt[2] > 0
    assert probe("resume", id_, routing, expected=2) == {"error": "RECOVERY_UNCERTAIN"}
    assert records(settings, id_) == (after, ledger)
    assert [len(deepseek), len(other)] == [1, 1]
