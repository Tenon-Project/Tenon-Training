"""只读的项目删除资产盘点，以及绑定发起人、短时效的删除范围审阅快照。"""
from __future__ import annotations

from src.plugin_sdk.optional_member import read_optional_member
import hashlib
import json
import re
from collections.abc import Mapping

from src.plugin_sdk.cache_namespace import CacheKey
from src.plugin_sdk.data import DataFilter
from src.plugin_sdk.errors import PluginError

from ..exceptions import Conflict, IDORError
from .job_deletion import _rows, _matches

_NAMESPACE = "project_delete_preview"
_TTL = 120
_DISPLAY_LIMIT = 8
_TOKEN = re.compile(r"^[0-9a-f]{64}$")
_CATALOG = (
    ("jobs", "TrainingJob", ("name",), ""),
    ("experiments", "Experiment", ("name",), ""),
    ("datasets", "Dataset", ("name",), ""),
    ("dataset_versions", "DatasetVersion", ("version", "dataset_id"), "datasets"),
    ("environments", "EnvPreset", ("name",), ""),
    ("environment_versions", "EnvPresetVersion", ("version", "preset_id"), "environments"),
    ("runs", "TrackingRun", ("name",), ""),
    ("models", "RegisteredModel", ("name",), ""),
    ("model_versions", "RegisteredModelVersion", ("version", "registered_model_id"), "models"),
    ("model_versions", "ModelVersion", ("version_name",), ""),
    ("reports", "ExperimentReport", ("title",), ""),
    ("pipelines", "Pipeline", ("name",), ""),
    ("pipeline_runs", "PipelineRun", ("state", "pipeline_id"), "pipelines"),
    ("views", "RunSavedView", ("name",), ""),
    ("views", "RunComparisonSet", ("name",), ""),
    ("tensorboard_sessions", "TensorBoardSession", ("status",), ""),
    ("artifacts", "TrainingArtifact", ("name",), ""),
)

def _hash(value) -> str:
    """对可序列化值做规范化 JSON 后取 SHA-256 摘要。"""
    return hashlib.sha256(json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode()).hexdigest()

def _name(value, fallback: str) -> str:
    """清洗展示名：去空白、截断 200 字符，为空时回退到给定兜底值。"""
    clean = str(value or "").strip()[:200]
    return clean or fallback

def _group(key: str, items) -> dict:
    """把条目列表分组为展示结构：排序、计数、截取前 N 条并给出剩余数。"""
    values = sorted(items, key=lambda item: (item["name"].casefold(), item["id"]))
    return {"key": key, "count": len(values), "items": values[:_DISPLAY_LIMIT],
            "remaining": max(0, len(values) - _DISPLAY_LIMIT)}

def local_inventory(data, project_id: str):
    """盘点项目关联的全部资产：分组计数、资产快照摘要与名称映射。

    Args:
        data: 插件 SDK 数据客户端。
        project_id: 项目 id。

    Returns:
        (分组列表, 资产摘要哈希, 各组名称映射) 三元组。
    """
    groups: dict[str, list] = {}
    names: dict[str, dict] = {}
    snapshots = []
    project = DataFilter("project_id", "eq", project_id)
    for group, model, fields, parent in _CATALOG:
        filters = (project, DataFilter("deleted", "eq", False)) if model == "TrainingArtifact" else (project,)
        if model == "TrainingJob":
            from ..repositories.deletion_batches import scan_jobs
            values = scan_jobs(data, fields, filters)
        else:
            values = _rows(data, model, filters=filters, fields=fields, page_size=100)
        for row in values:
            identity = str(row.key.id)
            label = _name(row.fields[fields[0]], identity[:8])
            if parent:
                parent_id = str(row.fields[fields[1]])
                label = names.get(parent, {}).get(parent_id, parent_id[:8]) + " · " + label
            item = {"id": identity, "name": label}
            groups.setdefault(group, []).append(item)
            names.setdefault(group, {})[identity] = label
            snapshots.append((model, identity, row.version, label))
        groups.setdefault(group, [])
    # 这些对象与上面的资产关联；其引用由权威删除事务再次核对，
    # 这里不计入磁盘字节。
    return [_group(key, items) for key, items in groups.items()], _hash(sorted(snapshots)), names

def assert_asset_digest(data, project_id, expected):
    """核对当前资产盘点摘要与期望值一致；不一致说明资产已变化。

    Raises:
        Conflict: 资产摘要不匹配时抛出。
    """
    if expected and local_inventory(data, project_id)[1] != expected:
        raise Conflict("项目关联资产已变化，请重新查看删除范围并审批")

def _repositories(data, project_id, approved):
    """统计项目代码仓库：已批准删除的与需保留的分组及仓库快照摘要。"""
    from .project_deletion_saga import _repo_path
    active = _rows(data, "CodeRepository", filters=(DataFilter("project_id", "eq", project_id),
        DataFilter("status", "eq", "active")), fields=("external_id", "url", "web_url", "status"), page_size=100)
    approved_ids = {item["code_repository_id"] for item in approved}
    preserved = []
    for row in active:
        if str(row.fields.get("external_id") or "") in approved_ids:
            continue
        path = _repo_path(row.fields.get("web_url")) or _repo_path(row.fields.get("url"))
        preserved.append({"id": str(row.key.id), "name": "/".join(path) if path else str(row.key.id)[:8]})
    snapshots = [(str(row.key.id), row.version, str(row.fields.get("external_id") or ""),
                  str(row.fields.get("status"))) for row in active]
    return _group("repositories", [{"id": item["id"], "name": item["repository_name"]} for item in approved]), \
        _group("preserved_repositories", preserved), _hash(sorted(snapshots))

def _storage(data, project_id, scope, display):
    """汇总项目存储账本：预留、已分配、未分配与不确定用量及账本摘要。"""
    owner = {item["id"]: item["owner_user_id"] for item in scope}
    project = DataFilter("project_id", "eq", project_id)
    approved = lambda fields: (fields["owner_plugin_id"] == "training-workspace"
                               and owner.get(str(fields["workspace_id"])) == fields["user_id"]
                               and fields["resource_kind"] == "workspace_volume")
    reserved = allocated = unallocated = 0
    ledger = []
    allocations = {}
    uncertain = 0
    for model, field in (("StorageReservation", "reserved_logical_bytes"), ("StorageAllocation", "logical_bytes")):
        for row in _rows(data, model, filters=(project, DataFilter("state", "eq", "active")),
                         fields=("owner_plugin_id", "workspace_id", "user_id", "resource_kind", field), page_size=100):
            amount = int(row.fields[field])
            if amount < 0: raise Conflict("项目存储账本包含无效计费数据")
            if not approved(row.fields):
                uncertain += amount
                continue
            if model == "StorageReservation": reserved += amount
            else:
                allocated += amount
                allocations[str(row.key.id)] = amount
            ledger.append((model, str(row.key.id), row.version, amount))
    for row in _rows(data, "StorageUsageCurrent", filters=(project,), fields=("owner_plugin_id", "workspace_id", "user_id",
            "resource_kind", "charged_logical_bytes", "logical_bytes", "allocation_id"), page_size=100):
        amount = int(row.fields["charged_logical_bytes"])
        if amount < 0: raise Conflict("项目存储账本包含无效计费数据")
        if not approved(row.fields):
            uncertain += amount
            continue
        unallocated += amount
        allocation_id = str(row.fields.get("allocation_id") or "")
        if allocation_id in allocations:
            # 已批准的工作区现在要求终态零回执：
            # 其观察到的逻辑字节在删除后不得再次计费。
            delta = int(row.fields["logical_bytes"]) - amount
            if not 0 <= delta <= allocations[allocation_id]:
                raise Conflict("项目存储账本的已分配和实际计费量不一致")
        ledger.append(("StorageUsageCurrent", str(row.key.id), row.version, amount))
    observations = [entry["observed_physical_bytes"] for entry in display]
    physical = (str(sum(int(x) for x in observations)) if len(observations) == len(scope)
                and all(x is not None for x in observations) else None)
    return {"logical_bytes": str(reserved + allocated + unallocated), "reserved_bytes": str(reserved),
            "allocated_bytes": str(allocated), "unallocated_usage_bytes": str(unallocated),
            "uncertain_usage_bytes": str(uncertain),
            "observed_physical_bytes": physical, "physical_release_known": False,
            "workspace_count": len(scope)}, _hash(sorted(ledger))

def _key(project_id, user_id, token):
    """构造快照缓存键（项目、用户、令牌三元组）。"""
    return CacheKey({"project_id": project_id, "user_id": user_id, "token": token})

def _cache(plugin):
    """获取删除预览命名空间缓存。"""
    return plugin.ctx.cache.namespace(_NAMESPACE)

def _cross_dataset_blocker(data, project_id, dataset_ids):
    """阻断跨项目数据集引用：其他项目任务仍引用待删数据集版本时拒绝删除。

    Raises:
        Conflict: 存在跨项目引用时抛出。
    """
    if not dataset_ids: return
    from ..repositories.deletion_batches import scan_jobs
    for row in scan_jobs(data, ("project_id", "dataset_version_ids_json", "repro_bundle_json")):
        if str(row.fields["project_id"]) == project_id: continue
        if (_matches(row.fields["dataset_version_ids_json"], dataset_ids)
                or _matches(row.fields["repro_bundle_json"], dataset_ids)):
            raise Conflict("其他项目任务仍引用该数据集版本，无法删除")

def preview(actor, project, repository):
    """生成项目删除范围预览：资产分组、存储汇总、阻断项与审阅令牌。

    Args:
        actor: 操作者上下文。
        project: 项目记录。
        repository: 代码仓库服务适配器。

    Returns:
        含 project_id、project_name、groups、storage、blockers、
        preview_token、expires_in_seconds（可选 resume_approval_id）的字典。
    """
    from .. import _get_plugin
    from .project_deletion_saga import active_intent, PARTIAL, inspect_workspace_scope_details, inspect_repository_scope
    plugin = _get_plugin()
    data = plugin.ctx.data
    project_id = project.id
    groups, assets_digest, names = local_inventory(data, project_id)
    blockers = []
    active = active_intent(data, project_id)
    supersedes = ""
    if active:
        if active.fields["state"] == "partial_reported" and active.fields["actor_user_id"] == actor.user_id:
            supersedes = str(active.fields["approval_id"])
        else:
            blockers.append("本项目已有删除操作正在处理，或需要原发起人继续")
    workspace_scope = repository_scope = ()
    workspace_display = []
    workspace_unknown = repo_unknown = bool(blockers)
    if not blockers:
        try:
            workspace_scope, workspace_display = inspect_workspace_scope_details(project_id)
        except (Conflict, PluginError) as error:
            workspace_unknown = True
            blockers.append(read_optional_member(error, lambda member: member.message, str(error))[:500])
        try:
            repository_scope = inspect_repository_scope(project_id)
        except (Conflict, PluginError) as error:
            repo_unknown = True
            blockers.append(read_optional_member(error, lambda member: member.message, str(error))[:500])
    if not blockers:
        try:
            from .project_deletion_saga import _actor_authorized
            _actor_authorized(plugin, project, actor.user_id, local_only=not workspace_scope and not repository_scope and not supersedes)
            repository.assert_project_delete_ready(project_id, approved_workspace_scope=workspace_scope)
            _cross_dataset_blocker(data, project_id, set(names.get("dataset_versions", {})))
        except (Conflict, IDORError, PluginError) as error:
            blockers.append(read_optional_member(error, lambda member: member.message, str(error))[:500])
    workspaces = [{"id": d["id"], "name": d["name"]} for d in workspace_display]
    points = [{"id": point["id"], "name": _name(next((d["name"] for d in workspace_display if d["id"] == item["id"]), ""),item["id"][:8]) + " · " + point["id"][:8]}
              for item in workspace_scope for point in item["recovery_points"]]
    groups.extend((_group("workspaces", workspaces), _group("recovery_points", points)))
    owned, preserved, repo_digest = _repositories(data, project_id, repository_scope)
    # 提供方不可用不能作为「其仓库将被保留」的证据。
    if repo_unknown:
        owned["unknown"] = preserved["unknown"] = True
    if workspace_unknown:
        groups[-2]["unknown"] = groups[-1]["unknown"] = True
    groups.extend((owned, preserved))
    storage, ledger_digest = _storage(data, project_id, workspace_scope, workspace_display)
    storage["scope_confirmed"] = not workspace_unknown
    token = None
    if not blockers:
        snapshot = {"project_id": project_id, "user_id": actor.user_id, "project_version": project.version,
                    "asset_digest": assets_digest, "repository_digest": repo_digest, "ledger_digest": ledger_digest,
                    "workspaces": list(workspace_scope), "repositories": list(repository_scope), "supersedes": supersedes,
                    "counts": {g["key"]: g["count"] for g in groups}, "quota_bytes": storage["logical_bytes"]}
        token = _hash(snapshot)
        try:
            _cache(plugin).set(key=_key(project_id, actor.user_id, token), value=snapshot, ttl_seconds=_TTL)
        except (PluginError, ValueError):
            token = None
            blockers.append("删除范围暂时无法保存，请重新检查后提交")
    result = {"project_id": project_id, "project_name": project.name, "groups": groups,
              "storage": storage, "blockers": blockers, "preview_token": token, "expires_in_seconds": _TTL}
    if supersedes:
        result["resume_approval_id"] = supersedes
    return result

def resolve_preview(actor, project, repository, token, supersedes):
    """校验并解析删除审阅快照：令牌、摘要、版本与 supersedes 必须全部一致。

    Args:
        actor: 操作者上下文。
        project: 项目记录。
        repository: 代码仓库服务适配器。
        token: 预览令牌（64 位十六进制）。
        supersedes: 续接的审批 id。

    Returns:
        (工作区范围, 仓库范围, 资产摘要, 计数, 配额字节) 五元组。

    Raises:
        Conflict: 令牌缺失、快照失效、摘要或版本变化时抛出。
    """
    from .. import _get_plugin
    from .project_deletion_saga import _optional_scope, _repo_scope, _repo_bindings
    if type(token) is not str or not _TOKEN.fullmatch(token):
        raise Conflict("请先查看当前项目删除范围")
    plugin = _get_plugin()
    try:
        snapshot = _cache(plugin).get(key=_key(project.id, actor.user_id, token), default=None)
    except PluginError as error:
        raise Conflict("删除范围已失效，请重新查看") from error
    if (not isinstance(snapshot, Mapping) or _hash(dict(snapshot)) != token
            or snapshot.get("project_id") != project.id or snapshot.get("user_id") != actor.user_id
            or snapshot.get("project_version") != project.version or snapshot.get("supersedes") != supersedes):
        raise Conflict("删除范围已变化或过期，请重新查看后提交")
    scope = _optional_scope(snapshot["workspaces"])
    repositories = _repo_scope(snapshot["repositories"])
    assert_asset_digest(plugin.ctx.data, project.id, snapshot["asset_digest"])
    if _repositories(plugin.ctx.data, project.id, repositories)[2] != snapshot["repository_digest"]:
        raise Conflict("项目仓库已变化，请重新查看删除范围")
    _repo_bindings(plugin.ctx.data, project.id, repositories)
    if _storage(plugin.ctx.data, project.id, scope, [])[1] != snapshot["ledger_digest"]:
        raise Conflict("项目存储用量已变化，请重新查看删除范围")
    repository.assert_project_delete_ready(project.id, approved_workspace_scope=scope)
    # 提供方的精确版本、远端引用与完整工作区集合在执行时再次核验。
    # 保留已批准快照，避免提交瞬间触发重复的同步远端请求风暴。
    return scope, repositories, snapshot["asset_digest"], snapshot["counts"], snapshot["quota_bytes"]
