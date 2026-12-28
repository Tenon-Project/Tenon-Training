"""工作区环境的 Guard 业务接入：摘要、预览与执行器三类注册点。

环境变更与环境构建各注册一套摘要/预览/执行器，执行前重新核验审批类型与
管理员身份，避免拆分前的旧类型挑战被继续执行。
"""
from src.plugin_sdk import guard
from src.plugin_sdk.runtime import get_plugin

from .exceptions import TrainingWorkspaceError, WorkspaceValidationError
from .environment_guard_contract import BUILD_GUARD_KIND, CHANGE_GUARD_KIND, full_guard_kind
from .services.environment_actions import guard_kind_for_payload
from .services.environment_requests import execute_authorized


def _assert_kind(payload, expected_kind):
    """断言载荷推导出的审批类型与期望类型一致，防止跨类型复用。"""
    if guard_kind_for_payload(payload) != expected_kind:
        raise WorkspaceValidationError("操作与审批类型不一致，请重新发起请求")


def _summary(payload):
    """生成审批摘要文本：动作中文名加上草稿摘要前缀。"""
    labels = {"build": "构建", "retry": "重试构建", "apply": "应用", "rollback": "回滚", "legacy_import": "导入旧版"}
    return labels.get(payload["action"], "更新") + "工作区环境 · " + payload["draft_hash"][:12]


@guard.summary("environment_change")
def summary(payload):
    """为环境变更生成审批摘要，供审批界面展示。"""
    _assert_kind(payload, CHANGE_GUARD_KIND)
    return _summary(payload)


@guard.summary("environment_build")
def build_summary(payload):
    """为环境构建生成审批摘要，明确标注仅构建不应用。"""
    _assert_kind(payload, BUILD_GUARD_KIND)
    return _summary(payload) + "（仅构建，不应用）"


def _preview(payload, *, build_only=False):
    """展示确切的非敏感审批范围，而不是原始自定义脚本内容。"""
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
    """为环境变更生成审批预览，列出影响范围与生效时机。"""
    _assert_kind(payload, CHANGE_GUARD_KIND)
    return _preview(payload)


@guard.preview("environment_build")
def build_preview(payload, risk):
    """为环境构建生成审批预览，强调只产出隔离镜像与校验报告。"""
    _assert_kind(payload, BUILD_GUARD_KIND)
    return _preview(payload, build_only=True)


def _execute_for_kind(ctx: guard.ExecuteContext, expected_kind: str) -> guard.ExecuteResult:
    """按审批类型执行环境操作，执行前重核类型、动作选项与管理员身份。

    Args:
        ctx: Guard 传入的执行上下文，含载荷、操作人与 guard_id。
        expected_kind: 本执行器期望的审批业务类型。

    Returns:
        执行结果；类型不符、身份失效或执行失败时返回 ok=False 的失败结果。

    Raises:
        RuntimeError: 原执行器仍在途或恢复中时抛出，交由宿主 outbox 有界重试。
    """
    # 在认领任何持久请求之前，同时重核宿主给出的类型与精确的动作/选项。
    # 拆分前的高位类型构建挑战已被有意作废，必须重新发起构建请求。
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
        # Guard 以原始操作者身份调用插件。此刻重新读取该身份，
        # 而不是使用缓存的请求 JWT，以便落实权限撤销。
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
        # 原执行器仍在途或正在恢复。触发宿主 Guard outbox 的有界重试，
        # 而不是返回具有误导性的 accepted 结果。
        raise RuntimeError("environment request execution is still in progress")
    return guard.ExecuteResult(ok=False, status="failed", detail={"error": result["error_code"] or result["state"]})


@guard.executor("environment_change")
def apply_change(ctx: guard.ExecuteContext) -> guard.ExecuteResult:
    """环境变更审批通过后的执行器入口。"""
    return _execute_for_kind(ctx, CHANGE_GUARD_KIND)


@guard.executor("environment_build")
def build_change(ctx: guard.ExecuteContext) -> guard.ExecuteResult:
    """环境构建审批通过后的执行器入口。"""
    return _execute_for_kind(ctx, BUILD_GUARD_KIND)
