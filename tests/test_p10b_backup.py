"""Zero-paid unit controls for the trusted logical backup envelope and restore review."""

import os
from contextlib import nullcontext
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

from datapilot.operations import backup

TENANT = "00000000-0000-0000-0000-00000000a101"
OTHER_TENANT = "00000000-0000-0000-0000-00000000b101"
SOURCE = {
    "system_id": "100",
    "database_oid": 17000,
    "database": "synthetic_source",
    "version": 170011,
    "endpoint_sha256": "a" * 64,
}
TARGET = SOURCE | {"system_id": "200", "database": "synthetic_target"}
SOURCE_URL = (
    "postgresql+psycopg://postgres:synthetic-password@127.0.0.1:55432/synthetic_source"
    "?sslmode=disable"
)
TARGET_URL = SOURCE_URL.replace("55432/synthetic_source", "55433/synthetic_target")
KEY = bytes(range(32))
KEY_ID = "drill-test-key"
DUMP = b"PGDMP simulated PostgreSQL content which must never appear outside ciphertext"
OBJECT = b"simulated private original business document"


class Connection:
    info = SimpleNamespace(hostaddr="127.0.0.1")

    def transaction(self):
        return nullcontext()

    def execute(self, query, params=None):
        result = (
            {"id": "synthetic-snapshot", "captured": datetime.now(UTC)}
            if "pg_export_snapshot" in query
            else {"ok": True}
        )
        return SimpleNamespace(fetchone=lambda: result)


@pytest.fixture
def source_files(tmp_path):
    root = tmp_path / "cell"
    for path in ("objects/test", "sources"):
        (root / path).mkdir(parents=True)
    (root / "objects/test/upload.csv").write_bytes(OBJECT)
    (root / "sources/digest.csv").write_bytes(OBJECT)
    (root / "host.json").write_text("SYNTHETIC_PRIVATE_HOST_KEY", encoding="utf-8")
    return root


@pytest.fixture
def fake_pg(monkeypatch):
    monkeypatch.setattr(backup, "_connect", lambda config: nullcontext(Connection()))
    monkeypatch.setattr(backup, "_identity", lambda conn, config: SOURCE)
    monkeypatch.setattr(backup, "_quiet", lambda conn: None)
    monkeypatch.setattr(backup, "_marker", lambda conn: TENANT)
    monkeypatch.setattr(backup, "_dump", lambda config, snapshot: DUMP)


@pytest.fixture
def archive(source_files, fake_pg, tmp_path):
    path = tmp_path / "cell.dpbackup"
    backup.create_backup(
        SOURCE_URL, TENANT, source_files, path, key_id=KEY_ID, key=KEY, writers_stopped=True
    )
    return path


def test_archive_is_authenticated_and_content_remains_private(archive, source_files):
    raw = archive.read_bytes()
    for marker in (DUMP, OBJECT, b"upload.csv", b"SYNTHETIC_PRIVATE_HOST_KEY"):
        assert marker not in raw
    info = backup.inspect_backup(archive, TENANT, key_id=KEY_ID, key=KEY)
    assert info["objects"] == 2
    assert info["archive_sha256"] == backup._sha(raw)
    assert info["dump_sha256"] == backup._sha(DUMP)
    second = archive.with_name("second.dpbackup")
    backup.create_backup(
        SOURCE_URL, TENANT, source_files, second, key_id=KEY_ID, key=KEY, writers_stopped=True
    )
    assert (
        raw[len(backup.MAGIC) : len(backup.MAGIC) + 12]
        != second.read_bytes()[len(backup.MAGIC) : len(backup.MAGIC) + 12]
    )
    with pytest.raises(backup.BackupError, match="fresh archive"):
        backup.create_backup(
            SOURCE_URL, TENANT, source_files, archive, key_id=KEY_ID, key=KEY, writers_stopped=True
        )
    assert archive.read_bytes() == raw


@pytest.mark.parametrize("changed", ["key", "key-id", "tenant", "ciphertext", "truncated"])
def test_archive_rejected_before_target_connection(archive, changed, monkeypatch):
    key, key_id, tenant = KEY, KEY_ID, TENANT
    if changed == "key":
        key = b"x" * 32
    elif changed == "key-id":
        key_id = "unknown-test-id"
    elif changed == "tenant":
        tenant = OTHER_TENANT
    elif changed == "ciphertext":
        raw = bytearray(archive.read_bytes())
        raw[-2] ^= 1
        archive.write_bytes(raw)
    else:
        archive.write_bytes(archive.read_bytes()[:-16])
    monkeypatch.setattr(backup, "_connect", lambda config: pytest.fail("Target was contacted"))
    target = archive.parent / "unused"
    with pytest.raises(backup.BackupError, match="authentication"):
        backup.plan_restore(TARGET_URL, tenant, target, archive, key_id=key_id, key=key)
    assert not target.exists()


def test_changed_files_and_missing_quiescence_block_publication(source_files, fake_pg, monkeypatch):
    archive = source_files.parent / "archive.dpbackup"
    with pytest.raises(backup.BackupError, match="quiescence"):
        backup.create_backup(SOURCE_URL, TENANT, source_files, archive, key_id=KEY_ID, key=KEY)

    def change_object(config, snapshot):
        (source_files / "objects/test/upload.csv").write_bytes(b"synthetic concurrent edit")
        return DUMP

    monkeypatch.setattr(backup, "_dump", change_object)
    with pytest.raises(backup.BackupError, match="changed during backup"):
        backup.create_backup(
            SOURCE_URL, TENANT, source_files, archive, key_id=KEY_ID, key=KEY, writers_stopped=True
        )
    assert not archive.exists()


@pytest.mark.parametrize(
    "unsafe",
    [
        "objects/../escape",
        "objects/a/../../escape",
        "/objects/a",
        "objects//a",
        "objects/C:\\path",
        "objects/NUL.txt",
        "objects/mode:stream",
        "other/file",
    ],
)
def test_object_names_cannot_escape_the_trusted_data_map(unsafe):
    raw, _ = backup._encode(
        TENANT, KEY_ID, SOURCE, datetime.now(UTC).isoformat(), DUMP, {unsafe: OBJECT}
    )
    with pytest.raises(backup.BackupError, match="Invalid object path"):
        backup._decode(raw, TENANT, KEY_ID)


def test_restore_binds_review_to_exact_target_and_never_overwrites(archive, monkeypatch):
    target = archive.parent / "restored"
    requests = []

    def target_check(conn, config, manifest, object_root):
        if object_root.exists():
            raise backup.BackupError("Restore object directory must be a new path")
        return TARGET | {"database": config["dbname"]}

    monkeypatch.setattr(backup, "_restore_target", target_check)
    monkeypatch.setattr(backup, "_restore", lambda config, dump: requests.append(dump))
    args = (TARGET_URL, TENANT, target, archive)
    key_args = {"key_id": KEY_ID, "key": KEY}
    plan = backup.plan_restore(*args, **key_args)
    with pytest.raises(backup.BackupError, match="Explicit review"):
        backup.restore_backup(*args, **key_args)
    with pytest.raises(backup.BackupError, match="Restore plan changed"):
        backup.restore_backup(
            TARGET_URL.replace("synthetic_target", "other_target"),
            *args[1:],
            **key_args,
            reviewed=True,
            confirm_hash=plan["plan_sha256"],
        )
    assert not requests and not target.exists()
    result = backup.restore_backup(
        *args, **key_args, reviewed=True, confirm_hash=plan["plan_sha256"]
    )
    assert result["status"] == "restored_offline" and requests == [DUMP]
    assert (target / "objects/test/upload.csv").read_bytes() == OBJECT
    assert (target / "sources/digest.csv").read_bytes() == OBJECT
    assert not (target / "host.json").exists()
    if os.name != "nt":
        assert (target / "objects/test/upload.csv").stat().st_mode & 0o077 == 0
    with pytest.raises(backup.BackupError, match="new path"):
        backup.restore_backup(*args, **key_args, reviewed=True, confirm_hash=plan["plan_sha256"])
    assert requests == [DUMP]


def test_remote_requires_exact_verified_tls_and_child_environment_is_scoped(monkeypatch, tmp_path):
    url = SOURCE_URL.partition("?")[0].replace("127.0.0.1", "db.example.test")
    with pytest.raises(backup.BackupError, match="verified PostgreSQL TLS"):
        backup._connection(url + "?sslmode=disable")
    with pytest.raises(backup.BackupError, match="root certificate"):
        backup._connection(url)
    with pytest.raises(backup.BackupError, match="absolute path"):
        backup._connection(url + "?sslmode=verify-full&sslrootcert=ca.pem")
    monkeypatch.setenv("DATAPILOT_API_KEY", "synthetic-not-for-backup")
    from sqlalchemy.engine import make_url

    certificate = str(tmp_path / "ca.pem")
    config = backup._connection(
        make_url(url).set(query={"sslmode": "verify-full", "sslrootcert": certificate})
    )
    child = backup._tools_env(backup._pin_peer(Connection(), config))
    assert child["PGSSLMODE"] == "verify-full" and child["PGSSLROOTCERT"] == certificate
    assert child["PGHOSTADDR"] == "127.0.0.1" and child["PGHOST"] == "db.example.test"
    assert child["PGGSSENCMODE"] == "disable"
    assert "DATAPILOT_API_KEY" not in child


def test_malformed_dsn_parse_error_is_redacted():
    url = SOURCE_URL.replace(":55432/", ":synthetic-sensitive-text/")
    with pytest.raises(backup.BackupError, match="^Invalid operator database connection$"):
        backup._connection(url)


def test_failed_restore_stays_quarantined_without_writing_objects(archive, monkeypatch):
    target = archive.parent / "failed"
    monkeypatch.setattr(backup, "_restore_target", lambda *args: TARGET)

    def failed(config, dump):
        raise backup.BackupError("PostgreSQL restore did not complete")

    monkeypatch.setattr(backup, "_restore", failed)
    args = (TARGET_URL, TENANT, target, archive)
    key_args = {"key_id": KEY_ID, "key": KEY}
    plan = backup.plan_restore(*args, **key_args)
    with pytest.raises(backup.BackupError, match="restore did not complete"):
        backup.restore_backup(*args, **key_args, reviewed=True, confirm_hash=plan["plan_sha256"])
    assert target.is_dir() and not list(Path(target).iterdir())
