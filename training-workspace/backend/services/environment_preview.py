"""隔离且会过期的、仅限管理员使用的镜像预览。

预览从不产生 Workspace 记录：它使用独立的运行时资源、卷与合成命名空间，
不下发任何 Git、推理、训练或用户凭据。持久化的预览行本身即清理检查点，
即便启动请求已派发但响应丢失，也能据此收敛。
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
    """校验预览相关标识是规范 UUID 字符串，否则抛出预览标识无效。"""
    if type(value) is str:
        try:
            if str(UUID(value)) == value:
                return value
        except ValueError:
            pass
    raise WorkspaceValidationError("预览标识无效")


def _date(value):
    """把 ISO 字符串或 datetime 归一为带时区的 datetime。"""
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if not isinstance(value, datetime) or value.tzinfo is None:
        raise WorkspaceProtocolError("预览时间无效")
    return value


def _kind():
    """返回预览记录所属的仓储名称。"""
    return "WorkspaceEnvPreview"


def _attempt(data, attempt_id):
    """读取并校验一次成功的构建尝试及其镜像产物。

    Args:
        data: 插件数据网关对象。
        attempt_id: 构建尝试标识。

    Returns:
        (尝试字段, 制品字段, 环境配方) 三元组。

    Raises:
        WorkspaceConflictError: 尝试未成功、产物或构建缺失、摘要或扫描状态无效、
            镜像架构与构建配置不匹配时抛出。
    """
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
    """把预览记录投影为对外视图字典。"""
    fields = row.fields
    attempt = data.repository("WorkspaceEnvAttempt").get(key=RecordKey(fields["attempt_id"]))
    return {
        "id": str(row.key.id), "attempt_id": str(fields["attempt_id"]),
        "arch": attempt.fields["arch"] if attempt else None,
        "state": fields["state"], "expires_at": fields["expires_at"],
        "error": fields.get("last_error"),
    }


class PreviewRepository:
    """预览记录的仓储封装，负责幂等创建、归属校验与乐观并发更新。"""

    def __init__(self, data):
        """绑定插件数据网关。

        Args:
            data: 插件数据网关对象。
        """
        self.data = data

    def list(self, actor_id):
        """列出指定管理员最近的预览视图。

        Args:
            actor_id: 管理员用户标识。

        Returns:
            按创建时间倒序、最多 20 条的预览视图列表。
        """
        return [_view(self.data, row) for row in self.data.repository(_kind()).list(DataQuery(
            filters=(DataFilter("actor_id", "eq", actor_id),),
            ordering=(DataSort("created_at", "desc"),), page_size=20,
        )).records]

    def owned(self, actor_id, preview_id):
        """取回并确认预览归属当前管理员。

        Args:
            actor_id: 管理员用户标识。
            preview_id: 预览标识。

        Returns:
            归属校验通过的预览记录。

        Raises:
            WorkspaceValidationError: 预览标识不是规范 UUID 时抛出。
            WorkspaceForbidden: 预览不存在或不属于该管理员时抛出。
        """
        canonical_id(preview_id)
        row = self.data.repository(_kind()).get(key=RecordKey(preview_id))
        if not row or row.fields["actor_id"] != actor_id:
            raise WorkspaceForbidden("预览不存在或无权访问")
        return row

    def view(self, actor_id, preview_id):
        """取回归属校验后的单个预览视图。"""
        return _view(self.data, self.owned(actor_id, preview_id))

    def create(self, actor_id, attempt_id, request_id, *, now):
        """按幂等键创建预览记录。

        Args:
            actor_id: 管理员用户标识。
            attempt_id: 已通过校验的构建尝试标识。
            request_id: 客户端请求标识，与 actor_id 共同构成幂等键。
            now: 当前时间，用于计算过期时刻。

        Returns:
            新建或已存在的预览视图。

        Raises:
            WorkspaceValidationError: 标识不是规范 UUID 时抛出。
            WorkspaceConflictError: 幂等键对应内容不一致、镜像不可预览，
                或该管理员并发预览数已达上限时抛出。
        """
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
            # 限制每位管理员的并发预览数，并与幂等插入串行化；
            # 运行时宿主侧会独立再做一次容量校验。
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
        """停止指定预览，把状态推进到 deleting。"""
        row = self.owned(actor_id, preview_id)
        if row.fields["state"] not in ("deleted", "deleting"):
            row = self.update(row, {"state": "deleting"})
        return _view(self.data, row)

    def update(self, row, values):
        """按记录版本号做乐观并发更新。"""
        return self.data.repository(_kind()).update(row.key, UpdateRecord(values), expected_version=row.version)

    def pending(self):
        """按状态遍历所有待处理的预览记录。"""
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
    """挑选满足架构与资源隔离要求的运行池。

    Args:
        host: 运行时宿主对象。
        fields: 预览记录字段。
        arch: 目标架构。

    Returns:
        选中的运行池字典。

    Raises:
        WorkspaceConflictError: 无匹配架构或无可用运行池时抛出。
    """
    raw = host.list_pools({"user_id": fields["actor_id"], "username": f"user-{fields['actor_id']}",
                           "is_superuser": True})
    # 受管准入把摘要绑定到 owner/架构/池；派发实际启动前先核对最终放置结果。
    candidates = [p for p in raw if arch in p["architectures"]
                  and p["available"] is True and p["draining"] is False]
    pinned = fields.get("pool_id")
    if pinned:
        candidates = [p for p in raw if p["id"] == pinned and arch in p["architectures"]]
    if not candidates:
        raise WorkspaceConflictError("没有匹配镜像架构且满足资源隔离要求的可用运行池")
    return candidates[0]


def _runtime_request(fields, artifact, recipe, pool):
    """构造预览的运行时启动请求（隔离命名空间、禁网、无凭据文件）。

    Args:
        fields: 预览记录字段。
        artifact: 镜像制品字段。
        recipe: 环境配方对象。
        pool: 选中的运行池字典。

    Returns:
        可直接交给运行时宿主的启动请求字典。

    Raises:
        WorkspaceProtocolError: 预览卷身份不一致时抛出。
    """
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
    """校验运行时返回的租约绑定归属于本预览且状态合法。

    Args:
        value: 运行时宿主返回的绑定字典。
        rid: 预览的运行时资源标识。
        states: 允许出现的状态集合。

    Returns:
        校验通过的绑定字典。

    Raises:
        WorkspaceValidationError: lease_id 不是规范 UUID 时抛出。
        WorkspaceProtocolError: 资源标识、状态、租约版本或过期时间非法时抛出。
    """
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
    """准备、放置并启动预览运行时，把预览推进到 running。

    Args:
        repo: 预览仓储对象。
        host: 运行时宿主对象。
        row: 预览记录。

    Returns:
        状态更新后的预览记录。

    Raises:
        WorkspaceProtocolError: 租约身份、放置架构或租约版本不一致时抛出。
        WorkspaceConflictError: 运行池存储后端不支持强制容量时抛出。
    """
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
    # 先落库再启动：Agent 首次用量回调需要租约绑定信息。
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
    """续期预览租约；租约已失效或即将过期时分别转为删除或提前续期。

    Args:
        repo: 预览仓储对象。
        host: 运行时宿主对象。
        row: 预览记录。
        now: 当前时间。

    Returns:
        续期后的预览记录；租约失效时返回状态改为 deleting 的记录。

    Raises:
        WorkspaceProtocolError: 租约查询失败、租约身份不一致或续期响应不一致时抛出。
    """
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
    """取消预览启动并回收卷，把预览推进到 deleted。

    Args:
        repo: 预览仓储对象。
        host: 运行时宿主对象。
        row: 预览记录。

    Returns:
        删除完成后的预览记录；启动取消或资源缺席未确认时返回原记录。

    Raises:
        WorkspaceProtocolError: 预览卷身份不一致、回收租约身份不一致或卷删除未确认时抛出。
    """
    fields = row.fields
    rid = fields["runtime_resource_id"]
    if fields["volume_ref"] != f"workspace-volume://{rid}":
        raise WorkspaceProtocolError("预览卷身份不一致")
    # 先借助宿主的持久化栅栏取消原始 START，再删除卷；
    # 这一步同样覆盖启动结果不确定与并发停止请求的情形。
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
    """判断预览是否已过期；期限损坏时按已过期处理。"""
    # 预览必须有有效、可确认的终止时间。损坏的期限不能无限续租。
    try:
        return _date(row.fields["expires_at"]) <= now
    except (ValueError, TypeError, WorkspaceProtocolError):
        return True


def _preview_work_kind(row, now):
    """判定预览当前应归入的工作类别。

    Args:
        row: 预览记录。
        now: 当前时间。

    Returns:
        未过期且仍在运行的预览返回 "renewal"，其它活跃预览返回 "operation"，
        非活跃预览返回 None。
    """
    state = row.fields["state"]
    if state not in _ACTIVE:
        return None
    if state == "running" and not _preview_expired(row, now):
        return "renewal"
    return "operation"


def reconcile_previews(plugin, payload):
    """只派发单预览任务；慢镜像启动不再占住其它预览的续租。

    Args:
        plugin: 插件宿主对象，提供数据网关与任务入队能力。
        payload: 调度载荷，必须为空字典。

    Returns:
        含 enqueued 计数的字典，表示本次派发的预览任务数量。

    Raises:
        ValueError: 载荷非空字典时抛出。
    """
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
    """重读权威状态并处理单个资源。跨队列迟到任务不得接管别的阶段。

    Args:
        plugin: 插件宿主对象，提供数据网关与运行时宿主入口。
        payload: 任务载荷，必须恰好包含 preview_id。
        kind: 工作类别，取值为 renewal 或 operation。

    Returns:
        含 processed 计数的字典；实际处理了预览时为 1，跳过或失败为 0。

    Raises:
        ValueError: 载荷形状不符或 kind 非法时抛出。
    """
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
                # 仅缓存拉取不算运行时启动失败。合并后的调度器会再次轮询这条预览；
                # 清理动作仍由原始的过期/取消路径负责。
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
    """只确认隔离预览的遥测事件，绝不转发任何操作。

    Args:
        plugin: 插件宿主对象，提供数据网关。
        payload: 运行时上报的事件载荷。

    Returns:
        事件属于本插件预览时返回含 accepted 与 usage_id 的确认字典；
        非预览事件返回 None。

    Raises:
        WorkspaceForbidden: 事件类型不属于用量/流量/活跃三类，或租约与预览
            记录不一致时抛出。
    """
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
    # 用量数据是临时的，由隔离运行时自身的配额强制执行；
    # 不会在任何用户的持久化存储画像中写入计量记录。
    return {"accepted": True, "usage_id": payload.get("nonce")}
