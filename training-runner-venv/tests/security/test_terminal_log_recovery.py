"""终态日志与状态事件投递的失败恢复边界。"""
import importlib.util
import sys
import time
from pathlib import Path


def test_timeout_waits_for_confirmed_exit_and_retries_kill(monkeypatch):
    """超时后按 TERM/KILL/KILL 顺序重试终止，直到确认进程退出才提交终态。"""
    from backend.services import monitor

    signals, events = [], []
    ctx = MonitorContext(job_id="job", handle_id="h", node_uuid="node",
        process_id="123", started_at_ms=1000, last_state="running", timeout_seconds=60)
    probe = {"status": "running"}
    deps = MonitorDeps(
        venv_probe=lambda *_: probe, venv_logs=lambda *_: {},
        publish_event=lambda name, data: events.append((name, data)),
        flush_stdout=lambda _: None, flush_stderr=lambda _: None, maybe_flush_buffers=lambda: [],
        save_state=lambda *_: None, request_termination=signals.append,
    )
    for now in (61, 62, 91, 211):
        monkeypatch.setattr(monitor.time, "time", lambda: now)
        assert not poll_once(ctx, deps)["terminal_committed"]
    assert signals == ["TERM", "KILL", "KILL"]
    probe.update({"status": "timeout", "exit_code": -9})
    assert poll_once(ctx, deps)["terminal_committed"]
    assert ctx.last_state == "failed"
    assert next(data for name, data in events if name == "runner.exec.state_changed")["failure_type"] == "timeout"
from backend.services.monitor import TERMINAL_LOG_GRACE_SECONDS, MonitorContext, MonitorDeps, poll_once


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



def test_large_log_chunks_fit_sdk_and_preserve_utf8_offsets():
    """大段多字节日志分块后仍满足 SDK 载荷上限，且偏移连续可完整还原。"""
    import base64
    from backend.services.log_buffer import LogBuffer
    from src.plugin_sdk.validation import validate_payload_size

    original = ("训练日志🌍" * 6000).encode()
    for limit in (7, 65536):
        received = bytearray()

        def store(stream, offset, data):
            """校验偏移连续与载荷上限并累积收到的字节。"""
            assert offset == len(received)
            assert len(data) <= limit
            data.decode()
            assert not validate_payload_size(("a" * 36,), {
                "stream": stream, "offset": offset, "exec_handle_id": "b" * 36,
                "data_base64": base64.b64encode(data).decode(),
            })
            received.extend(data)
            return "key"

        buffer = LogBuffer("job", "stdout", store, flush_bytes_threshold=limit)
        buffer.append(original)
        buffer.close()
        assert received == original


def _failed_beyond_grace() -> int:
    """返回早于宽限窗口的失败起点（墙钟毫秒）。"""
    return int(time.time() * 1000) - TERMINAL_LOG_GRACE_SECONDS * 1000 - 1


def test_terminal_log_failure_keeps_execution_active_until_flush_recovers():
    """终态日志刷盘失败时任务保持运行态，存储恢复后才结算并清零失败起点。"""
    events, saved, data = [], [], []
    failing = [True]

    def flush():
        """按开关抛异常或返回空结果。"""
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
    assert context.terminal_log_failed_since_ms > 0
    failing[0] = False
    poll_once(context, dependencies)
    assert context.last_state == "completed"
    assert events[0][0] == "runner.exec.state_changed"
    assert events[0][1]["state"] == "completed"
    assert len(saved) == 1
    assert context.terminal_log_failed_since_ms == 0
    assert "logs_incomplete" not in events[0][1]


def test_terminal_log_failure_beyond_grace_settles_with_incomplete_logs():
    """日志存储持续不可用时不得让任务永久停在运行态：超宽限即结算并声明日志不完整。"""
    events, saved = [], []

    def flush():
        """模拟日志存储持续不可用。"""
        raise ConnectionError("persistent log storage outage")

    context = MonitorContext(job_id="job", handle_id="handle", node_uuid="node",
        process_id="123", started_at_ms=1000, last_state="running",
        terminal_log_failed_since_ms=_failed_beyond_grace())
    dependencies = MonitorDeps(
        venv_probe=lambda *_args: {"state": "failed", "exit_code": 2},
        venv_logs=lambda *_args: {"stdout": b"epoch done\n", "stderr": b"boom\n"},
        publish_event=lambda name, payload: events.append((name, payload)),
        flush_stdout=lambda _data: None, flush_stderr=lambda _data: None,
        maybe_flush_buffers=lambda: [], flush_terminal_buffers=flush,
        save_state=lambda *args: saved.append(args))
    outcome = poll_once(context, dependencies)
    assert outcome["logs_incomplete"] is True and outcome["terminal_committed"] is True
    assert context.last_state == "failed" and len(saved) == 1
    assert events[0][1]["logs_incomplete"] is True
    assert events[0][1]["stdout_tail"] == "epoch done\n"
    assert events[0][1]["stderr_tail"] == "boom\n"


def test_terminal_log_fetch_failure_waits_within_grace_and_keeps_wait_start():
    """终态日志拉取失败时在宽限窗口内等待，恢复后正常结算且不带不完整标记。"""
    events, saved, failing = [], [], [True]

    def logs(*_args: object) -> dict:
        """按开关抛异常或返回已就绪的日志内容。"""
        if failing[0]:
            raise ConnectionError("node output unavailable")
        return {"stdout": b"epoch done\n", "stderr": b""}

    context = MonitorContext(job_id="job", handle_id="handle", node_uuid="node",
        process_id="123", started_at_ms=1000, last_state="running")
    dependencies = MonitorDeps(
        venv_probe=lambda *_args: {"state": "completed", "exit_code": 0},
        venv_logs=logs,
        publish_event=lambda name, payload: events.append((name, payload)),
        flush_stdout=lambda _data: None, flush_stderr=lambda _data: None,
        maybe_flush_buffers=lambda: [], flush_terminal_buffers=lambda: [],
        save_state=lambda *args: saved.append(args))
    outcome = poll_once(context, dependencies)
    assert outcome["terminal_committed"] is False and not events and not saved
    assert context.terminal_log_failed_since_ms > 0
    failing[0] = False
    outcome = poll_once(context, dependencies)
    assert outcome["terminal_committed"] is True and "logs_incomplete" not in outcome
    assert context.terminal_log_failed_since_ms == 0 and len(events) == 1


def test_running_log_failure_does_not_start_terminal_wait():
    """运行态的日志缓冲刷盘失败不触发终态等待，仅正常上报 running 状态。"""
    events = []

    def flush():
        """模拟瞬时日志存储故障。"""
        raise ConnectionError("transient log storage outage")

    context = MonitorContext(job_id="job", handle_id="handle", node_uuid="node",
        process_id="123", started_at_ms=1000, last_state="preparing")
    dependencies = MonitorDeps(
        venv_probe=lambda *_args: {"state": "running", "exit_code": None},
        venv_logs=lambda *_args: {"stdout": b"epoch 1\n", "stderr": b""},
        publish_event=lambda name, payload: events.append((name, payload)),
        flush_stdout=lambda _data: None, flush_stderr=lambda _data: None,
        maybe_flush_buffers=flush, flush_terminal_buffers=lambda: [],
        save_state=lambda *_args: None)
    outcome = poll_once(context, dependencies)
    assert context.last_state == "running" and context.terminal_log_failed_since_ms == 0
    assert "logs_incomplete" not in outcome and events[0][1]["state"] == "running"


def test_monitor_reports_overwritten_output_and_flushes_remaining_tail(in_memory_cache, monkeypatch):
    """节点输出被环形缓冲覆盖时只刷出剩余尾部，并声明日志不完整。"""
    import base64
    from backend import event_handlers
    from backend.services import state_cache

    fixtures = _load_fixture_loader().load_test_module('test_event_handlers')
    chunks = []

    class Plugin(fixtures._StubPlugin):
        """额外记录日志分块内容的监控桩插件。"""

        def call_plugin_api(self, target, name, *args, **kwargs):
            """额外记录解码后的日志分块内容，其余调用沿用父类行为。"""
            if name == 'training.logs.store_chunk':
                chunks.append(base64.b64decode(kwargs['data_base64']))
            return super().call_plugin_api(target, name, *args, **kwargs)

    monkeypatch.setattr(state_cache, 'OUTPUT_MAX_BYTES', 5)
    plugin = Plugin()
    plugin.host_dispatch_node_action = lambda *_args: {'request_id': 'probe'}
    plugin.host_get_node_operation_result = lambda *_args: {
        'status': 'completed', 'result': {'state': 'completed', 'exit_code': 0, 'pid': 123}}
    handle = 'rolled-log'
    event_handlers._persist_secret_redactions(plugin, handle, ())
    state_cache.save_exec_state(handle, {'handle_id': handle, 'job_id': 'job-1', 'node_uuid': 'node-1',
        'process_id': '123', 'actor_context': {'user_id': 99}, 'started_at_ms': 1000, 'last_known_state': 'running'})
    state_cache.append_node_output(handle, 'stdout', b'overwritten-final')
    state_cache.add_active_exec(handle)
    assert event_handlers.monitor_tick_handler(plugin, {})['terminated'] == 1
    assert chunks == [b'final']
    terminal, = [data for name, data in plugin.published if name == 'runner.exec.state_changed']
    assert terminal.get('logs_incomplete') is True, terminal


def test_terminal_event_uses_previous_redacted_output_without_duplicate_chunks(in_memory_cache):
    """终态归因复用已落盘的脱敏输出，不再重复推送日志分块。"""
    from backend import event_handlers
    from backend.services import state_cache

    fixtures = _load_fixture_loader().load_test_module("test_event_handlers")
    plugin = fixtures._StubPlugin()
    plugin.host_dispatch_node_action = lambda *_args: {"request_id": "probe"}
    plugin.host_get_node_operation_result = lambda *_args: {
        "status": "completed", "result": {"state": "failed", "exit_code": 1, "pid": 123}}
    handle = "flushed-log"
    event_handlers._persist_secret_redactions(plugin, handle, ("secret-value",))
    state_cache.save_exec_state(handle, {"handle_id": handle, "job_id": "job-1", "node_uuid": "node-1",
        "process_id": "123", "actor_context": {"user_id": 99}, "started_at_ms": 1000, "last_known_state": "running"})
    message = b"TypeError: secret-value"
    state_cache.append_node_output(handle, "stderr", message)
    state_cache.save_log_offset(handle, "stderr", len(message))
    state_cache.add_active_exec(handle)
    assert event_handlers.monitor_tick_handler(plugin, {})["terminated"] == 1
    terminal, = [data for name, data in plugin.published if name == "runner.exec.state_changed"]
    assert "TypeError" in terminal["failure_reason"] and "secret-value" not in repr(terminal)
    assert not any(name == "runner.exec.log_chunk" for name, _ in plugin.published)


def test_monitor_tick_carries_terminal_log_wait_start_across_ticks(in_memory_cache):
    """终态日志落盘失败时等待起点写入执行状态，超过宽限后沿用该起点放行结算。"""
    from backend import event_handlers
    from backend.services import state_cache
    fixtures = _load_fixture_loader().load_test_module('test_event_handlers')

    class Plugin(fixtures._StubPlugin):
        """让日志分块写入始终失败的监控桩插件。"""

        def call_plugin_api(self, target, name, *args, **kwargs):
            """日志分块写入一律抛连接错误，其余调用沿用父类行为。"""
            if name == 'training.logs.store_chunk':
                raise ConnectionError('log storage outage')
            return super().call_plugin_api(target, name, *args, **kwargs)

    plugin = Plugin()
    plugin.host_dispatch_node_action = lambda *_args: {'request_id': 'probe'}
    plugin.host_get_node_operation_result = lambda *_args: {
        'status': 'completed', 'result': {'state': 'completed', 'exit_code': 0, 'pid': 123}}
    handle = 'terminal-log-wait-execution'
    event_handlers._persist_secret_redactions(plugin, handle, ())
    state_cache.save_exec_state(handle, {'handle_id': handle, 'job_id': 'job-1', 'node_uuid': 'node-1',
        'process_id': '123', 'actor_context': {'user_id': 99}, 'started_at_ms': 1000, 'last_known_state': 'running'})
    state_cache.append_node_output(handle, 'stdout', b'training finished\n')
    state_cache.add_active_exec(handle)

    assert event_handlers.monitor_tick_handler(plugin, {})['terminated'] == 0
    since = state_cache.load_exec_state(handle)['terminal_log_failed_since_ms']
    assert since > 0 and handle in state_cache.list_active_execs() and not plugin.published

    state_cache.update_exec_state(
        handle, terminal_log_failed_since_ms=since - TERMINAL_LOG_GRACE_SECONDS * 1000 - 1)
    assert event_handlers.monitor_tick_handler(plugin, {})['terminated'] == 1
    assert plugin.published[0][0] == 'runner.exec.state_changed'
    assert plugin.published[0][1]['logs_incomplete'] is True
    assert handle not in state_cache.list_active_execs()


def test_terminal_event_failure_is_retried_before_state_cache_advances():
    """终态事件发布失败时先重试，状态缓存不得提前推进到终态。"""
    events, saved = [], []
    failing = [True]

    def publish(name, payload):
        """按开关抛异常或记录事件。"""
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
    """下游消费部分提交失败时终态保留在活跃索引中重试，成功后才入队清理。"""
    from backend import event_handlers
    from backend.services import state_cache
    from src.apps.plugin.core.event_bus import EventBus
    fixtures = _load_fixture_loader().load_test_module('test_event_handlers')
    monkeypatch.setattr(EventBus, '_instance', None)
    bus = EventBus()
    core_terminal, consumed = [False], []

    class Plugin(fixtures._StubPlugin):
        """把事件发布接到真实事件总线的监控桩插件。"""

        def call_plugin_api(self, target, name, *args, **kwargs):
            """结算消费后活跃列表返回空，用于确认终态已持久化。"""
            if name == 'training.runner.execution.list_active' and core_terminal[0]:
                return {'items': [], 'total': 0, 'next_page': None}
            return super().call_plugin_api(target, name, *args, **kwargs)
        def publish_event(self, name, data):
            """经事件总线同步发布事件。"""
            return bus.publish_sync(name, dict(data), source_plugin=self.plugin_id)
        def publish_event_strict(self, name, data):
            """经事件总线同步发布事件（严格模式）。"""
            return bus.publish_sync_strict(name, dict(data), source_plugin=self.plugin_id)

    def consume(event):
        """首次消费抛异常模拟结算失败，之后记录状态。"""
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


def test_short_failed_job_waits_empty_log_grace_and_captures_late_push_output(in_memory_cache):
    """E141/U-32：短任务终态首 tick 尚未收到节点 PUSH 输出时，宽限内延迟提交与清理，捕获迟到 stderr 并落入 failure_reason。"""
    from backend import event_handlers
    from backend.services import state_cache

    fixtures = _load_fixture_loader().load_test_module("test_event_handlers")
    chunks = []

    class Plugin(fixtures._StubPlugin):
        """记录日志分块内容的监控桩插件。"""

        def call_plugin_api(self, target, name, *args, **kwargs):
            """额外记录日志分块的流名与解码内容，其余调用沿用父类行为。"""
            if name == "training.logs.store_chunk":
                chunks.append((kwargs["stream"], base64.b64decode(kwargs["data_base64"])))
            return super().call_plugin_api(target, name, *args, **kwargs)

    import base64
    plugin = Plugin()
    plugin.host_dispatch_node_action = lambda *_args: {"request_id": "probe"}
    plugin.host_get_node_operation_result = lambda *_args: {
        "status": "completed", "result": {"state": "failed", "exit_code": 1, "pid": 456}}
    handle = "short-failed-late-push"
    event_handlers._persist_secret_redactions(plugin, handle, ())
    state_cache.save_exec_state(handle, {
        "handle_id": handle, "job_id": "job-e141", "node_uuid": "node-1",
        "process_id": "456", "actor_context": {"user_id": 99},
        "started_at_ms": int(time.time() * 1000) - 2000, "last_known_state": "running",
    })
    state_cache.add_active_exec(handle)

    # Tick 1: 进程已退出但节点 PUSH 尚未抵达 -> 延迟提交、不入队清理
    assert event_handlers.monitor_tick_handler(plugin, {})["terminated"] == 0
    assert not plugin.published
    assert not plugin.enqueued_tasks
    assert handle in state_cache.list_active_execs()
    assert state_cache.load_exec_state(handle)["terminal_empty_log_since_ms"] > 0

    # 迟到的节点 stderr PUSH 抵达
    state_cache.append_node_output(handle, "stderr", b"TypeError: bad urlopen arg\n")

    # Tick 2: 立即刷出日志 chunk，提交终态且 failure_reason 带真实 stderr，然后才入队清理
    assert event_handlers.monitor_tick_handler(plugin, {})["terminated"] == 1
    assert ("stderr", b"TypeError: bad urlopen arg\n") in chunks
    terminal, = [data for name, data in plugin.published if name == "runner.exec.state_changed"]
    assert terminal["state"] == "failed"
    assert terminal["failure_type"] == "process_exit"
    assert "TypeError: bad urlopen arg" in terminal["failure_reason"]
    assert len(plugin.enqueued_tasks) == 1
    assert handle not in state_cache.list_active_execs()


def test_silent_short_job_settles_after_empty_log_grace_expires(in_memory_cache):
    """真正零输出的短任务在短宽限到期后正常结算，且不误报 logs_incomplete。"""
    from backend import event_handlers
    from backend.services import state_cache
    from backend.services.monitor import TERMINAL_EMPTY_LOG_GRACE_SECONDS

    fixtures = _load_fixture_loader().load_test_module("test_event_handlers")
    plugin = fixtures._StubPlugin()
    plugin.host_dispatch_node_action = lambda *_args: {"request_id": "probe"}
    plugin.host_get_node_operation_result = lambda *_args: {
        "status": "completed", "result": {"state": "completed", "exit_code": 0, "pid": 789}}
    handle = "short-silent-completed"
    event_handlers._persist_secret_redactions(plugin, handle, ())
    state_cache.save_exec_state(handle, {
        "handle_id": handle, "job_id": "job-silent", "node_uuid": "node-1",
        "process_id": "789", "actor_context": {"user_id": 99},
        "started_at_ms": int(time.time() * 1000) - 1000, "last_known_state": "running",
    })
    state_cache.add_active_exec(handle)

    assert event_handlers.monitor_tick_handler(plugin, {})["terminated"] == 0
    since = state_cache.load_exec_state(handle)["terminal_empty_log_since_ms"]
    assert since > 0
    state_cache.update_exec_state(
        handle,
        terminal_empty_log_since_ms=since - TERMINAL_EMPTY_LOG_GRACE_SECONDS * 1000 - 1,
    )
    assert event_handlers.monitor_tick_handler(plugin, {})["terminated"] == 1
    terminal, = [data for name, data in plugin.published if name == "runner.exec.state_changed"]
    assert terminal["state"] == "completed"
    assert not terminal.get("logs_incomplete")
