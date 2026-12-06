"""模型审批测试使用的真实宿主分发器与调用身份。"""

from __future__ import annotations

from contextlib import contextmanager
from collections.abc import Iterator

from src.apps.core.approval.review_plugin_services import APPROVAL_REVIEW_PLUGIN_SERVICE
from src.apps.core.plugin_services import SystemOperationGrant
from src.apps.core.plugin_services.dispatcher import SystemServiceDispatcher
from src.apps.core.plugin_services.registry import SystemServiceRegistry
from src.apps.plugin.core.invocation import InvocationContextManager, create_invocation_context, trusted_plugin_invocation_identity
from src.plugin_sdk.context import PluginContext
from src.plugin_sdk.system.approval_review import ApprovalReviewClient


class ApprovalReviewGateway:
    """保留实际宿主身份、权限与数据库审批逻辑的测试网关。"""

    def __init__(self) -> None:
        """为每个测试构造独立的服务注册表与速率窗口。"""
        self.dispatcher = SystemServiceDispatcher(SystemServiceRegistry((APPROVAL_REVIEW_PLUGIN_SERVICE,)))
        self.grants = (
            SystemOperationGrant('approval_review', 'decision.read', 'Read a model-bound approval'),
            SystemOperationGrant('approval_review', 'decision.submit', 'Review a model-bound approval'),
        )

    def call_system(self, service: str, operation: str, request: object) -> object:
        """通过正式分发器执行操作，审批人只取当前可信调用身份。"""
        return self.dispatcher.dispatch(trusted_plugin_invocation_identity('training-core'),
            self.grants, service, operation, request)


def bind_review_client(context: PluginContext) -> None:
    """给声明式业务数据夹具接入真实的宿主审批公共能力。"""
    context.approval_review = ApprovalReviewClient(ApprovalReviewGateway())


@contextmanager
def promotion_invocation(user_id: int, project_id: str) -> Iterator[None]:
    """模拟宿主为指定最终用户及项目注入的操作上下文。"""
    invocation = create_invocation_context(caller_plugin_id='system', target_plugin_id='training-core',
        capability='plugin.route', callable_name='model-promotion-test', actor_user_id=user_id, project_ids=(project_id,))
    with InvocationContextManager(invocation):
        yield
