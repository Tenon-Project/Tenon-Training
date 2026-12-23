from src.plugin_sdk import guard
from src.plugin_sdk.runtime import get_plugin

from .exceptions import TrainingWorkspaceError, WorkspaceValidationError
from .environment_guard_contract import BUILD_GUARD_KIND, CHANGE_GUARD_KIND, full_guard_kind
from .services.environment_actions import guard_kind_for_payload
from .services.environment_requests import execute_authorized


def _assert_kind(payload, expected_kind):
    if guard_kind_for_payload(payload) != expected_kind:
        raise WorkspaceValidationError("操作与审批类型不一致，请重新发起请求")


def _summary(payload):
    labels = {"build": "构建", "retry": "重试构建", "apply": "应用", "rollback": "回滚", "legacy_import": "导入旧版"}
    return labels.get(payload["action"], "更新") + "工作区环境 · " + payload["draft_hash"][:12]


@guard.summary("environment_change")
def summary(payload):
    _assert_kind(payload, CHANGE_GUARD_KIND)
    return _summary(payload)


@guard.summary("environment_build")
def build_summary(payload):
    _assert_kind(payload, BUILD_GUARD_KIND)
    return _summary(payload) + "（仅构建，不应用）"


def _preview(payload, *, build_only=False):
    """Show the exact non-secret approval scope, not raw custom scripts."""
    action = payload["action"]
    opts = payload["options"]
    items = [("草稿或导入候选摘要", payload["draft_hash"]),
             ("当前生效版本", payload["base_revision_id"] or "尚未生效")]
    if action == "legacy_import":
        items.extend((arch, str(artifact)) for arch, artifact in sorted(opts["targets"].items()))
    elif action == "apply":
        items.extend((("构建批次", opts["build_id"] or "仅资源调整"),
                      ("更新架构", "、".join(opts["accepted"]) or "保持当前镜像"),
                      ("允许部分应用", "是" if opts["confirm_partial"] else "否")))
    elif action == "rollback":
        items.append(("回滚至版本", opts["target_id"]))
    elif action == "retry":
        items.extend((("构建批次", opts["build_id"]), ("重试架构", opts["arch"]),
                      ("原尝试序号", str(opts["number"]))))
    return guard.PreviewBundle(
        headline=guard.Headline(action=action, object_kind="workspace_environment",
                                object_label="隔离构建工作区镜像（不应用）" if build_only else "全局工作区环境"),
        blocks=(guard.Summary(text=build_summary(payload) if build_only else summary(payload)),
                guard.KeyValues(items=tuple(items)),
                guard.Summary(text=("仅构建隔离镜像并生成校验报告，不应用、不改变生效环境或运行会话。"
                                    if build_only else
                                    "变更仅在后续工作区启动时应用；已有用户文件与运行会话不被覆盖。"))),
    )


@guard.preview("environment_change")
def preview(payload, risk):
    _assert_kind(payload, CHANGE_GUARD_KIND)
    return _preview(payload)


@guard.preview("environment_build")
def build_preview(payload, risk):
    _assert_kind(payload, BUILD_GUARD_KIND)
    return _preview(payload, build_only=True)


def _execute_for_kind(ctx: guard.ExecuteContext, expected_kind: str) -> guard.ExecuteResult:
    # Re-check BOTH the host-provided kind and the exact action/options before
    # claiming any durable request. A pre-split high-kind build challenge is
    # deliberately no longer executable; a new build request is required.
    try:
        payload = dict(ctx.payload)
        _assert_kind(payload, expected_kind)
        if ctx.kind_id != full_guard_kind(payload["action"]):
            raise WorkspaceValidationError("操作与审批类型不一致，请重新发起请求")
    except (TrainingWorkspaceError, TypeError, ValueError):
        return guard.ExecuteResult(ok=False, status="failed", detail={"error": "操作与审批类型不一致，请重新发起请求"})
    if not ctx.actor_user_id:
        return guard.ExecuteResult(ok=False, status="failed", detail={"error": "缺少操作人"})
    plugin = get_plugin("training-workspace")
    try:
        # Guard invokes the plugin with the original actor identity. Re-read
        # that identity now, not the cached request JWT, to enforce revocation.
        actor = plugin.ctx.users.get_current_profile()
        if actor.user_id != ctx.actor_user_id or actor.is_superuser is not True:
            return guard.ExecuteResult(ok=False, status="failed", detail={"error": "管理员授权已失效"})
        result = execute_authorized(plugin.ctx.data, ctx.actor_user_id, payload, ctx.guard_id, plugin=plugin)
    except TrainingWorkspaceError as error:
        return guard.ExecuteResult(ok=False, status="failed", detail={"error": error.code})
    except Exception:
        return guard.ExecuteResult(ok=False, status="failed", detail={"error": "管理员身份核验或执行失败"})
    if result["state"] == "succeeded":
        return guard.ExecuteResult(ok=True, status="succeeded", detail={"id": result["result_id"]})
    if result["state"] == "executing":
        # The original executor is still in-flight or recovering. Trigger the
        # host Guard outbox's bounded retry, not a misleading accepted result.
        raise RuntimeError("environment request execution is still in progress")
    return guard.ExecuteResult(ok=False, status="failed", detail={"error": result["error_code"] or result["state"]})


@guard.executor("environment_change")
def apply_change(ctx: guard.ExecuteContext) -> guard.ExecuteResult:
    return _execute_for_kind(ctx, CHANGE_GUARD_KIND)


@guard.executor("environment_build")
def build_change(ctx: guard.ExecuteContext) -> guard.ExecuteResult:
    return _execute_for_kind(ctx, BUILD_GUARD_KIND)
