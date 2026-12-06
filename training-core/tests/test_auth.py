from types import SimpleNamespace


def test_current_caller_plugin_id_uses_host_invocation_context():
    from src.apps.plugin.core.invocation import InvocationContextManager, create_invocation_context
    from backend.services._auth import _current_caller_plugin_id
    from src.plugin_sdk.runtime import bind_context

    invocation = create_invocation_context(
        caller_plugin_id='training-scheduler',
        target_plugin_id='training-core',
        capability='plugin.api',
        callable_name='training.job.get',
    )

    # Production PluginContext does not expose a mutable call_context field.
    with bind_context(SimpleNamespace(plugin_id='training-core')):
        with InvocationContextManager(invocation):
            assert _current_caller_plugin_id() == 'training-scheduler'
