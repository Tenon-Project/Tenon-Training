"""工作区环境的审批发布、请求查询、草稿管理与版本查看路由。

写操作统一经 Guard 审批门控，并以幂等键与操作者绑定的请求记录保证重放安全。
"""
from ..exceptions import TrainingWorkspaceError, WorkspaceForbidden, WorkspaceValidationError, WorkspaceDependencyUnavailable
from ..repositories.environment import EnvironmentRepository
from . import _helpers as H
from ..repositories.environment_build import EnvironmentBuildRepository
from ..services.environment_actions import guard_kind_for_payload
from ..environment_guard_contract import full_guard_kind
from src.plugin_sdk import guard
from ..repositories.environment_requests import EnvironmentRequestRepository, _TERMINAL
from ..services.environment_requests import execute_authorized


def _bound_guard_status(state):
    """读取操作绑定请求对应的 Guard 状态，并校验业务类型一致。"""
    try:
        status = guard.get_status(state["guard_id"])
    except Exception as exc:
        # PASS 判定可能没有 Guard 状态对象。
        # 不要在缺少凭据的情况下仅凭请求重放就重启被中断的 PASS 执行。
        raise WorkspaceDependencyUnavailable("暂时无法读取审批状态") from exc
    if status.get("guard_id") != state["guard_id"]:
        raise WorkspaceDependencyUnavailable("审批状态响应不一致")
    if status.get("kind_id") != full_guard_kind(state["action"]):
        raise WorkspaceForbidden("操作授权类型不一致，请重新发起请求")
    return status


def environment_change(request):
    """提交工作区环境变更请求：走 Guard 审批门控，幂等且支持重放续跑。

    Args:
        request: 含 action、request_id、draft_hash、base_revision_id、options
            的请求体，可选携带与 request_id 一致的 Idempotency-Key 头。

    Returns:
        操作请求状态的响应；已终态返回 200，等待审批或执行中返回 202。

    Raises:
        WorkspaceForbidden: 非管理员、草稿过期、未获授权或授权类型不一致时抛出。
        WorkspaceValidationError: 请求体字段非法或旧版候选已变化时抛出。
        WorkspaceDependencyUnavailable: Guard 状态或提交不可用时抛出。
    """
    try:
        actor = H.require_actor(request)
        if not actor.is_superuser:
            raise WorkspaceForbidden("仅系统管理员可以发布工作区环境")
        if request.GET:
            raise WorkspaceValidationError("不支持查询参数")
        names = {"action", "request_id", "draft_hash", "base_revision_id", "options"}
        payload = H.parse_body(request, allowed=names, required=names)
        guard_kind = guard_kind_for_payload(payload)
        key = request.headers.get("Idempotency-Key")
        if key is not None and key != payload["request_id"]:
            raise WorkspaceValidationError("幂等键与请求标识不一致")
        plugin = H.plugin_service()
        data = plugin.ctx.data
        env = EnvironmentRepository(data)
        requests = EnvironmentRequestRepository(data)
        # 即便活跃版本或草稿已变更，重放仍需可观测；
        # 内容在咨询 Guard 之前已绑定到原始操作者与摘要。
        state = requests.begin(actor.user_id, payload)
        if state["state"] == "executing" and state["guard_id"]:
            # 重试已获批且严格绑定操作者的请求；
            # 执行器的租约与恢复逻辑可防止重复的在途工作。
            _bound_guard_status(state)
            state = execute_authorized(data, actor.user_id, payload, state["guard_id"], plugin=plugin)
            return H.success(state, status=200 if state["state"] in _TERMINAL else 202)
        if state["state"] in _TERMINAL:
            return H.success(state)
        if state["guard_id"] and state["state"] != "submitting":
            _bound_guard_status(state)
            return H.success(state, status=202)
        if payload["action"] == "legacy_import":
            from ..services.environment_legacy import legacy_migration_status
            migration = legacy_migration_status(data)
            if (migration["state"] != "choose"
                    or migration["selection_hash"] != payload["draft_hash"]
                    or payload["base_revision_id"] is not None):
                raise WorkspaceValidationError("旧版镜像候选已变化，请刷新后确认")
        else:
            if not env.read()["active_revision_id"]:
                from ..services.environment_legacy import seed_legacy_environment
                imported = seed_legacy_environment(data, actor.user_id)
                if imported:
                    raise WorkspaceValidationError("已导入原运行环境，请刷新后重新确认")
            current = env.read()
            if (current["draft_hash"] != payload["draft_hash"]
                    or current["active_revision_id"] != payload["base_revision_id"]):
                raise WorkspaceValidationError("草稿或生效版本已更新，请重新加载")
        try:
            result = guard.submit(kind=guard_kind, payload=payload,
                                  idempotency_key="environment:" + payload["request_id"])
        except guard.GuardError:
            raise
        except Exception as error:
            raise WorkspaceDependencyUnavailable("无法获得操作确认，请稍后重新查询或发起") from error
        outcome = result["outcome"]
        guard_id = str(result.get("guard_id") or "")
        if outcome == "deny" or not guard_id:
            requests.submitted(actor.user_id, payload, guard_id, "denied")
            raise WorkspaceForbidden("当前操作未获授权")
        if outcome == "pass":
            # SDK 的 submit 只记录 PASS 判定，不会调用执行器。
            # 这里在已完成认证的操作者身份下同步执行。
            state = execute_authorized(data, actor.user_id, payload, guard_id, plugin=plugin)
        else:
            state = requests.submitted(actor.user_id, payload, guard_id, result["status"])
        state["outcome"] = outcome
        return H.success(state, status=200 if state["state"] in _TERMINAL else 202)
    except TrainingWorkspaceError as error:
        return H.failure(error)
    except guard.GuardError:
        return H.failure(WorkspaceForbidden("操作确认失败"))


def environment_request(request, request_id, *args, **kwargs):
    """查询单个环境操作请求的状态，必要时向 Guard 同步审批进展。

    Args:
        request: 不含查询参数的 GET 请求。
        request_id: 环境操作请求标识。

    Returns:
        操作请求状态的响应。

    Raises:
        WorkspaceForbidden: 非管理员或授权类型不一致时抛出。
        WorkspaceValidationError: 携带查询参数时抛出。
        WorkspaceDependencyUnavailable: Guard 状态不可读时抛出。
    """
    try:
        actor = H.require_actor(request)
        if not actor.is_superuser:
            raise WorkspaceForbidden("仅系统管理员可以查询环境操作")
        if request.GET:
            raise WorkspaceValidationError("不支持查询参数")
        requests = EnvironmentRequestRepository(H.plugin_service().ctx.data)
        state = requests.get(actor.user_id, str(request_id))
        if state["guard_id"] and state["state"] not in _TERMINAL:
            # 绑定操作者的请求查询可防止 Guard 状态被越权读取（IDOR）。
            # PASS 判定日志不是 Guard 对象；PASS 执行会在此记录自身结果，
            # 常规轮询前即会进入终态。
            if state["state"] != "executing":
                status = _bound_guard_status(state)
                # 取状态期间执行器可能已完成。
                current = requests.get(actor.user_id, str(request_id))
                if current["state"] not in _TERMINAL and current["state"] != "executing":
                    state["state"] = status["status"]
                    state["outcome"] = "approval" if status.get("subsystem") == "approval" else "confirm"
                else:
                    state = current
        return H.success(state)
    except TrainingWorkspaceError as error:
        return H.failure(error)


def environment_draft(request):
    """读取或保存工作区环境草稿；保存需携带 If-Match 草稿修订号做乐观并发控制。

    Args:
        request: GET 读取草稿与历史；其余方法须提交 code_server、packages、
            scripts、resources、architectures 五个字段。

    Returns:
        草稿及其历史、最新构建、旧版迁移状态与明细的响应。

    Raises:
        WorkspaceForbidden: 非管理员时抛出。
        WorkspaceValidationError: 携带查询参数、缺少有效修订号或字段非法时抛出。
    """
    try:
        actor = H.require_actor(request)
        if not actor.is_superuser:
            raise WorkspaceForbidden("仅系统管理员可以管理工作区环境")
        if request.GET:
            raise WorkspaceValidationError("环境设置不接受查询参数")
        plugin = H.plugin_service()
        repo = EnvironmentRepository(plugin.ctx.data)
        if request.method == "GET":
            saved = repo.read()
            from ..services.environment_legacy import legacy_migration_status
            return H.success({**saved, "history": repo.history(),
                              "build": EnvironmentBuildRepository(plugin.ctx.data).latest(draft=saved["draft"]),
                              "legacy_migration": legacy_migration_status(plugin.ctx.data),
                              **repo.current_details()})
        names = {"code_server", "packages", "scripts", "resources", "architectures"}
        config = H.parse_body(request, allowed=names, required=names)
        seq = str(request.headers.get("If-Match", ""))
        if seq.startswith('"') and seq.endswith('"'):
            seq = seq[1:-1]
        if not seq.isascii() or not seq.isdigit() or len(seq) > 16:
            raise WorkspaceValidationError("缺少有效的草稿修订号")
        result = repo.save(actor.user_id, int(seq), config)
        return H.success(result)
    except TrainingWorkspaceError as error:
        return H.failure(error)


def environment_reclamation_plan(request):
    """返回镜像回收计划，供管理员判断可释放的存储空间。"""
    try:
        actor = H.require_actor(request)
        if not actor.is_superuser:
            raise WorkspaceForbidden("仅系统管理员可以查询回收计划")
        if request.GET:
            raise WorkspaceValidationError("不支持查询参数")
        from ..services.environment_gc import image_reclamation_plan
        return H.success(image_reclamation_plan(H.plugin_service().ctx.data))
    except TrainingWorkspaceError as error:
        return H.failure(error)


def environment_revision(request, revision_id, *args, **kwargs):
    """返回指定环境版本的完整配置明细。"""
    try:
        actor = H.require_actor(request)
        if not actor.is_superuser:
            raise WorkspaceForbidden("仅系统管理员可以查看完整环境配置")
        if request.GET:
            raise WorkspaceValidationError("不支持查询参数")
        repo = EnvironmentRepository(H.plugin_service().ctx.data)
        return H.success(repo.revision_details(str(revision_id)))
    except TrainingWorkspaceError as error:
        return H.failure(error)
