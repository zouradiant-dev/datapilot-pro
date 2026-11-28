"""Host-only removal of expired, unconfirmed Web upload previews."""

import hashlib
import secrets
from typing import Literal
from uuid import UUID

from pydantic import Field

from datapilot.ingestion.common import digest
from datapilot.ingestion.contracts import DTO, Digest, SchemaProposal
from datapilot.persistence.backend import execute
from datapilot.web.store import deny

MAX_PREVIEWS = 32
PREVIEW_KEYS = frozenset({"id", "object_ref", "proposal", "purpose"})


class PreviewRemoval(DTO):
    upload_id: UUID
    payload_sha256: Digest


class PreviewRemovalPlan(DTO):
    version: Literal["expired-upload-previews-v1"] = "expired-upload-previews-v1"
    host_sha256: Digest
    items: list[PreviewRemoval] = Field(max_length=MAX_PREVIEWS)

    def sha256(self):
        return digest(self.model_dump(mode="json"))


def _preview_path(policy, row):
    payload = row["payload"]
    upload_id = str(row["upload_id"])
    if (
        not {"id", "object_ref", "proposal"} <= payload.keys() <= PREVIEW_KEYS
        or payload["id"] != upload_id
        or payload["object_ref"].partition("/")[0] != upload_id
        or digest(payload) != row["payload_hash"]
    ):
        deny("UPLOAD_RETENTION_CHANGED", "Upload is no longer an unconfirmed preview")
    proposal = SchemaProposal.model_validate(payload["proposal"])
    path = policy.object_path(payload["object_ref"])
    if path.name != proposal.upload.filename:
        deny("UPLOAD_RETENTION_CHANGED", "Upload object identity changed")
    return path, proposal.upload


def _check_preview_bytes(path, upload):
    try:
        if not path.is_file() and path.exists():
            deny("UPLOAD_RETENTION_CHANGED", "Upload object is not a regular file")
        with path.open("rb") as file:
            raw = file.read(upload.size_bytes + 1)
    except FileNotFoundError:
        # A previous unlink can finish before its database transaction commits.
        return False
    if len(raw) != upload.size_bytes or hashlib.sha256(raw).hexdigest() != upload.sha256:
        deny("UPLOAD_RETENTION_CHANGED", "Upload object hash does not match the reviewed preview")
    return True


class UploadPreviewRetention:
    def __init__(self, store):
        self.store = store
        self.policy = store.policy
        if self.policy.tenant:
            deny("UPLOAD_RETENTION_LOCAL_ONLY", "This maintenance command requires a local host")
        url = store.engine.url
        self.host_sha256 = digest(
            {
                "owner": self.policy.owner,
                "object_root": str(self.policy.private_data_dir.resolve()),
                "database": [url.host, url.port, url.database],
            }
        )

    def plan(self):
        with self.store.transaction() as conn:
            rows = execute(
                conn,
                "SELECT upload_id,payload,payload_hash FROM execution.web_uploads "
                "WHERE owner=:owner AND expires_at<=clock_timestamp() "
                "AND (payload - ARRAY['id','object_ref','proposal','purpose']) = '{}'::jsonb "
                "ORDER BY expires_at,upload_id LIMIT :limit",
                owner=self.policy.owner,
                limit=MAX_PREVIEWS,
            ).mappings()
            items = []
            for row in rows:
                _preview_path(self.policy, row)
                items.append(
                    PreviewRemoval(
                        upload_id=UUID(row["upload_id"]), payload_sha256=row["payload_hash"]
                    )
                )
        return PreviewRemovalPlan(host_sha256=self.host_sha256, items=items)

    def apply(self, plan, *, reviewed, confirm_hash):
        if (
            not reviewed
            or not confirm_hash
            or not secrets.compare_digest(plan.sha256(), confirm_hash)
            or plan.host_sha256 != self.host_sha256
            or len({item.upload_id for item in plan.items}) != len(plan.items)
        ):
            deny("UPLOAD_RETENTION_REVIEW", "Review and confirm the exact local preview plan")

        ready, already_removed = [], 0
        with self.store.transaction() as conn:
            for item in sorted(plan.items, key=lambda entry: entry.upload_id):
                row = (
                    execute(
                        conn,
                        "SELECT upload_id,payload,payload_hash FROM execution.web_uploads "
                        "WHERE owner=:owner AND upload_id=:upload "
                        "AND expires_at<=clock_timestamp() FOR UPDATE",
                        owner=self.policy.owner,
                        upload=str(item.upload_id),
                    )
                    .mappings()
                    .one_or_none()
                )
                tombstone = {
                    "id": str(item.upload_id),
                    "discarded_preview": item.payload_sha256,
                }
                if not row or digest(row["payload"]) != row["payload_hash"]:
                    deny("UPLOAD_RETENTION_CHANGED", "Approved upload preview is no longer current")
                if row["payload"] == tombstone:
                    already_removed += 1
                    continue
                if row["payload_hash"] != item.payload_sha256:
                    deny("UPLOAD_RETENTION_CHANGED", "Approved upload preview changed")
                path, upload = _preview_path(self.policy, row)
                ready.append((item, tombstone, path, _check_preview_bytes(path, upload)))

            removed = 0
            for item, tombstone, path, present in ready:
                if present:
                    path.unlink()
                    removed += 1
                else:
                    already_removed += 1
                self.store.put_upload(str(item.upload_id), tombstone, conn=conn)
        return {
            "removed": removed,
            "already_removed": already_removed,
            "plan_sha256": plan.sha256(),
        }
