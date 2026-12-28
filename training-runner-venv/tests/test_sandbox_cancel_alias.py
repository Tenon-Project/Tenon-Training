"""插件沙箱取消异常别名的契约测试：SDK 取消异常必须与 asyncio 取消异常同一类型且不泄漏原文。"""
import asyncio
from types import SimpleNamespace
import pytest
from src.plugin_sdk.runtime import CancelledError
from src.apps.plugin.core.sandbox import PluginSandbox, enter_plugin_context, exit_plugin_context
from backend.services import guarded_artifact_collection as adapter
from pathlib import Path

def test_actual_static_scanner_and_exact_exception_type():
    """真实静态扫描器放行采集适配器，且沙箱内取消异常类型精确、原文与异常链均不外泄。"""
    assert CancelledError is asyncio.CancelledError
    assert PluginSandbox().validate_plugin_code(str(Path(adapter.__file__).parents[2]),[]) == []
    sandbox=PluginSandbox()
    sandbox.activate()
    token=enter_plugin_context('training-runner-venv', [])
    try:
        from src.plugin_sdk.runtime import CancelledError as imported
        assert imported is asyncio.CancelledError
        def cancel(*args):
            """派发节点动作时抛出带金丝雀原文的取消异常，用于验证上抛前的脱敏。"""
            raise CancelledError('opaque-private-cancellation-canary')
        with pytest.raises(CancelledError) as caught:
            adapter._push_one(None, SimpleNamespace(dispatch_node_action=cancel), {'actor_context':{},'node_uuid':'test'}, {}, {},0,0,1)
        assert str(caught.value)=='' and caught.value.__cause__ is None and caught.value.__context__ is None
    finally:
        exit_plugin_context(token)
        sandbox.deactivate()
