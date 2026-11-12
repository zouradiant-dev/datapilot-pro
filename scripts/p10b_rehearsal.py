"""Run the P10B rehearsal against newly created PostgreSQL 17 cells only."""

import json
import re
import secrets
import shutil
import subprocess
import sys
import tempfile
import time
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from ipaddress import ip_address
from pathlib import Path
from uuid import UUID

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID
from p10a_tenant_admission import (
    BGE,
    BGE_FILES,
    DOCKER,
    LINUX,
    LINUX_ID,
    PG,
    ROLES,
    ROOT,
    command,
    dump,
    local_environment,
    seal_snapshot,
    sha,
    snapshot,
    tracked,
)

OUT = ROOT / "artifacts/p10b-rehearsal-20261110"
PREFIX = "datapilot-p10b-rehearsal-20261110"
CELLS = {
    "source": str(UUID(int=0xB101)),
    "target": str(UUID(int=0xB101)),
    "foreign": str(UUID(int=0xB102)),
}
TEST_FILES = (
    "tests/test_p10b_drill_postgres.py",
    "tests/test_p10b_lifecycle_postgres.py",
)
REQUIRED_EVIDENCE = {"P10B-LIFECYCLE.json", "P10B-RESTORE.json", "P10B-TLS.json"}
PYTEST_MARKER = "integration and p10b and not live"
TLS_QUERY = "?sslmode=verify-full&sslrootcert=/run/p10b-trust/ca.pem"
BOOT = (
    "set -eu\n"
    "install -d -o postgres -g postgres -m 700 /run/p10b-server\n"
    "install -o postgres -g postgres -m 600 /p10b-identity/server.key /run/p10b-server/server.key\n"
    "install -o postgres -g postgres -m 644 /p10b-identity/server.pem /run/p10b-server/server.pem\n"
    "exec /usr/local/bin/docker-entrypoint.sh postgres -c ssl=on "
    "-c ssl_cert_file=/run/p10b-server/server.pem -c ssl_key_file=/run/p10b-server/server.key "
    "-c ssl_min_protocol_version=TLSv1.2"
)
HBA = """
tmp=$(mktemp "$PGDATA/pg_hba.p10b.XXXXXX")
printf 'hostnossl all all all reject\nhostnossl replication all all reject\n' >"$tmp"
cat "$PGDATA/pg_hba.conf" >>"$tmp"
chmod 600 "$tmp"
mv "$tmp" "$PGDATA/pg_hba.conf"
"""
CLIENTS = r"""
set -eu
mkdir -p /clients/bin /clients/lib /clients/pgbin
for tool in pg_dump pg_restore; do
    exe="/usr/lib/postgresql/17/bin/$tool"
    test -x "$exe"
    cp -L "$exe" "/clients/pgbin/$tool"
    ldd "$exe" | awk '{for (i=1;i<=NF;i++) if ($i ~ /^\//) print $i}' | while read -r lib; do
        cp -L "$lib" "/clients/lib/${lib##*/}"
    done
    cat >"/clients/bin/$tool" <<'WRAPPER'
#!/bin/sh
set -eu
root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
set -- "$root"/lib/ld-linux-*.so.* "$@"
loader=$1
shift
exec "$loader" --library-path "$root/lib" "$root/pgbin/${0##*/}" "$@"
WRAPPER
    chmod 755 "/clients/bin/$tool"
    "/clients/bin/$tool" --version
done
"""


def certify(directory, names):
    start = datetime.now(UTC) - timedelta(minutes=10)
    end = start + timedelta(days=1)
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Synthetic P10B CA")])
    ca = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(start)
        .not_valid_after(end)
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .sign(key, hashes.SHA256())
    )
    trust = directory / "trust"
    trust.mkdir()
    (trust / "ca.pem").write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    for cell, host in names.items():
        identity = directory / cell
        identity.mkdir()
        leaf = rsa.generate_private_key(public_exponent=65537, key_size=2048)
        server = (
            x509.CertificateBuilder()
            .subject_name(x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, host)]))
            .issuer_name(name)
            .public_key(leaf.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(start)
            .not_valid_after(end)
            .add_extension(
                x509.SubjectAlternativeName(
                    [x509.DNSName(host), x509.IPAddress(ip_address("127.0.0.1"))]
                ),
                critical=False,
            )
            .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
            .sign(key, hashes.SHA256())
        )
        (identity / "server.pem").write_bytes(server.public_bytes(serialization.Encoding.PEM))
        (identity / "server.key").write_bytes(
            leaf.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
    (directory / "hba.sh").write_text(HBA.strip() + "\n", encoding="ascii", newline="\n")


def profile(container, name):
    database = "datapilot_test_p10b_" + ("foreign" if name == "foreign" else "cell")
    env = {}
    for role in ROLES:
        password = secrets.token_urlsafe(24)
        login = "postgres" if role == "admin" else "datapilot_" + role
        env[f"DATAPILOT_{role.upper()}_PASSWORD"] = password
        env[f"DATAPILOT_{role.upper()}_DATABASE_URL"] = (
            f"postgresql+psycopg://{login}:{password}@{container}:5432/{database}"
        )
    return {"database": database, "tenant_id": CELLS[name], "env": env}


def copy_source(checkout):
    manifest = snapshot(checkout)
    additions = tracked("--others", "--exclude-standard")
    for name in sorted(additions):
        if name.startswith(("tests/test_p10b_", "tests/p10b_", "scripts/p10b_")) and name.endswith(
            ".py"
        ):
            source, target = ROOT / name, checkout / name
            assert source.is_file() and not source.is_symlink()
            assert target.resolve().is_relative_to(checkout)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(source, target)
            manifest[name] = sha(target)
    return manifest


def run(attempt, *selectors):
    if not re.fullmatch(r"r[1-9]", attempt):
        raise ValueError("Choose a new r1 to r9 rehearsal identifier")
    selected = selectors or TEST_FILES
    if any(s.split("::", 1)[0] not in TEST_FILES for s in selected):
        raise ValueError("Select only approved P10B native tests")
    prefix = f"{PREFIX}-{attempt}"
    names = {name: f"{prefix}-{name}" for name in CELLS}
    network, tools_volume = f"{prefix}-isolated", f"{prefix}-pg17-tools"
    profiles = {name: profile(container, name) for name, container in names.items()}
    volumes = {f"{container}-data" for container in names.values()} | {tools_volume}
    assert not set(names.values()).intersection(
        command("ps", "-a", "--format", "{{.Names}}").splitlines()
    )
    assert not volumes.intersection(command("volume", "ls", "--format", "{{.Name}}").splitlines())
    assert network not in command("network", "ls", "--format", "{{.Name}}").splitlines()
    assert command("image", "inspect", "--format", "{{.Id}}", LINUX) == LINUX_ID
    assert command("image", "inspect", "--format", "{{.Id}}", PG) == PG.split("@")[1]

    OUT.mkdir(parents=True, exist_ok=True)
    base = OUT / attempt
    base.mkdir()
    checkout = base / "source"
    manifest = seal_snapshot(
        base, copy_source, "scripts/p10a_tenant_admission.py", "scripts/p10b_rehearsal.py"
    )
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
            "pg_transport": "verify-full with a fresh synthetic CA",
        },
    )
    baseline = local_environment()
    with tempfile.TemporaryDirectory(prefix=".tls-", dir=OUT) as location:
        certificates = Path(location)
        certify(certificates, names)
        command(
            "network",
            "create",
            "--internal",
            "--subnet",
            f"10.241.{80 + int(attempt[1])}.0/28",
            "--label",
            f"datapilot.synthetic.test={prefix}",
            network,
        )
        assert command("network", "inspect", "--format", "{{.Internal}}", network) == "true"

        def logged(label, env, *args, timeout=210):
            prefix_args = [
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
                "-v",
                f"{certificates / 'trust'}:/run/p10b-trust:ro",
                "-v",
                f"{tools_volume}:/clients:ro",
            ]
            for key in env:
                if key.startswith(
                    ("DATAPILOT_", "PYTHON", "LANGSMITH_", "HF_HUB_", "TRANSFORMERS_")
                ):
                    prefix_args += ["-e", key]
            python = "/app/.venv/bin/python"
            if label == "pytest":
                verify = (
                    "import hashlib,json,pathlib; p=pathlib.Path('/tmp/p10b-source'); "
                    "s=json.loads(pathlib.Path('/evidence/SOURCE.json').read_bytes()); "
                    "assert all(hashlib.sha256((p/f).read_bytes()).hexdigest()==v "
                    "for f,v in s.items()); "
                    f"b=p/{str(BGE.as_posix())!r}; "
                    "m=json.loads(pathlib.Path('/evidence/SELECTION.json').read_bytes()); "
                    "assert all(hashlib.sha256((b/f).read_bytes()).hexdigest()==v "
                    "for f,v in m['bge_files'].items())"
                )
                launcher = (
                    "set -eu; umask 077; mkdir /tmp/p10b-source; "
                    "cp -a /app/run/. /tmp/p10b-source/; cd /tmp/p10b-source; "
                    "export PYTHONPATH=/tmp/p10b-source/src:/tmp/p10b-source/scripts:"
                    "/tmp/p10b-source/tests; export PATH=/clients/bin:$PATH; "
                    f'{python} -I -B -c "$1"; shift; '
                    f'exec {python} -B -u "$@"'
                )
                prefix_args += ["--entrypoint", "/bin/sh", LINUX, "-c", launcher, "p10b", verify]
            else:
                prefix_args += ["--entrypoint", python, LINUX, "-B", "-u"]
            with (base / f"{label}.log").open("x", encoding="utf-8") as log:
                return subprocess.run(
                    [*prefix_args, *args],
                    env=env,
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    timeout=timeout,
                ).returncode

        def prepare(name):
            container, identity = names[name], profiles[name]
            env = {**baseline, **identity["env"]}
            env["POSTGRES_PASSWORD"] = env["DATAPILOT_ADMIN_PASSWORD"]
            for role in ROLES:
                env[f"DATAPILOT_{role.upper()}_DATABASE_URL"] += TLS_QUERY
            command(
                "volume",
                "create",
                "--label",
                f"datapilot.synthetic.test={prefix}",
                container + "-data",
            )
            command(
                "run",
                "-d",
                "--pull=never",
                "--name",
                container,
                "--network",
                network,
                "--network-alias",
                container + "-wrong-name",
                "--label",
                f"datapilot.synthetic.test={prefix}",
                "-e",
                f"POSTGRES_DB={identity['database']}",
                "-e",
                "POSTGRES_PASSWORD",
                "-e",
                "POSTGRES_INITDB_ARGS=--auth-host=scram-sha-256",
                "-v",
                f"{container}-data:/var/lib/postgresql/data",
                "-v",
                f"{certificates / name}:/p10b-identity:ro",
                "-v",
                f"{certificates / 'hba.sh'}:/docker-entrypoint-initdb.d/00-p10b-hba.sh:ro",
                "--entrypoint",
                "/bin/sh",
                PG,
                "-c",
                BOOT,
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
                        identity["database"],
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
                raise RuntimeError(f"Fresh {name} PostgreSQL did not become ready")
            if name == "target":
                bootstrap = env.copy()
                bootstrap["DATAPILOT_ADMIN_DATABASE_URL"] = env[
                    "DATAPILOT_ADMIN_DATABASE_URL"
                ].replace(f"/{identity['database']}?", "/postgres?")
                assert (
                    logged("target-db-role-bootstrap", bootstrap, "-m", "datapilot.cli", "db-init")
                    == 0
                )
                assert (
                    logged(
                        "target-connect-quarantine",
                        env,
                        "-c",
                        "import os,sqlalchemy as s; from psycopg import sql; "
                        "e=s.create_engine(os.environ['DATAPILOT_ADMIN_DATABASE_URL'],"
                        "hide_parameters=True); "
                        "c=e.connect().execution_options(isolation_level='AUTOCOMMIT'); "
                        "stmt=sql.SQL('REVOKE ALL ON DATABASE {} FROM PUBLIC'); "
                        "c.connection.driver_connection.execute("
                        "stmt.format(sql.Identifier(c.engine.url.database))); "
                        "c.close(); e.dispose()",
                    )
                    == 0
                )
                return
            for action in ("db-init", "migrate"):
                assert logged(f"{name}-{action}", env, "-m", "datapilot.cli", action) == 0
            env["DATAPILOT_P10B_TENANT_ID"] = identity["tenant_id"]
            assert (
                logged(
                    f"{name}-bind",
                    env,
                    "-c",
                    "import os; from datapilot.db.tenant_cell import bind_cell; "
                    "bind_cell(os.environ['DATAPILOT_OWNER_DATABASE_URL'], "
                    "os.environ['DATAPILOT_P10B_TENANT_ID'])",
                )
                == 0
            )
            for action in ("runtime-init", "seed", "health"):
                assert logged(f"{name}-{action}", env, "-m", "datapilot.cli", action) == 0

        stopped = {}
        try:
            command(
                "volume", "create", "--label", f"datapilot.synthetic.test={prefix}", tools_volume
            )
            clients = command(
                "run",
                "--rm",
                "--pull=never",
                "--network",
                "none",
                "-v",
                f"{tools_volume}:/clients",
                "--entrypoint",
                "/bin/sh",
                PG,
                "-c",
                CLIENTS,
            )
            assert len(re.findall(r"pg_(?:dump|restore) \(PostgreSQL\) 17\.", clients)) == 2
            (base / "PG-CLIENTS.txt").write_text(clients + "\n", encoding="utf-8")
            with ThreadPoolExecutor(max_workers=len(CELLS)) as workers:
                list(workers.map(prepare, CELLS))
            print(
                "P10B source, quarantined restore target and foreign PostgreSQL cell ready",
                flush=True,
            )
            env = {**baseline, **profiles["foreign"]["env"]}
            env["DATAPILOT_P10B_CELLS"] = json.dumps(profiles, separators=(",", ":"))
            env["DATAPILOT_P10B_OUTPUT"] = "/evidence"
            env["DATAPILOT_RUN_P10B_TESTS"] = "1"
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
                timeout=3600,
            )
            assert all(sha(checkout / file) == identity for file, identity in manifest.items())
            xml = base / "junit.xml"
            counts = {}
            if xml.is_file():
                suite = ET.parse(xml).getroot().find("testsuite")
                if suite is not None:
                    counts = {
                        key: int(suite.attrib[key])
                        for key in ("tests", "failures", "errors", "skipped")
                    }
                    counts["passed"] = counts["tests"] - sum(
                        counts[k] for k in ("failures", "errors", "skipped")
                    )
            evidence = {p.name: sha(p) for p in base.glob("P10B-*.json")}
            if (
                not counts.get("passed")
                or counts.get("skipped")
                or (not selectors and not REQUIRED_EVIDENCE <= evidence.keys())
            ):
                code = code or 1
            dump(
                base / "RESULT.json",
                {
                    "exit_code": code,
                    "source_sha256": sha(base / "SOURCE.json"),
                    "junit_sha256": sha(xml) if xml.is_file() else None,
                    "test_counts": counts,
                    "drill_evidence": evidence,
                    "elapsed_seconds": round(time.monotonic() - started, 2),
                    "external_provider_calls": 0,
                    "existing_data_migrated": False,
                },
            )
            print(f"P10B pytest exit {code}", flush=True)
            return code
        finally:
            existing = command("ps", "-a", "--format", "{{.Names}}").splitlines()
            for name, container in names.items():
                if container in existing:
                    assert (
                        command(
                            "inspect",
                            "--format",
                            '{{index .Config.Labels "datapilot.synthetic.test"}}',
                            container,
                        )
                        == prefix
                    )
                    if command("inspect", "--format", "{{.State.Running}}", container) == "true":
                        command("stop", container)
                    stopped[name] = (
                        command("inspect", "--format", "{{.State.Running}}", container) == "false"
                    )
            dump(base / "CLEANUP.json", {"cells_stopped": stopped, "volumes_retained": True})


if __name__ == "__main__":
    raise SystemExit(run(*sys.argv[1:]))
