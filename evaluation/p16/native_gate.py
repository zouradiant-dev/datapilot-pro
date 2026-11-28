"""Fixed-image P16 test lanes with isolated PG and an explicit restart handshake."""

import argparse
import re
import secrets
import shutil
import subprocess
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from ipaddress import IPv4Network
from pathlib import Path

from scripts.p10a_tenant_admission import (
    BGE,
    BGE_FILES,
    DOCKER,
    PG,
    ROLES,
    ROOT,
    command,
    copy_bge,
    dump,
    local_environment,
    sha,
)

OUT = ROOT / "artifacts/p16-native-release"
IMAGES = {
    "311": "sha256:6402d5de162e01231e7f508e800b9d33e93d034f223f6bdbe106b40c61748dd5",
    "313": "sha256:3f7af67bc0a6276ee0135cdb7d1f73927a5729f2a045ef6add8be91af7f79e10",
}
DEDICATED = {"provider", "restart"}
TESTS = {
    "a": "tests/test_p16_study_postgres.py::test_preregistered_ablation[A]",
    "study": "tests/test_p16_study_postgres.py",
    "monitor": "tests/test_p16_monitor_postgres.py",
    "provider": "tests/test_p16_provider_postgres.py",
    "delivery": "tests/test_p15_delivery_postgres.py",
    "checkpoint": "tests/test_p14_investigation_postgres.py::test_cold_checkpoint",
    "restart": "tests/test_p16_restart_postgres.py",
}
INPUTS = (
    "alembic.ini",
    "pyproject.toml",
    "uv.lock",
    "evaluation/p16/events.json",
    "evaluation/p16/gold.json",
    "evaluation/p16/oracle.py",
    "evaluation/p16/replay.py",
    "evaluation/p16/native_gate.py",
    "docs/research/p16-protocol.json",
    "docs/research/p13-signal-evaluation.json",
    "docs/research/p14-investigation-evaluation.json",
)


def restart(base, prefix, version, job):
    out = base / version
    ready = out / "RESTART-READY.json"
    for _ in range(240):
        if ready.is_file():
            break
        if job.done():
            return
        time.sleep(0.5)
    else:
        raise RuntimeError("P16 probe did not reach its restart barrier")
    name = f"{prefix}-{version}"
    actual = command(
        "inspect", "--format", '{{index .Config.Labels "datapilot.synthetic.test"}}', name
    )
    if actual != prefix:
        raise RuntimeError("PostgreSQL container does not belong to this rehearsal")
    command("restart", "--time", "5", name)
    for _ in range(30):
        try:
            command("exec", name, "pg_isready", "-h", "127.0.0.1", "-U", "postgres")
        except subprocess.CalledProcessError:
            time.sleep(0.5)
        else:
            break
    else:
        raise RuntimeError("PG did not return to ready")
    dump(out / "RESTART-DONE.json", {"restarted": True, "original_test_label": actual})


def lane(base, version, image, prefix, network, suite):
    out = base / version
    out.mkdir()
    name = f"{prefix}-{version}"
    volume = name + "-data"
    database = f"datapilot_test_p16_{suite}"
    env = local_environment()
    for role in ROLES:
        user = "postgres" if role == "admin" else "datapilot_" + role
        password = secrets.token_urlsafe(28)
        env[f"DATAPILOT_{role.upper()}_PASSWORD"] = password
        env[f"DATAPILOT_{role.upper()}_DATABASE_URL"] = (
            f"postgresql+psycopg://{user}:{password}@{name}:5432/{database}"
        )
    env.update(
        POSTGRES_PASSWORD=env["DATAPILOT_ADMIN_PASSWORD"],
        DATAPILOT_P16_OUTPUT="/evidence",
        DATAPILOT_P14_OUTPUT="/evidence",
        DATAPILOT_P15_OUTPUT="/evidence",
    )
    if suite in DEDICATED:
        env["DATAPILOT_P16_REHEARSAL"] = suite
    if suite == "restart":
        env["DATAPILOT_P16_RESTART"] = "/evidence"
    args = [
        *DOCKER,
        "run",
        "--rm",
        "--pull=never",
        "--network",
        network,
        "--workdir",
        "/app/run",
        "-v",
        f"{base / 'source'}:/app/run:ro",
        "-v",
        f"{out}:/evidence",
        "--entrypoint",
        "/app/.venv/bin/python",
    ]
    for key in env:
        if key.startswith(("DATAPILOT_", "PYTHON", "LANGSMITH_", "HF_", "TRANSFORMERS_")):
            args += ["-e", key]
    args += [image, "-B"]

    def run(label, *module):
        with (out / f"{label}.log").open("x", encoding="utf-8") as file:
            return subprocess.run(
                [*args, *module], env=env, stdout=file, stderr=subprocess.STDOUT, timeout=900
            ).returncode

    if (
        name in command("ps", "-a", "--format", "{{.Names}}").splitlines()
        or volume in command("volume", "ls", "--format", "{{.Name}}").splitlines()
    ):
        raise RuntimeError(f"Rehearsal resources already exist for {name}")
    if run("python", "--version") or not (out / "python.log").read_text().startswith(
        f"Python {version[0]}.{version[1:]}."
    ):
        raise RuntimeError(f"Unexpected Python version in {image}")
    command("volume", "create", "--label", f"datapilot.synthetic.test={prefix}", volume)
    try:
        command(
            "run",
            "-d",
            "--pull=never",
            "--name",
            name,
            "--network",
            network,
            "--label",
            f"datapilot.synthetic.test={prefix}",
            "-e",
            f"POSTGRES_DB={database}",
            "-e",
            "POSTGRES_PASSWORD",
            "-e",
            "POSTGRES_INITDB_ARGS=--auth-host=scram-sha-256",
            "-v",
            f"{volume}:/var/lib/postgresql/data",
            PG,
            env=env,
        )
        for _ in range(60):
            probe = subprocess.run(
                [
                    *DOCKER,
                    "exec",
                    name,
                    "pg_isready",
                    "-h",
                    "127.0.0.1",
                    "-U",
                    "postgres",
                    "-d",
                    database,
                ],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.STDOUT,
                timeout=10,
            )
            if probe.returncode == 0:
                break
            time.sleep(1)
        else:
            raise RuntimeError("P16 disposable PG did not become ready")
        version_num = command(
            "exec",
            name,
            "psql",
            "-U",
            "postgres",
            "-d",
            database,
            "-Atc",
            "SHOW server_version_num",
        )
        assert version_num.startswith("17")
        if run("db-init", "-m", "datapilot.cli", "db-init"):
            raise RuntimeError(f"Database initialization failed; see {out / 'db-init.log'}")
        code = run(
            "pytest",
            "-m",
            "pytest",
            TESTS[suite],
            "-m",
            "integration and not live and p16"
            if suite in DEDICATED
            else "integration and not live",
            "--tb=short",
            "-vv",
            "-p",
            "no:cacheprovider",
            "--junitxml=/evidence/junit.xml",
        )
        xml = out / "junit.xml"
        counts = {}
        if xml.is_file():
            xml_suite = ET.parse(xml).getroot().find("testsuite")
            counts = {
                key: int(xml_suite.attrib[key])
                for key in ("tests", "failures", "errors", "skipped")
            }
        if not counts.get("tests") or counts.get("skipped"):
            code = code or 1
        dump(
            out / "RESULT.json",
            {
                "exit_code": code,
                "counts": counts,
                "postgres_version_num": int(version_num),
                "external_provider_calls": 0,
                "suite_seeds_synthetic_saas": suite == "provider",
                "source_sha256": sha(base / "SOURCE.json"),
                "junit_sha256": sha(xml) if xml.is_file() else None,
            },
        )
        print(f"P16 {suite} {version} exit {code}: {counts}", flush=True)
        return code
    finally:
        if name in command("ps", "-a", "--format", "{{.Names}}").splitlines():
            label = command(
                "inspect", "--format", '{{index .Config.Labels "datapilot.synthetic.test"}}', name
            )
            if label != prefix:
                raise RuntimeError("PostgreSQL container does not belong to this rehearsal")
            command("stop", name)
            assert command("inspect", "--format", "{{.State.Running}}", name) == "false"
            dump(out / "CLEANUP.json", {"container_stopped": True, "volume_retained": True})


def snapshot(checkout):
    sources = {ROOT / name for name in INPUTS}
    for directory in ("src/datapilot", "migrations", "tests"):
        sources.update((ROOT / directory).rglob("*.py"))
    sources.update(
        path
        for path in (ROOT / "tests/fixtures").rglob("*")
        if path.is_file() and "__pycache__" not in path.parts
    )
    manifest = {}
    for origin in sorted(sources):
        relative = origin.relative_to(ROOT)
        if not origin.is_file() or origin.resolve() != ROOT / relative:
            raise ValueError(f"Expected a regular in-tree source file: {relative}")
        target = checkout / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(origin, target)
        manifest[relative.as_posix()] = sha(target)
    return manifest


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("attempt", help="New local attempt ID, for example r1")
    parser.add_argument("subnet", type=IPv4Network, help="Unused private Docker /28 subnet")
    parser.add_argument("suite", choices=TESTS)
    parser.add_argument("versions", metavar="PYTHON", nargs="*", help="311 or 313")
    parser.add_argument("--image", help="Locally built immutable Python image ID for one version")
    args = parser.parse_args(argv)
    versions = args.versions or (["313"] if args.suite == "restart" else list(IMAGES))
    if not re.fullmatch(r"r[1-9][0-9]?", args.attempt):
        parser.error("attempt must be r1 through r99")
    if not args.subnet.is_private or args.subnet.prefixlen != 28:
        parser.error("subnet must be an unused private IPv4 /28")
    if len(set(versions)) != len(versions) or not set(versions) <= IMAGES.keys():
        parser.error("choose 311, 313, or both")
    if args.image and (len(versions) != 1 or not re.fullmatch(r"sha256:[a-f0-9]{64}", args.image)):
        parser.error("--image requires one Python version and a full local sha256 image ID")
    if args.suite == "restart" and len(versions) != 1:
        parser.error("restart requires a single Python version")
    images = {version: args.image or IMAGES[version] for version in versions}
    for image in (*images.values(), PG):
        command("image", "inspect", "--format", "{{.Id}}", image)

    suite = args.suite
    base = OUT / f"{suite}-{args.attempt}"
    base.mkdir(parents=True)
    checkout = base / "source"
    manifest = snapshot(checkout)
    if suite == "study":
        copy_bge(checkout)
        manifest.update({(BGE / name).as_posix(): value for name, value in BGE_FILES.items()})
    dump(base / "SOURCE.json", manifest)
    prefix = f"datapilot-p16-release-{suite}-{args.attempt}"
    network = prefix + "-isolated"
    command("network", "create", "--internal", "--subnet", str(args.subnet), network)
    if command("network", "inspect", "--format", "{{.Internal}}", network) != "true":
        raise RuntimeError("P16 rehearsal requires an internal Docker network")
    dump(
        base / "SELECTION.json",
        {
            "source_sha256": sha(base / "SOURCE.json"),
            "test": TESTS[suite],
            "suite": suite,
            "images": images,
            "pg": PG,
            "network": "internal",
            "probe_sha256": sha(Path(__file__)),
            "provider": "loopback_only",
            "seeded_synthetic_saas": suite == "provider",
        },
    )
    with ThreadPoolExecutor(max_workers=len(versions)) as pool:
        jobs = [
            pool.submit(lane, base, version, image, prefix, network, suite)
            for version, image in images.items()
        ]
        if suite == "restart":
            restart(base, prefix, versions[0], jobs[0])
        codes = [job.result() for job in jobs]
    assert all(sha(checkout / name) == value for name, value in manifest.items())
    return max(codes)


if __name__ == "__main__":
    raise SystemExit(main())
