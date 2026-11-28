"""Explicit zero-paid PostgreSQL/MCP P10A admission against fresh tenant cells."""

import hashlib
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "artifacts/p10a-tenant-20261109"
RELEASE_ROOT_ENV = "DATAPILOT_RELEASE_CANDIDATE_ROOT"
DOCKER = ["docker", "--context", "desktop-linux"]
PG = (
    "pgvector/pgvector:0.8.6-pg17@"
    "sha256:cf134a767f474095eeba57e0117be8e568e011a63f33fbf252f14c9b760f8e6f"
)
LINUX = "datapilot-unified-test:313"
LINUX_ID = "sha256:3f7af67bc0a6276ee0135cdb7d1f73927a5729f2a045ef6add8be91af7f79e10"
ROLES = (
    "admin",
    "owner",
    "seed",
    "reader",
    "ingest",
    "upload_reader",
    "registry",
    "runtime",
    "checkpoint_owner",
    "rag_ingest",
    "rag_reader",
    "web",
    "maintenance",
)
CELLS = {
    "alpha": str(UUID(int=0xA101)),
    "beta": str(UUID(int=0xB101)),
    "capacity": None,
}
BGE = Path(".cache/rag-models/46fbe35fd4374a00fee7de77dfddaeb6dd6a2c59")
BGE_FILES = {
    "model_optimized.onnx": "1294ea4b6331115a353d81f96b85e8c8d7fdcc284453d5b2fab5b016230aad38",
    "tokenizer.json": "48cea5d44424912a6fd1ea647bf4fe50b55ab8b1e5879c3275f80e339e8fae26",
}
ADMISSION_FILES = (
    "tests/test_p10a_tenant_postgres.py",
    "tests/test_p10a_tenant_rls_postgres.py",
    "tests/test_p10a_capacity_postgres.py",
)
PYTEST_MARKER = "integration and p10a and not live"


def command(*args, env=None):
    return subprocess.check_output(
        [*DOCKER, *args],
        env=env,
        text=True,
        encoding="utf-8",
        timeout=80,
    ).strip()


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def dump(path, data):
    with path.open("x", encoding="utf-8") as stream:
        json.dump(data, stream, indent=2, sort_keys=True)
        stream.write("\n")


def tracked(*flags):
    raw = subprocess.check_output(["git", "ls-files", "-z", *flags], cwd=ROOT)
    return {name for name in raw.decode().split("\0") if name}


def copy_bge(checkout):
    (checkout / BGE).mkdir(parents=True)
    for name, expected in BGE_FILES.items():
        source = ROOT / BGE / name
        assert sha(source) == expected
        shutil.copyfile(source, checkout / BGE / name)


def read_release_manifest(*runners):
    configured = os.environ.get(RELEASE_ROOT_ENV)
    if not configured:
        return None
    release = Path(configured).resolve(strict=True)
    source = (release / "source").resolve(strict=True)
    assert source.is_relative_to(release)
    raw = (release / "SOURCE.json").read_bytes()
    manifest = json.loads(raw)
    assert isinstance(manifest, dict) and manifest, "Empty release source manifest"
    for runner in runners:
        assert manifest[runner] == sha(ROOT / runner), f"Running {runner} differs from candidate"
    return source, raw, manifest


def seal_snapshot(base, fallback, *runners):
    """Bind the lane to a reviewed source snapshot when explicitly configured."""
    checkout = base / "source"
    candidate = read_release_manifest(*runners)
    if candidate is None:
        manifest = fallback(checkout)
        dump(base / "SOURCE.json", manifest)
        return manifest
    source, raw, manifest = candidate
    for name, digest in manifest.items():
        origin, target = source / name, checkout / name
        assert origin.is_file() and not origin.is_symlink()
        assert origin.resolve().is_relative_to(source)
        assert target.resolve().is_relative_to(checkout)
        assert not target.exists()
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(origin, target)
        assert sha(target) == digest, f"Release source hash differs for {name}"
    copy_bge(checkout)
    with (base / "SOURCE.json").open("xb") as stream:
        stream.write(raw)
    return manifest


def snapshot(checkout):
    approved = {
        name
        for name in tracked("--others", "--exclude-standard")
        if name.endswith(".py")
        and name.startswith(("src/datapilot/", "migrations/versions/"))
        or name.startswith(("tests/test_p10a_", "tests/p10a_"))
    }
    approved.update(
        {
            "tests/test_model_routing.py",
            "tests/test_model_routing_postgres.py",
            "tests/test_provider_health.py",
            "tests/test_exact_metric_cache_postgres.py",
            "tests/test_p11d_capacity_postgres.py",
            "docs/research/p11c-zero-paid-admission-matrix.json",
            "docs/p10a-admission-plan.md",
            "scripts/p10a_tenant_admission.py",
        }
    )
    manifest = {}
    for name in sorted(tracked() | approved):
        source, target = ROOT / name, checkout / name
        assert source.is_file() and not source.is_symlink()
        assert target.resolve().is_relative_to(checkout)
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(source, target)
        manifest[name] = sha(target)
    copy_bge(checkout)
    return manifest


def local_environment():
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(
            (
                "DATAPILOT_",
                "LANGSMITH_",
                "LANGCHAIN_",
                "OPENAI_",
                "DEEPSEEK_",
                "ANTHROPIC_",
                "PYTEST_",
            )
        )
    }
    env.update(
        PYTHONUTF8="1",
        PYTHONDONTWRITEBYTECODE="1",
        PYTHONPATH="/app/run/src:/app/run/scripts:/app/run/tests",
        LANGSMITH_TRACING="false",
        HF_HUB_OFFLINE="1",
        TRANSFORMERS_OFFLINE="1",
        DATAPILOT_LLM_MODE="fake",
        DATAPILOT_API_KEY="",
        DATAPILOT_RUN_DB_TESTS="1",
        DATAPILOT_TEST_ISOLATED="1",
        DATAPILOT_P7_ISOLATED="1",
        DATAPILOT_RUN_LIVE_TESTS="0",
        DATAPILOT_RUN_QWEN_TESTS="0",
    )
    return env


def cell_profile(container, cell):
    db = f"datapilot_test_p10a_{cell}"
    roles = {}
    for role in ROLES:
        password = secrets.token_urlsafe(24)
        user = "postgres" if role == "admin" else "datapilot_" + role
        roles[f"DATAPILOT_{role.upper()}_PASSWORD"] = password
        roles[f"DATAPILOT_{role.upper()}_DATABASE_URL"] = (
            f"postgresql+psycopg://{user}:{password}@{container}:5432/{db}"
        )
    return {"tenant_id": CELLS[cell], "database": db, "env": roles}


def run(attempt, *selectors):
    assert re.fullmatch(r"r[1-9][0-9]?", attempt)
    assert all(
        selector.split("::", 1)[0].startswith("tests/test_p10a_")
        and selector.split("::", 1)[0].endswith(".py")
        and "/" not in selector[len("tests/") :].split("::", 1)[0]
        for selector in selectors
    )
    selected = selectors or ADMISSION_FILES
    assert selected and all((ROOT / x.split("::", 1)[0]).is_file() for x in selected)
    OUT.mkdir(exist_ok=True, parents=True)
    base = OUT / attempt
    base.mkdir()
    checkout = base / "source"
    manifest = seal_snapshot(base, snapshot, "scripts/p10a_tenant_admission.py")
    dump(
        base / "SELECTION.json",
        {
            "test_ids": selected,
            "pytest_marker": PYTEST_MARKER,
            "source_sha256": sha(base / "SOURCE.json"),
            "tenant_ids": CELLS,
            "existing_cells_used": False,
            "external_provider_calls_allowed": 0,
            "pg_image": PG,
            "linux_image": LINUX_ID,
            "bge_files": BGE_FILES,
        },
    )
    name = f"datapilot-p10a-tenant-20261109-{attempt}"
    network = name + "-isolated"
    names = {cell: f"{name}-{cell}" for cell in CELLS}
    profiles = {cell: cell_profile(container, cell) for cell, container in names.items()}
    stopped = {}
    for container in names.values():
        assert container not in command("ps", "-a", "--format", "{{.Names}}").splitlines()
        assert (
            container + "-data" not in command("volume", "ls", "--format", "{{.Name}}").splitlines()
        )
    assert network not in command("network", "ls", "--format", "{{.Name}}").splitlines()
    assert command("image", "inspect", "--format", "{{.Id}}", LINUX) == LINUX_ID
    assert command("image", "inspect", "--format", "{{.Id}}", PG) == PG.split("@")[1]
    command(
        "network",
        "create",
        "--internal",
        "--subnet",
        f"10.240.{50 + int(attempt[1:])}.0/28",
        network,
    )
    assert command("network", "inspect", "--format", "{{.Internal}}", network) == "true"
    baseline = local_environment()

    def logged(label, env, *args, timeout=180):
        prefix = [
            *DOCKER,
            "run",
            "--rm",
            "--pull=never",
            "--network",
            network,
            "--workdir",
            "/app/run",
            "-v",
            f"{checkout}:/app/run:ro",
            "-v",
            f"{base}:/evidence",
        ]
        for key in env:
            if key.startswith(("DATAPILOT_", "PYTHON", "LANGSMITH_", "HF_HUB_", "TRANSFORMERS_")):
                prefix += ["-e", key]
        python = "/app/.venv/bin/python"
        if label == "pytest":
            # Durable tests spawn real MCP processes repeatedly. Reading imports from a verified
            # container-local copy avoids a Windows bind-mounted import on every cold process.
            verify = (
                "import hashlib,json,pathlib; p=pathlib.Path('/tmp/p10a-source'); "
                "s=json.loads(pathlib.Path('/evidence/SOURCE.json').read_bytes()); "
                "assert all(hashlib.sha256((p/f).read_bytes()).hexdigest()==v "
                "for f,v in s.items()); "
                f"b=p/{str(BGE.as_posix())!r}; "
                "m=json.loads(pathlib.Path('/evidence/SELECTION.json').read_bytes()); "
                "assert all(hashlib.sha256((b/f).read_bytes()).hexdigest()==v "
                "for f,v in m['bge_files'].items())"
            )
            launcher = (
                "set -eu; umask 077; mkdir /tmp/p10a-source; "
                "cp -a /app/run/. /tmp/p10a-source/; "
                "cd /tmp/p10a-source; "
                "export PYTHONPATH=/tmp/p10a-source/src:/tmp/p10a-source/scripts:"
                "/tmp/p10a-source/tests; "
                f'{python} -I -B -c "$1"; shift; '
                f'exec {python} -B -u "$@"'
            )
            prefix += ["--entrypoint", "/bin/sh", LINUX, "-c", launcher, "p10a", verify]
        else:
            prefix += ["--entrypoint", python, LINUX, "-B", "-u"]
        with (base / f"{label}.log").open("x", encoding="utf-8") as log:
            return subprocess.run(
                [*prefix, *args],
                env=env,
                stdout=log,
                stderr=subprocess.STDOUT,
                timeout=timeout,
            ).returncode

    def prepare(cell):
        container, profile = names[cell], profiles[cell]
        env = {**baseline, **profile["env"]}
        env["POSTGRES_PASSWORD"] = env["DATAPILOT_ADMIN_PASSWORD"]
        command("volume", "create", container + "-data")
        command(
            "run",
            "-d",
            "--pull=never",
            "--name",
            container,
            "--network",
            network,
            "--label",
            f"datapilot.synthetic.test={container}",
            "-e",
            f"POSTGRES_DB={profile['database']}",
            "-e",
            "POSTGRES_PASSWORD",
            "-e",
            "POSTGRES_INITDB_ARGS=--auth-host=scram-sha-256",
            "-v",
            f"{container}-data:/var/lib/postgresql/data",
            PG,
            env=env,
        )
        for _ in range(60):
            ready = subprocess.run(
                [
                    *DOCKER,
                    "exec",
                    container,
                    "pg_isready",
                    "-U",
                    "postgres",
                    "-d",
                    profile["database"],
                    "-h",
                    "127.0.0.1",
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
            if ready.returncode == 0:
                break
            time.sleep(1)
        else:
            raise RuntimeError(f"Fresh {cell} PostgreSQL did not become ready")
        for action in ("db-init", "migrate"):
            assert logged(f"{cell}-{action}", env, "-m", "datapilot.cli", action) == 0, (
                cell,
                action,
            )
        if profile["tenant_id"]:
            env["DATAPILOT_P10A_TENANT_ID"] = profile["tenant_id"]
            assert (
                logged(
                    f"{cell}-bind",
                    env,
                    "-c",
                    "import os; from datapilot.db.tenant_cell import bind_cell; "
                    "bind_cell(os.environ['DATAPILOT_OWNER_DATABASE_URL'], "
                    "os.environ['DATAPILOT_P10A_TENANT_ID'])",
                )
                == 0
            ), (cell, "bind")
        for action in ("runtime-init", "seed", "health"):
            assert logged(f"{cell}-{action}", env, "-m", "datapilot.cli", action) == 0, (
                cell,
                action,
            )

    try:
        with ThreadPoolExecutor(max_workers=3) as workers:
            list(workers.map(prepare, CELLS))
        print("P10A isolated PostgreSQL 17, Alembic, cell fences and Saver ready", flush=True)
        env = {**baseline, **profiles["capacity"]["env"]}
        # The test process and its children receive secrets in env only. No file, arguments or
        # logs contain this map. Separate OS processes use each cell's actual management DSNs.
        env["DATAPILOT_P10A_CELLS"] = json.dumps(profiles, separators=(",", ":"))
        env["DATAPILOT_P10A_OUTPUT"] = "/evidence"
        env["DATAPILOT_RUN_P10A_TESTS"] = "1"
        started = time.monotonic()
        code = logged(
            "pytest",
            env,
            "-m",
            "pytest",
            *selected,
            "-m",
            PYTEST_MARKER,
            "-p",
            "no:cacheprovider",
            "-vv",
            "--tb=short",
            "--junitxml=/evidence/junit.xml",
            timeout=7200,
        )
        assert all(sha(checkout / file) == identity for file, identity in manifest.items())
        xml = base / "junit.xml"
        counts, outcomes = {}, {}
        if xml.is_file():
            suite = ET.parse(xml).getroot().find("testsuite")
            if suite is not None:
                counts = {
                    key: int(suite.attrib[key])
                    for key in ("tests", "failures", "errors", "skipped")
                }
                counts["passed"] = (
                    counts["tests"] - counts["failures"] - counts["errors"] - counts["skipped"]
                )
                for test in suite.iter("testcase"):
                    name = test.attrib["name"]
                    outcomes[name] = next(
                        (
                            tag
                            for tag in ("failure", "error", "skipped")
                            if test.find(tag) is not None
                        ),
                        "passed",
                    )
        gates = {
            "TEN-01": ("test_ten01_identity_and_role",),
            "TEN-02": ("test_ten02_pg_cell_rls_and_pool", "test_ten02_membership_lock_and_epoch"),
            "TEN-03": ("test_ten03_upload_sql_registry",),
            "TEN-04": ("test_ten04_rag_and_object",),
            "TEN-05": ("test_ten05_durable_recovery_and_retention",),
            "TEN-06": ("test_ten06_cache_and_revocation",),
            "TEN-07": (
                "test_ungoverned_dispatch_is_fenced_after_activation",
                "test_offline_high_tier_head_yields_free_slot",
                "test_ten07_same_owner_cells_have_independent_capacity",
            ),
            "TEN-08": ("test_ten08_legacy_activation_and_rollback",),
        }
        gate_outcomes = {
            gate: {test: outcomes.get(test, "not_run") for test in tests}
            for gate, tests in gates.items()
        }
        complete = all(
            status == "passed" for tests in gate_outcomes.values() for status in tests.values()
        )
        if not selectors and not complete and code == 0:
            code = 1
        dump(
            base / "RESULT.json",
            {
                "exit_code": code,
                "source_sha256": sha(base / "SOURCE.json"),
                "junit_sha256": sha(xml) if xml.is_file() else None,
                "test_counts": counts,
                "gate_test_outcomes": gate_outcomes,
                "all_admission_gates_passed": complete,
                "gate_evidence": {p.name: sha(p) for p in base.glob("TEN-*.json")},
                "elapsed_seconds": round(time.monotonic() - started, 2),
                "external_provider_calls": 0,
                "existing_data_migrated": False,
            },
        )
        print(f"P10A pytest exit {code}", flush=True)
        return code
    finally:
        for cell, container in names.items():
            if container in command("ps", "-a", "--format", "{{.Names}}").splitlines():
                assert (
                    command(
                        "inspect",
                        "--format",
                        '{{index .Config.Labels "datapilot.synthetic.test"}}',
                        container,
                    )
                    == container
                )
                if command("inspect", "--format", "{{.State.Running}}", container) == "true":
                    command("stop", container)
                stopped[cell] = (
                    command(
                        "inspect",
                        "--format",
                        "{{.State.Running}}",
                        container,
                    )
                    == "false"
                )
        dump(base / "CLEANUP.json", {"cells_stopped": stopped, "volumes_retained": True})


if __name__ == "__main__":
    raise SystemExit(run(*sys.argv[1:]))
