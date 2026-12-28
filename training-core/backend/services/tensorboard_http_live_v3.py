"""声明式数据 TensorBoard 会话的实时 HTTP 代理适配层。"""

from __future__ import annotations

from src.plugin_sdk.time import system_now

from .tensorboard_session_v3 import (
    PROXY_GRANT_TTL_SECONDS,
    TensorBoardSessionDependencies,
    TensorBoardSessionV3Service,
)


def tensorboard_proxy_base_path(session_id: object) -> str:
    """构造 TensorBoard 会话的代理基础路径。"""
    return f"/api/plugins/training-core/tensorboard-sessions/{session_id}/proxy"


def proxy_cookie_name(session_id: object) -> str:
    """按会话 id 生成代理票据 Cookie 名称（去掉连字符）。"""
    return f"sm_tb_{str(session_id).replace('-', '')}"


def service(plugin: object) -> TensorBoardSessionV3Service:
    """组装 TensorBoard 会话 V3 服务：注入宿主任务队列、本地服务与审计依赖。"""
    def enqueue_prepare(session_id: str, attempt: int) -> object:
        """把会话准备任务投递到默认队列（按尝试次数幂等）。"""
        # 把会话准备任务投递到默认队列，按尝试次数生成幂等键。
        return plugin.host_enqueue_task(
            "default",
            "training_core.tensorboard_session.prepare",
            {"session_id": session_id},
            idempotency_key=f"tensorboard-session:{session_id}:a{attempt}",
        )

    def running(session_id: str) -> bool:
        """查询 TensorBoard 本地服务是否处于运行态。"""
        # 查询 TensorBoard 本地服务是否处于运行态；查询异常视为未运行。
        try:
            status = plugin.host_get_local_service_status(f"tensorboard-{session_id}")
        except Exception:
            return False
        return bool(status.running)

    def audit(action: str, actor: object, session_id: str) -> None:
        """写入 TensorBoard 会话相关审计记录。"""
        # 写入 TensorBoard 会话相关审计记录。
        plugin.write_audit(
            int(actor.user_id),
            action,
            "TrainingTensorBoard",
            f"session_id={session_id}",
        )

    return TensorBoardSessionV3Service(
        plugin.ctx.data,
        TensorBoardSessionDependencies(
            now=system_now,
            enqueue_prepare=enqueue_prepare,
            stop_runtime=lambda session_id: plugin.host_stop_local_service(
                f"tensorboard-{session_id}",
            ),
            runtime_running=running,
            audit=audit,
            user_account_status=lambda user_id: dict(
                plugin.host_get_user_account_status(user_id) or {},
            ),
        ),
    )


def proxy_request(
    plugin: object,
    *,
    session_id: str,
    raw_token: str,
    method: str,
    proxy_path: str,
    query_string: str,
    headers: tuple[tuple[str, str], ...],
    body: bytes,
) -> object:
    """校验代理票据后，把 HTTP 请求转发到对应会话的 TensorBoard 本地服务。

    Args:
        plugin: training-core 插件实例。
        session_id: TensorBoard 会话 id。
        raw_token: 原始代理票据。
        method: HTTP 方法。
        proxy_path: 代理子路径。
        query_string: 查询串。
        headers: 请求头元组列表。
        body: 请求体字节。

    Returns:
        宿主本地服务代理的响应对象。
    """
    session, _actor = service(plugin).authorize_proxy_ticket(session_id, raw_token)
    suffix = str(proxy_path or "").lstrip("/")
    upstream_path = f"{tensorboard_proxy_base_path(session['id'])}/{suffix}"
    safe_query = str(query_string or "").lstrip("?")
    if safe_query:
        upstream_path = f"{upstream_path}?{safe_query}"
    return plugin.host_proxy_local_service(
        f"tensorboard-{session['id']}",
        method=str(method),
        path=upstream_path,
        headers=headers,
        body=bytes(body or b""),
        timeout_seconds=30.0,
    )


__all__ = (
    "PROXY_GRANT_TTL_SECONDS",
    "proxy_cookie_name",
    "proxy_request",
    "service",
    "tensorboard_proxy_base_path",
)
