"""只执行载荷已冻结且确实获得统一审批授权的环境变更请求。"""
from ..exceptions import TrainingWorkspaceError, WorkspaceDependencyUnavailable, WorkspaceConflictError
from src.plugin_sdk.data import DataFilter, DataQuery, RecordKey
from ..repositories.environment import EnvironmentRepository
from ..repositories.environment_build import _attempts
from ..repositories.environment_requests import EnvironmentRequestRepository
from .environment_actions import execute_change


def _recheck_admission(plugin, data, payload):
    """在数据库事务之外做宿主只读准入复核；提交阶段会再次比对同一份不可变
    来源与摘要。受管镜像在发布前还必须通过受信镜像仓库的在线验证。旧版签名行
    没有受管构建作业，仍走各自独立的签名运行时信任路径。

    Args:
        plugin: 插件宿主对象，用于访问运行时宿主。
        data: 插件数据网关对象。
        payload: 已冻结的环境操作载荷。

    Raises:
        WorkspaceConflictError: 所选构建产物不可用、摘要不一致、镜像来源未知、
            宿主准入不通过或镜像验证失败时抛出。
        WorkspaceDependencyUnavailable: 宿主在线完整性检查不可用时抛出。
    """
    from ..runtime_host import workspace_runtime_host
    env = EnvironmentRepository(data)
    action = payload["action"]
    if action not in ("apply", "rollback"):
        return
    if action == "rollback":
        snapshot = env._resolve(data, payload["options"]["target_id"])
        targets = {target.arch: (target.artifact_id, env._target_digest(data, target))
                   for target in snapshot.targets}
    else:
        snapshot = env.current()
        selected = set(payload["options"]["accepted"])
        targets = {target.arch: (target.artifact_id, env._target_digest(data, target))
                   for target in snapshot.targets if target.arch not in selected} if snapshot else {}
        build_id = payload["options"]["build_id"]
        if build_id:
            attempts = _attempts(data, build_id)
            for arch in selected:
                row = attempts.get(arch)
                if not row or row.fields["state"] != "succeeded":
                    raise WorkspaceConflictError("所选构建产物不可用")
                targets[arch] = (row.fields["artifact_id"], row.fields["image_digest"])
    host = workspace_runtime_host(plugin)
    repo = data.repository("WorkspaceRuntimeTemplateVersion")
    for arch, (artifact_id, digest) in targets.items():
        artifact = repo.get(key=RecordKey(artifact_id))
        if not artifact or artifact.fields.get("image_digest") != digest:
            raise WorkspaceConflictError("环境镜像摘要不一致")
        if artifact.fields.get("origin") != "environment_builder":
            if not artifact.fields.get("signature_ref"):
                raise WorkspaceConflictError("未知镜像来源")
            continue
        try:
            result = host.check_runtime_image({"architecture": arch, "image_digest": digest})
            if (type(result) is not dict or result.get("admitted") is not True
                    or result.get("architecture") != arch or result.get("image_digest") != digest):
                raise WorkspaceConflictError("环境镜像已不再满足宿主准入策略")
            verified = host.verify_runtime_image({"architecture": arch, "image_digest": digest})
        except WorkspaceConflictError:
            raise
        except Exception as error:
            raise WorkspaceDependencyUnavailable("宿主镜像在线完整性检查不可用") from error
        if (type(verified) is not dict or verified.get("verified") is not True
                or verified.get("architecture") != arch or verified.get("image_digest") != digest):
            raise WorkspaceConflictError("镜像在受信镜像仓库中已不存在或验证失败")


def _committed_result(data, actor_id, payload):
    """在请求终态盖章被中断时，恢复已提交的幂等操作结果。

    绝不认领其它执行者或不同载荷对应的记录。

    Args:
        data: 插件数据网关对象。
        actor_id: 执行者用户标识。
        payload: 已冻结的环境操作载荷。

    Returns:
        找到完全匹配的已提交结果时返回其标识；否则返回 None。
    """
    action = payload["action"]
    request_id = payload["request_id"]
    if action in ("build", "apply", "rollback"):
        name = "WorkspaceEnvBuild" if action == "build" else "WorkspaceEnvRevision"
        rows = data.repository(name).list(DataQuery(filters=(
            DataFilter("request_id", "eq", request_id),
        ), page_size=1)).records
        if not rows or rows[0].fields["actor_id"] != actor_id:
            return None
        fields = rows[0].fields
        if action == "build" and (fields["input_hash"] != payload["draft_hash"]
                                 or fields.get("base_revision_id") != payload["base_revision_id"]):
            return None
        if action == "apply" and (fields["config_hash"] != payload["draft_hash"]
            or fields.get("parent_id") != payload["base_revision_id"]
            or fields.get("build_id") != payload["options"]["build_id"]):
            return None
        if action == "rollback" and (fields.get("rollback_from_id") != payload["options"]["target_id"]
                                     or fields.get("parent_id") != payload["base_revision_id"]):
            return None
        return str(rows[0].key.id)
    if action == "legacy_import":
        from .environment_legacy import IMPORT_REQUEST_ID
        rows = data.repository("WorkspaceEnvRevision").list(DataQuery(filters=(
            DataFilter("request_id", "eq", IMPORT_REQUEST_ID),), page_size=1)).records
        if not rows or rows[0].fields["actor_id"] != actor_id:
            return None
        targets = EnvironmentRepository(data)._resolve(data, str(rows[0].key.id)).targets
        if {target.arch:target.artifact_id for target in targets} == payload["options"]["targets"]:
            return str(rows[0].key.id)
    if action == "retry":
        options = payload["options"]
        row = _attempts(data, options["build_id"]).get(options["arch"])
        if row and row.fields["attempt"] == options["number"] + 1:
            return options["build_id"]
    return None


def execute_authorized(data, actor_id, payload, guard_id, *, plugin=None):
    """在审批授权下执行环境变更，并把结果或错误码写回持久化请求记录。

    Args:
        data: 插件数据网关对象。
        actor_id: 执行者用户标识。
        payload: 已冻结的环境操作载荷。
        guard_id: 统一审批回执标识。
        plugin: 可选的插件宿主对象；给定时会在执行前做宿主准入复核。

    Returns:
        请求仓储返回的终态字典，含结果标识或错误码。
    """
    request = EnvironmentRequestRepository(data)
    previous = request.get(actor_id, payload["request_id"])
    claimed, state = request.claim(actor_id, payload, guard_id)
    if not claimed and state["state"] != "executing":
        return state
    try:
        # 前一个执行者可能已在持久化请求盖章终态之前提交了这次变更；
        # 先确认这条已提交的事实。
        committed = (_committed_result(data, actor_id, payload)
                     if previous["state"] == "executing" or not claimed else None)
        if committed is not None:
            return request.finish(actor_id, payload, guard_ref=guard_id, result_id=committed)
        if not claimed:
            return state
        if plugin is not None:
            _recheck_admission(plugin, data, payload)
        result = execute_change(data, actor_id, payload)
    except TrainingWorkspaceError as exc:
        if not claimed:
            return state
        return request.finish(actor_id, payload, guard_ref=guard_id, error_code=exc.code)
    except Exception:
        if not claimed:
            return state
        # 由请求/审批记录承载失败结论；不外泄脚本、密钥或后端错误细节。
        return request.finish(actor_id, payload, guard_ref=guard_id,
                              error_code=WorkspaceDependencyUnavailable.code)
    return request.finish(actor_id, payload, guard_ref=guard_id, result_id=str(result))
