"""环境预设删除审批回调的闭环与 IDOR 回归。"""
from __future__ import annotations

import uuid

import pytest

import training_core_test_factories as F


@pytest.fixture(autouse=True)
def declared_data_gateway(monkeypatch):
    F.bind_declared_worker_plugin(monkeypatch)


def _request(*, operation: str, subject_id, requester_id: int, project_id, preset_id, version_id=None):
    context = {
        "project_id": str(project_id),
        "preset_id": str(preset_id),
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


def _wire_approved_callback(monkeypatch, requests):
    import src.plugin_sdk.services.approval as approval_service

    resumed: list[str] = []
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
    monkeypatch.setattr(
        approval_service,
        "mark_resumed",
        lambda approval_id: resumed.append(str(approval_id)) or len(resumed) == 1,
    )
    return resumed


@pytest.mark.django_db(transaction=True)
def test_approved_preset_delete_callback_physically_deletes_and_recovers_after_mark_failure(monkeypatch):
    project = F.make_project(owner_user_id=1001)
    version = F.make_env_preset_version(project_id=project.id, created_by_id=1001)
    request = _request(
        operation="training.delete.envpreset",
        subject_id=version.preset_id,
        requester_id=1001,
        project_id=project.id,
        preset_id=version.preset_id,
    )
    resumed = _wire_approved_callback(monkeypatch, [request])

    from backend.services.approval_callback import approval_callback_handler

    first = approval_callback_handler({"limit": 50})
    second = approval_callback_handler({"limit": 50})

    EnvPreset = F.get_model("EnvPreset")
    EnvPresetVersion = F.get_model("EnvPresetVersion")
    JobOutboxEvent = F.get_model("JobOutboxEvent")
    assert first["success"] is True
    assert first["replayed"] == 1
    assert second["success"] is True
    assert second["skipped"] == 1
    assert not EnvPreset.objects.filter(id=version.preset_id).exists()
    assert not EnvPresetVersion.objects.filter(id=version.id).exists()
    events = JobOutboxEvent.objects.filter(
        aggregate_id=version.preset_id,
        event_type="training.envpreset.deleted",
    )
    assert events.count() == 1
    assert resumed == [request["approval_id"], request["approval_id"]]


@pytest.mark.django_db(transaction=True)
def test_approved_version_delete_callback_rejects_non_member_and_accepts_matching_owner(monkeypatch):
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
    _wire_approved_callback(monkeypatch, [request])

    from backend.services.approval_callback import approval_callback_handler

    denied = approval_callback_handler()
    EnvPresetVersion = F.get_model("EnvPresetVersion")
    assert denied["success"] is False
    assert denied["failed"] == 1
    assert denied["details"][0]["error"] == "resource_state_or_permission_changed"
    assert EnvPresetVersion.objects.filter(id=version.id).exists()


def test_approval_context_rejects_unknown_fields_and_mismatched_subject():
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

