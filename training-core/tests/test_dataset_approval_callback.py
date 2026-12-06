"""数据集删除审批回调的闭环、幂等与 IDOR 回归。"""
from __future__ import annotations

import uuid

import pytest

import training_core_test_factories as F


@pytest.fixture(autouse=True)
def declared_data_gateway(monkeypatch):
    F.bind_declared_worker_plugin(monkeypatch)


def _request(*, operation: str, subject_id, requester_id: int, project_id, dataset_id, version_id=None):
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


def _wire_approved_callback(monkeypatch, requests, mark_results=(True,)):
    import src.plugin_sdk.services.approval as approval_service

    resumed: list[str] = []

    def mark_resumed(approval_id):
        index = len(resumed)
        resumed.append(str(approval_id))
        return mark_results[min(index, len(mark_results) - 1)]

    monkeypatch.setattr(
        approval_service,
        "list_approved_unresumed",
        lambda **kwargs: requests,
    )
    monkeypatch.setattr(
        approval_service,
        "get_decision",
        lambda approval_id: {"approval_id": approval_id, "decision": "approved", "status": "approved"},
    )
    monkeypatch.setattr(approval_service, "mark_resumed", mark_resumed)
    return resumed


@pytest.mark.django_db(transaction=True)
def test_approved_dataset_delete_callback_physically_deletes_and_recovers_after_mark_failure(monkeypatch):
    project = F.make_project(owner_user_id=2001)
    version = F.make_dataset_version(project_id=project.id, created_by_id=2001)
    request = _request(
        operation="training.delete.dataset",
        subject_id=version.dataset_id,
        requester_id=2001,
        project_id=project.id,
        dataset_id=version.dataset_id,
    )
    resumed = _wire_approved_callback(monkeypatch, [request], mark_results=(False, True))

    from backend.services.approval_callback import approval_callback_handler

    first = approval_callback_handler({"limit": 50})
    second = approval_callback_handler({"limit": 50})

    Dataset = F.get_model("Dataset")
    DatasetVersion = F.get_model("DatasetVersion")
    JobOutboxEvent = F.get_model("JobOutboxEvent")
    assert first["success"] is True
    assert first["skipped"] == 1
    assert second["success"] is True
    assert second["replayed"] == 1
    assert not Dataset.objects.filter(id=version.dataset_id).exists()
    assert not DatasetVersion.objects.filter(id=version.id).exists()
    events = JobOutboxEvent.objects.filter(
        aggregate_id=version.dataset_id,
        event_type="training.dataset.deleted",
    )
    assert events.count() == 1
    assert resumed == [request["approval_id"], request["approval_id"]]


@pytest.mark.django_db(transaction=True)
def test_approved_dataset_version_callback_rejects_non_member_and_accepts_matching_owner(monkeypatch):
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
    _wire_approved_callback(monkeypatch, [request])

    from backend.services.approval_callback import approval_callback_handler

    denied = approval_callback_handler()
    DatasetVersion = F.get_model("DatasetVersion")
    assert denied["success"] is False
    assert denied["failed"] == 1
    assert denied["details"][0]["error"] == "resource_state_or_permission_changed"
    assert DatasetVersion.objects.filter(id=version.id).exists()

    request["requester_id"] = 2002
    accepted = approval_callback_handler()
    assert accepted["success"] is True
    assert accepted["replayed"] == 1
    assert not DatasetVersion.objects.filter(id=version.id).exists()


def test_dataset_approval_context_rejects_unknown_fields_and_mismatched_subject():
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
