"""Node 字节分页经过完整 Runner tick 后才能提交终态。"""
from src.tests.plugin_modules import REPOSITORY_ROOT
import base64
import importlib
from pathlib import Path

import pytest

from test_event_handlers import _StubPlugin


def _node_repository_root() -> Path:
    """定位 Node 仓库：即本仓仓库内的 node 子模块。"""
    panel_root = REPOSITORY_ROOT
    return panel_root / 'node'


def node_service(monkeypatch):
    monkeypatch.syspath_prepend(str(_node_repository_root()))
    return importlib.import_module('node_agent.services.docker').DockerService(None)


class Plugin(_StubPlugin):
    def __init__(self, service, *, stdout, stderr=b'', terminal=True):
        super().__init__()
        self.service, self.stdout, self.stderr, self.terminal = service, stdout, stderr, terminal
        self.operations, self.stored = {}, {'stdout': [], 'stderr': []}
        self.storage_down = False
        self.resume_failures = 0
        self.resume_calls = 0

    def logs(self, **kwargs):
        return self.stdout if kwargs['stdout'] else self.stderr

    def host_dispatch_docker_action(self, actor, node, resource, operation, payload):
        request_id = str(len(self.operations))
        self.operations[request_id] = (operation, dict(payload))
        return {'request_id': request_id}

    def host_get_node_operation_result(self, actor, request_id):
        operation, payload = self.operations[request_id]
        data = (self.service._container_log_delta(self, payload) if operation == 'logs'
            else {'State': {'Status': 'exited' if self.terminal else 'running', 'ExitCode': 0}})
        return {'status': 'completed', 'result': {'ok': True, 'data': data}}

    def call_plugin_api(self, target, name, *args, **kwargs):
        if name == 'training.logs.store_chunk':
            if self.storage_down:
                raise ConnectionError('isolated storage outage')
            self.stored[kwargs['stream']].append((kwargs['offset'], base64.b64decode(kwargs['data_base64'], validate=True)))
        if name == 'training.logs.resume_offsets':
            self.resume_calls += 1
            if self.resume_failures:
                self.resume_failures -= 1
                raise ConnectionError('isolated resume outage')
            return {'stdout': 4, 'stderr': 0}
        return super().call_plugin_api(target, name, *args, **kwargs)


def prepare(plugin, secret):
    from backend import event_handlers
    from backend.services import state_cache
    handle = 'dispatch-' + 'a' * 64
    event_handlers._persist_secret_redactions(plugin, handle, (secret,))
    # The byte pagination lane is supported only for exact gang members. The
    # signed singleton path has its own durable capture/ACK tests.
    plugin.gang_members = [{
        'job_id': 'job-1', 'project_id': 'project-1', 'exec_handle_id': handle,
        'node_uuid': 'node-1', 'resource_id': 'container-1', 'gang_id': 'gang-1',
        'runner_kind': 'docker', 'runner_plugin_id': plugin.plugin_id,
        'actor_context': {'user_id': 99}, 'started_at_ms': 1000,
    }]
    state_cache.save_exec_state(handle, {'handle_id': handle, 'job_id': 'job-1', 'node_uuid': 'node-1',
        'project_id': 'project-1', 'gang_id': 'gang-1',
        'container_id': 'container-1', 'actor_context': {'user_id': 99}, 'started_at_ms': 1000,
        'last_known_state': 'running'})
    state_cache.add_active_exec(handle)
    return handle


def test_legacy_singleton_never_uses_gang_byte_pagination(in_memory_cache, monkeypatch):
    from backend import event_handlers
    from backend.services import state_cache
    plugin = Plugin(node_service(monkeypatch), stdout=b'private-canary', terminal=True)
    handle = "legacy-singleton"
    plugin.gang_members = []
    state_cache.save_exec_state(handle, {"handle_id": handle, "job_id": "job-1",
        "node_uuid": "node-1", "container_id": "container-1", "actor_context": {"user_id": 99},
        "last_known_state": "running"})
    state_cache.add_active_exec(handle)
    original = plugin.call_plugin_api

    def recovery_unavailable(target, name, *args, **kwargs):
        if name == "training.runner.execution.list_active":
            raise ConnectionError("isolated Core outage")
        return original(target, name, *args, **kwargs)

    plugin.call_plugin_api = recovery_unavailable
    stats = event_handlers.monitor_tick_handler(plugin, {})
    assert stats["errors"] == 1 and stats["terminated"] == 0
    assert plugin.operations == {} and plugin.stored == {"stdout": [], "stderr": []}
    assert handle in state_cache.list_active_execs()


def test_terminal_waits_for_both_streams_and_all_binary_pages(in_memory_cache, monkeypatch):
    from backend import event_handlers
    from backend.services import state_cache
    secret = 'x' * 65536
    stdout = ('中文行\n' * 60000).encode() + secret.encode() + b'\nSTDOUT_END\n'
    stderr = b'error\n' * 60000 + b'STDERR_END\n'
    plugin = Plugin(node_service(monkeypatch), stdout=stdout, stderr=stderr)
    handle = prepare(plugin, secret)
    for tick in range(12):
        result = event_handlers.monitor_tick_handler(plugin, {})
        if result['terminated']:
            break
        assert handle in state_cache.list_active_execs()
        assert not plugin.enqueued_tasks
    else:
        pytest.fail('终态日志未能排空')
    assert tick >= 2 and handle not in state_cache.list_active_execs()
    for stream, expected in (('stdout', stdout), ('stderr', stderr)):
        chunks = plugin.stored[stream]
        combined = b''.join(data for _offset, data in chunks)
        assert len(combined) == len(expected)
        assert all(len(data) <= 64 * 1024 for _offset, data in chunks)
        assert combined.endswith(b'STDOUT_END\n' if stream == 'stdout' else b'STDERR_END\n')
        assert secret.encode() not in combined
        assert all(offset == sum(len(data) for _start, data in chunks[:index]) for index, (offset, _data) in enumerate(chunks))


def test_failed_terminal_upload_keeps_buffers_and_execution_until_retry(in_memory_cache, monkeypatch):
    from backend import event_handlers
    from backend.services import state_cache
    plugin = Plugin(node_service(monkeypatch), stdout=b'final tail\n')
    handle = prepare(plugin, 'private-canary')
    plugin.storage_down = True
    assert event_handlers.monitor_tick_handler(plugin, {})['terminated'] == 0
    assert handle in state_cache.list_active_execs() and not plugin.enqueued_tasks
    assert not any(payload.get('state') == 'completed' for _name, payload in plugin.published)
    plugin.storage_down = False
    assert event_handlers.monitor_tick_handler(plugin, {})['terminated'] == 1
    assert plugin.stored['stdout'] == [(0, b'final tail\n')]


def test_resume_failure_is_retried_before_any_node_log_read(in_memory_cache, monkeypatch):
    from backend import event_handlers
    from backend.services import state_cache
    plugin = Plugin(node_service(monkeypatch), stdout=b'old\nprivate-canary\ntail\n', terminal=False)
    handle = prepare(plugin, 'private-canary')
    event_handlers._SECRET_REDACTIONS.clear()
    plugin.resume_failures = 1
    assert event_handlers.monitor_tick_handler(plugin, {})['errors'] == 1
    assert not plugin.operations
    assert event_handlers.monitor_tick_handler(plugin, {})['polled'] == 1
    assert plugin.resume_calls == 2
    assert state_cache.load_log_offset(handle, 'stdout') == 4


def test_unavailable_redactions_never_confirm_terminal_eof(in_memory_cache, monkeypatch):
    from backend import event_handlers
    from backend.services import state_cache
    plugin = Plugin(node_service(monkeypatch), stdout=b'private-canary\nfinal\n')
    handle = prepare(plugin, 'private-canary')
    saved = dict(plugin.secret_contexts)
    plugin.secret_contexts.clear()
    event_handlers._drop_secret_redactions(handle)
    assert event_handlers.monitor_tick_handler(plugin, {})['terminated'] == 0
    assert not plugin.operations and not plugin.enqueued_tasks
    assert handle in state_cache.list_active_execs()
    plugin.secret_contexts.update(saved)
    assert event_handlers.monitor_tick_handler(plugin, {})['terminated'] == 1
    combined = b''.join(data for _offset, data in plugin.stored['stdout'])
    assert b'private-canary' not in combined and combined.endswith(b'final\n')


def test_partial_redis_loss_during_core_outage_preserves_durable_context(in_memory_cache, monkeypatch):
    from backend import event_handlers
    from backend.services import state_cache
    plugin = Plugin(node_service(monkeypatch), stdout=b'old\nprivate-canary\nfinal\n')
    handle = prepare(plugin, 'private-canary')
    contexts = dict(plugin.secret_contexts)
    state_cache.delete_exec_state(handle)
    original = plugin.call_plugin_api
    unavailable = [True]

    def core(target, name, *args, **kwargs):
        if name == 'training.runner.execution.list_active':
            if unavailable[0]:
                raise ConnectionError('isolated Core outage')
            rows = list(plugin.gang_members) if kwargs.get('gang') else []
            return {'total': len(rows), 'next_page': None, 'items': rows}
        return original(target, name, *args, **kwargs)

    plugin.call_plugin_api = core
    event_handlers.monitor_tick_handler(plugin, {})
    assert plugin.secret_contexts == contexts and not plugin.operations
    unavailable[0] = False
    result = event_handlers.monitor_tick_handler(plugin, {})
    assert result['recovered'] == 1 and result['terminated'] == 1
    assert b'private-canary' not in b''.join(data for _offset, data in plugin.stored['stdout'])


def test_consumer_failure_after_core_terminal_does_not_lose_retry_or_cleanup(in_memory_cache, monkeypatch):
    from backend import event_handlers
    from backend.services import state_cache
    from src.apps.plugin.core.event_bus import EventBus
    monkeypatch.setattr(EventBus, '_instance', None)
    bus = EventBus()
    core_terminal, accepted = [False], []

    class ConsumerPlugin(Plugin):
        def call_plugin_api(self, target, name, *args, **kwargs):
            if name == 'training.runner.execution.list_active':
                return {'items': [], 'total': 0, 'next_page': None} if core_terminal[0] else super().call_plugin_api(target, name, *args, **kwargs)
            return super().call_plugin_api(target, name, *args, **kwargs)
        def publish_event(self, name, payload):
            return bus.publish_sync(name, dict(payload), source_plugin=self.plugin_id)
        def publish_event_strict(self, name, payload):
            return bus.publish_sync_strict(name, dict(payload), source_plugin=self.plugin_id)

    def consume(event):
        core_terminal[0] = True
        if not accepted:
            accepted.append('failed-settlement')
            raise ConnectionError('settlement temporarily unavailable')
        accepted.append(event.data['state'])

    bus.subscribe('runner.exec.state_changed', 'state-consumer', consume)
    plugin = ConsumerPlugin(node_service(monkeypatch), stdout=b'final\n')
    handle = prepare(plugin, 'private-canary')
    assert event_handlers.monitor_tick_handler(plugin, {})['terminated'] == 0
    assert handle in state_cache.list_active_execs() and not plugin.enqueued_tasks
    assert event_handlers.monitor_tick_handler(plugin, {})['terminated'] == 1
    assert accepted == ['failed-settlement', 'completed'] and len(plugin.enqueued_tasks) == 1
