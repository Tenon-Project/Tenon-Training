"""审批权限不得成为插件直接访问宿主 ORM 或内部服务的通行证。"""
from __future__ import annotations

import types
from collections.abc import Callable

import pytest

from src.apps.plugin.core.sandbox import (
    ORIGINAL_EXEC,
    ORIGINAL_GETATTR,
    PluginExecutionError,
    PluginSandbox,
)

_PLUGIN_ID = 'training-core'


def _plugin_frame_func(source: str, func_name: str) -> Callable[[], object]:
    """构造插件帧形态的函数：globals 的 __name__ 为 plugins.<id>.<module>，
    与真实沙箱加载的插件模块命名一致，确保 _is_plugin_import_caller 判定为
    插件调用方（导入门控仅对插件帧生效）。"""
    module = types.ModuleType(f'plugins.{_PLUGIN_ID}.{func_name}')
    module.__dict__['__name__'] = f'plugins.{_PLUGIN_ID}.{func_name}'
    ORIGINAL_EXEC(compile(source, f'<plugins.{_PLUGIN_ID}.{func_name}>', 'exec'), module.__dict__)
    return ORIGINAL_GETATTR(module, func_name)


@pytest.mark.django_db(transaction=True)
class TestApprovalImportGate:
    """真实插件帧只能经公共能力访问审批服务。"""

    def test_review_permission_does_not_allow_host_model_import(self) -> None:
        """持有审批权限也不能直接读取宿主审批模型。"""
        sandbox = PluginSandbox()
        with pytest.raises(PluginExecutionError):
            sandbox.execute_safe(
                _PLUGIN_ID,
                _plugin_frame_func(_host_approval_query_src, 'approval_query'),
                permissions=['approval.review'], plugin_dir='/tmp',
            )

    def test_review_permission_does_not_allow_host_service_import(self) -> None:
        """审批服务实现也不得通过权限声明直接导入。"""
        sandbox = PluginSandbox()
        with pytest.raises(PluginExecutionError):
            sandbox.execute_safe(
                _PLUGIN_ID,
                _plugin_frame_func(_host_approval_service_src, 'approval_service'),
                permissions=['approval.review'], plugin_dir='/tmp',
            )

    def test_without_review_permission_import_denied(self) -> None:
        """未持有 approval.review 时同一导入必须被拒。"""
        sandbox = PluginSandbox()
        for permissions in ([], ['model.admin'], ['model.read', 'model.write']):
            with pytest.raises(PluginExecutionError):
                sandbox.execute_safe(
                    _PLUGIN_ID,
                    _plugin_frame_func(_host_approval_query_src, 'approval_query'),
                    permissions=permissions, plugin_dir='/tmp',
                )

    def test_sensitive_internal_still_denied_with_review(self) -> None:
        """approval.review 不得扩大到其他敏感内部模块。"""
        sandbox = PluginSandbox()
        with pytest.raises(PluginExecutionError):
            sandbox.execute_safe(
                _PLUGIN_ID,
                _plugin_frame_func(_sensitive_internal_src, 'sensitive_internal'),
                permissions=['approval.review'], plugin_dir='/tmp',
            )


# 插件帧源码（编译到伪造插件模块命名空间，模拟真实插件模块导入）
_host_approval_query_src = """
def approval_query() -> int:
    from src.apps.core.approval.models import ApprovalRequest
    return ApprovalRequest.objects.filter(status='pending').count()
"""

_host_approval_service_src = """
def approval_service():
    from src.apps.core.approval.services.approval_service import ApprovalService
    return ApprovalService
"""

_sensitive_internal_src = """
def sensitive_internal():
    from src.apps.plugin.core.manager import plugin_manager
    return plugin_manager
"""
