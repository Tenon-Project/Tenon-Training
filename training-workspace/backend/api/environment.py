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
    try:
        status = guard.get_status(state["guard_id"])
    except Exception as exc:
        # A PASS decision may have no Guard status object. Do not restart an
        # interrupted PASS execution solely on a request replay without proof.
        raise WorkspaceDependencyUnavailable("暂时无法读取审批状态") from exc
    if status.get("guard_id") != state["guard_id"]:
        raise WorkspaceDependencyUnavailable("审批状态响应不一致")
    if status.get("kind_id") != full_guard_kind(state["action"]):
        raise WorkspaceForbidden("操作授权类型不一致，请重新发起请求")
    return status


def environment_change(request):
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
        # Replays remain observable after active/draft changed; content is bound
        # to the original actor and digest before consulting Guard.
        state = requests.begin(actor.user_id, payload)
        if state["state"] == "executing" and state["guard_id"]:
            # Retry an already-approved exact actor-bound request; the executor
            # lease/recovery logic prevents duplicate in-flight work.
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
            # SDK submit only records a PASS decision; it does not call the
            # executor. Run synchronously under the already authenticated actor.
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
    try:
        actor = H.require_actor(request)
        if not actor.is_superuser:
            raise WorkspaceForbidden("仅系统管理员可以查询环境操作")
        if request.GET:
            raise WorkspaceValidationError("不支持查询参数")
        requests = EnvironmentRequestRepository(H.plugin_service().ctx.data)
        state = requests.get(actor.user_id, str(request_id))
        if state["guard_id"] and state["state"] not in _TERMINAL:
            # The actor-bound request lookup protects Guard status from IDOR.
            # A PASS decision log is not a Guard object; PASS execution records
            # its own result here and will be terminal before ordinary polling.
            if state["state"] != "executing":
                status = _bound_guard_status(state)
                # Executor may have completed while status was fetched.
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
