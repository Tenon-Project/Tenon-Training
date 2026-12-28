"""日志响应丢失后的重试保持原分块内容。"""
import importlib.util
from pathlib import Path

import pytest


def _load_fixture_loader():
    """按文件路径加载本插件自己的 ``_fixture_loader``。

    不能写 ``from _fixture_loader import load_test_module``：``tests/`` 目录在
    ``sys.path`` 上，两个 runner 插件都发布同名模块，裸名导入会命中先加载的
    另一个插件，导致用错前缀并复用对方的夹具模块。
    """
    path = Path(__file__).resolve().parents[1] / "runner_venv_fixture_loader.py"
    module_name = "training_runner_venv_fixture_loader"
    cached = __import__("sys").modules.get(module_name)
    if cached is not None:
        return cached
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load fixture loader: {path}")
    module = importlib.util.module_from_spec(spec)
    __import__("sys").modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def test_response_loss_does_not_merge_new_bytes_into_previous_offset():
    """上传响应丢失后重试保持原偏移与原分块内容，新字节按新偏移追加。"""
    from backend.services.log_buffer import LogBuffer
    writes = []
    def upload(stream, offset, data):
        """首次上传抛连接异常模拟响应丢失。"""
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
    """密钥清理失败不改写已确认的资源补偿结论，改由后台任务重试清理。"""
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
    assert _compensate_unregistered_execution(plugin, fixtures._payload(), receipt) is True
    assert queued[0][0][2] == {'exec_handle_id': handle, 'redactions_only': True}
    plugin.host_delete_secrets = original
    event_handlers.cleanup_task_handler(plugin, queued[0][0][2])
    assert not plugin.secret_contexts


def test_prelaunch_cleanup_failure_keeps_dispatch_retryable(in_memory_cache, monkeypatch):
    """启动前补偿清理失败时派发仍可重试，每次都留下清理任务。"""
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
