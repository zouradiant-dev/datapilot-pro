"""Recover a named WAL restore point in an isolated PostgreSQL 17 test cluster."""

import argparse
import hashlib
import json
import os
import secrets
import subprocess
import time
from ipaddress import ip_network
from pathlib import Path

from p10a_tenant_admission import read_release_manifest

PG = (
    "pgvector/pgvector:0.8.6-pg17@"
    "sha256:cf134a767f474095eeba57e0117be8e568e011a63f33fbf252f14c9b760f8e6f"
)
PGDATA = "/var/lib/postgresql/data"
DATABASE = "datapilot_test_p10b_pitr"
LABEL = "datapilot.synthetic.p10b"
DOCKER = ("docker", "--context", "desktop-linux")


def docker(*args, env=None, timeout=60):
    return subprocess.run(
        [*DOCKER, *args],
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
        timeout=timeout,
    ).stdout.strip()


def psql(container, sql):
    return docker(
        "exec",
        "--user",
        "postgres",
        container,
        "psql",
        "-XAt",
        "--no-password",
        "--set",
        "ON_ERROR_STOP=1",
        "--dbname",
        DATABASE,
        "--command",
        sql,
        timeout=8,
    )


def wait_for(check, *, seconds=90):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        try:
            if result := check():
                return result
        except (subprocess.CalledProcessError, subprocess.TimeoutExpired):
            pass
        time.sleep(0.5)
    raise TimeoutError("Synthetic PostgreSQL check did not complete")


def unique(names, object_type):
    command = ("ps", "-a") if object_type == "container" else (object_type, "ls")
    existing = set(
        docker(
            *command, "--format", "{{.Names}}" if object_type == "container" else "{{.Name}}"
        ).splitlines()
    )
    if existing.intersection(names):
        raise ValueError("Synthetic rehearsal requires unused resource names")


def rehearse(attempt, evidence):
    scope = f"datapilot-p10b-pitr-20261110-r{attempt}"
    source, target, base, wal, network = (
        f"{scope}-{suffix}" for suffix in ("source", "target", "base", "wal", "net")
    )
    source_disk = source + "-data"
    unique((source, target), "container")
    unique((source_disk, base, wal), "volume")
    unique((network,), "network")
    docker("image", "inspect", "--format", "{{.Id}}", PG)
    env = os.environ.copy()
    env["POSTGRES_PASSWORD"] = env["PGPASSWORD"] = secrets.token_urlsafe(32)
    cleanups = {}
    stage = "isolated_network"
    try:
        docker(
            "network",
            "create",
            "--internal",
            "--subnet",
            f"10.241.{90 + attempt}.0/28",
            "--label",
            f"{LABEL}={scope}",
            network,
        )
        stage = "isolated_storage"
        for volume in (source_disk, base, wal):
            docker("volume", "create", "--label", f"{LABEL}={scope}", volume)
        docker(
            "run",
            "--rm",
            "--pull=never",
            "--network",
            "none",
            "-v",
            f"{base}:/base",
            "-v",
            f"{wal}:/archive",
            "--entrypoint",
            "chown",
            PG,
            "postgres:postgres",
            "/base",
            "/archive",
        )
        stage = "physical_backup"
        docker(
            "run",
            "-d",
            "--pull=never",
            "--name",
            source,
            "--label",
            f"{LABEL}={scope}",
            "--network",
            network,
            "-e",
            f"POSTGRES_DB={DATABASE}",
            "-e",
            "POSTGRES_PASSWORD",
            "-e",
            "POSTGRES_INITDB_ARGS=--auth-host=scram-sha-256",
            "-v",
            f"{source_disk}:{PGDATA}",
            "-v",
            f"{wal}:/archive",
            PG,
            "-c",
            "archive_mode=on",
            "-c",
            "wal_level=replica",
            "-c",
            "listen_addresses=*",
            "-c",
            "archive_command=test ! -f /archive/%f && cp %p /archive/%f",
            env=env,
        )
        wait_for(lambda: psql(source, "SELECT current_setting('listen_addresses')") == "*")
        subnet = str(
            ip_network(
                docker(
                    "network", "inspect", "--format", "{{(index .IPAM.Config 0).Subnet}}", network
                )
            )
        )
        docker(
            "exec",
            "--user",
            "postgres",
            source,
            "sh",
            "-c",
            'printf "\\nhost replication postgres %s scram-sha-256\\n" "$1"'
            ' >> "$PGDATA/pg_hba.conf"',
            "p10b",
            subnet,
        )
        assert psql(source, "SELECT pg_reload_conf()") == "t"
        wait_for(
            lambda: (
                psql(
                    source,
                    "SELECT count(*) FROM pg_hba_file_rules "
                    "WHERE type='host' AND database=ARRAY['replication'] "
                    "AND user_name=ARRAY['postgres'] AND error IS NULL",
                )
                == "1"
            )
        )
        psql(
            source,
            "CREATE TABLE drill_events (id integer PRIMARY KEY, committed_at timestamptz NOT NULL);"
            "INSERT INTO drill_events VALUES (1,clock_timestamp())",
        )
        backup_start = time.monotonic()
        docker(
            "run",
            "--rm",
            "--pull=never",
            "--network",
            network,
            "--user",
            "postgres",
            "-v",
            f"{base}:/base",
            "-e",
            "PGPASSWORD",
            "--entrypoint",
            "pg_basebackup",
            PG,
            "--host",
            source,
            "--username",
            "postgres",
            "--pgdata",
            "/base",
            "--wal-method=stream",
            "--checkpoint=fast",
            "--manifest-checksums=SHA256",
            "--no-password",
            env=env,
            timeout=120,
        )
        docker(
            "run",
            "--rm",
            "--pull=never",
            "--network",
            "none",
            "--user",
            "postgres",
            "-v",
            f"{base}:/base:ro",
            "--entrypoint",
            "pg_verifybackup",
            PG,
            "/base",
        )
        backup_seconds = time.monotonic() - backup_start

        stage = "archive_restore_point"
        psql(source, "INSERT INTO drill_events VALUES (2,clock_timestamp())")
        name = "p10b_verified_cut"
        wal_file = psql(source, f"SELECT pg_walfile_name(pg_create_restore_point('{name}'))")
        psql(source, "INSERT INTO drill_events VALUES (3,clock_timestamp())")
        assert psql(source, "SELECT array_agg(id ORDER BY id) FROM drill_events") == "{1,2,3}"
        exposure = float(
            psql(
                source,
                "SELECT extract(epoch FROM max(committed_at)-min(committed_at)) "
                "FROM drill_events WHERE id IN (2,3)",
            )
        )
        psql(source, "SELECT pg_switch_wal()")

        def archived():
            docker("exec", source, "test", "-s", f"/archive/{wal_file}")
            return True

        wait_for(archived)

        stage = "target_restore"
        restore_start = time.monotonic()
        docker(
            "run",
            "--rm",
            "--pull=never",
            "--network",
            "none",
            "--user",
            "postgres",
            "-v",
            f"{base}:/base",
            "--entrypoint",
            "touch",
            PG,
            "/base/recovery.signal",
        )
        docker(
            "run",
            "-d",
            "--pull=never",
            "--name",
            target,
            "--label",
            f"{LABEL}={scope}",
            "--network",
            network,
            "-v",
            f"{base}:{PGDATA}",
            "-v",
            f"{wal}:/archive:ro",
            PG,
            "-c",
            "archive_mode=off",
            "-c",
            "hot_standby=on",
            "-c",
            "restore_command=cp /archive/%f %p",
            "-c",
            f"recovery_target_name={name}",
            "-c",
            "recovery_target_action=pause",
        )
        wait_for(
            lambda: (
                psql(
                    target,
                    "SELECT pg_is_in_recovery() AND pg_get_wal_replay_pause_state()='paused'",
                )
                == "t"
            )
        )
        assert psql(target, "SELECT array_agg(id ORDER BY id) FROM drill_events") == "{1,2}"
        assert docker("inspect", "--format", "{{json .HostConfig.PortBindings}}", target) in {
            "{}",
            "null",
        }
        evidence.update(
            status="passed",
            postgres_version_num=int(psql(target, "SHOW server_version_num")),
            image=PG,
            verified_base_backup=True,
            named_restore_point=name,
            archived_wal=wal_file,
            restore_paused_read_only=True,
            source_rows=3,
            recovered_rows=2,
            committed_after_cut_rows_omitted=1,
            last_pre_to_post_cut_seconds=exposure,
            base_backup_verify_seconds=round(backup_seconds, 3),
            recovery_start_to_verified_seconds=round(time.monotonic() - restore_start, 3),
        )
    except Exception as exc:
        evidence.update(status="failed", stage=stage, error=type(exc).__name__)
    finally:
        for container in (target, source):
            if container not in docker("ps", "-a", "--format", "{{.Names}}").splitlines():
                continue
            if (
                docker("inspect", "--format", f'{{{{index .Config.Labels "{LABEL}"}}}}', container)
                != scope
            ):
                raise RuntimeError("Unexpected synthetic container ownership")
            if docker("inspect", "--format", "{{.State.Running}}", container) == "true":
                docker("stop", container)
            cleanups[container] = (
                docker("inspect", "--format", "{{.State.Running}}", container) == "false"
            )
        evidence["containers_stopped"] = cleanups
        evidence["synthetic_volumes_retained"] = True


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("attempt", type=int, choices=range(1, 10))
    args = parser.parse_args()
    path = Path(__file__).resolve().parents[1] / "artifacts" / "p10b-pitr-20261110"
    path.mkdir(parents=True, exist_ok=True)
    evidence = {"external_provider_calls": 0, "existing_data_used": False}
    with (path / f"r{args.attempt}.json").open("x", encoding="utf-8") as output:
        try:
            candidate = read_release_manifest(
                "scripts/p10a_tenant_admission.py", "scripts/p10b_pitr_drill.py"
            )
            if candidate is not None:
                _, raw, _ = candidate
                evidence["source_sha256"] = hashlib.sha256(raw).hexdigest()
            rehearse(args.attempt, evidence)
        except Exception as exc:
            evidence.update(status="failed", error=type(exc).__name__)
        json.dump(evidence, output, indent=2, sort_keys=True)
        output.write("\n")
    print(json.dumps(evidence, sort_keys=True))
    return 0 if evidence["status"] == "passed" else 1


if __name__ == "__main__":
    raise SystemExit(main())
