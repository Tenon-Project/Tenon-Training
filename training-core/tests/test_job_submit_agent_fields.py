"""api_job_submit（Agent 提交入口）字段转发回归。

E70：JobSpec 构造此前漏传 ``name``，Agent 指定的任务名永远到不了任务，
job 恒为 auto 命名。此处锁定 name（以及 priority / idempotency_key）正确
转发到 JobSpec。
"""
from __future__ import annotations

import uuid
from types import SimpleNamespace

import pytest

import training_core_test_factories as F
from backend.services import job_query


def _profile(user_id: int):
    """构造指定用户的当前身份档案。

    Args:
        user_id: 用户标识。

    Returns:
        CurrentUserProfile: 非超管的当前用户档案。
    """
    from src.plugin_sdk.system.users import CurrentUserProfile

    return CurrentUserProfile(
        user_id=user_id, username="owner", real_name="", email="",
        avatar="", role_id=None, is_superuser=False,
    )


@pytest.fixture
def captured_spec(monkeypatch):
    """mock SubmissionService.submit：捕获 JobSpec 并返回最小结果。"""
    import backend

    spec_holder: dict = {}

    def _fake_submit(_actor, spec):
        """替换提交入口：记录 JobSpec 并返回最小提交结果。

        Args:
            _actor: 未被使用的操作者上下文。
            spec: 待捕获的任务规格对象。

        Returns:
            SimpleNamespace: 含 job_id、state 与 GPU 小时占位值的结果。
        """
        spec_holder["spec"] = spec
        return SimpleNamespace(
            job_id="job-x", state="queued",
            reserved_gpu_hours="0.0", estimated_gpu_hours="0.0",
        )

    monkeypatch.setattr(backend, "_get_plugin", lambda: SimpleNamespace(
        ctx=SimpleNamespace(users=SimpleNamespace(
            get_current_profile=lambda *, identity_only=False: _profile(7001)))))
    monkeypatch.setattr(job_query.SubmissionService, "submit", _fake_submit)
    return spec_holder


def test_agent_submit_forwards_name_to_job_spec(
    monkeypatch: pytest.MonkeyPatch, captured_spec,
) -> None:
    """Agent 指定任务名必须落入 JobSpec.name（非 auto 命名）。"""
    with F.sdk_call_context(
        caller_plugin_id="agent-core",
        callable_name="training.job.submit",
        actor_user_id=7001,
    ):
        job_query.api_job_submit(
            {"user_id": 7001},
            project_id=str(uuid.uuid4()),
            experiment_id=str(uuid.uuid4()),
            name="a512-agent-pending6",
            config={"entrypoint": "longrun/longrun.py"},
            priority=1000,
        )
    spec = captured_spec["spec"]
    assert spec.name == "a512-agent-pending6"


def test_agent_submit_name_is_stripped_and_truncated(
    monkeypatch: pytest.MonkeyPatch, captured_spec,
) -> None:
    """任务名去除首尾空白并截断到 200 字符上限。"""
    with F.sdk_call_context(
        caller_plugin_id="agent-core",
        callable_name="training.job.submit",
        actor_user_id=7001,
    ):
        long_name = "x" * 300
        job_query.api_job_submit(
            {"user_id": 7001},
            project_id=str(uuid.uuid4()),
            experiment_id=str(uuid.uuid4()),
            name=f"  {long_name}  ",
            config={"entrypoint": "train.py"},
        )
    spec = captured_spec["spec"]
    assert spec.name == long_name[:200]
    assert len(spec.name) == 200


def test_agent_submit_empty_name_yields_auto(
    monkeypatch: pytest.MonkeyPatch, captured_spec,
) -> None:
    """空 name 应落空串（由下游按占位名 + auto 处理）。"""
    with F.sdk_call_context(
        caller_plugin_id="agent-core",
        callable_name="training.job.submit",
        actor_user_id=7001,
    ):
        job_query.api_job_submit(
            {"user_id": 7001},
            project_id=str(uuid.uuid4()),
            experiment_id=str(uuid.uuid4()),
            name="",
            config={"entrypoint": "train.py"},
        )
    assert captured_spec["spec"].name == ""


def test_agent_submit_forwards_priority_and_idempotency_key(
    monkeypatch: pytest.MonkeyPatch, captured_spec,
) -> None:
    """优先级与幂等键从 config 正确转发到 JobSpec。"""
    with F.sdk_call_context(
        caller_plugin_id="agent-core",
        callable_name="training.job.submit",
        actor_user_id=7001,
    ):
        job_query.api_job_submit(
            {"user_id": 7001},
            project_id=str(uuid.uuid4()),
            experiment_id=str(uuid.uuid4()),
            name="a512-agent-pending6",
            config={"entrypoint": "train.py", "idempotency_key": "agent-sub:7001:abc"},
            priority=-1000,
        )
    spec = captured_spec["spec"]
    assert spec.priority == -1000
    assert spec.idempotency_key == "agent-sub:7001:abc"


def test_agent_cpu_legacy_zero_count_preserves_bounded_runtime(captured_spec):
    with F.sdk_call_context(
        caller_plugin_id="agent-core", callable_name="training.job.submit", actor_user_id=7001,
    ):
        job_query.api_job_submit(
            {"user_id": 7001}, project_id=str(uuid.uuid4()), experiment_id=str(uuid.uuid4()),
            name="cpu", config={"gpu_count": 0, "max_runtime_seconds": 0, "entrypoint": "train.py"},
        )
    spec = captured_spec["spec"]
    assert spec.gpu_request == {"count": 1, "kind": "cpu", "vendor": "cpu", "min_memory_gb": 0}
    assert spec.max_runtime_seconds == 3600
