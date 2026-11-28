"""Bounded encrypted logical backup and reviewed restore to an offline PostgreSQL cell."""

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
from datetime import datetime
from ipaddress import ip_address
from pathlib import Path, PurePosixPath
from threading import Timer
from uuid import UUID

import psycopg
from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from psycopg.rows import dict_row
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

MAGIC = b"datapilot-p10b-logical-v1\x00"
MAX_PAYLOAD = 128 * 1024**2
MAX_MANIFEST = 4 * 1024**2
MAX_OBJECTS = 10000
PG_TIMEOUT = 120
OBJECT_DIRS = {"objects", "sources"}
OPERATOR = "datapilot-p10b-operator"
RESTORE_LOCK = 368035758643727188
WINDOWS_DEVICE = re.compile(
    r"(?:CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|COM[1-9¹²³]|LPT[1-9¹²³])", re.IGNORECASE
)


class BackupError(ValueError):
    """A redacted refusal from the trusted backup operator."""


def _sha(raw):
    return hashlib.sha256(raw).hexdigest()


def _json(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()


def _aad(tenant_id, key_id, key):
    try:
        tenant = UUID(tenant_id)
    except (ValueError, TypeError, AttributeError):
        raise BackupError("A canonical tenant UUID is required") from None
    if str(tenant) != tenant_id or not tenant.int:
        raise BackupError("A canonical tenant UUID is required")
    if not isinstance(key_id, str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", key_id):
        raise BackupError("A bounded key identifier is required")
    if not isinstance(key, bytes) or len(key) != 32:
        raise BackupError("A 32-byte archive encryption key is required")
    return MAGIC + tenant.bytes + key_id.encode("ascii")


def _full_path(value):
    path = Path(value).absolute()
    if path.resolve() != path:
        raise BackupError("Use an unaliased operator path")
    return path


def _relative_object(value):
    if not isinstance(value, str):
        raise BackupError("Invalid object path in archive")
    path = PurePosixPath(value)
    if (
        value != path.as_posix()
        or len(value) > 1024
        or len(path.parts) < 2
        or path.parts[0] not in OBJECT_DIRS
        or any(
            part in {".", ".."}
            or part.endswith((" ", "."))
            or WINDOWS_DEVICE.fullmatch(part.partition(".")[0].rstrip(" "))
            or re.search(r'[\x00-\x1f\\:<>?"|*]', part)
            for part in path.parts
        )
    ):
        raise BackupError("Invalid object path in archive")
    return path


def _read_regular(path, limit):
    if not stat.S_ISREG(path.lstat().st_mode):
        raise BackupError("Backup input must be a regular file")
    flags = os.O_RDONLY | getattr(os, "O_BINARY", 0)
    flags |= getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_size > limit:
            raise BackupError("Backup input exceeds limits or is not a regular file")
        content = stream.read(limit + 1)
        if len(content) != info.st_size or len(content) > limit:
            raise BackupError("Backup input size changed during the read")
        return content


def _objects(root, byte_limit):
    if not root.is_dir():
        raise BackupError("The trusted private source directory is missing")
    output = {}
    canonical = set()
    entries = 0
    for folder in sorted(OBJECT_DIRS):
        current = root / folder
        if not current.exists() and not current.is_symlink():
            continue
        if current.is_symlink() or not current.is_dir():
            raise BackupError("Backup object tree includes a non-directory or alias")
        for path in current.rglob("*"):
            entries += 1
            if entries > 2 * MAX_OBJECTS:
                raise BackupError("Backup object tree exceeds its entry limit")
            if path.is_symlink():
                raise BackupError("Backup object tree includes a link")
            if path.is_dir():
                continue
            name = _relative_object(path.relative_to(root).as_posix()).as_posix()
            if not path.is_file() or name.casefold() in canonical or len(output) >= MAX_OBJECTS:
                raise BackupError("Backup object tree violates path or count limits")
            data = _read_regular(path, byte_limit)
            byte_limit -= len(data)
            canonical.add(name.casefold())
            output[name] = data
    return dict(sorted(output.items()))


def _encode(tenant_id, key_id, source, snapshot_at, dump, objects):
    manifest = {
        "tenant_id": tenant_id,
        "key_id": key_id,
        "source": source,
        "snapshot_at": snapshot_at,
        "dump": {"size": len(dump), "sha256": _sha(dump)},
        "objects": [
            {"path": name, "size": len(raw), "sha256": _sha(raw)} for name, raw in objects.items()
        ],
    }
    raw = _json(manifest)
    size = 4 + len(raw) + len(dump) + sum(len(value) for value in objects.values())
    if len(raw) > MAX_MANIFEST or size > MAX_PAYLOAD:
        raise BackupError("Backup payload exceeds the local operator limit")
    return b"".join((len(raw).to_bytes(4, "big"), raw, dump, *objects.values())), manifest


def _decode(payload, tenant_id, key_id):
    size = int.from_bytes(payload[:4], "big")
    if not 0 < size <= MAX_MANIFEST:
        raise BackupError("Archive manifest is invalid")
    position = 4 + size
    try:
        manifest = json.loads(payload[4:position])
        if (
            manifest["tenant_id"] != tenant_id
            or manifest["key_id"] != key_id
            or len(manifest["objects"]) > MAX_OBJECTS
        ):
            raise BackupError("Archive identity does not match the trusted request")
        source = manifest["source"]
        if (
            not re.fullmatch(r"[0-9]+", source["system_id"])
            or type(source["database_oid"]) is not int
            or datetime.fromisoformat(manifest["snapshot_at"]).utcoffset() is None
        ):
            raise BackupError("Archive source identity is invalid")

        def read_member(entry):
            nonlocal position
            size = entry["size"]
            if type(size) is not int or not 0 <= size <= len(payload) - position:
                raise BackupError("Archive member length is invalid")
            value = payload[position : position + size]
            position += size
            if _sha(value) != entry["sha256"]:
                raise BackupError("Archive member checksum does not match")
            return value

        dump = read_member(manifest["dump"])
        if not dump.startswith(b"PGDMP"):
            raise BackupError("Archive lacks a PostgreSQL custom dump")
        objects = {}
        paths = set()
        for entry in manifest["objects"]:
            path = _relative_object(entry["path"])
            folded = path.as_posix().casefold()
            if folded in paths:
                raise BackupError("Archive contains colliding object paths")
            paths.add(folded)
            objects[path] = read_member(entry)
        if any(str(parent).casefold() in paths for path in objects for parent in path.parents):
            raise BackupError("Archive has conflicting file and directory paths")
        if position != len(payload):
            raise BackupError("Archive contains unexpected trailing content")
        return manifest, dump, objects
    except BackupError:
        raise
    except (KeyError, TypeError, ValueError):
        raise BackupError("Archive manifest is invalid") from None


def _load_archive(archive_path, tenant_id, key_id, key):
    aad = _aad(tenant_id, key_id, key)
    ciphertext = _read_regular(_full_path(archive_path), len(MAGIC) + 12 + MAX_PAYLOAD + 16)
    if not ciphertext.startswith(MAGIC) or len(ciphertext) < len(MAGIC) + 28:
        raise BackupError("Archive authentication failed")
    offset = len(MAGIC)
    nonce = ciphertext[offset : offset + 12]
    try:
        payload = AESGCM(key).decrypt(nonce, ciphertext[offset + 12 :], aad)
    except InvalidTag:
        raise BackupError("Archive authentication failed") from None
    manifest, dump, objects = _decode(payload, tenant_id, key_id)
    return _sha(ciphertext), manifest, dump, objects


def _archive_output(path, data):
    if not _trusted_directory(path.parent) or path.exists() or path.is_symlink():
        raise BackupError("Archive destination must be a new file in a trusted directory")
    # A same-filesystem hard link gives atomic publication without overwrite.
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".p10b-", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            stream.close()
            os.link(temporary, path)
        finally:
            temporary.unlink()


def _trusted_directory(path):
    return path.is_dir() and (os.name == "nt" or not path.stat().st_mode & 0o022)


def _connection(url):
    try:
        parsed = make_url(url)
    except (ArgumentError, ValueError):
        raise BackupError("Invalid operator database connection") from None
    if (
        parsed.drivername != "postgresql+psycopg"
        or not parsed.host
        or not re.fullmatch(r"[a-zA-Z0-9.:-]{1,255}", parsed.host)
        or not parsed.username
        or not parsed.password
        or not parsed.database
        or not re.fullmatch(r"[A-Za-z0-9_]{1,63}", parsed.database)
        or parsed.query.keys() - {"sslmode", "sslrootcert"}
    ):
        raise BackupError("Use a complete trusted PostgreSQL operator connection")
    isolated = parsed.host in {"127.0.0.1", "::1"} or (
        parsed.host.startswith("datapilot-p10b-")
        and parsed.database.startswith("datapilot_test_p10b_")
    )
    sslmode = parsed.query.get("sslmode", "verify-full")
    if sslmode != "verify-full" and not (sslmode == "disable" and isolated):
        raise BackupError("Remote backup operations require verified PostgreSQL TLS")
    sslrootcert = parsed.query.get("sslrootcert")
    if sslmode == "verify-full" and (
        not isinstance(sslrootcert, str) or not Path(sslrootcert).is_absolute()
    ):
        raise BackupError("Configure the trusted PostgreSQL TLS root certificate by absolute path")
    config = {
        "host": parsed.host,
        "port": parsed.port or 5432,
        "user": parsed.username,
        "password": parsed.password,
        "dbname": parsed.database,
        "sslmode": sslmode,
        "gssencmode": "disable",
        "application_name": OPERATOR,
        "connect_timeout": 5,
        "options": "-c statement_timeout=120s -c lock_timeout=5s",
    }
    if sslrootcert:
        config["sslrootcert"] = sslrootcert
    return config


def _connect(config):
    return psycopg.connect(**config, autocommit=True, row_factory=dict_row)


def _pin_peer(conn, config):
    try:
        hostaddr = str(ip_address(conn.info.hostaddr))
    except ValueError:
        raise BackupError("The operator requires a direct PostgreSQL TCP endpoint") from None
    # Retain the hostname for verify-full while preventing a second DNS resolution.
    return config | {"hostaddr": hostaddr}


def _identity(conn, config):
    identity = conn.execute(
        "SELECT s.system_identifier::text AS system_id, d.oid::bigint AS database_oid, "
        "current_database() AS database, current_setting('server_version_num')::int AS version, "
        "pg_catalog.host(inet_server_addr()) AS hostaddr, inet_server_port() AS port "
        "FROM pg_catalog.pg_control_system() s JOIN pg_catalog.pg_database d "
        "ON d.datname=current_database()"
    ).fetchone()
    if identity is None or identity["version"] // 10000 != 17:
        raise BackupError("Backup and restore require PostgreSQL 17")
    actual_host, actual_port = identity.pop("hostaddr"), identity.pop("port")
    if not actual_host or str(ip_address(actual_host)) != config["hostaddr"]:
        raise BackupError("The operator database must use a direct PostgreSQL address")
    if actual_port != config["port"]:
        raise BackupError("The operator database must use a direct PostgreSQL port")
    identity["endpoint_sha256"] = _sha(
        _json(
            {key: config[key] for key in ("host", "hostaddr", "port", "user", "dbname", "sslmode")}
        )
    )
    return identity


def _quiet(conn):
    if conn.execute(
        "SELECT 1 FROM pg_catalog.pg_stat_activity "
        "WHERE datname=current_database() AND pid<>pg_backend_pid() "
        "AND backend_type='client backend' LIMIT 1"
    ).fetchone():
        raise BackupError("Stop all other sessions in the operator database first")


def _marker(conn):
    row = conn.execute("SELECT tenant_id::text AS tenant FROM execution.p10a_cell").fetchone()
    return row["tenant"] if row else None


def _restore_target(conn, config, manifest, object_root):
    target = _identity(conn, config)
    if target["system_id"] == manifest["source"]["system_id"]:
        raise BackupError("Restore requires a different PostgreSQL cluster")
    _quiet(conn)
    occupied = conn.execute(
        """
        SELECT 1 FROM pg_catalog.pg_namespace
        WHERE nspname NOT IN ('public','pg_catalog','pg_toast','information_schema')
        UNION ALL
        SELECT 1 FROM pg_catalog.pg_depend
        WHERE refclassid='pg_catalog.pg_namespace'::regclass
          AND refobjid='public'::regnamespace
        UNION ALL
        SELECT 1 FROM pg_catalog.pg_extension WHERE extname<>'plpgsql'
        UNION ALL
        SELECT 1 FROM pg_catalog.pg_largeobject_metadata
        LIMIT 1
        """
    ).fetchone()
    if occupied:
        raise BackupError("Restore target database must be a fresh empty template0 database")
    if conn.execute(
        """
        SELECT 1 FROM pg_catalog.pg_roles
        WHERE rolcanlogin AND rolname<>session_user
          AND NOT rolsuper AND has_database_privilege(rolname,current_database(),'CONNECT')
        LIMIT 1
        """
    ).fetchone():
        raise BackupError("Revoke application and PUBLIC CONNECT from the offline restore target")
    if (
        not _trusted_directory(object_root.parent)
        or object_root.exists()
        or object_root.is_symlink()
    ):
        raise BackupError("Restore object directory must be a new path")
    return target


def _tools_env(config):
    env = {
        key: value
        for key, value in os.environ.items()
        if key.upper() in {"PATH", "SYSTEMROOT", "WINDIR", "TEMP", "TMP", "TMPDIR"}
    }
    names = {
        "host": "PGHOST",
        "hostaddr": "PGHOSTADDR",
        "port": "PGPORT",
        "user": "PGUSER",
        "password": "PGPASSWORD",
        "dbname": "PGDATABASE",
        "sslmode": "PGSSLMODE",
        "gssencmode": "PGGSSENCMODE",
        "sslrootcert": "PGSSLROOTCERT",
        "application_name": "PGAPPNAME",
        "connect_timeout": "PGCONNECT_TIMEOUT",
        "options": "PGOPTIONS",
    }
    env.update({names[key]: str(value) for key, value in config.items()})
    return env


def _program(name):
    program = shutil.which(name)
    if not program:
        raise BackupError("PostgreSQL 17 client utilities are required")
    version = subprocess.run(
        [program, "--version"],
        stdin=subprocess.DEVNULL,
        capture_output=True,
        check=False,
        timeout=5,
        env=_tools_env({}),
    )
    if version.returncode or not re.search(rb"PostgreSQL\) 17(?:\.|\s|$)", version.stdout):
        raise BackupError("PostgreSQL 17 client utilities are required")
    return program


def _dump(config, snapshot):
    with subprocess.Popen(
        [_program("pg_dump"), "--format=custom", "--no-password", f"--snapshot={snapshot}"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=_tools_env(config),
    ) as process:
        timer = Timer(PG_TIMEOUT, process.kill)
        timer.start()
        try:
            dump = process.stdout.read(MAX_PAYLOAD + 1)
            if len(dump) > MAX_PAYLOAD:
                process.kill()
                raise BackupError("PostgreSQL dump exceeds the local operator limit")
            if process.wait() or not dump.startswith(b"PGDMP"):
                raise BackupError("PostgreSQL custom dump did not complete")
            return dump
        finally:
            timer.cancel()


def _restore(config, dump):
    process = subprocess.run(
        [
            _program("pg_restore"),
            "--format=custom",
            "--single-transaction",
            "--exit-on-error",
            "--no-password",
            "--dbname=" + config["dbname"],
        ],
        input=dump,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        check=False,
        timeout=PG_TIMEOUT,
        env=_tools_env(config),
    )
    if process.returncode:
        raise BackupError("PostgreSQL restore did not complete")


def _summary(archive_sha, manifest):
    return {
        "archive_sha256": archive_sha,
        "tenant_id": manifest["tenant_id"],
        "key_id": manifest["key_id"],
        "snapshot_at": manifest["snapshot_at"],
        "objects": len(manifest["objects"]),
        "dump_sha256": manifest["dump"]["sha256"],
    }


def create_backup(
    source_url, tenant_id, object_root, archive_path, *, key_id, key, writers_stopped=False
):
    """Capture PG plus original object files while the trusted cell is quiesced."""
    if writers_stopped is not True:
        raise BackupError("Explicit database and object writer quiescence is required")
    aad = _aad(tenant_id, key_id, key)
    object_root, archive_path = _full_path(object_root), _full_path(archive_path)
    if archive_path.is_relative_to(object_root) or archive_path.exists():
        raise BackupError("Use a fresh archive path outside the source object directory")
    try:
        config = _connection(source_url)
        with _connect(config) as conn, conn.transaction():
            config = _pin_peer(conn, config)
            conn.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ READ ONLY")
            snapshot = conn.execute(
                "SELECT pg_export_snapshot() AS id, clock_timestamp() AS captured"
            ).fetchone()
            source = _identity(conn, config)
            _quiet(conn)
            if _marker(conn) != tenant_id:
                raise BackupError("Backup source tenant binding differs")
            before = _objects(object_root, MAX_PAYLOAD)
            dump = _dump(config, snapshot["id"])
            if _objects(object_root, MAX_PAYLOAD - len(dump)) != before:
                raise BackupError("Source object directory changed during backup")
            conn.execute("SELECT pg_catalog.pg_stat_clear_snapshot()")
            _quiet(conn)
            payload, manifest = _encode(
                tenant_id, key_id, source, snapshot["captured"].isoformat(), dump, before
            )
        nonce = os.urandom(12)
        archive = MAGIC + nonce + AESGCM(key).encrypt(nonce, payload, aad)
        _archive_output(archive_path, archive)
    except (psycopg.Error, OSError, subprocess.SubprocessError):
        raise BackupError("Backup could not be completed; details withheld") from None
    return {"status": "backed_up", **_summary(_sha(archive), manifest)}


def inspect_backup(archive_path, tenant_id, *, key_id, key):
    """Authenticate and verify an archive without publishing its data or opening a database."""
    try:
        archive_sha, manifest, _, _ = _load_archive(archive_path, tenant_id, key_id, key)
    except OSError:
        raise BackupError("Archive could not be read") from None
    return {"status": "verified", **_summary(archive_sha, manifest)}


def _plan(conn, config, manifest, archive_sha, object_root):
    target = _restore_target(conn, config, manifest, object_root)
    plan = {
        **_summary(archive_sha, manifest),
        "target": target,
        "object_root_sha256": _sha(os.fsencode(object_root)),
    }
    return {**plan, "plan_sha256": _sha(_json(plan))}


def plan_restore(target_url, tenant_id, object_root, archive_path, *, key_id, key):
    """Read-only preflight for an exact encrypted archive and a quarantined destination."""
    try:
        archive_sha, manifest, _, _ = _load_archive(archive_path, tenant_id, key_id, key)
        config = _connection(target_url)
        with _connect(config) as conn:
            config = _pin_peer(conn, config)
            return _plan(conn, config, manifest, archive_sha, _full_path(object_root))
    except (psycopg.Error, OSError, subprocess.SubprocessError):
        raise BackupError("Restore preflight failed; details withheld") from None


def restore_backup(
    target_url,
    tenant_id,
    object_root,
    archive_path,
    *,
    key_id,
    key,
    reviewed=False,
    confirm_hash=None,
):
    """Restore only to the reviewed empty clone, which remains offline for reconciliation."""
    if reviewed is not True or not isinstance(confirm_hash, str):
        raise BackupError("Explicit review of the current restore plan is required")
    try:
        archive_sha, manifest, dump, objects = _load_archive(archive_path, tenant_id, key_id, key)
        config = _connection(target_url)
        object_root = _full_path(object_root)
        with _connect(config) as conn:
            config = _pin_peer(conn, config)
            if not conn.execute(
                "SELECT pg_try_advisory_lock(%s) AS ok", (RESTORE_LOCK,)
            ).fetchone()["ok"]:
                raise BackupError("The restore target is already reserved")
            plan = _plan(conn, config, manifest, archive_sha, object_root)
            if confirm_hash != plan["plan_sha256"]:
                raise BackupError("Restore plan changed; review the exact archive and target again")
            object_root.mkdir(mode=0o700)
            _restore(config, dump)
            if _marker(conn) != tenant_id:
                raise BackupError("Restored tenant binding differs; keep the clone offline")
            for path, data in objects.items():
                destination = object_root.joinpath(*path.parts)
                destination.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
                with os.fdopen(os.open(destination, flags, 0o600), "wb") as stream:
                    stream.write(data)
                    stream.flush()
                    os.fsync(stream.fileno())
            if {
                PurePosixPath(name): data
                for name, data in _objects(object_root, MAX_PAYLOAD).items()
            } != objects:
                raise BackupError("Restored objects differ; keep the clone offline")
    except (psycopg.Error, OSError, subprocess.SubprocessError):
        raise BackupError("Restore did not complete; keep the clone offline") from None
    return {"status": "restored_offline", **plan}


def _key_file(value):
    path = _full_path(value)
    if os.name != "nt" and path.stat().st_mode & 0o077:
        raise BackupError("Archive key must be stored with operator-only permissions")
    return _read_regular(path, 32)


def main():
    parser = argparse.ArgumentParser(description="DataPilot trusted encrypted backup operator")
    parser.add_argument("action", choices=("create", "inspect", "plan-restore", "restore"))
    parser.add_argument("--tenant-id", required=True)
    parser.add_argument("--key-id", required=True)
    parser.add_argument("--archive", type=Path, required=True)
    parser.add_argument("--object-root", type=Path)
    parser.add_argument("--writers-stopped", action="store_true")
    parser.add_argument("--reviewed", action="store_true")
    parser.add_argument("--confirm-hash")
    args = parser.parse_args()
    try:
        key = _key_file(os.environ["DATAPILOT_P10B_KEY_FILE"])
        kwargs = {"key_id": args.key_id, "key": key}
        if args.action == "inspect":
            result = inspect_backup(args.archive, args.tenant_id, **kwargs)
        else:
            if args.object_root is None:
                raise BackupError("A trusted object root is required")
            url = os.environ["DATAPILOT_P10B_DATABASE_URL"]
            inputs = (url, args.tenant_id, args.object_root, args.archive)
            if args.action == "create":
                result = create_backup(*inputs, **kwargs, writers_stopped=args.writers_stopped)
            elif args.action == "plan-restore":
                result = plan_restore(*inputs, **kwargs)
            else:
                result = restore_backup(
                    *inputs, **kwargs, reviewed=args.reviewed, confirm_hash=args.confirm_hash
                )
    except BackupError as exc:
        print(json.dumps({"status": "blocked", "reason": str(exc)}))
        return 2
    except (KeyError, OSError):
        print(json.dumps({"status": "blocked", "reason": "Operator configuration unavailable"}))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
