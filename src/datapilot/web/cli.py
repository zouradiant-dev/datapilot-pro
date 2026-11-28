"""Explicit host deployment and maintenance; no HTTP administrative shortcuts."""

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path

from datapilot.web.client import TENANT_API_HOST, TENANT_ORIGINS, TENANT_UI_ORIGIN
from datapilot.web.config import ROOT, bootstrap, load_policy
from datapilot.web.tenant_access import tenant_context

TENANT_UI_RUNTIME_ENV = frozenset(
    {
        "PATH",
        "PATHEXT",
        "SYSTEMROOT",
        "SYSTEMDRIVE",
        "WINDIR",
        "COMSPEC",
        "HOME",
        "USERPROFILE",
        "APPDATA",
        "LOCALAPPDATA",
        "TEMP",
        "TMP",
        "TMPDIR",
        "LANG",
        "LC_ALL",
        "LC_CTYPE",
        "TZ",
        "PYTHONUTF8",
        "PYTHONIOENCODING",
    }
)


def container_connections():
    from dotenv import load_dotenv
    from sqlalchemy.engine import make_url

    load_dotenv()
    for name, value in list(os.environ.items()):
        if name.startswith("DATAPILOT_") and name.endswith("_DATABASE_URL"):
            os.environ[name] = (
                make_url(value)
                .set(host="postgres", port=5432)
                .render_as_string(hide_password=False)
            )


def streamlit_environment(common, tenant_origin=None):
    if tenant_origin is not None:
        if tenant_origin not in TENANT_ORIGINS:
            raise ValueError("The tenant UI requires an approved loopback Origin")
        return {
            **{key: value for key, value in common.items() if key.upper() in TENANT_UI_RUNTIME_ENV},
            TENANT_UI_ORIGIN: tenant_origin,
        }
    return {
        key: value
        for key, value in common.items()
        if not key.upper().endswith(("DATABASE_URL", "PASSWORD", "API_KEY"))
        and not key.upper().startswith("POSTGRES_")
        and key.upper() != TENANT_UI_ORIGIN
    }


def main():
    parser = argparse.ArgumentParser(description="DataPilot trusted local product host")
    parser.add_argument(
        "--host-file",
        type=Path,
        default=Path(os.environ.get("DATAPILOT_WEB_HOST_FILE", ROOT / "artifacts/web/host.json")),
    )
    commands = parser.add_subparsers(dest="action", required=True)
    commands.add_parser(
        "bootstrap", help="Explicitly create private host policy; never migrate/seed"
    )
    for name in ("serve", "launch"):
        command = commands.add_parser(name)
        command.add_argument("--mode", choices=("fake", "live"), default="fake")
        if name == "serve":
            command.add_argument(
                "--container",
                action="store_true",
                help="Internal container listener; publish loopback ports only",
            )
    grant = commands.add_parser("grant", help="Host explicitly grants an existing Dataset snapshot")
    grant.add_argument("dataset_id")
    grant.add_argument("version", type=int)
    grant.add_argument("--reviewed", action="store_true")
    retention = commands.add_parser("retention", help="Maintenance only, defaults to dry-run")
    retention.add_argument("run_id")
    retention.add_argument("--execute", action="store_true")
    retention.add_argument("--reviewed", action="store_true")
    retention.add_argument("--confirm-hash")
    retention.add_argument("--hold", choices=("on", "off"))
    retention.add_argument("--reason", default="host review")
    cache_retention = commands.add_parser(
        "cache-retention", help="Expired cache dry-run by default"
    )
    cache_retention.add_argument("--execute", action="store_true")
    cache_retention.add_argument("--reviewed", action="store_true")
    cache_retention.add_argument("--confirm-hash")
    uploads = commands.add_parser(
        "upload-preview-retention", help="Plan removal of expired unconfirmed upload files"
    )
    plan_file = uploads.add_mutually_exclusive_group()
    plan_file.add_argument("--write-plan", type=Path)
    plan_file.add_argument("--apply-plan", type=Path)
    uploads.add_argument("--reviewed", action="store_true")
    uploads.add_argument("--confirm-hash")
    egress = commands.add_parser(
        "model-egress-review-plan", help="Print a private exact-scope model review entry"
    )
    egress.add_argument("run_id")
    egress.add_argument("--profile")
    metric_review = commands.add_parser("metric-cache-review", help="Review a complete metric task")
    metric_review.add_argument("run_id")
    metric_review.add_argument("--reviewed", action="store_true")
    metric_review.add_argument("--confirm-hash")
    metric_review.add_argument("--revoke", action="store_true")
    args = parser.parse_args()
    try:
        if args.action == "bootstrap":
            bootstrap(args.host_file)
            result = {"status": "host_configured", "path": str(args.host_file), "secret": "private"}
        elif args.action in {"retention", "cache-retention"}:
            from datapilot.db.management import management_url
            from datapilot.db.tenant_cell import assert_cell
            from datapilot.persistence.retention import Retainer

            tenant = load_policy(args.host_file).tenant if args.host_file.is_file() else None
            with tenant_context(tenant):
                maintenance_url = management_url("maintenance")
            if tenant:
                assert_cell(maintenance_url, str(tenant.tenant_id))
            retainer = Retainer(maintenance_url)
            try:
                if args.action == "cache-retention":
                    result = retainer.cache_retention(
                        apply=args.execute, reviewed=args.reviewed, confirm_hash=args.confirm_hash
                    )
                elif args.hold:
                    if not args.reviewed:
                        raise ValueError("Host review required")
                    retainer.hold(args.run_id, active=args.hold == "on", reason=args.reason)
                    result = {"status": "hold_updated"}
                elif args.execute:
                    result = retainer.purge(
                        args.run_id, reviewed=args.reviewed, confirm_hash=args.confirm_hash
                    )
                else:
                    result = retainer.plan(args.run_id)
            finally:
                retainer.close()
        elif args.action == "upload-preview-retention":
            from datapilot.db.management import management_url
            from datapilot.web.store import WebStore
            from datapilot.web.uploads_retention import PreviewRemovalPlan, UploadPreviewRetention

            policy = load_policy(args.host_file)
            if policy.tenant:
                raise ValueError("Upload preview retention currently requires a local host")
            store = WebStore(management_url("web"), policy)
            try:
                preview_retention = UploadPreviewRetention(store)
                if args.apply_plan:
                    with args.apply_plan.open("rb") as plan_stream:
                        plan = PreviewRemovalPlan.model_validate_json(plan_stream.read(16_385))
                    result = preview_retention.apply(
                        plan, reviewed=args.reviewed, confirm_hash=args.confirm_hash
                    )
                else:
                    plan = preview_retention.plan()
                    if args.write_plan:
                        with args.write_plan.open("x", encoding="utf-8") as output:
                            output.write(plan.model_dump_json(indent=2))
                    result = {"plan_sha256": plan.sha256(), "preview_count": len(plan.items)}
            finally:
                store.close()
        elif args.action == "model-egress-review-plan":
            from uuid import UUID

            from datapilot.config import Settings
            from datapilot.db.management import management_url
            from datapilot.llm.egress import destination_sha256, scope_sha256
            from datapilot.web.service import ProductService
            from datapilot.web.store import WebStore

            policy = load_policy(args.host_file)
            settings = Settings()
            if policy.tenant:
                settings = policy.tenant.settings(settings)
            with tenant_context(policy.tenant):
                store = WebStore(management_url("web"), policy)
                try:
                    product = ProductService(settings, store)
                    run_id = str(UUID(args.run_id))
                    payload = store.run(run_id)["payload"]
                    product.check_dispatch_authority(run_id, payload)
                    current = product.settings
                    if current.llm_mode != "live":
                        raise ValueError(
                            "Model review planning requires a configured live provider"
                        )
                    if routing := current.model_routing:
                        profile = next(
                            (p for p in routing.profiles if p.profile_id == args.profile), None
                        )
                        if not profile or profile.profile_id not in routing.allowed_profiles:
                            raise ValueError("Select an enabled --profile for review")
                        destination = (
                            profile.provider,
                            profile.model,
                            profile.endpoint.get_secret_value(),
                        )
                    else:
                        if args.profile:
                            raise ValueError(
                                "--profile applies only to a configured routing policy"
                            )
                        destination = (current.model_provider, current.model, current.base_url)
                    result = {
                        "scope_sha256": scope_sha256(payload),
                        "destination_sha256s": [destination_sha256(*destination)],
                    }
                finally:
                    store.close()
        elif args.action == "metric-cache-review":
            from datapilot.db.management import management_url
            from datapilot.web.metric_cache import review_structure
            from datapilot.web.store import WebStore

            policy = load_policy(args.host_file)
            with tenant_context(policy.tenant):
                store = WebStore(management_url("web"), policy)
            try:
                result = review_structure(
                    store,
                    args.run_id,
                    reviewed=args.reviewed,
                    confirm_hash=args.confirm_hash,
                    revoke=args.revoke,
                )
            finally:
                store.close()
        elif args.action == "grant":
            if not args.reviewed:
                raise ValueError("Host review required")
            from datapilot.config import Settings
            from datapilot.datasets.contracts import DatasetBinding, DatasetScope
            from datapilot.db.management import management_url
            from datapilot.persistence.session import run_async
            from datapilot.runtime.mcp_client import dataset_session
            from datapilot.web.store import WebStore

            policy = load_policy(args.host_file)
            settings = Settings(llm_mode="fake")
            if policy.tenant:
                settings = policy.tenant.settings(settings)

            async def grant_source():
                scope = DatasetScope(
                    bindings=[DatasetBinding(dataset_id=args.dataset_id, version=args.version)]
                )
                async with dataset_session(settings, scope) as tools:
                    store.grant(await tools.schema(args.dataset_id))

            with tenant_context(policy.tenant):
                store = WebStore(management_url("web"), policy)
                try:
                    run_async(grant_source())
                finally:
                    store.close()
            result = {"status": "dataset_granted"}
        elif args.action == "serve":
            import uvicorn

            policy = load_policy(args.host_file)
            if args.container:
                if policy.tenant:
                    raise ValueError("The synthetic tenant host requires a loopback listener")
                container_connections()
            if policy.api_host != "127.0.0.1:8000":
                raise ValueError("Default host requires loopback port 8000")
            os.environ["DATAPILOT_WEB_HOST_FILE"] = str(args.host_file.resolve())
            os.environ["DATAPILOT_LLM_MODE"] = args.mode
            uvicorn.run(
                "datapilot.web.app:factory",
                factory=True,
                host="0.0.0.0" if args.container else "127.0.0.1",
                port=8000,
                access_log=False,
                log_level="critical",
            )
            return 0
        else:
            policy = bootstrap(args.host_file)
            tenant_origin = policy.ui_origin if policy.tenant else None
            if policy.tenant and policy.api_host != TENANT_API_HOST:
                raise ValueError("The tenant UI requires the fixed loopback API listener")
            common = {
                **os.environ,
                "DATAPILOT_WEB_HOST_FILE": str(args.host_file.resolve()),
                "PYTHONUTF8": "1",
            }
            ui_env = streamlit_environment(common, tenant_origin)
            flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            api = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "datapilot.web.cli",
                    "--host-file",
                    str(args.host_file),
                    "serve",
                    "--mode",
                    args.mode,
                ],
                env=common,
                creationflags=flags,
            )
            ui = subprocess.Popen(
                [
                    sys.executable,
                    "-m",
                    "streamlit",
                    "run",
                    str(ROOT / "src/datapilot/web/ui.py"),
                    "--server.address",
                    "127.0.0.1",
                    "--server.port",
                    "8501",
                    "--server.headless",
                    "true",
                    "--browser.gatherUsageStats",
                    "false",
                ],
                env=ui_env,
                creationflags=flags,
            )
            print("UI: http://127.0.0.1:8501; API: http://127.0.0.1:8000/api/v1; Ctrl+C stops host")
            try:
                ui.wait()
            except KeyboardInterrupt:
                pass
            finally:
                for child in (ui, api):
                    if child.poll() is None:
                        child.terminate()
                        child.wait(timeout=15)
            return 0
        print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as exc:
        from datapilot.contracts import AgentFailure

        print(
            json.dumps(
                {
                    "status": "blocked",
                    "code": exc.error.code
                    if isinstance(exc, AgentFailure)
                    else "HOST_CONFIGURATION_ERROR",
                    "message": "Host operation failed safely; check configuration and grants",
                }
            )
        )
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
