"""Runner 状态事件的发布方与执行类型边界。"""
from types import SimpleNamespace

import pytest

from src.plugin_sdk.events import PluginEvent


@pytest.mark.parametrize(('publisher', 'kind'), (
    ('other-plugin', 'docker'), ('training-core', 'docker'),
    ('training-runner-docker', 'venv'), ('training-runner-venv', 'docker'),
))
def test_foreign_or_mismatched_runner_event_cannot_write_core(publisher, kind):
    """外部插件或执行类型不匹配的 Runner 事件被拒绝且不产生任何副作用。"""
    from backend.scheduler.services.terminal_events_v3 import handle_runner_exec_state_changed_v3

    calls = []
    plugin = SimpleNamespace(call_plugin_api=lambda *args, **kwargs: calls.append((args, kwargs)))
    with pytest.raises(ValueError, match='发布方'):
        handle_runner_exec_state_changed_v3(plugin, PluginEvent(name='runner.exec.state_changed',
            source_plugin=publisher, data={'job_id': 'job-1', 'handle_id': 'exec-1',
                'state': 'running', 'runner_kind': kind, 'actor_context': {'user_id': 1}}))
    assert calls == []
