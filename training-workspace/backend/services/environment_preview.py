"""Isolated, expiring administrator-only environment previews.

A preview is never a Workspace record: it uses its own fresh Runtime resource,
volume and synthetic namespace. No Git, inference, training or user secrets are
issued. The persistent preview row is the cleanup checkpoint, including when a
start request was dispatched but its response was lost.
"""
from datetime import datetime, timedelta, timezone
import re
from uuid import UUID, uuid4

from src.plugin_sdk.data import CreateRecord, DataFilter, DataQuery, DataSort, RecordKey, UpdateRecord
from src.plugin_sdk.errors import PluginConflictError

from ..exceptions import WorkspaceConflictError, WorkspaceForbidden, WorkspaceProtocolError, WorkspaceValidationError
from ..repositories.runtime_start_cleanup import RuntimeStartCancellation
from ..runtime_host import workspace_runtime_host
from .environment import EnvironmentRecipe
from .runtime_defaults import validate_runtime_defaults

_PREVIEW_TTL = timedelta(minutes=30)
_ACTIVE = ("queued", "starting", "running", "deleting")
_DIGEST = re.compile(r"sha256:[0-9a-f]{64}")


def canonical_id(value):
    if type(value) is str:
        try:
            if str(UUID(value)) == value:
                return value
        except ValueError:
            pass
    raise WorkspaceValidationError("预览标识无效")


def _date(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise WorkspaceProtocolError("预览时间无效")
    return value


def _kind():
    return "WorkspaceEnvPreview"


def _attempt(data, attempt_id):
    attempt = data.repository("WorkspaceEnvAttempt").get(key=RecordKey(attempt_id))
    if attempt is None or attempt.fields["state"] != "succeeded":
        raise WorkspaceConflictError("只有校验成功的镜像可以启动预览")
    fields = attempt.fields
    artifact = data.repository("WorkspaceRuntimeTemplateVersion").get(key=RecordKey(fields["artifact_id"]))
    build = data.repository("WorkspaceEnvBuild").get(key=RecordKey(fields["build_id"]))
    if not artifact or not build:
        raise WorkspaceConflictError("预览构建产物不存在")
    af = artifact.fields
    digest = fields["image_digest"]
    if (type(digest) is not str or not _DIGEST.fullmatch(digest)
            or digest != af["image_digest"]
            or af["architectures_json"] != [fields["arch"]]
            or af.get("origin") != "environment_builder" or not af.get("verified_at")
            or af["vulnerability_state"] != "clean"
            or af["rollout_state"] == "blocked"
            or not af["sbom_ref"]):
        raise WorkspaceConflictError("预览镜像的摘要或扫描状态无效")
    recipe = EnvironmentRecipe.parse(build.fields["input_json"])
    if fields["arch"] not in recipe.architectures or af.get("recipe_hash") != recipe.digest:
        raise WorkspaceConflictError("预览镜像架构与构建配置不匹配")
    return fields, af, recipe


def _view(data, row):
    fields = row.fields
    attempt = data.repository("WorkspaceEnvAttempt").get(key=RecordKey(fields["attempt_id"]))
    return {
        "id": str(row.key.id), "attempt_id": str(fields["attempt_id"]),
        "arch": attempt.fields["arch"] if attempt else None,
        "state": fields["state"], "expires_at": fields["expires_at"],
        "error": fields.get("last_error"),
    }


class PreviewRepository:
    def __init__(self, data):
        self.data = data

    def list(self, actor_id):
        return [_view(self.data, row) for row in self.data.repository(_kind()).list(DataQuery(
            filters=(DataFilter("actor_id", "eq", actor_id),),
            ordering=(DataSort("created_at", "desc"),), page_size=20,
        )).records]

    def owned(self, actor_id, preview_id):
        canonical_id(preview_id)
        row = self.data.repository(_kind()).get(key=RecordKey(preview_id))
        if not row or row.fields["actor_id"] != actor_id:
            raise WorkspaceForbidden("预览不存在或无权访问")
        return row

    def view(self, actor_id, preview_id):
        return _view(self.data, self.owned(actor_id, preview_id))

    def create(self, actor_id, attempt_id, request_id, *, now):
        canonical_id(attempt_id)
        canonical_id(request_id)
        key = f"preview:{actor_id}:{request_id}"
        with self.data.transaction() as tx:
            repo = tx.repository(_kind())
            original = repo.list(DataQuery(filters=(DataFilter("idempotency_key", "eq", key),), page_size=1)).records
            if original:
                row = original[0]
                if row.fields["attempt_id"] != attempt_id or row.fields["actor_id"] != actor_id:
                    raise WorkspaceConflictError("预览请求内容不一致")
                return _view(tx, row)
            _attempt(tx, attempt_id)
            # Bound simultaneous previews per admin, serialized with the
            # idempotent insert. The Runtime host independently enforces capacity.
            if repo.list(DataQuery(filters=(DataFilter("actor_id", "eq", actor_id),
                DataFilter("state", "in", _ACTIVE)), page_size=3)).total >= 3:
                raise WorkspaceConflictError("请清理现有预览后重试")
            rid = str(uuid4())
            row = repo.create(CreateRecord({
                "attempt_id": attempt_id, "actor_id": actor_id,
                "runtime_resource_id": rid, "state": "queued",
                "expires_at": now + _PREVIEW_TTL, "volume_ref": f"workspace-volume://{rid}",
                "cleanup_attempts": 0,
            }), idempotency_key=key)
            if row.fields["actor_id"] != actor_id or row.fields["attempt_id"] != attempt_id:
                raise WorkspaceConflictError("预览请求内容不一致")
            return _view(tx, row)

    def stop(self, actor_id, preview_id):
        row = self.owned(actor_id, preview_id)
        if row.fields["state"] not in ("deleted", "deleting"):
            row = self.update(row, {"state": "deleting"})
        return _view(self.data, row)

    def update(self, row, values):
        return self.data.repository(_kind()).update(row.key, UpdateRecord(values), expected_version=row.version)

    def pending(self):
        # 只扫描数据库；宿主RPC由每个预览的独立任务处理。稳定排序
        # 并遍历初始页数，避免前20项（不变的running状态）长期占满扫描。
        for state in ("deleting", "running", "starting", "queued"):
            repository = self.data.repository(_kind())
            page_number, total_pages = 1, 1
            while page_number <= total_pages:
                page = repository.list(DataQuery(
                    filters=(DataFilter("state", "eq", state),),
                    ordering=(DataSort("id"),), page=page_number, page_size=100,
                ))
                if page_number == 1:
                    total_pages = (page.total + 99) // 100
                yield from page.records
                page_number += 1

def _pool(host, fields, arch):
    raw = host.list_pools({"user_id": fields["actor_id"], "username": f"user-{fields['actor_id']}",
                           "is_superuser": True})
    # Managed admission binds digest to owner/architecture/pool; verify
    # the exact resulting placement before dispatching the actual start.
    candidates = [p for p in raw if arch in p["architectures"]
                  and p["available"] is True and p["draining"] is False]
    pinned = fields.get("pool_id")
    if pinned:
        candidates = [p for p in raw if p["id"] == pinned and arch in p["architectures"]]
    if not candidates:
        raise WorkspaceConflictError("没有匹配镜像架构且满足资源隔离要求的可用运行池")
    return candidates[0]


def _runtime_request(fields, artifact, recipe, pool):
    defaults = validate_runtime_defaults(artifact["runtime_defaults_json"])
    r = recipe.resources
    rid = fields["runtime_resource_id"]
    if fields["volume_ref"] != f"workspace-volume://{rid}":
        raise WorkspaceProtocolError("预览卷身份不一致")
    return {
        "pool_id": pool["id"], "request_id": rid,
        "idempotency_key": f"environment-preview:{rid}",
        "spec": {
            "schema_version": 2, "workspace_id": rid, "owner_user_id": fields["actor_id"],
            "project_id": rid, "image_digest": artifact["image_digest"],
            "resources": {
                "cpu_millicores": r.cpu_millicores, "cpu_weight": defaults["cpu_weight"],
                "memory_high_bytes": max(64 << 20, r.memory_bytes * defaults["memory_high_percent"] // 100),
                "memory_max_bytes": r.memory_bytes,
                "memory_swap_max_bytes": defaults["memory_swap_max_bytes"],
                "pids_max": defaults["pids_max"], "nofile_max": defaults["nofile_max"],
                "max_runtime_seconds": int(_PREVIEW_TTL.total_seconds()),
            },
            "volume": {
                "volume_ref": fields["volume_ref"], "storage_mode": pool["storage_mode"],
                "bytes_logical_limit": r.disk_bytes, "inodes_logical_limit": defaults["inodes_logical_limit"],
                "single_file_bytes": min(r.disk_bytes, defaults["single_file_bytes"]),
                "tmpfs_bytes": min(r.disk_bytes, defaults["tmpfs_bytes"]),
                "uid": defaults["uid"], "gid": defaults["gid"],
            },
            "io": defaults["io"],
            "network": {
                "egress_bps": defaults["network"]["egress_bps"],
                "max_connections": defaults["network"]["max_connections"],
                "dns_policy": "deny_all", "allowed_hosts": [], "allowed_ports": [],
            },
            "secret_files": [],
            "environment": {"SM_RUNTIME_IDLE_TIMEOUT_SECONDS": str(max(61, min(300, r.idle_timeout_seconds)))},
            "plugin_environment": {"SM_WORKSPACE_ENV_PREVIEW": "1"},
            "container_port": defaults["container_port"], "base_path": "/",
            "image_pull_policy": "if_not_present",
        },
    }


def _binding(value, rid, states):
    if (not isinstance(value, dict) or value.get("workspace_id") != rid
            or value.get("state") not in states):
        raise WorkspaceProtocolError("预览运行时响应不一致")
    canonical_id(value.get("lease_id"))
    for name in ("fencing_epoch", "placement_version"):
        if type(value.get(name)) is not int or value[name] < 1:
            raise WorkspaceProtocolError("预览租约版本无效")
    _date(value["expires_at"])
    return value


def _start(repo, host, row):
    fields = row.fields
    rid = fields["runtime_resource_id"]
    attempt, artifact, recipe = _attempt(repo.data, fields["attempt_id"])
    pool = _pool(host, fields, attempt["arch"])
    if fields["state"] == "queued":
        row = repo.update(row, {"state": "starting", "pool_id": pool["id"]})
    request = _runtime_request(row.fields, artifact, recipe, pool)
    prepared = _binding(host.prepare_runtime(request), rid, {"acquiring", "active"})
    if row.fields.get("lease_id") and row.fields["lease_id"] != prepared["lease_id"]:
        raise WorkspaceProtocolError("预览租约身份不一致")
    # Store before start: initial Agent usage callback needs lease binding.
    row = repo.update(row, {"lease_id": prepared["lease_id"]})
    placement = host.resolve_runtime_placement(rid)
    if (not isinstance(placement, dict) or placement.get("workspace_id") != rid
            or placement.get("pool_id") != pool["id"] or placement.get("architecture") != attempt["arch"]):
        raise WorkspaceProtocolError("预览运行时放置架构不一致")
    if placement.get("disk_hard_quota") is not True:
        raise WorkspaceConflictError("运行池存储后端不支持可强制执行的预览容量")
    started = _binding(host.start_runtime(request), rid, {"active"})
    if any(started[k] != prepared[k] for k in ("lease_id", "placement_version", "fencing_epoch")):
        raise WorkspaceProtocolError("预览启动租约与准备阶段不一致")
    return repo.update(row, {"state": "running", "last_error": None})


def _renew(repo, host, row, now):
    fields = row.fields
    rid = fields["runtime_resource_id"]
    lease = host.resolve_runtime_lease(rid)
    if (not isinstance(lease, dict) or lease.get("workspace_id") != rid
            or type(lease.get("active")) is not bool):
        raise WorkspaceProtocolError("预览租约查询失败")
    if not lease["active"] or _date(lease["expires_at"]) <= now:
        return repo.update(row, {"state": "deleting"})
    if lease["lease_id"] != fields["lease_id"]:
        raise WorkspaceProtocolError("预览租约身份不一致")
    if (_date(lease["expires_at"]) - now) < timedelta(seconds=100):
        renewed = _binding(host.renew_runtime({
            "workspace_id": rid, "lease_id": lease["lease_id"],
            "fencing_epoch": lease["fencing_epoch"], "placement_version": lease["placement_version"],
        }), rid, {"active"})
        if renewed["lease_id"] != fields["lease_id"]:
            raise WorkspaceProtocolError("预览续期响应不一致")
    return row


def _delete(repo, host, row):
    fields = row.fields
    rid = fields["runtime_resource_id"]
    if fields["volume_ref"] != f"workspace-volume://{rid}":
        raise WorkspaceProtocolError("预览卷身份不一致")
    # Cancel original START using the durable host fence before removing
    # volume. This also covers uncertain starts and concurrent stop requests.
    cancelled = RuntimeStartCancellation.parse(host.cancel_runtime_start({
        "workspace_id": rid, "request_id": rid, "idempotency_key": f"environment-preview:{rid}",
    }), workspace_id=rid, operation_id=rid)
    if cancelled.state != "cancelled":
        return row
    if fields.get("lease_id") and cancelled.lease_id != fields["lease_id"]:
        raise WorkspaceProtocolError("预览回收租约身份不一致")
    if host.resolve_runtime_absence(rid) != {"workspace_id": rid, "absent": True}:
        return row
    if host.delete_volume({
        "schema_version": 1, "workspace_id": rid, "volume_ref": fields["volume_ref"],
        "idempotency_key": f"environment-preview-delete:{rid}",
    }) != {"workspace_id": rid, "volume_ref": fields["volume_ref"], "deleted": True}:
        raise WorkspaceProtocolError("预览卷删除未确认")
    return repo.update(row, {"state": "deleted"})


def _preview_expired(row, now):
    # 预览必须有有效、可确认的终止时间。损坏的期限不能无限续租。
    try:
        return _date(row.fields["expires_at"]) <= now
    except (ValueError, TypeError, WorkspaceProtocolError):
        return True


def _preview_work_kind(row, now):
    state = row.fields["state"]
    if state not in _ACTIVE:
        return None
    if state == "running" and not _preview_expired(row, now):
        return "renewal"
    return "operation"


def reconcile_previews(plugin, payload):
    """只派发单预览任务；慢镜像启动不再占住其它预览的续租。"""
    if payload != {}:
        raise ValueError("预览任务参数错误")
    repo = PreviewRepository(plugin.ctx.data)
    now = datetime.now(timezone.utc)
    enqueued = 0
    for row in repo.pending():
        kind = _preview_work_kind(row, now)
        if kind is None:
            continue
        preview_id = canonical_id(str(row.key.id))
        plugin.host_enqueue_task(
            "workspace-preview-renewals" if kind == "renewal" else "workspace-preview-operations",
            f"training_workspace.environment_preview_{kind}",
            {"preview_id": preview_id},
            coalesce_key=f"preview:{preview_id}",
        )
        enqueued += 1
    return {"enqueued": enqueued}


def process_preview(plugin, payload, *, kind):
    """重读权威状态并处理单个资源。跨队列迟到任务不得接管别的阶段。"""
    if not isinstance(payload, dict) or set(payload) != {"preview_id"} or kind not in {"renewal", "operation"}:
        raise ValueError("预览任务参数错误")
    preview_id = canonical_id(payload["preview_id"])
    repo = PreviewRepository(plugin.ctx.data)
    row = plugin.ctx.data.repository(_kind()).get(key=RecordKey(preview_id))
    now = datetime.now(timezone.utc)
    if not row or _preview_work_kind(row, now) != kind:
        return {"processed": 0}
    host = workspace_runtime_host(plugin)
    try:
        if kind == "renewal":
            _renew(repo, host, row, now)
        else:
            if row.fields["state"] != "deleting" and _preview_expired(row, now):
                row = repo.update(row, {"state": "deleting"})
            if row.fields["state"] in ("queued", "starting"):
                row = _start(repo, host, row)
            if row.fields["state"] == "deleting":
                _delete(repo, host, row)
        return {"processed": 1}
    except Exception as failure:
        # 不回显宿主响应。重新读取；例如延迟续租碰上管理员停止时，
        # 只有清理任务可以记录清理失败，绝不能改写删除意图。
        try:
            current = repo.owned(row.fields["actor_id"], preview_id)
            if kind == "operation" and current.fields["state"] == "deleting":
                repo.update(current, {"cleanup_attempts": current.fields["cleanup_attempts"] + 1,
                                      "last_error": current.fields.get("last_error") or "预览回收待重试"})
            elif kind == "operation" and current.fields["state"] in ("queued", "starting"):
                # A cache-only pull is not a Runtime startup failure. The
                # coalesced scheduler will poll this exact preview again; the
                # original expiry/cancel path still owns cleanup.
                if (isinstance(failure, PluginConflictError) and failure.retryable
                        and failure.code == "RUNTIME_IMAGE_PREPARATION_PENDING"
                        and not _preview_expired(current, datetime.now(timezone.utc))):
                    return {"processed": 0}
                message = failure.message if isinstance(failure, (WorkspaceConflictError, WorkspaceProtocolError, WorkspaceValidationError)) else "预览启动失败，正在回收"
                repo.update(current, {"state": "deleting", "last_error": message})
            elif kind == "renewal" and current.fields["state"] == "running":
                repo.update(current, {"last_error": "预览租约同步待重试"})
        except Exception:
            pass
        return {"processed": 0}

def preview_runtime_event(plugin, payload):
    """Acknowledge only telemetry for an isolated preview; never route actions."""
    rid = payload.get("workspace_id")
    if type(rid) is not str:
        return None
    try:
        canonical_id(rid)
    except WorkspaceValidationError:
        return None
    rows = plugin.ctx.data.repository(_kind()).list(DataQuery(
        filters=(DataFilter("runtime_resource_id", "eq", rid),), page_size=1)).records
    if not rows:
        return None
    fields = rows[0].fields
    if payload.get("event_type") not in ("volume_usage", "traffic_usage", "activity"):
        raise WorkspaceForbidden("隔离预览不允许项目、训练或凭据操作")
    if not fields.get("lease_id") or payload.get("lease_id") != fields["lease_id"]:
        raise WorkspaceForbidden("预览事件租约不一致")
    # Usage is ephemeral and enforced by the isolated Runtime's quota; no
    # accounting entry is written into any user's persistent storage profile.
    return {"accepted": True, "usage_id": payload.get("nonce")}
