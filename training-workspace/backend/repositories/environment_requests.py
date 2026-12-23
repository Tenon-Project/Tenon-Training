"""Durable, actor-bound environment change requests around the host Guard."""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone

from src.plugin_sdk.data import CreateRecord, DataFilter, DataQuery, UpdateRecord

from ..exceptions import WorkspaceConflictError, WorkspaceNotFound, WorkspaceForbidden
from ..environment_guard_contract import LEGACY_GUARD_KIND_ID, full_guard_kind

_TERMINAL = frozenset(("succeeded", "failed", "rejected", "expired", "cancelled",
                       "invalidated", "withdrawn", "errored", "denied"))


def payload_digest(payload):
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()


class EnvironmentRequestRepository:
    def __init__(self, data):
        self.data = data

    @staticmethod
    def _find(repo, key):
        rows = repo.list(DataQuery(filters=(DataFilter("idempotency_key", "eq", "environment-request:"+key),),
                                   page_size=1))
        return rows.records[0] if rows.records else None

    @staticmethod
    def _check(row, actor_id, payload=None):
        if not row or row.fields["actor_id"] != actor_id:
            raise WorkspaceNotFound("操作请求不存在")
        if payload and (row.fields["payload_hash"] != payload_digest(payload)
                        or row.fields["action"] != payload["action"]):
            raise WorkspaceConflictError("请求标识已用于其他操作")
        return row

    @staticmethod
    def _kind_matches(row):
        # Blank rows were written before the split (or by the old image after
        # rollback). They are HIGH environment_change, never new build grants.
        stored = row.fields.get("guard_kind") or LEGACY_GUARD_KIND_ID
        return stored == full_guard_kind(row.fields["action"])

    @classmethod
    def _assert_kind(cls, row):
        if not cls._kind_matches(row):
            raise WorkspaceForbidden("旧版操作审批不可复用，请重新发起请求")

    def begin(self, actor_id, payload):
        key = payload["request_id"]
        with self.data.transaction() as tx:
            repo = tx.repository("WorkspaceEnvRequest")
            row = self._find(repo, key)
            if not row:
                row = repo.create(CreateRecord({
                    "actor_id": actor_id, "action": payload["action"], "key": key,
                    "payload_hash": payload_digest(payload), "state": "submitting",
                    "guard_kind": full_guard_kind(payload["action"]),
                }), idempotency_key="environment-request:"+key)
            return self.view(self._check(row, actor_id, payload))

    def get(self, actor_id, key):
        repo = self.data.repository("WorkspaceEnvRequest")
        return self.view(self._check(self._find(repo, key), actor_id))

    def submitted(self, actor_id, payload, guard_ref, state):
        with self.data.transaction() as tx:
            repo = tx.repository("WorkspaceEnvRequest")
            row = self._check(self._find(repo, payload["request_id"]), actor_id, payload)
            if row.fields["state"] not in _TERMINAL:
                self._assert_kind(row)
            old = row.fields.get("guard_ref")
            if old and old != guard_ref and row.fields["state"] not in _TERMINAL:
                raise WorkspaceConflictError("操作审批标识不一致")
            if row.fields["state"] in _TERMINAL or row.fields["state"] == "executing":
                return self.view(row)
            return self.view(repo.update(row.key, UpdateRecord({
                "guard_ref": guard_ref, "state": state,
            }), expected_version=row.version))

    def claim(self, actor_id, payload, guard_ref):
        with self.data.transaction() as tx:
            repo = tx.repository("WorkspaceEnvRequest")
            row = self._check(self._find(repo, payload["request_id"]), actor_id, payload)
            if row.fields["state"] not in _TERMINAL:
                self._assert_kind(row)
            existing = row.fields.get("guard_ref")
            if existing and existing != guard_ref:
                raise WorkspaceForbidden("操作授权与申请不一致")
            if row.fields["state"] in _TERMINAL:
                return False, self.view(row)
            if row.fields["state"] == "executing":
                # The host executor timeout is shorter than this lease. A replay
                # before expiry can observe completion but cannot duplicate work.
                updated_at = row.fields.get("updated_at")
                if isinstance(updated_at, str):
                    updated_at = datetime.fromisoformat(updated_at.replace("Z", "+00:00"))
                if not isinstance(updated_at, datetime) or updated_at.tzinfo is None:
                    return False, self.view(row)
                if datetime.now(timezone.utc) - updated_at < timedelta(minutes=2):
                    return False, self.view(row)
            updated = repo.update(row.key, UpdateRecord({
                "guard_ref": guard_ref, "state": "executing",
            }), expected_version=row.version)
            return True, self.view(updated)

    def finish(self, actor_id, payload, *, guard_ref, result_id=None, error_code=None):
        with self.data.transaction() as tx:
            repo = tx.repository("WorkspaceEnvRequest")
            row = self._check(self._find(repo, payload["request_id"]), actor_id, payload)
            if row.fields["state"] not in _TERMINAL:
                self._assert_kind(row)
            if row.fields.get("guard_ref") != guard_ref:
                raise WorkspaceForbidden("操作授权与申请不一致")
            if row.fields["state"] in _TERMINAL:
                return self.view(row)
            if row.fields["state"] != "executing":
                raise WorkspaceConflictError("操作尚未授权执行")
            return self.view(repo.update(row.key, UpdateRecord({
                "state": "failed" if error_code else "succeeded",
                "result_ref": result_id, "error_code": error_code,
            }), expected_version=row.version))

    @classmethod
    def view(cls, row):
        fields = row.fields
        stale = fields["state"] not in _TERMINAL and not cls._kind_matches(row)
        return {
            "request_id": fields["key"], "action": fields["action"],
            "guard_id": fields.get("guard_ref"),
            "state": "invalidated" if stale else fields["state"],
            "result_id": fields.get("result_ref"),
            "error_code": "stale_guard_kind" if stale else fields.get("error_code"),
            "outcome": None,
        }
