"""当前调用方插件标识必须取自宿主调用上下文而非插件运行时上下文。"""
from types import SimpleNamespace


def test_current_caller_plugin_id_uses_host_invocation_context():
    """验证 _current_caller_plugin_id 优先读取 InvocationContextManager 绑定的调用方插件 id。"""
    from src.apps.plugin.core.invocation import InvocationContextManager, create_invocation_context
    from backend.services._auth import _current_caller_plugin_id
    from src.plugin_sdk.runtime import bind_context

    invocation = create_invocation_context(
        caller_plugin_id='training-scheduler',
        target_plugin_id='training-core',
        capability='plugin.api',
        callable_name='training.job.get',
    )

    # 生产环境的 PluginContext 不暴露可变的 call_context 字段。
    with bind_context(SimpleNamespace(plugin_id='training-core')):
        with InvocationContextManager(invocation):
            assert _current_caller_plugin_id() == 'training-scheduler'
