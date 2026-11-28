"""Replaceable HTTP client; deliberately imports no business/runtime/database modules."""

import json
import os
import re
from pathlib import Path
from uuid import uuid4

import httpx

TENANT_UI_ORIGIN = "DATAPILOT_TENANT_UI_ORIGIN"
TENANT_API_HOST = "127.0.0.1:8000"
TENANT_ORIGINS = frozenset({"http://127.0.0.1:8501", "http://localhost:8501"})


class ClientError(Exception):
    def __init__(self, error):
        self.error = error
        super().__init__(error.get("message", "API request failed"))


def creation_intent(previous, body):
    """Serializable UI intent survives reruns/client reconnects, separate from HTTP state."""
    snapshot = json.loads(json.dumps(body, ensure_ascii=False, allow_nan=False))
    if previous is not None:
        if previous["body"] != snapshot:
            raise ClientError(
                {
                    "code": "CREATE_INTENT_PENDING",
                    "message": "请重试原创建请求，或明确选择创建新分析任务",
                }
            )
        return previous
    return {"key": uuid4().hex, "body": snapshot}


class APIClient:
    def __init__(self, policy_path=None, *, tenant_bearer=None):
        tenant_origin = os.environ.get(TENANT_UI_ORIGIN)
        self.tenant_pilot = tenant_origin is not None
        self.tenant_role = None
        if self.tenant_pilot:
            if tenant_origin not in TENANT_ORIGINS:
                raise ValueError("The tenant UI requires an approved loopback Origin")
            if not tenant_bearer or not re.fullmatch(
                r"[A-Za-z0-9_-]{1,1976}\.[a-f0-9]{64}", tenant_bearer
            ):
                raise ClientError(
                    {"code": "WEB_FORBIDDEN", "message": "请输入有效的试点登录凭据。"}
                )
            host, origin = TENANT_API_HOST, tenant_origin
            base = "http://" + host
            credentials = {"Authorization": "Bearer " + tenant_bearer}
        else:
            path = Path(
                policy_path
                or os.environ.get(
                    "DATAPILOT_WEB_HOST_FILE",
                    Path(__file__).resolve().parents[3] / "artifacts/web/host.json",
                )
            )
            config = json.loads(path.read_text(encoding="utf-8"))
            if tenant_bearer is not None or config.get("tenant") is not None:
                raise ValueError("Start the tenant UI with the trusted launcher")
            host, origin = config["api_host"], config["ui_origin"]
            base = os.environ.get("DATAPILOT_WEB_API_URL", "http://" + host)
            credentials = {"X-DataPilot-Host-Key": config["secret"]}
        self.http = httpx.Client(
            base_url=base,
            timeout=120,
            follow_redirects=False,
            trust_env=False,
            headers={"Origin": origin, "Host": host},
        )
        try:
            data = self._read(self.http.post("/api/v1/session", headers=credentials))
            if self.tenant_pilot and data.get("deployment") != "isolated-tenant-pilot":
                raise ClientError({"code": "WEB_FORBIDDEN", "message": "试点 API 身份不匹配。"})
            self.http.headers["X-CSRF-Token"] = data["csrf_token"]
        except Exception:
            self.close()
            raise

    def _read(self, response):
        try:
            result = response.json()
        except ValueError:
            raise ClientError(
                {"code": "HTTP_UNAVAILABLE", "message": "API 返回无法识别的响应"}
            ) from None
        if response.is_error:
            raise ClientError(result.get("error", {"code": "HTTP_ERROR", "message": "请求未完成"}))
        return result

    def get(self, path):
        return self._read(self.http.get("/api/v1" + path))

    def identity(self):
        identity = self.get("/session/current")
        self.tenant_role = identity["role"]
        return identity

    def logout(self):
        response = self.http.post("/api/v1/session/logout")
        if response.is_error:
            self._read(response)

    def report_csv(self, run_id):
        response = self.http.get(f"/api/v1/tasks/{run_id}/report.csv")
        if response.is_error:
            self._read(response)
        if not response.headers.get("content-type", "").startswith("text/csv"):
            raise ClientError({"code": "HTTP_UNAVAILABLE", "message": "CSV 导出暂不可用"})
        return response.content

    def post(self, path, body=None, *, files=None, data=None, key=None):
        # An uncertain create keeps its key even when the caller did not supply one.
        # Explicit UI intents supply their own key and survive a new APIClient instance.
        implicit = path == "/tasks" and key is None
        if implicit:
            self._pending_create = creation_intent(getattr(self, "_pending_create", None), body)
            key = self._pending_create["key"]
        result = self._read(
            self.http.post(
                "/api/v1" + path,
                json=body if files is None else None,
                files=files,
                data=data,
                headers={"Idempotency-Key": key or uuid4().hex},
            )
        )
        if implicit:
            self._pending_create = None
        return result

    def close(self):
        self.http.cookies.clear()
        self.http.headers.pop("X-CSRF-Token", None)
        self._pending_create = None
        self.http.close()
