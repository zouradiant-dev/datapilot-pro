"""Read-only checks for trusted PostgreSQL transport and container port exposure."""

from ipaddress import ip_address
from pathlib import Path

import psycopg
from sqlalchemy.engine import make_url

TLS_VERSIONS = {"TLSv1.2", "TLSv1.3"}
TLS_OPTIONS = {"sslmode", "sslrootcert", "ssl_min_protocol_version"}
APP_ROLES = {
    "datapilot_web",
    "datapilot_runtime",
    "datapilot_reader",
    "datapilot_upload_reader",
    "datapilot_rag_reader",
    "datapilot_ingest",
    "datapilot_registry",
    "datapilot_rag_ingest",
    "datapilot_maintenance",
}


def checked_tls_options(url):
    options = url.query
    if (
        set(options) - TLS_OPTIONS
        or options.get("sslmode") != "verify-full"
        or not isinstance(options.get("sslrootcert"), str)
        or not Path(options["sslrootcert"]).is_absolute()
        or options.get("ssl_min_protocol_version", "TLSv1.2") not in TLS_VERSIONS
    ):
        raise ValueError("Use verify-full with an explicit trusted CA and TLS 1.2 or newer")
    return options


def probe_pg_transport(dsn):
    url = make_url(dsn)
    options = checked_tls_options(url)
    if (
        url.drivername != "postgresql+psycopg"
        or url.username not in APP_ROLES
        or not (url.host and url.database and url.password)
    ):
        raise ValueError("Use an explicit unprivileged application role")
    try:
        with psycopg.connect(
            host=url.host,
            port=url.port or 5432,
            dbname=url.database,
            user=url.username,
            password=url.password,
            connect_timeout=5,
            options="-c default_transaction_read_only=on",
            gssencmode="disable",
            **options,
        ) as conn:
            row = conn.execute(
                "SELECT ssl,version,rolsuper OR rolbypassrls OR rolcreatedb "
                "OR rolcreaterole OR rolreplication OR EXISTS "
                "(SELECT 1 FROM pg_catalog.pg_auth_members WHERE member=r.oid), "
                "current_setting('transaction_read_only') "
                "FROM pg_catalog.pg_stat_ssl s, pg_catalog.pg_roles r "
                "WHERE s.pid=pg_backend_pid() AND r.rolname=session_user "
                "AND current_user=session_user"
            ).fetchone()
    except psycopg.Error:
        raise ValueError("PostgreSQL transport or role verification failed") from None
    if not row or not row[0] or row[1] not in TLS_VERSIONS or row[2] or row[3] != "on":
        raise ValueError("PostgreSQL transport or role verification failed")
    return {
        "role": url.username,
        "protocol": row[1],
        "certificate": "verify-full",
        "read_only": True,
    }


def check_port_exposure(compose, *, edge=None):
    """Accept normalized Compose JSON. Report only counts and never serialize the config."""
    services = compose["services"]
    if not services or (edge is not None and edge not in services):
        raise ValueError("Choose an explicit edge service in a nonempty deployment plan")
    published = 0
    for name, spec in services.items():
        if any(
            spec.get(field) for field in ("network_mode", "privileged", "devices", "cap_add")
        ) or (spec.get("pid") == "host" or spec.get("ipc") == "host"):
            raise ValueError("Deployment must use isolated container networking and privileges")
        for mount in spec.get("volumes", ()):
            if not isinstance(mount, dict) or any(
                str(mount.get(part, "")).replace("\\", "/").rstrip("/").endswith("/docker.sock")
                or "docker_engine" in str(mount.get(part, "")).casefold()
                for part in ("source", "target")
            ):
                raise ValueError("Unexpected container control socket mount")
        for port in spec.get("ports", ()):
            if not isinstance(port, dict) or port.get("protocol", "tcp") != "tcp":
                raise ValueError("Review normalized TCP publication entries")
            if edge is None:
                if not ip_address(port.get("host_ip", "0.0.0.0")).is_loopback:
                    raise ValueError("Local publications must bind to loopback")
            elif name != edge or str(port.get("published")) != "443":
                raise ValueError("Only the trusted edge may publish HTTPS")
            published += 1
    if edge is not None and not published:
        raise ValueError("The trusted edge requires a reviewed HTTPS publication")
    return {
        "services": len(services),
        "published_ports": published,
        "edge_443_publication": edge is not None,
    }


def main():
    import argparse
    import json
    import os
    import sys

    parser = argparse.ArgumentParser(description="Read-only DataPilot deployment preflight")
    commands = parser.add_subparsers(dest="check", required=True)
    compose = commands.add_parser(
        "compose", help="Read normalized Compose JSON from standard input"
    )
    compose.add_argument("--edge")
    pg = commands.add_parser("pg-tls")
    pg.add_argument("--dsn-env", default="DATAPILOT_P10B_AUDIT_DATABASE_URL")
    args = parser.parse_args()
    try:
        if args.check == "compose":
            limit = 2 * 1024**2
            data = sys.stdin.buffer.read(limit + 1)
            if len(data) > limit:
                raise ValueError("Configuration exceeds preflight limit")
            result = check_port_exposure(json.loads(data), edge=args.edge)
        else:
            result = probe_pg_transport(os.environ[args.dsn_env])
    except (KeyError, ValueError, TypeError, AttributeError):
        print(json.dumps({"status": "blocked", "check": args.check}))
        return 2
    print(json.dumps({"status": "passed", **result}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
