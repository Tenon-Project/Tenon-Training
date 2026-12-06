"""模型审批测试使用的 Guard 业务审批入口与调用身份。"""

from __future__ import annotations

from contextlib import contextmanager
from collections.abc import Iterator

from src.apps.plugin.core.invocation import (
    InvocationContextManager,
    create_invocation_context,
)
from src.plugin_sdk.context import PluginContext
from src.plugin_sdk.services.business_approval import BusinessApprovalClient


def bind_review_client(context: PluginContext) -> None:
    """给声明式业务数据夹具接入 Guard 业务审批能力。"""
    context.business_approval = BusinessApprovalClient()


@contextmanager
def promotion_invocation(user_id: int, project_id: str) -> Iterator[None]:
    """模拟宿主为指定最终用户及项目注入的操作上下文。"""
    invocation = create_invocation_context(
        caller_plugin_id='system',
        target_plugin_id='training-core',
        capability='plugin.route',
        callable_name='model-promotion-test',
        actor_user_id=user_id,
        project_ids=(project_id,),
    )
    with InvocationContextManager(invocation):
        yield
