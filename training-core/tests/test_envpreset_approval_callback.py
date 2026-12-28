"""环境预设删除的执行器重放闭环与 IDOR 回归。"""
from __future__ import annotations

import uuid

import pytest

import training_core_test_factories as F


@pytest.fixture(autouse=True)
def declared_data_gateway(monkeypatch):
    """绑定已声明的 worker 插件数据网关。

    Args:
        monkeypatch: pytest 的补丁夹具，用于在测试结束后自动还原改动。

    Returns:
        None: 不返回夹具产物，仅在测试期间完成绑定。
    """
    F.bind_declared_worker_plugin(monkeypatch)


def _request(*, operation: str, subject_id, requester_id: int, project_id, preset_id, version_id=None):
    """构造审批通过后待重放的删除请求体。

    Args:
        operation: 业务操作标识。
        subject_id: 审批主体标识。
        requester_id: 发起人用户标识。
        project_id: 所属项目标识。
        preset_id: 环境预设标识。
        version_id: 环境预设版本标识，缺省表示不带版本上下文。

    Returns:
        dict: 含审批号、主体、发起人与待处理上下文的请求字典。
    """
    context = {
        "project_id": str(project_id),
        "preset_id": str(preset_id),
        "actor_is_superuser": False,
    }
    if version_id is not None:
        context["version_id"] = str(version_id)
    return {
        "approval_id": str(uuid.uuid4()),
        "subject_type": operation,
        "subject_id": str(subject_id),
        "requester_id": requester_id,
        "decision": "approved",
        "pending_context": context,
    }


def _wire_approved(monkeypatch) -> None:
    """把审批门控的裁决查询固定为「已通过」。

    Args:
        monkeypatch: pytest 的补丁夹具，用于在测试结束后自动还原改动。

    Returns:
        None: 只打桩，不返回结果。
    """
    from backend.services import approval_gate

    monkeypatch.setattr(
        approval_gate,
        "get_decision",
        lambda approval_id: approval_gate.DecisionResult(
            status=approval_gate.STATUS_APPROVED,
            approval_id=str(approval_id),
        ),
    )


@pytest.mark.django_db(transaction=True)
def test_approved_preset_delete_replay_physically_deletes_and_is_idempotent(monkeypatch):
    """审批通过的重放会物理删除预设与版本，重复重放幂等且事件只发一次。"""
    project = F.make_project(owner_user_id=1001)
    version = F.make_env_preset_version(project_id=project.id, created_by_id=1001)
    request = _request(
        operation="training.delete.envpreset",
        subject_id=version.preset_id,
        requester_id=1001,
        project_id=project.id,
        preset_id=version.preset_id,
    )
    _wire_approved(monkeypatch)

    from backend.services.approval_callback import replay_approved_envpreset_delete

    first = replay_approved_envpreset_delete(request)
    second = replay_approved_envpreset_delete(request)

    EnvPreset = F.get_model("EnvPreset")
    EnvPresetVersion = F.get_model("EnvPresetVersion")
    JobOutboxEvent = F.get_model("JobOutboxEvent")
    assert first["success"] is True
    assert second["success"] is True
    assert second["state"] == "already_deleted"
    assert not EnvPreset.objects.filter(id=version.preset_id).exists()
    assert not EnvPresetVersion.objects.filter(id=version.id).exists()
    events = JobOutboxEvent.objects.filter(
        aggregate_id=version.preset_id,
        event_type="training.envpreset.deleted",
    )
    assert events.count() == 1


@pytest.mark.django_db(transaction=True)
def test_approved_version_delete_replay_rejects_non_member_and_accepts_matching_owner(monkeypatch):
    """版本删除重放拒绝非归属发起人，改为归属人后正常删除。"""
    project = F.make_project(owner_user_id=1002)
    version = F.make_env_preset_version(project_id=project.id, created_by_id=1002)
    request = _request(
        operation="training.delete.envpreset_version",
        subject_id=version.id,
        requester_id=1003,
        project_id=project.id,
        preset_id=version.preset_id,
        version_id=version.id,
    )
    _wire_approved(monkeypatch)

    from backend.exceptions import IDORError
    from backend.services.approval_callback import replay_approved_envpreset_delete

    with pytest.raises(IDORError):
        replay_approved_envpreset_delete(request)
    EnvPresetVersion = F.get_model("EnvPresetVersion")
    assert EnvPresetVersion.objects.filter(id=version.id).exists()

    request["requester_id"] = 1002
    accepted = replay_approved_envpreset_delete(request)
    assert accepted["success"] is True
    assert not EnvPresetVersion.objects.filter(id=version.id).exists()


def test_approval_context_rejects_unknown_fields_and_mismatched_subject():
    """审批上下文解析拒绝未知字段，防止夹带越权参数。"""
    from backend.services.approval_callback import _parse_request

    request = {
        "approval_id": str(uuid.uuid4()),
        "subject_type": "training.delete.envpreset",
        "subject_id": str(uuid.uuid4()),
        "requester_id": 1001,
        "decision": "approved",
        "pending_context": {
            "project_id": str(uuid.uuid4()),
            "preset_id": str(uuid.uuid4()),
            "unexpected": "reject",
        },
    }
    with pytest.raises(ValueError, match="未知字段"):
        _parse_request(request)
