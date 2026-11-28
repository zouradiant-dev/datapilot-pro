"""Trusted tenant-cell binding and synthetic identity adapter for P10A."""

import base64
import hashlib
import hmac
import json
import re
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from urllib.parse import urlsplit
from uuid import UUID

from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator
from sqlalchemy.engine import make_url
from sqlalchemy.exc import ArgumentError

from datapilot.contracts import AgentFailure
from datapilot.db.management import bind_role_urls
from datapilot.operations.deployment import checked_tls_options
from datapilot.persistence.backend import execute

ROLES = frozenset(
    {
        "web",
        "runtime",
        "reader",
        "upload_reader",
        "rag_reader",
        "ingest",
        "registry",
        "rag_ingest",
        "maintenance",
    }
)
TOKEN_LIFETIME_SECONDS = 900
_principal = ContextVar("tenant_principal", default=None)


class TenantPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    tenant_id: UUID
    issuer: str = Field(min_length=1, max_length=96)
    audience: str = Field(min_length=1, max_length=96)
    token_key: SecretStr
    urls: dict[str, SecretStr]

    @model_validator(mode="after")
    def validate_cell(self):
        if len(self.token_key.get_secret_value().encode()) < 32 or self.urls.keys() != ROLES:
            raise ValueError(
                "Use a strong synthetic signing key and exactly the required cell roles"
            )
        try:
            parsed = {name: make_url(value.get_secret_value()) for name, value in self.urls.items()}
        except ArgumentError:
            raise ValueError("Invalid protected cell-role URL") from None
        for role, url in parsed.items():
            if (
                url.drivername != "postgresql+psycopg"
                or url.username != f"datapilot_{role}"
                or not (url.host and url.database and url.password)
            ):
                raise ValueError("Use exact protected cell-role URLs")
            if url.query:
                checked_tls_options(url)
        if any(url.query for url in parsed.values()) and not all(
            url.query for url in parsed.values()
        ):
            raise ValueError("All tenant roles must use the same transport protection mode")
        if len({(url.host, url.port or 5432, url.database) for url in parsed.values()}) != 1:
            raise ValueError("All roles must belong to the same physical tenant cell")
        if len({url.password for url in parsed.values()}) != len(ROLES):
            raise ValueError("Tenant cell roles require distinct passwords")
        return self

    def settings(self, base):
        if base.llm_mode == "live":
            routing = base.model_routing
            if not routing or any(
                urlsplit(profile.endpoint.get_secret_value()).hostname not in {"127.0.0.1", "::1"}
                for profile in routing.profiles
                if profile.profile_id in routing.allowed_profiles
            ):
                raise ValueError(
                    "The P10A synthetic pilot requires routed loopback model transport"
                )
        return base.model_copy(
            update={
                "tenant_cell_id": self.tenant_id,
                **{
                    f"{role}_database_url": self.urls[role]
                    for role in ("runtime", "reader", "upload_reader", "rag_reader")
                },
            }
        )

    def binding(self):
        return {"tenant_id": str(self.tenant_id), "issuer": self.issuer, "audience": self.audience}


@dataclass(frozen=True)
class Principal:
    tenant_id: str
    subject: str
    role: str
    epoch: int


def reject():
    raise AgentFailure("WEB_FORBIDDEN", "A current tenant membership is required")


@contextmanager
def tenant_context(policy, principal=None):
    if not policy:
        yield
        return
    if principal and principal.tenant_id != str(policy.tenant_id):
        reject()
    token = _principal.set(principal)
    try:
        with bind_role_urls({k: v.get_secret_value() for k, v in policy.urls.items()}):
            yield
    finally:
        _principal.reset(token)


def actor(policy, *, required=False):
    value = _principal.get()
    if policy and (
        (required and value is None)
        or (value is not None and value.tenant_id != str(policy.tenant_id))
    ):
        reject()
    return value if policy else None


def _signature(policy, encoded):
    return hmac.new(
        policy.token_key.get_secret_value().encode(),
        b"datapilot-synthetic-p10a-v1." + encoded.encode("ascii"),
        hashlib.sha256,
    ).hexdigest()


def sign_test_token(policy, subject, expires_at):
    """Synthetic loopback test issuer. No endpoint issues tokens."""
    raw = json.dumps(
        {
            **policy.binding(),
            "sub": subject,
            "exp": int(expires_at.timestamp()),
        },
        separators=(",", ":"),
    ).encode()
    encoded = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    return encoded + "." + _signature(policy, encoded)


def verify_bearer(policy, authorization):
    if not authorization or not authorization.startswith("Bearer ") or len(authorization) > 2048:
        reject()
    encoded, dot, signature = authorization[7:].partition(".")
    if (
        not dot
        or not re.fullmatch(r"[A-Za-z0-9_-]+", encoded)
        or not re.fullmatch(r"[a-f0-9]{64}", signature)
        or not hmac.compare_digest(_signature(policy, encoded), signature)
    ):
        reject()
    try:
        claims = json.loads(base64.urlsafe_b64decode(encoded + "=" * (-len(encoded) % 4)))
    except (ValueError, UnicodeError):
        reject()
    if not isinstance(claims, dict) or set(claims) != {*policy.binding(), "sub", "exp"}:
        reject()
    subject, expires = claims["sub"], claims["exp"]
    now = int(datetime.now(UTC).timestamp())
    if (
        any(claims[key] != value for key, value in policy.binding().items())
        or not isinstance(subject, str)
        or not re.fullmatch(r"[A-Za-z0-9._@:-]{1,128}", subject)
        or type(expires) is not int
        or not now < expires <= now + TOKEN_LIFETIME_SECONDS
    ):
        reject()
    return subject, datetime.fromtimestamp(expires, UTC)


def membership(conn, policy, subject, epoch=None):
    row = (
        execute(
            conn,
            "SELECT * FROM execution.p10a_member(:subject,:epoch)",
            subject=subject,
            epoch=epoch,
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        reject()
    return Principal(str(policy.tenant_id), subject, row["role"], row["epoch"])


def session_principal(conn, policy, session_hash):
    row = (
        execute(
            conn,
            "SELECT subject,epoch,role FROM execution.p10a_session_authority "
            "WHERE session_hash=:key",
            key=session_hash,
        )
        .mappings()
        .one_or_none()
    )
    if row is None:
        reject()
    current = membership(conn, policy, row["subject"], row["epoch"])
    if current.role != row["role"]:
        reject()
    return current


def authorize_run(conn, policy, row):
    bound = (
        execute(
            conn,
            "SELECT subject,epoch FROM execution.p10a_run_authority WHERE run_id=:id",
            id=row["run_id"],
        )
        .mappings()
        .one_or_none()
    )
    current = actor(policy)
    if bound is None or (
        current and current.subject != bound["subject"] and current.role != "reviewer"
    ):
        reject()
    if current:
        if membership(conn, policy, current.subject, current.epoch).role != current.role:
            reject()
    membership(conn, policy, bound["subject"], bound["epoch"])
    command = (
        execute(
            conn,
            "SELECT subject,epoch,role FROM execution.p10a_command_authority "
            "WHERE run_id=:id AND command_seq=:seq",
            id=row["run_id"],
            seq=row["command_seq"],
        )
        .mappings()
        .one_or_none()
    )
    if (
        command is None
        or membership(conn, policy, command["subject"], command["epoch"]).role != command["role"]
    ):
        reject()


def bind_command(conn, run_id, sequence, principal, *, create=False):
    params = {
        "id": run_id,
        "seq": sequence,
        "subject": principal.subject,
        "epoch": principal.epoch,
        "role": principal.role,
    }
    if create:
        execute(
            conn,
            "INSERT INTO execution.p10a_run_authority(run_id,subject,epoch) "
            "VALUES (:id,:subject,:epoch)",
            **params,
        )
    execute(
        conn,
        "INSERT INTO execution.p10a_command_authority"
        "(run_id,command_seq,subject,epoch,role) VALUES (:id,:seq,:subject,:epoch,:role)",
        **params,
    )
