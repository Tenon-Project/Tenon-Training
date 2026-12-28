"""围绕宿主 Guard 的持久化、绑定操作者的环境变更请求仓储。

以幂等键固化请求身份，记录审批类型与状态机，使重放既能观测又不会重复执行。
"""
from __future__ import annotations

import hashlib
import json
from datetime import datetime, timedelta, timezone

from src.plugin_sdk.data import CreateRecord, DataFilter, DataQuery, UpdateRecord

from ..exceptions import WorkspaceConflictError, WorkspaceNotFound, WorkspaceForbidden
from ..environment_guard_contract import LEGACY_GUARD_KIND_ID, full_guard_kind

# 请求的终态集合，处于终态后不再允许状态迁移。
_TERMINAL = frozenset(("succeeded", "failed", "rejected", "expired", "cancelled",
                       "invalidated", "withdrawn", "errored", "denied"))


def payload_digest(payload):
    """计算请求载荷的 SHA-256 摘要，用于检测同一标识被复用于不同操作。"""
    return hashlib.sha256(json.dumps(payload, sort_keys=True, ensure_ascii=False,
                                     separators=(",", ":")).encode()).hexdigest()


class EnvironmentRequestRepository:
    """环境变更请求的持久化仓储，封装查找、状态迁移与视图投影。"""

    def __init__(self, data):
        """绑定数据客户端。"""
        self.data = data

    @staticmethod
    def _find(repo, key):
        """按幂等键查找请求记录，未找到返回 None。"""
        rows = repo.list(DataQuery(filters=(DataFilter("idempotency_key", "eq", "environment-request:"+key),),
                                   page_size=1))
        return rows.records[0] if rows.records else None

    @staticmethod
    def _check(row, actor_id, payload=None):
        """校验请求归属操作者，并在给出载荷时比对摘要与动作。"""
        if not row or row.fields["actor_id"] != actor_id:
            raise WorkspaceNotFound("操作请求不存在")
        if payload and (row.fields["payload_hash"] != payload_digest(payload)
                        or row.fields["action"] != payload["action"]):
            raise WorkspaceConflictError("请求标识已用于其他操作")
        return row

    @staticmethod
    def _kind_matches(row):
        """判断存储的审批类型是否仍与当前动作匹配。"""
        # 空值行写于拆分之前（或回滚后由旧镜像写入）。
        # 它们属于 HIGH 的 environment_change，绝不是新的构建授权。
        stored = row.fields.get("guard_kind") or LEGACY_GUARD_KIND_ID
        return stored == full_guard_kind(row.fields["action"])

    @classmethod
    def _assert_kind(cls, row):
        """审批类型不匹配时拒绝复用旧版授权。"""
        if not cls._kind_matches(row):
            raise WorkspaceForbidden("旧版操作审批不可复用，请重新发起请求")

    def begin(self, actor_id, payload):
        """开启或复用一个环境变更请求，幂等绑定操作者与载荷摘要。"""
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
        """读取归属于指定操作者的请求状态。"""
        repo = self.data.repository("WorkspaceEnvRequest")
        return self.view(self._check(self._find(repo, key), actor_id))

    def submitted(self, actor_id, payload, guard_ref, state):
        """记录审批提交结果，校验审批标识一致性并做乐观并发更新。"""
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
        """认领执行权，把请求推进到 executing；租约未过期时拒绝重复认领。

        Args:
            actor_id: 操作者标识。
            payload: 原始请求载荷，用于比对摘要与动作。
            guard_ref: 审批标识。

        Returns:
            二元组：是否成功认领，以及请求的当前视图。

        Raises:
            WorkspaceForbidden: 审批类型不匹配或授权与申请不一致时抛出。
            WorkspaceConflictError: 请求标识被复用于其他操作时抛出。
        """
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
                # 宿主执行器超时短于本租约。
                # 过期前的重放可能观察到完成，但无法重复执行工作。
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
        """结算执行中的请求，按有无错误码落为 succeeded 或 failed。"""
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
        """把持久记录投影为对外视图，审批类型失效时标记为 invalidated。"""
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
