"""项目删除前的工作区/专属仓库持久化回收协调（saga）。

删除项目前必须先经显式审批回收其专属工作区与 SCM 托管仓库。本模块
维护 ``ProjectDeletionIntent`` 协调状态机：

- ``review_pending`` → ``pending`` → ``reclaiming``（工作区）→
  ``reclaiming_repo``（专属仓库）→ ``finalizing`` → ``succeeded``；
- 每个阶段可停在 ``blocked_partial``/``partial_reported``，由调度器
  ``reconcile`` 按同一批准范围重试；
- 跨插件回收（training-workspace / scm-gitea）经宿主委托凭证以原请求者
  身份执行，回收范围严格锁定在审批快照内。
"""
from __future__ import annotations

import time
import uuid
from collections.abc import Mapping
from urllib.parse import unquote, urlsplit

from src.plugin_sdk import guard
from src.plugin_sdk.data import CreateRecord, DataFilter, DataQuery, DataSort, UpdateRecord
from src.plugin_sdk.errors import PluginConflictError, PluginNotFoundError, PluginPermissionError, PluginUnavailableError
from src.plugin_sdk.runtime import get_actor_user_id, get_caller_plugin_id, get_invocation_project_ids, get_invocation_delegation_id

from ..exceptions import Conflict, IDORError, NotFound
from ..repositories.project_management import ActiveProjectJobs, ProjectManagementRepository

OPERATION = "training.delete.project_assets_workspaces"
REPOSITORY_OPERATION = "training.delete.project_assets_repositories"
RESUME_OPERATION = "training.delete.project_assets_resume"
KIND = "plugin:training-core/project_delete"
MODEL = "ProjectDeletionIntent"
FIELDS = ("approval_id", "project_id", "actor_user_id", "scope_json", "progress_json", "state", "reason")
REVIEW = "review_pending"
ACTIVE = ("pending", "reclaiming", "reclaiming_repo", "finalizing")
PARTIAL = ("blocked_partial", "partial_reported")
FENCED = ACTIVE + PARTIAL
TERMINAL = ("succeeded", "failed", "blocked_partial")
PROCESS_API = "training.project_delete.process"
AUTHORIZE_API = "training.project_delete.authorize"


class DeleteDryRunComplete(Exception):
    """删除树预检完整通过时抛出：回滚验证结果但不提交实际删除。"""


def _uuid(value):
    """校验值为规范 UUID 字符串；非法时抛 ValueError。"""
    if type(value) is not str or str(uuid.UUID(value)) != value:
        raise ValueError("审批标识无效")
    return value


def _scope(value):
    """校验并规范化工作区删除范围（字段集、状态、恢复点、去重排序）。

    Raises:
        Conflict: 范围无效、超限、含未结束工作区或恢复点非法/重复。
    """
    if type(value) is not list or not 1 <= len(value) <= 100:
        raise Conflict("工作区删除范围无效或超过安全上限")
    items = []
    for item in value:
        if type(item) is not dict or set(item) != {"id", "version", "owner_user_id", "state", "recovery_points"}:
            raise Conflict("工作区删除范围无效")
        if (type(item["version"]) is not int or item["version"] < 1
                or type(item["owner_user_id"]) is not int or item["owner_user_id"] <= 0
                or item["state"] not in ("stopped", "dormant", "expired", "failed")):
            raise Conflict("请先正常结束项目中运行或尚未完成操作的工作区")
        points = item["recovery_points"]
        if type(points) is not list or len(points) > 500:
            raise Conflict("工作区恢复点删除范围无效")
        normalized = []
        for point in points:
            if (type(point) is not dict or set(point) != {"id", "version"}
                    or type(point["version"]) is not int or point["version"] < 1):
                raise Conflict("工作区恢复点删除范围无效")
            normalized.append({"id": _uuid(point["id"]), "version": point["version"]})
        if len({point["id"] for point in normalized}) != len(normalized):
            raise Conflict("工作区恢复点删除范围重复")
        items.append({**item, "id": _uuid(item["id"]),
                      "recovery_points": sorted(normalized, key=lambda point: point["id"])})
    if len({i["id"] for i in items}) != len(items):
        raise Conflict("工作区删除范围重复")
    return tuple(sorted(items, key=lambda i: i["id"]))


def _optional_scope(value):
    """空列表视为无范围；否则走完整 _scope 校验。"""
    return () if value == [] else _scope(value)


_REPOSITORY_FIELDS = {"id", "code_repository_id", "version", "owner_plugin_id",
                      "organization_name", "organization_id", "repository_name",
                      "gitea_repository_id", "refs_sha256"}


def _repo_scope(value):
    """校验并规范化专属仓库删除范围（字段集、归属、引用快照哈希、去重）。

    Raises:
        Conflict: 范围无效、归属不一致、仓库名含路径分隔符或哈希非法。
    """
    if type(value) is not list or len(value) > 100:
        raise Conflict("专属仓库删除范围无效")
    rows = []
    for item in value:
        if type(item) is not dict or set(item) != _REPOSITORY_FIELDS:
            raise Conflict("专属仓库删除范围无效")
        if (item["owner_plugin_id"] != "training-workspace"
                or any(type(item[k]) is not int or item[k] <= 0
                       for k in ("version", "organization_id", "gitea_repository_id"))
                or not isinstance(item["organization_name"], str)
                or not isinstance(item["repository_name"], str)
                or not item["repository_name"]
                or any(ch in item["repository_name"] for ch in "/\\")
                or not isinstance(item["refs_sha256"], str)
                or len(item["refs_sha256"]) != 64
                or any(ch not in "0123456789abcdef" for ch in item["refs_sha256"])):
            raise Conflict("专属仓库归属或引用快照无效")
        rows.append({**item, "id": _uuid(item["id"]), "code_repository_id": _uuid(item["code_repository_id"])})
    if len({row["id"] for row in rows}) != len(rows) or len({row["gitea_repository_id"] for row in rows}) != len(rows):
        raise Conflict("专属仓库删除范围重复")
    return tuple(sorted(rows, key=lambda row: row["id"]))


def _repo_path(url):
    """保守地规范化仓库 URL 为 (org, name) 小写元组，用于跨项目引用比对。"""
    if not isinstance(url, str) or not url:
        return None
    parts = unquote(urlsplit(url).path).strip("/").split("/")
    if len(parts) < 2:
        return None
    org, name = parts[-2:]
    if name.casefold().endswith(".git"):
        name = name[:-4]
    return org.casefold(), name.casefold()


def _repo_bindings(data, project_id, candidates, *, omit_shared=False, allow_deleted=False):
    """核验候选仓库确属项目专属：组织名、登记一致性与跨项目引用排查。

    Args:
        candidates: _repo_scope 规范化后的仓库范围。
        omit_shared: 为真时跳过存在其他项目引用的仓库（预检展示用）。
        allow_deleted: 允许已标记 deleted 的登记（回收阶段复验用）。

    Returns:
        确认专属的仓库元组。

    Raises:
        Conflict: 不在专属组织、登记不一致或存在跨项目引用。
    """
    if not candidates:
        return ()
    from .job_deletion import _rows
    rows = _rows(data, "CodeRepository", fields=("project_id", "external_id", "url", "web_url", "status"))
    exclusive = []
    for item in candidates:
        expected_org = "sm-p-" + uuid.UUID(project_id).hex
        if item["organization_name"].casefold() != expected_org:
            raise Conflict("仓库不在项目专属组织内")
        matched = (item["organization_name"].casefold(), item["repository_name"].casefold())
        owned = [r for r in rows if str(r.fields["project_id"]) == project_id
                 and str(r.fields["external_id"] or "") == item["code_repository_id"]]
        if (len(owned) != 1 or owned[0].fields["status"] not in ({"active", "deleted"} if allow_deleted else {"active"})
                or matched not in {_repo_path(owned[0].fields["url"]), _repo_path(owned[0].fields["web_url"])}):
            raise Conflict("托管仓库登记与专属物理仓库归属不一致")
        shared = any(str(r.fields["project_id"]) != project_id
                     and matched in {_repo_path(r.fields["url"]), _repo_path(r.fields["web_url"])}
                     for r in rows)
        if shared:
            if omit_shared:
                continue
            raise Conflict("该仓库出现其他项目引用，已停止永久删除")
        exclusive.append(item)
    return tuple(exclusive)


def inspect_repository_scope(project_id):
    """向 scm-gitea 预检项目专属仓库的安全回收范围并本地复验归属。

    Returns:
        可安全删除的仓库范围元组；无托管仓库且提供方不可用时返回空元组。

    Raises:
        Conflict: 无法核实范围、提供方返回明确拒绝原因或复验失败。
    """
    plugin = _plugin()
    from .job_deletion import _exists
    managed = _exists(plugin.ctx.data, "CodeRepository", DataFilter("project_id", "eq", project_id),
                      DataFilter("external_id", "is_null", False), DataFilter("status", "eq", "active"),
                      select=("external_id",))
    try:
        raw = plugin.call_plugin_api("scm-gitea", "scm.project_delete.inspect", {"project_id": project_id})
    except (PermissionError, ValueError, PluginNotFoundError, PluginUnavailableError) as exc:
        if (not managed and (isinstance(exc, (PluginNotFoundError, PluginUnavailableError)) or
                str(exc) in {"目标插件 scm-gitea 未加载", "目标插件 scm-gitea 未启用"})):
            return ()
        raise Conflict("无法核实项目专属托管仓库的安全回收范围") from exc
    if (isinstance(raw, Mapping) and set(raw) == {"project_id", "repositories", "reason"}
            and raw["project_id"] == project_id and raw["repositories"] == [] and isinstance(raw["reason"], str)):
        raise Conflict(raw["reason"][:500])
    if not isinstance(raw, Mapping) or set(raw) != {"project_id", "repositories"} or raw["project_id"] != project_id:
        raise Conflict("专属仓库回收检查结果无效")
    scope = _repo_scope(raw["repositories"])
    # 提供方会省略已知的原生共享或 external/fork/public/mirror 绑定；
    # 含义不明的响应已在上方以 reason 形式明确拒绝。
    return _repo_bindings(plugin.ctx.data, project_id, scope, omit_shared=True)


def fence_repository_attachment(data, project_id, url, web_url):
    """把新的托管仓库挂载序列化到所属项目删除围栏之后，防止竞态挂载。"""
    from src.plugin_sdk.data import RecordKey
    from .job_deletion import touch_project_scope
    for target in sorted({path[0] for path in (_repo_path(url), _repo_path(web_url)) if path}):
        if not target.startswith("sm-p-") or len(target) != 37:
            continue
        try:
            owner_id = str(uuid.UUID(target[5:]))
        except ValueError:
            continue
        if owner_id == str(project_id):
            continue
        owner = data.repository("Project").get(key=RecordKey(owner_id), select=("membership_version",))
        if owner is not None:
            touch_project_scope(data, project_id=owner_id, expected_version=owner.version)


def _plugin():
    """取 training-core 插件实例。"""
    from .. import _get_plugin
    return _get_plugin()


def inspect_workspace_scope(project_id):
    """预检项目工作区回收范围（仅范围，不含显示信息）。"""
    return _inspect_workspace_scope(project_id, include_details=False)[0]


def inspect_workspace_scope_details(project_id):
    """预检项目工作区回收范围，附带展示信息（名称与观测物理字节）。"""
    return _inspect_workspace_scope(project_id, include_details=True)


def _inspect_workspace_scope(project_id, *, include_details):
    """调用 training-workspace 预检回收范围并严格校验响应结构。

    提供方未加载/未启用时视为无工作区；明确拒绝原因以 Conflict 抛出。

    Returns:
        (工作区范围元组, 显示信息列表) 二元组。
    """
    plugin = _plugin()
    payload = {"project_id": project_id, **({"include_details": True} if include_details else {})}
    try:
        raw = plugin.call_plugin_api("training-workspace", "workspace.project_delete.inspect", payload)
    except (PluginNotFoundError, PluginUnavailableError):
        return (), []
    except (PermissionError, ValueError) as exc:
        if str(exc) in {"目标插件 training-workspace 未加载", "目标插件 training-workspace 未启用"}:
            return (), []
        raise
    if isinstance(raw, Mapping) and set(raw) == {"project_id", "workspaces", "reason"} and raw["project_id"] == project_id and raw["workspaces"] == [] and isinstance(raw["reason"], str):
        raise Conflict(raw["reason"][:500])
    fields = {"project_id", "workspaces", "display"} if include_details else {"project_id", "workspaces"}
    if (not isinstance(raw, Mapping) or set(raw) != fields or raw["project_id"] != project_id
            or type(raw["workspaces"]) is not list):
        raise Conflict("工作区回收检查结果无效")
    scope = _scope(raw["workspaces"]) if raw["workspaces"] else ()
    if not include_details:
        return scope, []
    display = raw["display"]
    if type(display) is not list or len(display) != len(scope):
        raise Conflict("工作区预检显示范围不完整")
    for entry, item in zip(display, scope):
        if (type(entry) is not dict or set(entry) != {"id", "name", "observed_physical_bytes"}
                or entry["id"] != item["id"] or type(entry["name"]) is not str or not entry["name"].strip()
                or len(entry["name"]) > 120
                or (entry["observed_physical_bytes"] is not None
                    and (type(entry["observed_physical_bytes"]) is not str or not entry["observed_physical_bytes"].isdigit()
                         or len(entry["observed_physical_bytes"]) > 19))):
            raise Conflict("工作区预检显示范围无效")
    return scope, display


def _one(data, filters):
    """按过滤条件取唯一协调记录；多于一条视为状态损坏。"""
    result = data.repository(MODEL).list(DataQuery(filters=tuple(filters), select=FIELDS, page_size=2))
    if result.total > 1:
        raise Conflict("项目删除协调状态不唯一")
    return result.records[0] if result.records else None


def find_by_approval(data, approval_id):
    """按审批 ID 查找协调记录。"""
    return _one(data, (DataFilter("approval_id", "eq", approval_id),))


def active_intent(data, project_id):
    """取项目当前处于围栏中（活动或部分完成）的协调记录。"""
    return _one(data, (DataFilter("project_id", "eq", project_id), DataFilter("state", "in", FENCED)))


def assert_no_pending_intent(data, project_id, *, approval_id=""):
    """项目存在其他进行中的回收协调时拒绝创建/修改关联资源。"""
    row = active_intent(data, str(project_id))
    if row is not None and str(row.fields["approval_id"]) != str(approval_id):
        raise Conflict("项目正在回收关联资源，暂不能创建或修改相关资源")


def _actor_authorized(plugin, project, actor_user_id, *, local_only=False):
    """校验审批请求者具备项目删除授权（项目所有者/管理员或本地超管）。"""
    if type(actor_user_id) is not int or actor_user_id <= 0:
        raise IDORError("审批请求者无效")
    permission = plugin.ctx.users.check_permission(
        user_id=actor_user_id, permissions=("plugin.training-core.project.admin",),
    )
    if permission.allowed is not True:
        raise IDORError("需要当前项目管理权限")
    if project.owner_user_id == actor_user_id:
        return
    member = ProjectManagementRepository(plugin.ctx.data).member(project.id, actor_user_id)
    if member is not None and member.role in {"owner", "admin"}:
        return
    # 仅当不回收任何工作区或原生仓库时，才为已核实的当前全局管理员
    # 保留原有的项目资产删除权限。
    if local_only and get_actor_user_id(default=None) == actor_user_id:
        profile = plugin.ctx.users.get_current_profile()
        if profile.user_id == actor_user_id and profile.is_superuser is True:
            return
    # 未加入本项目的系统管理员不得静默冒充已加入用户来批准销毁私有文件。
    raise IDORError("回收项目内工作区必须由项目所有者或项目管理员发起")


def _approval_state(approval_id):
    """查询宿主 Guard 审批状态；记录不存在时返回 'missing'。"""
    try:
        state = guard.get_status(approval_id)
    except Exception as exc:
        # 宿主当前把记录不存在的 GuardDenied 直接经 SDK 抛出。
        # 这不是审批状态，绝不能推进删除流程。
        if type(exc).__name__ == "GuardDenied" and str(exc) == "Guard 记录不存在":
            return "missing"
        raise
    if state.get("kind_id") != KIND:
        raise IDORError("项目删除审批类型无效")
    return state.get("status")


def _approved(approval_id):
    """审批是否已批准/已派发（可执行回收）。"""
    return _approval_state(approval_id) in {"approved", "dispatched"}


def _intent_snapshot(scope, repositories, supersedes="", asset_digest="", project_version=None):
    """构造审批意图快照（范围 + 可选的续接审批与资产摘要版本）。"""
    snapshot = {"workspaces": list(scope), "repositories": list(repositories)}
    if supersedes:
        snapshot["supersedes_approval_id"] = _uuid(supersedes)
    if asset_digest:
        import re
        if type(asset_digest) is not str or not re.fullmatch(r"[0-9a-f]{64}", asset_digest) or type(project_version) is not int or project_version < 0:
            raise Conflict("删除预检版本无效")
        snapshot["asset_digest"] = asset_digest
        snapshot["project_version"] = project_version
    return snapshot


def _match_intent(row, project_id, actor_user_id, snapshot):
    """核对既有协调记录与当前请求的项目/请求者/快照完全一致。"""
    _same(row, project_id, actor_user_id, tuple(snapshot["workspaces"]), tuple(snapshot["repositories"]))
    if row.fields["scope_json"] != snapshot:
        raise IDORError("审批记录与预检范围不一致")


def record_review_intent(approval_id, project_id, actor_user_id, scope, repositories, supersedes, asset_digest, project_version):
    """登记待审批意图供 UI 持久展示；审批通过前不围栏、不执行。"""
    plugin = _plugin()
    data = plugin.ctx.data
    snapshot = _intent_snapshot(scope, repositories, supersedes, asset_digest, project_version)
    approval_id = _uuid(approval_id)
    existing = find_by_approval(data, approval_id)
    if existing is not None:
        _match_intent(existing, project_id, actor_user_id, snapshot)
        return
    try:
        data.repository(MODEL).create(CreateRecord({
            "approval_id": approval_id, "project_id": project_id, "actor_user_id": actor_user_id,
            "scope_json": snapshot, "state": REVIEW, "reason": "",
        }), idempotency_key=f"project-delete:{approval_id}", select=FIELDS)
    except PluginConflictError:
        existing = find_by_approval(data, approval_id)
        if existing is None:
            raise
        _match_intent(existing, project_id, actor_user_id, snapshot)


def begin(approval_id, project_id, actor_user_id, scope, repositories=(), supersedes="", asset_digest="", project_version=None):
    """审批通过后开启回收协调：校验授权与范围，置项目删除围栏并落 pending。

    幂等：同一 approval_id 重复调用时核对意图一致后直接返回。
    supersedes 非空时表示续接一个此前部分失败的删除审批。

    Raises:
        NotFound: 项目不存在。
        IDORError: 请求者未授权或续接审批无效。
        Conflict: 范围为空、资产摘要不匹配或审批被其他操作接管。
    """
    plugin = _plugin()
    data = plugin.ctx.data
    scope = _optional_scope(list(scope))
    repositories = _repo_scope(list(repositories))
    snapshot = _intent_snapshot(scope, repositories, supersedes, asset_digest, project_version)
    if not scope and not repositories and not supersedes and not asset_digest:
        raise Conflict("本次审批没有可回收的工作区或专属仓库")
    existing = find_by_approval(data, approval_id)
    if existing is not None:
        _match_intent(existing, project_id, actor_user_id, snapshot)
        if existing.fields["state"] != REVIEW:
            return
    project_repo = ProjectManagementRepository(data)
    project = project_repo.project(project_id)
    if project is None:
        raise NotFound("项目不存在")
    _actor_authorized(plugin, project, actor_user_id, local_only=bool(asset_digest and not scope and not repositories and not supersedes))
    if asset_digest:
        from .project_delete_preview import assert_asset_digest
        if project.version != project_version:
            raise Conflict("项目版本已变化，请重新查看删除范围并审批")
        assert_asset_digest(data, project_id, asset_digest)
    _repo_bindings(data, project_id, repositories)
    from .job_deletion import touch_project_scope
    with data.transaction() as tx:
        touch_project_scope(tx, project_id=project_id, expected_version=project.version,
                            deletion_approval_id=supersedes)
        if supersedes:
            previous = find_by_approval(tx, supersedes)
            if (previous is None or str(previous.fields["project_id"]) != project_id
                    or previous.fields["actor_user_id"] != actor_user_id
                    or previous.fields["state"] != "partial_reported"
                    or _approval_state(supersedes) not in {"failed", "expired", "cancelled", "invalidated", "errored", "withdrawn", "rejected", "missing"}):
                raise IDORError("没有可继续的原项目删除审批")
            _finish(tx, previous, "done_failure", previous.fields["reason"])
        pending = find_by_approval(tx, approval_id)
        if pending is not None:
            _match_intent(pending, project_id, actor_user_id, snapshot)
            if pending.fields["state"] != REVIEW:
                raise Conflict("项目审批已被其他操作接管")
            _finish(tx, pending, "pending")
        else:
            tx.repository(MODEL).create(CreateRecord({
                "approval_id": approval_id, "project_id": project_id, "actor_user_id": actor_user_id,
                "scope_json": snapshot, "state": "pending", "reason": "",
            }), idempotency_key=f"project-delete:{approval_id}", select=FIELDS)


def _stored_scope(row):
    """从协调记录解析存储的 (工作区范围, 仓库范围)；快照不完整时拒绝。"""
    stored = row.fields["scope_json"]
    if type(stored) is not dict or not {"workspaces", "repositories"} <= set(stored) or set(stored) - {
            "workspaces", "repositories", "supersedes_approval_id", "asset_digest", "project_version"}:
        raise Conflict("旧删除审批没有完整回收范围")
    if "asset_digest" in stored or "project_version" in stored:
        _intent_snapshot((), (), "", stored.get("asset_digest") or "", stored.get("project_version"))
        if not stored.get("asset_digest"):
            raise Conflict("删除预检范围不完整")
    return _optional_scope(stored["workspaces"]), _repo_scope(stored["repositories"])


def _asset_digest(row):
    """取协调记录中的删除预检资产摘要（无则为空串）。"""
    return row.fields["scope_json"].get("asset_digest", "")


def _superseded(row):
    """取本协调记录续接的原审批 ID（无则为空串）。"""
    return row.fields["scope_json"].get("supersedes_approval_id", "")


def _same(row, project_id, actor_user_id, workspace_scope, repository_scope):
    """核对协调记录的项目、请求者与双范围与当前请求一致。"""
    if (row is None or str(row.fields["project_id"]) != project_id
            or row.fields["actor_user_id"] != actor_user_id):
        raise IDORError("回收范围与批准内容不一致")
    stored_workspaces, stored_repos = _stored_scope(row)
    if (stored_workspaces != workspace_scope or stored_repos != repository_scope):
        raise IDORError("回收范围与批准内容不一致")


def _delegate(plugin, row, api):
    """以宿主签发的项目绑定短期委托，按原请求者身份调用自身插件 API。"""
    approval_id = str(row.fields["approval_id"])
    purpose = f"project-delete:{approval_id}:{row.version}:{api.rsplit('.', 1)[-1]}"
    lease = plugin.host_issue_invocation_delegation(
        caller_plugin_id="training-core", target_plugin_id="training-core", api_name=api,
        final_user_id=row.fields["actor_user_id"], project_ids=(str(row.fields["project_id"]),),
        purpose=purpose, expires_at=int(time.time()) + 300,
    )
    return plugin.call_plugin_api_delegated("training-core", api, lease.reference, purpose,
                                            {"approval_id": approval_id})


def _delegated_row(payload):
    """校验委托调用身份与协调记录匹配，返回 (插件实例, 协调记录)。"""
    if type(payload) is not dict or set(payload) != {"approval_id"}:
        raise IDORError("项目删除协调参数无效")
    plugin = _plugin()
    row = find_by_approval(plugin.ctx.data, _uuid(payload["approval_id"]))
    if (row is None or get_caller_plugin_id() != "training-core"
            or not get_invocation_delegation_id()
            or get_actor_user_id(default=None) != row.fields["actor_user_id"]
            or get_invocation_project_ids() != (str(row.fields["project_id"]),)):
        raise IDORError("项目删除协调委托身份不匹配")
    return plugin, row


def authorize(payload):
    """委托 API：复核原请求者仍具备项目删除授权，供回收插件回验。"""
    plugin, row = _delegated_row(payload)
    project = ProjectManagementRepository(plugin.ctx.data).project(str(row.fields["project_id"]))
    if project is None:
        raise NotFound("项目不存在")
    _actor_authorized(plugin, project, row.fields["actor_user_id"])
    return {"allowed": True}


def process(payload):
    """委托 API：以原请求者身份推进一次协调状态机步骤。"""
    plugin, row = _delegated_row(payload)
    data = plugin.ctx.data
    try:
        _step(plugin, data, row)
    except (Conflict, IDORError, ActiveProjectJobs) as exc:
        _fail_active(data, row, exc)
    return {"processed": True}


def _request(row):
    """把协调记录展开为跨插件回收请求载荷。"""
    return {
        "project_id": str(row.fields["project_id"]),
        "approval_id": str(row.fields["approval_id"]),
        "actor_user_id": row.fields["actor_user_id"],
        "workspaces": list(_stored_scope(row)[0]),
        "repositories": list(_stored_scope(row)[1]),
    }


def verify_workspace_scope(payload):
    """供 training-workspace 回验工作区回收请求：审批有效且范围一致。"""
    if get_caller_plugin_id() != "training-workspace":
        raise IDORError("只有工作区插件可验证项目删除范围")
    if type(payload) is not dict or set(payload) != {"project_id", "approval_id", "actor_user_id", "workspaces"}:
        raise IDORError("工作区回收请求格式无效")
    plugin = _plugin()
    project_id, approval_id = _uuid(payload["project_id"]), _uuid(payload["approval_id"])
    actor_user_id = payload["actor_user_id"]
    row = find_by_approval(plugin.ctx.data, approval_id)
    if row is None:
        raise IDORError("工作区回收审批不存在")
    _same(row, project_id, actor_user_id, _scope(payload["workspaces"]), _stored_scope(row)[1])
    if row.fields["state"] != "reclaiming" or not _approved(approval_id):
        raise IDORError("工作区回收没有有效执行中的审批")
    project = ProjectManagementRepository(plugin.ctx.data).project(project_id)
    if project is None:
        raise NotFound("项目不存在")
    if get_actor_user_id(default=None) == actor_user_id:
        _actor_authorized(plugin, project, actor_user_id)
    else:
        result = _delegate(plugin, row, AUTHORIZE_API)
        if result != {"allowed": True}:
            raise IDORError("工作区回收请求者授权无效")
    return {"project_id": project_id, "approval_id": approval_id,
            "actor_user_id": actor_user_id, "approved": True}


def verify_repository_scope(payload):
    """供 scm-gitea 回验专属仓库回收请求：审批有效且范围一致。"""
    if get_caller_plugin_id() != "scm-gitea":
        raise IDORError("只有 SCM 提供者可验证专属仓库删除范围")
    if type(payload) is not dict or set(payload) != {"project_id", "approval_id", "actor_user_id", "repositories"}:
        raise IDORError("专属仓库回收请求格式无效")
    plugin = _plugin()
    project_id, approval_id = _uuid(payload["project_id"]), _uuid(payload["approval_id"])
    actor_user_id = payload["actor_user_id"]
    row = find_by_approval(plugin.ctx.data, approval_id)
    if row is None:
        raise IDORError("仓库回收审批不存在")
    repositories = _repo_scope(payload["repositories"])
    _same(row, project_id, actor_user_id, _stored_scope(row)[0], repositories)
    if not repositories or row.fields["state"] != "reclaiming_repo" or not _approved(approval_id):
        raise IDORError("专属仓库回收没有有效执行中的审批")
    project = ProjectManagementRepository(plugin.ctx.data).project(project_id)
    if project is None:
        raise NotFound("项目不存在")
    if get_actor_user_id(default=None) == actor_user_id:
        _actor_authorized(plugin, project, actor_user_id)
    else:
        result = _delegate(plugin, row, AUTHORIZE_API)
        if result != {"allowed": True}:
            raise IDORError("仓库回收原请求者授权无效")
    _repo_bindings(plugin.ctx.data, project_id, repositories, allow_deleted=True)
    return {"project_id": project_id, "approval_id": approval_id,
            "actor_user_id": actor_user_id, "approved": True}


def _finish(data, row, state, reason=""):
    """以乐观锁把协调记录迁移到指定终态/中间态并记录原因。"""
    return data.repository(MODEL).update(
        row.key, UpdateRecord({"state": state, "reason": str(reason)[:500]}),
        expected_version=row.version, select=FIELDS,
    )


def _report(data, row):
    """向宿主 Guard 上报回收结果并落对应终态；审批记录缺失时自行收尾。"""
    success = row.fields["state"] == "succeeded"
    approval_id = str(row.fields["approval_id"])
    payload = {"project_id": str(row.fields["project_id"]), "approval_id": approval_id,
               "state": "deleted" if success else "failed", "message": row.fields["reason"]}
    if _approval_state(approval_id) == "missing":
        state = ("done_success" if success else "partial_reported"
                 if row.fields["state"] == "blocked_partial" else "done_failure")
        _finish(data, row, state, row.fields["reason"] or "原审批记录已不存在")
        return
    status = guard.report_result(approval_id, ok=success, detail=payload)
    expected = "succeeded" if success else "failed"
    if status == expected or (not success and status in {"expired", "cancelled", "invalidated", "errored", "withdrawn", "rejected"}):
        state = ("done_success" if success else "partial_reported"
                 if row.fields["state"] == "blocked_partial" else "done_failure")
        _finish(data, row, state, row.fields["reason"])


def _workspace_unsettled_ids(data, project_id, scope):
    """找出存储账本仍未清零的已批准工作区 ID 集合。"""
    if not scope:
        return set()
    from .job_deletion import _rows
    owners = {item["id"]: item["owner_user_id"] for item in scope}
    seen = set()
    pending = set()
    for row in _rows(data, "StorageUsageCurrent",
                     filters=(DataFilter("project_id", "eq", project_id),),
                     fields=("workspace_id", "user_id", "owner_plugin_id", "resource_kind", "allocation_id",
                             "logical_bytes", "charged_logical_bytes", "physical_bytes", "inodes",
                             "charged_inodes", "accounting_complete"), page_size=100):
        fields = row.fields
        workspace_id = str(fields["workspace_id"])
        if workspace_id not in owners:
            continue
        if (workspace_id in seen or fields["user_id"] != owners[workspace_id]
                or fields["owner_plugin_id"] != "training-workspace"
                or fields["resource_kind"] != "workspace_volume"):
            raise Conflict("已批准工作区存储账本归属不一致")
        seen.add(workspace_id)
        if (fields["allocation_id"] or fields["logical_bytes"] != 0 or fields["charged_logical_bytes"] != 0
                or fields["physical_bytes"] not in (None, 0) or fields["inodes"] not in (None, 0)
                or fields["charged_inodes"] != 0 or fields["accounting_complete"] is not True):
            pending.add(workspace_id)
    return pending


def workspace_usage_cleared(data, project_id, scope):
    """父项目删除前要求已批准工作区的存储账本精确清零。"""
    return not _workspace_unsettled_ids(data, project_id, scope)


_WORKSPACE_STEPS = {"queued", "recovery_points", "volume", "ledger", "completed", "blocked"}
_REPO_STEPS = {"reserved", "checked", "archived", "deleted", "blocked"}


def _progress(row):
    """读取协调记录的进度 JSON；格式非法时拒绝。"""
    value = row.fields.get("progress_json") or {}
    if not isinstance(value, dict):
        raise Conflict("项目资源回收进度格式无效")
    return value


def _save_progress(data, row, changes):
    """合并写入进度字段；无变化时不写库。"""
    current = _progress(row)
    updated = {**current, **changes}
    if updated == current:
        return row
    return data.repository(MODEL).update(row.key, UpdateRecord({"progress_json": updated}),
                                       expected_version=row.version, select=FIELDS)


def _receipt_ids(values, allowed):
    """校验回执 ID 列表全部在批准范围内且不重复，返回集合。"""
    if (type(values) is not list or any(type(v) is not str or v not in allowed for v in values)
            or len(set(values)) != len(values)):
        raise Conflict("资源回收回执超出已批准范围")
    return set(values)


def _record_workspace_progress(data, row, scope, result, project_id):
    """校验并合并工作区回收进度；仅账本清零的工作区记为已完成。"""
    allowed = {item["id"]: item for item in scope}
    previous = _progress(row)
    details = dict(previous.get("workspace_details", {}))
    completed = _receipt_ids(result.get("completed_workspace_ids", list(allowed) if result["state"] == "complete" else []), allowed)
    if result["state"] == "complete" and completed != set(allowed):
        raise Conflict("工作区尚未全部取得销毁回执")
    raw = result.get("workspace_progress", [])
    if type(raw) is not list:
        raise Conflict("工作区回收进度格式无效")
    seen = set()
    for entry in raw:
        if (type(entry) is not dict or set(entry) != {"id", "name", "phase", "completed_recovery_ids"}
                or type(entry["id"]) is not str or entry["id"] not in allowed or entry["id"] in seen
                or type(entry["name"]) is not str or len(entry["name"]) > 120
                or type(entry["phase"]) is not str or entry["phase"] not in _WORKSPACE_STEPS):
            raise Conflict("工作区回收进度超出批准范围")
        wid = entry["id"]
        if entry["phase"] == "completed" and wid not in completed:
            raise Conflict("工作区进度缺少实际销毁回执")
        seen.add(wid)
        points = {p["id"] for p in allowed[wid]["recovery_points"]}
        recovered = _receipt_ids(entry["completed_recovery_ids"], points)
        old = details.get(wid, {})
        details[wid] = {"name": entry["name"], "step": entry["phase"],
                        "recovery_completed_ids": sorted(recovered | set(old.get("recovery_completed_ids", [])))}
    done = set(previous.get("workspace_completed_ids", [])) | completed
    if not done <= set(allowed):
        raise Conflict("已记录工作区回执超出批准范围")
    unsettled = _workspace_unsettled_ids(data, project_id, tuple(allowed[wid] for wid in done))
    if done:
        from .job_deletion import _rows
        for model in ("StorageReservation", "StorageAllocation"):
            unsettled.update(str(record.fields["workspace_id"]) for record in _rows(
                data, model, filters=(DataFilter("project_id", "eq", project_id), DataFilter("state", "eq", "active")),
                fields=("workspace_id",), page_size=100) if str(record.fields["workspace_id"]) in done)
    verified = set()
    for wid in done:
        detail = details.setdefault(wid, {})
        if wid not in unsettled:
            verified.add(wid)
            detail.update(step="completed", recovery_completed_ids=sorted(p["id"] for p in allowed[wid]["recovery_points"]))
        else:
            detail["step"] = "ledger"
    return _save_progress(data, row, {"workspace_completed_ids": sorted(verified), "workspace_details": details})


def _record_repository_progress(data, row, repositories, result, completed):
    """校验并合并专属仓库回收进度；仅取得销毁回执的仓库记为已删除。"""
    allowed = {item["id"] for item in repositories}
    previous = _progress(row)
    details = dict(previous.get("repository_details", {}))
    raw = result.get("repository_progress", [])
    if type(raw) is not list:
        raise Conflict("专属仓库回收进度格式无效")
    seen = set()
    for entry in raw:
        if (type(entry) is not dict or set(entry) != {"id", "phase"} or type(entry["id"]) is not str
                or entry["id"] not in allowed or entry["id"] in seen or type(entry["phase"]) is not str
                or entry["phase"] not in _REPO_STEPS):
            raise Conflict("专属仓库回收进度超出批准范围")
        seen.add(entry["id"])
        if entry["phase"] == "deleted" and entry["id"] not in completed:
            raise Conflict("专属仓库进度缺少实际销毁回执")
        details[entry["id"]] = {"step": entry["phase"]}
    done = set(previous.get("repository_completed_ids", [])) | completed
    for rid in done:
        if rid not in allowed:
            raise Conflict("已记录仓库回执超出批准范围")
        details[rid] = {"step": "deleted"}
    return _save_progress(data, row, {"repository_completed_ids": sorted(done), "repository_details": details})


def _build_progress(row, public_state, *, detailed=False):
    """构造对外展示的回收进度（阶段、各类计数与逐项明细）。"""
    scope, repos = _stored_scope(row)
    progress = _progress(row)
    workspace_done = set(progress.get("workspace_completed_ids", []))
    repository_done = set(progress.get("repository_completed_ids", []))
    details = progress.get("workspace_details", {})
    repository_details = progress.get("repository_details", {})
    items = []
    point_count = point_completed = 0
    for workspace in scope:
        wid = workspace["id"]
        detail = details.get(wid, {})
        complete = wid in workspace_done
        name = detail.get("name") or wid[:8]
        items.append({"id": wid, "name": name, "phase": "workspaces",
                      "step": "completed" if complete else detail.get("step", "waiting"), "completed": complete})
        points = {p["id"] for p in workspace["recovery_points"]}
        known = points.intersection(detail.get("recovery_completed_ids", []))
        point_count += len(points)
        point_completed += len(known)
        for point in sorted(points):
            items.append({"id": point, "name": name + " / " + point[:8], "phase": "recovery_points",
                          "step": "completed" if point in known else "waiting", "completed": point in known})
    for repo in repos:
        rid = repo["id"]
        complete = rid in repository_done
        items.append({"id": rid, "name": repo["repository_name"], "phase": "repositories",
                      "step": "deleted" if complete else repository_details.get(rid, {}).get("step", "waiting"), "completed": complete})
    phase = {"pending_approval": "awaiting_approval", "awaiting_execution": "awaiting_execution",
             "failed": "failed", "deleted": "finalizing"}.get(public_state)
    if phase is None:
        phase = {"reclaiming": "workspaces", "reclaiming_repo": "repositories",
                 "finalizing": "finalizing"}.get(row.fields["state"], "awaiting_execution")
    result = {"phase": phase, "workspaces": {"total": len(scope), "completed": sum(w["id"] in workspace_done for w in scope)},
              "recovery_points": {"total": point_count, "completed": point_completed},
              "repositories": {"total": len(repos), "completed": sum(r["id"] in repository_done for r in repos)}}
    if detailed:
        result["items"] = items
        if row.fields.get("reason"):
            result["reason"] = row.fields["reason"]
    return result


def _step(plugin, data, row):
    """推进协调状态机一步：pending → reclaiming → reclaiming_repo → finalizing。

    每次调用从存储重读状态，天然支持调度器重试与断点续跑。
    """
    req = _request(row)
    approval_id = req["approval_id"]
    if row.fields["state"] in TERMINAL:
        _report(data, row)
        return
    approval_state = _approval_state(approval_id)
    if approval_state not in {"approved", "dispatched"}:
        # 已过期或已作废的审批不得让项目被永久围栏。
        if approval_state in {"failed", "errored", "expired", "cancelled", "invalidated",
                              "denied", "rejected", "missing"}:
            state = "partial_reported" if row.fields["state"] != "pending" or _superseded(row) else "done_failure"
            _finish(data, row, state, "审批已终止，未完成的回收已停止，请重新发起删除申请")
        return
    project_repo = ProjectManagementRepository(data)
    project = project_repo.project(req["project_id"])
    if project is None:
        # 项目可能已在结果上报前完成提交删除；查到删除事件则直接收尾。
        from .job_deletion import _exists
        if _exists(data, "JobOutboxEvent", DataFilter("project_id", "eq", req["project_id"]),
                   DataFilter("event_type", "eq", "training.project.deleted"), select=("payload_json",)):
            events = data.repository("JobOutboxEvent").list(DataQuery(
                filters=(DataFilter("project_id", "eq", req["project_id"]),
                         DataFilter("event_type", "eq", "training.project.deleted")),
                select=("payload_json",), page_size=20))
            if any(r.fields["payload_json"].get("approval_id") == approval_id for r in events.records):
                _report(data, _finish(data, row, "succeeded"))
                return
        raise Conflict("项目删除回执不存在")
    scope = tuple(req["workspaces"])
    repositories = tuple(req["repositories"])
    _actor_authorized(plugin, project, req["actor_user_id"],
                      local_only=bool(_asset_digest(row) and not scope and not repositories and not _superseded(row)))
    _repo_bindings(data, req["project_id"], repositories,
                   allow_deleted=row.fields["state"] in {"reclaiming", "reclaiming_repo", "finalizing"})
    if row.fields["state"] in {"reclaiming_repo", "finalizing"} and (
            not workspace_usage_cleared(data, req["project_id"], scope)
            or {item["id"] for item in scope} != set(_progress(row).get("workspace_completed_ids", []))):
        # 旧部署可能已释放预留但计量用量仍在计费。只重访同一批准
        # 工作区的墓碑记录；由提供方核实原生删除并给出清零回执。
        row = _finish(data, row, "reclaiming")
    if row.fields["state"] == "pending":
        try:
            project_repo.delete_project_tree(
                project, approval_id=approval_id, actor_user_id=req["actor_user_id"],
                include_assets=True, approved_workspace_scope=scope,
                approval_repository_scope=repositories,
                deletion_approval_id=approval_id, dry_run=True, expected_asset_digest=_asset_digest(row),
            )
        except DeleteDryRunComplete:
            row = _finish(data, row, "reclaiming" if scope else "reclaiming_repo" if repositories else "finalizing")
        else:
            raise Conflict("项目删除预检未回滚")
    if row.fields["state"] == "reclaiming":
        workspace_req = {key: value for key, value in req.items() if key != "repositories"}
        result = plugin.call_plugin_api("training-workspace", "workspace.project_delete.reclaim", workspace_req)
        if (not isinstance(result, Mapping) or result.get("project_id") != req["project_id"]
                or result.get("state") not in {"pending", "complete", "blocked"}):
            raise Conflict("工作区回收回执无效")
        row = _record_workspace_progress(data, row, scope, result, req["project_id"])
        if result["state"] == "pending":
            return
        if result["state"] == "blocked":
            _report(data, _finish(data, row, "blocked_partial", result.get("reason") or "工作区未能安全回收"))
            return
        from .job_deletion import assert_project_quiescent, _exists
        assert_project_quiescent(data, req["project_id"], approved_workspace_scope=scope)
        for model in ("StorageReservation", "StorageAllocation"):
            if _exists(data, model, DataFilter("project_id", "eq", req["project_id"]),
                       DataFilter("state", "eq", "active"), select=("state",)):
                return
        if not workspace_usage_cleared(data, req["project_id"], scope):
            return
        row = _finish(data, row, "reclaiming_repo" if repositories else "finalizing")
    if row.fields["state"] == "reclaiming_repo" and repositories:
        _repo_bindings(data, req["project_id"], repositories, allow_deleted=True)
        repo_req = {key: value for key, value in req.items() if key != "workspaces"}
        result = plugin.call_plugin_api("scm-gitea", "scm.project_delete.reclaim", repo_req)
        if (not isinstance(result, Mapping) or not {"project_id", "state", "completed_repository_ids"} <= set(result)
                or set(result) - {"project_id", "state", "completed_repository_ids", "reason", "repository_progress"}
                or result.get("project_id") != req["project_id"]
                or result.get("state") not in {"pending", "complete", "blocked"}
                or type(result["completed_repository_ids"]) is not list):
            raise Conflict("专属仓库回收回执无效")
        scope_ids = {item["id"] for item in repositories}
        completed = result["completed_repository_ids"]
        if (any(type(item) is not str or item not in scope_ids for item in completed)
                or len(set(completed)) != len(completed)):
            raise Conflict("专属仓库回收回执超出已批准范围")
        completed_ids = set(completed)
        if completed_ids:
            _retire_native_bindings(data, req["project_id"], approval_id,
                                    tuple(item for item in repositories if item["id"] in completed_ids))
        row = _record_repository_progress(data, row, repositories, result, completed_ids)
        if result["state"] == "pending":
            return
        if result["state"] == "blocked":
            _report(data, _finish(data, row, "blocked_partial", result.get("reason") or "专属仓库未能安全回收"))
            return
        if completed_ids != scope_ids:
            raise Conflict("专属仓库尚未全部取得缺失回执")
        row = _finish(data, row, "finalizing")
    if row.fields["state"] == "reclaiming_repo" and not repositories:
        row = _finish(data, row, "finalizing")
    if row.fields["state"] != "finalizing":
        return
    # 最终事务独立复核存储与全部引用后才提交删除。
    if not workspace_usage_cleared(data, req["project_id"], scope):
        return
    project_repo.delete_project_tree(
        project_repo.project(req["project_id"]), approval_id=approval_id,
        actor_user_id=req["actor_user_id"], include_assets=True, deletion_approval_id=approval_id,
        approval_repository_scope=repositories, expected_asset_digest=_asset_digest(row),
        workspace_usage_scope=scope,
    )
    _report(data, _finish(data, row, "succeeded"))


def _retire_native_bindings(data, project_id, approval_id, repository_scope):
    """独立持久化已确认的远端仓库缺失，不依赖后续项目树删除完成。"""
    from .job_deletion import touch_project_scope
    with data.transaction() as tx:
        touch_project_scope(tx, project_id=project_id, deletion_approval_id=approval_id)
        _repo_bindings(tx, project_id, repository_scope, allow_deleted=True)
        repository = tx.repository("CodeRepository")
        for item in repository_scope:
            page = repository.list(DataQuery(filters=(DataFilter("project_id", "eq", project_id),
                         DataFilter("external_id", "eq", item["code_repository_id"])),
                         select=("status",), page_size=2))
            if page.total != 1:
                raise Conflict("专属仓库登记不完整")
            row = page.records[0]
            if row.fields["status"] == "active":
                repository.update(row.key, UpdateRecord({"status": "deleted"}),
                                  expected_version=row.version, select=("status",))


def _fail_active(data, row, exc):
    """把活动中的协调记录置为失败/部分上报终态并向 Guard 上报原因。"""
    current = find_by_approval(data, str(row.fields["approval_id"]))
    if current is not None and current.fields["state"] in ACTIVE:
        reason = ("项目仍有运行中的训练任务，请先正常结束" if isinstance(exc, ActiveProjectJobs)
                  else "项目删除原请求者的授权已失效" if isinstance(exc, PluginPermissionError)
                  else str(exc))
        after_reclaim = current.fields["state"] != "pending" or bool(_superseded(current))
        _report(data, _finish(data, current, "blocked_partial" if after_reclaim else "failed", reason))


def _reconcile_page(data, condition):
    repository = data.repository(MODEL)
    def read(number):
        return repository.list(DataQuery(
            filters=(condition,), select=FIELDS, ordering=(DataSort("id"),),
            page=number, page_size=100,
        ))
    first = read(1)
    if first.total <= 100:
        return first.records
    number = int(time.time() // 10) % ((first.total + 99) // 100) + 1
    return first.records if number == 1 else read(number).records


def reconcile(plugin, payload):
    """持久化的调度协调：重试瞬时失败且不丢失回收意图。"""
    if payload != {}:
        raise ValueError("项目删除协调任务参数无效")
    data = plugin.ctx.data
    rows = _reconcile_page(data, DataFilter("state", "in", ACTIVE + TERMINAL))
    project_ids = tuple({str(row.fields["project_id"]) for row in rows if row.fields["state"] in ACTIVE})
    existing = set()
    if project_ids:
        page = data.repository("Project").list(DataQuery(
            filters=(DataFilter("id", "in", project_ids),), select=("id",), page_size=len(project_ids),
        ))
        if len(page.records) != page.total:
            raise Conflict("项目回收范围读取不完整")
        existing = {str(project.key.id) for project in page.records}
    for row in rows:
        try:
            if row.fields["state"] in TERMINAL or str(row.fields["project_id"]) not in existing:
                _step(plugin, data, row)
            else:
                _delegate(plugin, row, PROCESS_API)
        except (PluginConflictError, PluginUnavailableError):
            # 下一轮调度迭代仍按同一批准范围续跑。
            continue
        except (Conflict, IDORError, ActiveProjectJobs, PluginPermissionError) as exc:
            _fail_active(data, row, exc)
    reviews = _reconcile_page(data, DataFilter("state", "eq", REVIEW))
    for row in reviews:
        try:
            source = _approval_state(str(row.fields["approval_id"]))
            if source in _REVIEW_FAILED:
                _finish(data, row, "done_failure", row.fields["reason"] or "审批已终止，请重新查看删除范围并提交")
        except (PluginConflictError, PluginUnavailableError):
            continue
    return {"processed": len(rows)}


_REVIEW_FAILED = {"failed", "errored", "denied", "rejected", "expired", "cancelled", "invalidated", "withdrawn", "missing"}
_REVIEW_APPROVED = {"confirmed", "cooling", "approved", "dispatched"}


def _review_status(approval_id, reason=""):
    """按宿主审批状态映射待审意图的对外状态字典。"""
    source = _approval_state(approval_id)
    if source in _REVIEW_FAILED:
        return {"state": "failed", "deleted": False,
                "reason": reason or "审批已终止，请重新查看删除范围并提交", "approval_id": approval_id}
    if source == "succeeded":
        return {"state": "deleted", "deleted": True, "approval_id": approval_id}
    if source in _REVIEW_APPROVED:
        return {"state": "awaiting_execution", "deleted": False,
                "reason": "审批已通过，正在等待后台处理", "approval_id": approval_id}
    return {"state": "pending_approval", "deleted": False, "approval_id": approval_id}


def fail_review_intent(approval_id, reason):
    """为围栏前被拒的已确认请求持久化可行动的失败原因。"""
    data = _plugin().ctx.data
    row = find_by_approval(data, approval_id)
    if row is not None and row.fields["state"] == REVIEW:
        _finish(data, row, "done_failure", reason)


def status(actor, project_id, approval_id):
    """查询项目删除请求的对外状态与进度（仅原请求者可见）。"""
    plugin = _plugin()
    row = find_by_approval(plugin.ctx.data, _uuid(approval_id))
    if row is None:
        from .approval_gate import get_decision
        decision = get_decision(approval_id)
        raw = decision.raw
        if (raw is None or raw.requester_user_id != actor.user_id
                or raw.resource_id != project_id or raw.operation not in {"training.delete.project_assets", OPERATION, REPOSITORY_OPERATION, RESUME_OPERATION}):
            raise NotFound("项目删除请求不存在")
        source = raw.source_status
        # 旧调用方沿用既有的回收状态词汇。
        if source in _REVIEW_FAILED:
            return {"state": "failed", "deleted": False,
                    "reason": raw.resolution_note or "审批未能执行，请重新提交删除申请", "approval_id": approval_id}
        if source == "succeeded":
            return {"state": "deleted", "deleted": True, "approval_id": approval_id}
        if source in _REVIEW_APPROVED:
            return {"state": "awaiting_execution", "deleted": False,
                    "reason": "审批已通过，正在等待后台处理", "approval_id": approval_id}
        return {"state": "pending_approval", "deleted": False, "approval_id": approval_id}
    if str(row.fields["project_id"]) != project_id or row.fields["actor_user_id"] != actor.user_id:
        raise NotFound("项目删除请求不存在")
    state = row.fields["state"]
    if state == REVIEW:
        result = _review_status(approval_id, row.fields["reason"])
        return {**result, "deletion_progress": _build_progress(row, result["state"], detailed=True)}
    result = {"state": ("deleted" if state in {"succeeded", "done_success"}
                      else "failed" if state in {"failed", "done_failure", *PARTIAL}
                      else "awaiting_execution" if state == "pending" else "reclaiming"),
            "deleted": state in {"succeeded", "done_success"},
            "reason": row.fields["reason"], "approval_id": approval_id}
    return {**result, "deletion_progress": _build_progress(row, result["state"], detailed=True)}


def project_projections(data, actor, project_ids):
    """为已授权可见的项目 ID 列表投影删除状态与进度。"""
    from .job_deletion import _rows
    project_ids = tuple(str(value) for value in project_ids)
    if not project_ids:
        return {}
    if len(project_ids) > 200:
        return {pid: value for start in range(0, len(project_ids), 200)
                for pid, value in project_projections(data, actor, project_ids[start:start + 200]).items()}
    result = {pid: {"deletion_state": None} for pid in project_ids}
    rows = _rows(data, MODEL, filters=(DataFilter("project_id", "in", project_ids),
        DataFilter("state", "in", ACTIVE + PARTIAL + (REVIEW,))),
        fields=FIELDS + ("updated_at",), page_size=100)
    for row in sorted(rows, key=lambda r: (r.fields["state"] in FENCED, str(r.fields["updated_at"])), reverse=True):
        fields = row.fields
        pid = str(fields["project_id"])
        current = result[pid]
        if current["deletion_state"] is not None:
            continue
        owner = fields["actor_user_id"] == actor.user_id
        if fields["state"] == REVIEW:
            # 未批准的请求详情仅原请求者可见；已批准尚未执行的
            # 操作对项目成员可见。
            try:
                visible = _review_status(str(fields["approval_id"]), fields["reason"])
            except (PluginUnavailableError, PluginPermissionError):
                continue
            state = visible["state"]
            if not owner and state not in {"awaiting_execution", "reclaiming"}:
                continue
            if state == "deleted": continue
            reason = visible.get("reason", "")
        else:
            state = ("failed" if fields["state"] in PARTIAL else
                     "awaiting_execution" if fields["state"] == "pending" else "reclaiming")
            reason = fields["reason"]
        current["deletion_state"] = state
        current["deletion_progress"] = _build_progress(row, state)
        if owner:
            current["deletion_approval_id"] = str(fields["approval_id"])
            current["deletion_reason"] = reason
    # 已持久化的失败请求在刷新后仍对发起人可见，
    # 但不会覆盖任何新的或进行中的请求。
    empty = tuple(pid for pid, current in result.items() if current["deletion_state"] is None)
    if empty:
        failures = _rows(data, MODEL, filters=(DataFilter("project_id", "in", empty),
            DataFilter("actor_user_id", "eq", actor.user_id), DataFilter("state", "eq", "done_failure")),
            fields=FIELDS + ("updated_at",), page_size=100)
        for row in sorted(failures, key=lambda r: str(r.fields["updated_at"]), reverse=True):
            f = row.fields
            current = result[str(f["project_id"])]
            if current["deletion_state"] is None:
                current.update(deletion_state="failed", deletion_approval_id=str(f["approval_id"]), deletion_reason=f["reason"],
                               deletion_progress=_build_progress(row, "failed"))
    return result
