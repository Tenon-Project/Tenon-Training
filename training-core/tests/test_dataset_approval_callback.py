"""数据集删除的执行器重放闭环、幂等与 IDOR 回归。"""
from __future__ import annotations

import uuid

import pytest

import training_core_test_factories as F


@pytest.fixture(autouse=True)
def declared_data_gateway(monkeypatch):
    """绑定已声明的 worker 插件数据网关。"""
    F.bind_declared_worker_plugin(monkeypatch)


def _request(*, operation: str, subject_id, requester_id: int, project_id, dataset_id, version_id=None):
    """构造已通过审批的数据集删除重放请求（含 pending_context 快照）。"""
    context = {
        "project_id": str(project_id),
        "dataset_id": str(dataset_id),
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
    """把审批决策查询桩为「已批准」。"""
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
def test_approved_dataset_delete_replay_physically_deletes_and_is_idempotent(monkeypatch):
    """验证已批准的数据集删除重放物理删除且幂等：第二次返回 already_deleted，Outbox 仅一条。"""
    project = F.make_project(owner_user_id=2001)
    version = F.make_dataset_version(project_id=project.id, created_by_id=2001)
    request = _request(
        operation="training.delete.dataset",
        subject_id=version.dataset_id,
        requester_id=2001,
        project_id=project.id,
        dataset_id=version.dataset_id,
    )
    _wire_approved(monkeypatch)

    from backend.services.approval_callback import replay_approved_dataset_delete

    first = replay_approved_dataset_delete(request)
    second = replay_approved_dataset_delete(request)

    Dataset = F.get_model("Dataset")
    DatasetVersion = F.get_model("DatasetVersion")
    JobOutboxEvent = F.get_model("JobOutboxEvent")
    assert first["success"] is True
    assert second["success"] is True
    assert second["state"] == "already_deleted"
    assert not Dataset.objects.filter(id=version.dataset_id).exists()
    assert not DatasetVersion.objects.filter(id=version.id).exists()
    events = JobOutboxEvent.objects.filter(
        aggregate_id=version.dataset_id,
        event_type="training.dataset.deleted",
    )
    assert events.count() == 1


@pytest.mark.django_db(transaction=True)
def test_approved_dataset_version_replay_rejects_non_member_and_accepts_matching_owner(monkeypatch):
    """验证版本删除重放拒绝非成员请求者，改为匹配的属主后成功删除。"""
    project = F.make_project(owner_user_id=2002)
    version = F.make_dataset_version(project_id=project.id, created_by_id=2002)
    request = _request(
        operation="training.delete.dataset_version",
        subject_id=version.id,
        requester_id=2003,
        project_id=project.id,
        dataset_id=version.dataset_id,
        version_id=version.id,
    )
    _wire_approved(monkeypatch)

    from backend.exceptions import IDORError
    from backend.services.approval_callback import replay_approved_dataset_delete

    with pytest.raises(IDORError):
        replay_approved_dataset_delete(request)
    DatasetVersion = F.get_model("DatasetVersion")
    assert DatasetVersion.objects.filter(id=version.id).exists()

    request["requester_id"] = 2002
    accepted = replay_approved_dataset_delete(request)
    assert accepted["success"] is True
    assert not DatasetVersion.objects.filter(id=version.id).exists()


def test_dataset_approval_context_rejects_unknown_fields_and_mismatched_subject():
    """验证审批上下文解析拒绝未知字段与 subject_id 不匹配数据集的请求。"""
    from backend.services.approval_callback import _parse_dataset_request

    dataset_id = str(uuid.uuid4())
    request = {
        "approval_id": str(uuid.uuid4()),
        "subject_type": "training.delete.dataset",
        "subject_id": dataset_id,
        "requester_id": 2001,
        "decision": "approved",
        "pending_context": {
            "project_id": str(uuid.uuid4()),
            "dataset_id": dataset_id,
            "unexpected": "reject",
        },
    }
    with pytest.raises(ValueError, match="未知字段"):
        _parse_dataset_request(request)

    request["pending_context"].pop("unexpected")
    request["subject_id"] = str(uuid.uuid4())
    with pytest.raises(ValueError, match="数据集审批对象"):
        _parse_dataset_request(request)
