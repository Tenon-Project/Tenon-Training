import asyncio
from types import SimpleNamespace
import pytest
from src.plugin_sdk.runtime import CancelledError
from src.apps.plugin.core.sandbox import PluginSandbox, enter_plugin_context, exit_plugin_context
from backend.services import guarded_artifact_collection as adapter
from pathlib import Path

def test_actual_static_scanner_and_exact_exception_type():
    assert CancelledError is asyncio.CancelledError
    assert PluginSandbox().validate_plugin_code(str(Path(adapter.__file__).parents[2]),[]) == []
    sandbox=PluginSandbox()
    sandbox.activate()
    token=enter_plugin_context('training-runner-venv', [])
    try:
        from src.plugin_sdk.runtime import CancelledError as imported
        assert imported is asyncio.CancelledError
        def cancel(*args):
            raise CancelledError('opaque-private-cancellation-canary')
        with pytest.raises(CancelledError) as caught:
            adapter._push_one(None, SimpleNamespace(dispatch_node_action=cancel), {'actor_context':{},'node_uuid':'test'}, {}, {},0,0,1)
        assert str(caught.value)=='' and caught.value.__cause__ is None and caught.value.__context__ is None
    finally:
        exit_plugin_context(token)
        sandbox.deactivate()
