from unittest.mock import MagicMock
from uuid import uuid4

import pytest


def test_collect_requires_matching_execution(monkeypatch):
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
