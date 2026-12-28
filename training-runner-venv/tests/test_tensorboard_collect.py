"""TensorBoard 日志采集 Hook 的越权与参数校验测试。

验证调用方插件身份、作业与节点归属、执行句柄一致性以及文件路径合法性
四道校验缺一不可，全部通过后才向节点派发采集动作。
"""

from unittest.mock import MagicMock
from uuid import uuid4

import pytest


def test_collect_requires_matching_execution(monkeypatch):
    """验证采集 Hook 在身份、归属、句柄与路径任一校验失败时均被拒绝。"""
    from backend import hooks
    from backend.services import state_cache

    plugin = MagicMock()
    monkeypatch.setattr(hooks, "_plugin", lambda: plugin)
    monkeypatch.setattr(hooks, "get_caller_plugin_id", lambda: "other")
    job, node = str(uuid4()), uuid4().hex
    payload = {"job_id": job, "node_uuid": node, "handle": "exec", "files": []}
    with pytest.raises(PermissionError):
        hooks.collect_tensorboard(payload)
    monkeypatch.setattr(hooks, "get_caller_plugin_id", lambda: "training-core")
    state = {"job_id": job, "node_uuid": node, "actor_context": {"user_id": 7}}
    monkeypatch.setattr(state_cache, "load_exec_state", lambda handle: state if handle == "exec" else None)
    for key in ("job_id", "node_uuid", "handle"):
        with pytest.raises(PermissionError):
            hooks.collect_tensorboard({**payload, key: "other"})
    with pytest.raises(ValueError):
        hooks.collect_tensorboard({**payload, "files": [{"path": "../events.out.tfevents.x"}]})
    dispatch = plugin.host_dispatch_node_action
    dispatch.assert_not_called()
    dispatch.return_value = {"status": "completed", "result": {"result": {"receipts": []}}}
    assert hooks.collect_tensorboard(payload) == {"files": []}
    assert dispatch.call_args.args[-1]["directory"] == "workspace/tb-logs"
