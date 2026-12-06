"""终态日志与状态事件投递的失败恢复边界。"""
import importlib.util
import sys
from pathlib import Path

from backend.services.monitor import MonitorContext, MonitorDeps, poll_once


def _load_fixture_loader():
    """按文件路径加载本插件自己的 ``_fixture_loader``。

    不能写 ``from _fixture_loader import load_test_module``：``tests/`` 目录在
    ``sys.path`` 上，两个 runner 插件都发布同名模块，裸名导入会命中先加载的
    另一个插件，导致用错前缀并复用对方的夹具模块。
    """
    path = Path(__file__).resolve().parents[1] / "runner_venv_fixture_loader.py"
    module_name = "training_runner_venv_fixture_loader"
    cached = sys.modules.get(module_name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load fixture loader: {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module



def test_terminal_log_failure_keeps_execution_active_until_flush_recovers():
    events, saved, data = [], [], []
    failing = [True]

    def flush():
        if failing[0]:
            raise ConnectionError("temporary log storage outage")
        return []

    context = MonitorContext(job_id="job", handle_id="handle", node_uuid="node",
        process_id="123", started_at_ms=1000, last_state="running")
    dependencies = MonitorDeps(
        venv_probe=lambda *_args: {"state": "completed", "exit_code": 0},
        venv_logs=lambda *_args: {"stdout": b"", "stderr": b""},
        publish_event=lambda name, payload: events.append((name, payload)),
        flush_stdout=data.append, flush_stderr=data.append,
        maybe_flush_buffers=lambda: [], flush_terminal_buffers=flush,
        save_state=lambda *args: saved.append(args))
    poll_once(context, dependencies)
    assert context.last_state == "running" and not events and not saved
    failing[0] = False
    poll_once(context, dependencies)
    assert context.last_state == "completed"
    assert events[0][0] == "runner.exec.state_changed"
    assert events[0][1]["state"] == "completed"
    assert len(saved) == 1


def test_terminal_event_failure_is_retried_before_state_cache_advances():
    events, saved = [], []
    failing = [True]

    def publish(name, payload):
        if failing[0]:
            raise ConnectionError("temporary event outage")
        events.append((name, payload))

    context = MonitorContext(job_id="job", handle_id="handle", node_uuid="node",
        process_id="123", started_at_ms=1000, last_state="running")
    dependencies = MonitorDeps(
        venv_probe=lambda *_args: {"state": "completed", "exit_code": 0},
        venv_logs=lambda *_args: {},
        publish_event=publish, flush_stdout=lambda _data: None, flush_stderr=lambda _data: None,
        maybe_flush_buffers=lambda: [], flush_terminal_buffers=lambda: [],
        save_state=lambda *args: saved.append(args))
    poll_once(context, dependencies)
    assert context.last_state == "running" and not saved
    failing[0] = False
    poll_once(context, dependencies)
    assert context.last_state == "completed" and len(saved) == 1 and len(events) == 1


def test_partial_consumer_commit_keeps_venv_terminal_retry_in_active_index(in_memory_cache, monkeypatch):
    from backend import event_handlers
    from backend.services import state_cache
    from src.apps.plugin.core.event_bus import EventBus
    fixtures = _load_fixture_loader().load_test_module('test_event_handlers')
    monkeypatch.setattr(EventBus, '_instance', None)
    bus = EventBus()
    core_terminal, consumed = [False], []

    class Plugin(fixtures._StubPlugin):
        def call_plugin_api(self, target, name, *args, **kwargs):
            if name == 'training.runner.execution.list_active' and core_terminal[0]:
                return {'items': [], 'total': 0, 'next_page': None}
            return super().call_plugin_api(target, name, *args, **kwargs)
        def publish_event(self, name, data):
            return bus.publish_sync(name, dict(data), source_plugin=self.plugin_id)
        def publish_event_strict(self, name, data):
            return bus.publish_sync_strict(name, dict(data), source_plugin=self.plugin_id)

    def consume(event):
        core_terminal[0] = True
        if not consumed:
            consumed.append('settlement-failed')
            raise ConnectionError('temporary settlement failure')
        consumed.append(event.data['state'])

    bus.subscribe('runner.exec.state_changed', 'state-consumer', consume)
    plugin = Plugin()
    plugin.host_dispatch_node_action = lambda *_args: {'request_id': 'probe'}
    plugin.host_get_node_operation_result = lambda *_args: {
        'status': 'completed', 'result': {'state': 'completed', 'exit_code': 0, 'pid': 123}}
    handle = 'terminal-venv-execution'
    event_handlers._persist_secret_redactions(plugin, handle, ())
    state_cache.save_exec_state(handle, {'handle_id': handle, 'job_id': 'job-1', 'node_uuid': 'node-1',
        'process_id': '123', 'actor_context': {'user_id': 99}, 'started_at_ms': 1000, 'last_known_state': 'running'})
    state_cache.add_active_exec(handle)
    assert event_handlers.monitor_tick_handler(plugin, {})['terminated'] == 0
    assert handle in state_cache.list_active_execs() and not plugin.enqueued_tasks
    assert event_handlers.monitor_tick_handler(plugin, {})['terminated'] == 1
    assert consumed == ['settlement-failed', 'completed'] and len(plugin.enqueued_tasks) == 1


def test_terminal_event_carries_log_tails_for_fault_attribution():
    """终态事件必须带上日志尾部，否则 Core 无法按关键词归因。"""
    events = []
    context = MonitorContext(job_id="job", handle_id="handle", node_uuid="node",
        process_id="123", started_at_ms=1000, last_state="running")
    dependencies = MonitorDeps(
        venv_probe=lambda *_args: {"state": "failed", "exit_code": 2},
        venv_logs=lambda *_args: {
            "stdout": b"[yolo-e2e] dataset yaml not found; entries=[]\n",
            "stderr": b"FileNotFoundError: dataset yaml missing\n",
        },
        publish_event=lambda name, payload: events.append((name, payload)),
        flush_stdout=lambda _data: None, flush_stderr=lambda _data: None,
        maybe_flush_buffers=lambda: [], flush_terminal_buffers=lambda: [],
        save_state=lambda *_args: None)
    poll_once(context, dependencies)
    payload = events[0][1]
    assert payload["state"] == "failed"
    assert "dataset yaml not found" in payload["stdout_tail"]
    assert "FileNotFoundError" in payload["stderr_tail"]


def test_non_terminal_venv_event_omits_log_tails():
    """运行中事件不携带尾部，避免每次状态流转都放大载荷。"""
    events = []
    context = MonitorContext(job_id="job", handle_id="handle", node_uuid="node",
        process_id="123", started_at_ms=1000, last_state="preparing")
    dependencies = MonitorDeps(
        venv_probe=lambda *_args: {"state": "running", "exit_code": None},
        venv_logs=lambda *_args: {"stdout": b"epoch 1\n", "stderr": b""},
        publish_event=lambda name, payload: events.append((name, payload)),
        flush_stdout=lambda _data: None, flush_stderr=lambda _data: None,
        maybe_flush_buffers=lambda: [], flush_terminal_buffers=lambda: [],
        save_state=lambda *_args: None)
    poll_once(context, dependencies)
    payload = events[0][1]
    assert payload["state"] == "running"
    assert "stdout_tail" not in payload and "stderr_tail" not in payload
