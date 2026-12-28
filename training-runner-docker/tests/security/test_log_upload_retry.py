"""日志响应丢失后的重试保持原分块内容。"""
import importlib.util
import sys
from pathlib import Path

import pytest
from importlib import import_module


def _load_fixture_loader():
    """按文件路径加载本插件自己的 ``_fixture_loader``。

    不能写 ``from _fixture_loader import load_test_module``：``tests/`` 目录在
    ``sys.path`` 上，两个 runner 插件都发布同名模块，裸名导入会命中先加载的
    另一个插件，导致用错前缀并复用对方的夹具模块。
    """
    path = Path(__file__).resolve().parents[1] / "runner_docker_fixture_loader.py"
    module_name = "training_runner_docker_fixture_loader"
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


def test_response_loss_does_not_merge_new_bytes_into_previous_offset():
    from backend.services.log_buffer import LogBuffer
    writes = []
    def upload(stream, offset, data):
        writes.append((offset, data))
        if len(writes) == 1:
            raise ConnectionError('response lost after storage commit')
        return 'object'
    buffer = LogBuffer('job', 'stdout', upload)
    buffer.append(b'first\n')
    with pytest.raises(ConnectionError):
        buffer.force_flush()
    buffer.append(b'next\n')
    buffer.force_flush()
    buffer.force_flush()
    assert writes == [(0, b'first\n'), (0, b'first\n'), (6, b'next\n')]
    assert buffer.offset == 11 and buffer.pending_bytes == 0


def test_secret_cleanup_failure_does_not_reverse_confirmed_resource_compensation(in_memory_cache, monkeypatch):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    fixtures = _load_fixture_loader().load_test_module('test_dispatch_v3')
    from backend import event_handlers
    from backend.services.dispatch_v3 import _compensate_unregistered_execution
    from src.plugin_sdk.workload import RunnerDispatchReceipt
    plugin = fixtures._DefaultExecutorPlugin()
    queued = []
    plugin.host_enqueue_task = lambda *args, **kwargs: queued.append((args, kwargs))
    handle = 'dispatch-' + fixtures.DISPATCH_ID
    event_handlers._persist_secret_redactions(plugin, handle, ('canary',))
    original = plugin.host_delete_secrets
    plugin.host_delete_secrets = lambda *_args: (_ for _ in ()).throw(ConnectionError('storage down'))
    receipt = RunnerDispatchReceipt(dispatch_id=fixtures.DISPATCH_ID, job_id='job-1', runner_kind=fixtures.RUNNER_KIND,
        runner_plugin_id=fixtures.PLUGIN_ID, exec_handle_id=handle, node_uuid='node-1', resource_id='123')
    payload = fixtures._payload()
    # Confirmed singleton executions cannot be destroyed on a registration failure.
    assert _compensate_unregistered_execution(plugin, payload, receipt) is False
    assert not plugin.dispatch_calls and not queued
    assert plugin.secret_contexts
    # A compensated, formally assigned gang member may remove the exact resource.
    payload["allocation"]["assignments"][0]["rendezvous"] = {
        "master_addr": "192.0.2.1", "master_port": 29500, "world_size": 2,
        "rank": 0, "node_rank": 0, "rdzv_secret": "fixture-only", "gang_id": "gang-1",
    }
    assert _compensate_unregistered_execution(plugin, payload, receipt) is True
    assert plugin.dispatch_calls == [("container", "remove")]
    assert queued[0][0][2] == {'exec_handle_id': handle, 'redactions_only': True}
    plugin.host_delete_secrets = original
    event_handlers.cleanup_task_handler(plugin, queued[0][0][2])
    assert not plugin.secret_contexts


def test_prelaunch_cleanup_failure_keeps_dispatch_retryable(in_memory_cache, monkeypatch):
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    fixtures = _load_fixture_loader().load_test_module('test_dispatch_v3')
    from backend import event_handlers
    from backend.hooks import dispatch_runner_v3
    from src.plugin_sdk.runner_dispatch import RunnerDispatchCompensatedError
    from src.plugin_sdk.runtime import bind_plugin
    plugin = fixtures._DefaultExecutorPlugin()
    queued = []
    plugin.host_enqueue_task = lambda *args, **kwargs: queued.append((args, kwargs))
    plugin.host_delete_secrets = lambda *_args: (_ for _ in ()).throw(ConnectionError('storage down'))
    monkeypatch.setattr(event_handlers, '_register_secret_redactions',
        lambda *_args: (_ for _ in ()).throw(RuntimeError('registration down')))
    with bind_plugin(plugin):
        for _attempt in range(2):
            with pytest.raises(RunnerDispatchCompensatedError):
                dispatch_runner_v3(fixtures._payload())
    assert len(queued) == 2
