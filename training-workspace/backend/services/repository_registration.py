"""托管仓库幂等登记：以工作区属主身份经宿主委托调用 training-core。

provisioning 在后台 worker 执行，没有 HTTP 最终用户上下文；直接透传
actor 载荷会被 training-core 的最终用户身份核对拒绝（invocation 最终
用户为空）。此处经宿主签发的短期委托（绑定 caller/target/API/最终用户/
项目/用途）以属主身份调用，与 editor_binding 同路径，身份由宿主固定。
"""
from __future__ import annotations

import time

from ..exceptions import WorkspaceProtocolError

_REGISTER_API = "training.code_repository.register_managed"
_TARGET_PLUGIN_ID = "training-core"
_CALLER_PLUGIN_ID = "training-workspace"
_LEASE_TTL_SECONDS = 300


def register_managed_repository(plugin, value: dict[str, object]) -> dict[str, object]:
    """签发宿主委托并以属主身份登记工作区托管仓库。

    参数：
        plugin: 插件宿主服务（提供委托签发与委托调用能力）。
        value: provisioning 构造的登记载荷，含 ``actor`` 与
            ``project_id`` / ``repository_id`` / ``url`` / ``web_url`` /
            ``default_branch`` 字段。

    返回：
        training-core 登记响应的原样映射（字段面由调用方校验）。

    异常：
        WorkspaceProtocolError: 登记载荷或身份字段无效。
    """
    data = dict(value)
    actor = data.pop("actor")
    if (
        type(actor) is not dict
        or set(actor) != {"user_id", "username", "is_superuser"}
        or type(actor["user_id"]) is not int
        or actor["user_id"] < 1
        or type(actor["username"]) is not str
        or type(actor["is_superuser"]) is not bool
    ):
        raise WorkspaceProtocolError("repository registration actor is invalid")
    user_id: int = actor["user_id"]
    project_id = data.get("project_id")
    if type(project_id) is not str or not project_id:
        raise WorkspaceProtocolError("repository registration scope is invalid")
    purpose = f"workspace-repository-registration:{project_id}:{user_id}"
    lease = plugin.host_issue_invocation_delegation(
        caller_plugin_id=_CALLER_PLUGIN_ID,
        target_plugin_id=_TARGET_PLUGIN_ID,
        api_name=_REGISTER_API,
        final_user_id=user_id,
        project_ids=(project_id,),
        purpose=purpose,
        expires_at=int(time.time()) + _LEASE_TTL_SECONDS,
    )
    if lease is None or type(lease.reference) is not str or not lease.reference:
        raise WorkspaceProtocolError("repository registration delegation is invalid")
    return plugin.call_plugin_api_delegated(
        _TARGET_PLUGIN_ID,
        _REGISTER_API,
        lease.reference,
        purpose,
        actor,
        **data,
    )
