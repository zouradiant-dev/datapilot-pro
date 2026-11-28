"""Bounded conversation history and user preferences for Web candidate generation."""

import re
from dataclasses import dataclass
from datetime import datetime
from typing import Literal
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator

from datapilot.ingestion.contracts import DTO
from datapilot.persistence.backend import execute, json_value
from datapilot.semantics.contracts import NATIVE_CASH_CURRENCIES
from datapilot.web import tenant_access
from datapilot.web.chat_contracts import ChatSelection
from datapilot.web.intent import parse_window
from datapilot.web.store import deny

DEFAULT_TIMEZONE = "Asia/Shanghai"
WINDOW_BYTES = 4096
WINDOW_MESSAGES = 8
MONTH_CHANGE = re.compile(
    r"\s*(?:换成|改成|改查|改为)\s*(?:\d{4}\s*年\s*)?"
    r"(?:\d{1,2}|[一二三四五六七八九十]{1,2})\s*月\s*[。？?]?\s*"
)


def is_followup(text: str) -> bool:
    return bool(re.search(r"那|继续|同样|对比|比较|比呢", text) or MONTH_CHANGE.fullmatch(text))


def month_followup_selection(text, selection, today, previous):
    if not previous or not previous["metrics"] or not MONTH_CHANGE.fullmatch(text):
        return selection
    prior = previous["metrics"][0]
    if prior["metric_id"] in NATIVE_CASH_CURRENCIES:
        # The cash resolver binds every previous measure. Picking the first one
        # here would silently narrow a grouped query when only the month changes.
        return selection
    data = selection.model_dump(mode="json")
    if selection.metric_id is None:
        data["metric_id"] = prior["metric_id"]
    if selection.window is None:
        data["window"] = parse_window(text, today, prior)
    if (
        selection.metric_version is None
        and data["metric_id"] == prior["metric_id"]
        and (
            selection.dataset_id is None
            or (selection.dataset_id, selection.dataset_version)
            == (prior["dataset_id"], prior["dataset_version"])
        )
    ):
        data["metric_version"] = prior["metric_version"]
    return ChatSelection.model_validate_json(json_value(data))


class UserProfile(DTO):
    timezone: str = Field(default=DEFAULT_TIMEZONE, min_length=1, max_length=64)
    report_format: Literal["markdown", "table"] = "markdown"

    @field_validator("timezone")
    @classmethod
    def known_timezone(cls, value):
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError):
            raise ValueError("Use an available IANA time zone") from None
        return value


class ProfileView(DTO):
    revision: int = Field(ge=0)
    profile: UserProfile | None


class ProfileUpdate(DTO):
    expected_revision: int = Field(ge=0)
    profile: UserProfile | None


class ProfileStore:
    def __init__(self, store):
        self.store = store

    def _key(self, conn):
        policy = self.store.policy
        principal = tenant_access.actor(policy.tenant, required=True)
        if principal:
            current = tenant_access.membership(
                conn, policy.tenant, principal.subject, principal.epoch
            )
            if current.role != principal.role:
                tenant_access.reject()
        return {
            "owner": policy.owner,
            "tenant": principal.tenant_id if principal else None,
            "subject": principal.subject if principal else "",
            "epoch": principal.epoch if principal else 0,
        }

    def read(self, conn):
        row = (
            execute(
                conn,
                "SELECT revision, profile FROM execution.web_conversation_profiles "
                "WHERE owner=:owner AND subject=:subject AND epoch=:epoch "
                "AND tenant_id IS NOT DISTINCT FROM CAST(:tenant AS uuid)",
                **self._key(conn),
            )
            .mappings()
            .one_or_none()
        )
        if row is None:
            return ProfileView(revision=0, profile=None)
        return ProfileView.model_validate(dict(row))

    def update(self, conn, update: ProfileUpdate):
        key = self._key(conn)
        profile = json_value(update.profile.model_dump(mode="json")) if update.profile else None
        if update.expected_revision == 0:
            statement = (
                "INSERT INTO execution.web_conversation_profiles "
                "(owner,tenant_id,subject,epoch,revision,profile) "
                "VALUES (:owner,:tenant,:subject,:epoch,1,CAST(:profile AS jsonb)) "
                "ON CONFLICT DO NOTHING RETURNING revision,profile"
            )
        else:
            statement = (
                "UPDATE execution.web_conversation_profiles "
                "SET revision=revision+1,profile=CAST(:profile AS jsonb),"
                "updated_at=clock_timestamp() WHERE owner=:owner AND subject=:subject "
                "AND epoch=:epoch AND tenant_id IS NOT DISTINCT FROM CAST(:tenant AS uuid) "
                "AND revision=:expected RETURNING revision,profile"
            )
        row = (
            execute(conn, statement, **key, profile=profile, expected=update.expected_revision)
            .mappings()
            .one_or_none()
        )
        if row is None:
            deny("CHAT_MEMORY_CONFLICT", "偏好已更新，请刷新后再保存。")
        return ProfileView.model_validate(dict(row))


@dataclass(frozen=True)
class ConversationMetadata:
    conversation_id: str
    expires_at: datetime
    last_sequence: int


@dataclass(frozen=True)
class ConversationTurn:
    message_id: str
    sequence: int
    run_id: str | None
    text: str
    has_draft: bool

    @property
    def has_candidate(self):
        return self.run_id is not None or self.has_draft


@dataclass(frozen=True)
class ConversationSummary:
    covered_until_sequence: int
    latest_candidate: ConversationTurn | None


@dataclass(frozen=True)
class ConversationMemory:
    metadata: ConversationMetadata
    summary: ConversationSummary
    window: tuple[ConversationTurn, ...]

    @property
    def latest_candidate(self):
        return next(
            (turn for turn in reversed(self.window) if turn.has_candidate),
            self.summary.latest_candidate,
        )


def load_memory(conn, conversation, checked_payload):
    # The conversation's existing quota bounds this read. Build from one MVCC snapshot.
    rows = (
        execute(
            conn,
            "SELECT message_id,sequence,run_id,payload,payload_hash "
            "FROM execution.web_messages WHERE conversation_id=:id ORDER BY sequence",
            id=conversation["conversation_id"],
        )
        .mappings()
        .all()
    )
    return build_memory(conversation, rows, checked_payload)


def build_memory(conversation, rows, checked_payload):
    payloads = [(row, checked_payload(row)) for row in rows]
    removed = {p["supersedes"] for _, p in payloads if p.get("supersedes")}
    removed.update(
        p["goal_event"]["message_id"]
        for _, p in payloads
        if (p.get("goal_event") or {}).get("action") == "rejected"
    )
    turns = [
        ConversationTurn(
            row["message_id"],
            row["sequence"],
            row["run_id"],
            p["text"],
            bool((p.get("draft") or {}).get("request")),
        )
        for row, p in payloads
        if row["message_id"] not in removed and not (p.get("goal_event") or p.get("upload_id"))
    ]
    start, remaining = len(turns), WINDOW_BYTES
    for turn in reversed(turns[-WINDOW_MESSAGES:]):
        remaining -= len(turn.text.encode("utf-8"))
        if remaining < 0:
            break
        start -= 1
    # Only carry a pointer across the window boundary. Authorization and the actual
    # metric/date fields come from the checked message or Run at candidate read time.
    earlier = turns[:start]
    anchor = next((turn for turn in reversed(earlier) if turn.has_candidate), None)
    if anchor:
        anchor = ConversationTurn(
            anchor.message_id, anchor.sequence, anchor.run_id, "", anchor.has_draft
        )
    return ConversationMemory(
        ConversationMetadata(
            conversation["conversation_id"],
            conversation["expires_at"],
            rows[-1]["sequence"] if rows else 0,
        ),
        ConversationSummary(earlier[-1].sequence if earlier else 0, anchor),
        tuple(turns[start:]),
    )
