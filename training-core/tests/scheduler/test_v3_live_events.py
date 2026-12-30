"""V3 实时事件适配器的入站校验与结果形态回归。"""
from __future__ import annotations
from src.tests.plugin_modules import plugin_paths_for

import pytest

from src.plugin_sdk.events import PluginEvent
from src.plugin_sdk.runtime import bind_context

from test_v3_inventory_repository_hardening import inventory_host
from test_v3_submission_bridge import _host as submission_host


pytestmark = pytest.mark.unit


def test_v3_live_submission_adapter_projects_full_authoritative_event(monkeypatch) -> None:
    """完整提交事件被投影入队，重复投递只回放不新建。"""
    from backend.scheduler.services.live_events_v3 import handle_training_job_submitted

    payload = {
        "job_id": "job-live",
        "project_id": "project-a",
        "experiment_id": "",
        "name_source": "auto",
        "submitted_by_user_id": 7,
        "submitted_via": "api",
        "source_workspace_id": "",
        "parent_job_id": "",
        "derived_from_job_id": "",
        "clone_source_job_id": "",
        "retry_attempt": 0,
        "lineage_kind": "original",
        "auto_retry_enabled": False,
        "auto_retry_max_attempts": 0,
        "auto_retry_backoff_seconds": 0,
        "auto_retry_failure_types": ["infrastructure"],
        "resume_checkpoint_id": "",
        "estimated_gpu_hours": "1",
        "reserved_gpu_hours": "1",
        "gpu_request": {"count": 1},
        "secret_refs": [],
        "secret_bindings": [],
        "service_endpoints": [],
        "priority": 10,
        "state": "queued",
    }
    from backend.scheduler.services import scheduler_wakeup
    calls = []
    monkeypatch.setattr(scheduler_wakeup, "wake_execution_cycle", lambda: calls.append("wake"))
    with bind_context(submission_host().context()):
        created = handle_training_job_submitted(
            PluginEvent(name="training.job.submitted", data=payload),
        )
        replayed = handle_training_job_submitted(payload)

    assert created["created"] is True
    assert replayed == {**created, "created": False}
    assert calls == ["wake"]


def test_v3_live_submission_adapter_rejects_unknown_field_before_data_access() -> None:
    """含未知字段的提交载荷在触达数据层之前就被拒绝。"""
    from backend.scheduler.services.live_events_v3 import handle_training_job_submitted

    host = submission_host()
    host.gateway.calls.clear()
    with bind_context(host.context()), pytest.raises(ValueError, match="未知字段"):
        handle_training_job_submitted({
            "job_id": "job-live",
            "priority": 1,
            "state": "queued",
            "unexpected": True,
        })
    assert not [name for name, _args, _kwargs in host.gateway.calls if name.startswith("data:")]


def test_v3_live_inventory_adapters_return_primitive_results() -> None:
    """清单更新与节点离线适配器返回可直接序列化的基础类型结果。"""
    from backend.scheduler.services.live_events_v3 import (
        handle_node_accelerator_inventory_updated,
        handle_node_offline_event,
    )

    with bind_context(inventory_host().context()):
        updated = handle_node_accelerator_inventory_updated({
            "node_uuid": "node-a",
            "accelerators": [{
                "gpu_uuid": "gpu-0",
                "name": "H100",
                "memory_total_mib": 80,
                "mig_mode": "disabled",
                "slices": [],
            }],
        })
        offline = handle_node_offline_event({"uuid": "node-a", "name": "Node A"})

    assert updated == {
        "node_uuid": "node-a",
        "device_count": 1,
        "created": 1,
        "updated": 0,
        "offlined": 0,
    }
    assert offline == {"node_uuid": "node-a", "name": "Node A", "offlined": 1}


def test_v3_live_submission_adapter_accepts_every_field_the_producer_sends() -> None:
    """training-core 的提交载荷必须整体被接受。

    生产方在 ``submission_v3`` 里构造 outbox 载荷，调度侧用白名单校验。
    白名单落后于生产方会让整条事件被判非法——任务永远不入队，而两侧
    各自的单测都通过。这里直接对照生产方源码里的字段集合。
    """
    import re
    from pathlib import Path

    from backend.scheduler.services.live_events_v3 import _SUBMISSION_FIELDS

    source = plugin_paths_for(__file__).root / 'backend' / 'services' / 'submission_v3.py'
    text = source.read_text(encoding='utf-8')
    block = re.search(
        r'outbox_payload: dict\[str, object\] = \{(?P<body>.*?)\n        \}',
        text,
        re.S,
    )
    assert block is not None, 'submission_v3 的 outbox_payload 构造块未找到'
    produced = set(re.findall(r'^\s+"([a-z_]+)":', block.group('body'), re.M))

    missing = sorted(produced - _SUBMISSION_FIELDS)
    assert not missing, f'调度侧白名单缺少生产方字段: {missing}'
