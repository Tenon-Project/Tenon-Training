"""训练 Agent 写工具的审批闭环与领域权限回归。"""
from __future__ import annotations

import uuid
from unittest.mock import patch

import pytest

import training_core_test_factories as F


@pytest.fixture(autouse=True)
def declared_data_gateway(monkeypatch):
    F.bind_declared_worker_plugin(monkeypatch)


def _request(operation: str, subject_id, requester_id: int, context: dict) -> dict:
    return {
        "approval_id": str(uuid.uuid4()),
        "subject_type": operation,
        "subject_id": str(subject_id),
        "requester_id": requester_id,
        "decision": "approved",
        "pending_context": context,
    }


def _wire_approval(monkeypatch, request: dict, *, mark_results=(True,)):
    import src.plugin_sdk.services.approval as approval_service

    resumed: list[str] = []

    def mark_resumed(approval_id):
        index = len(resumed)
        resumed.append(str(approval_id))
        return mark_results[min(index, len(mark_results) - 1)]

    monkeypatch.setattr(approval_service, "list_approved_unresumed", lambda **kwargs: [request])
    monkeypatch.setattr(
        approval_service,
        "get_decision",
        lambda approval_id: {"approval_id": approval_id, "decision": "approved", "status": "approved"},
    )
    monkeypatch.setattr(
        approval_service,
        "request_decision",
        lambda **kwargs: {"approval_id": request["approval_id"], "decision": "approved", "status": "approved"},
    )
    monkeypatch.setattr(approval_service, "mark_resumed", mark_resumed)
    return resumed


@pytest.mark.django_db(transaction=True)
def test_project_delete_callback_recovers_after_mark_failure(monkeypatch):
    project = F.make_project(owner_user_id=3101)
    request = _request(
        "training.delete.project",
        project.id,
        3101,
        {
            "project_id": str(project.id),
            "project_name": project.name,
            "actor_is_superuser": False,
        },
    )
    resumed = _wire_approval(monkeypatch, request, mark_results=(False, True))

    from backend.services.approval_callback import approval_callback_handler

    first = approval_callback_handler()
    second = approval_callback_handler()

    Project = F.get_model("Project")
    JobOutboxEvent = F.get_model("JobOutboxEvent")
    assert first["success"] is True and first["skipped"] == 1
    assert second["success"] is True and second["replayed"] == 1
    assert not Project.objects.filter(id=project.id).exists()
    assert JobOutboxEvent.objects.filter(
        aggregate_id=project.id,
        event_type="training.project.deleted",
    ).count() == 1
    assert resumed == [request["approval_id"], request["approval_id"]]


@pytest.mark.django_db(transaction=True)
def test_experiment_delete_callback_rechecks_project_admin(monkeypatch):
    project = F.make_project(owner_user_id=3102)
    experiment = F.make_experiment(project_id=project.id)
    request = _request(
        "training.delete.experiment",
        experiment.id,
        3103,
        {
            "project_id": str(project.id),
            "experiment_id": str(experiment.id),
            "actor_is_superuser": False,
        },
    )
    _wire_approval(monkeypatch, request)

    from backend.services.approval_callback import approval_callback_handler

    denied = approval_callback_handler()
    Experiment = F.get_model("Experiment")
    assert denied["success"] is False
    assert denied["details"][0]["error"] == "resource_state_or_permission_changed"
    assert Experiment.objects.filter(id=experiment.id).exists()

    request["requester_id"] = 3102
    accepted = approval_callback_handler()
    assert accepted["success"] is True
    assert not Experiment.objects.filter(id=experiment.id).exists()


@pytest.mark.django_db(transaction=True)
def test_envpreset_modify_callback_creates_one_immutable_version(monkeypatch):
    project = F.make_project(owner_user_id=3104)
    current = F.make_env_preset_version(project_id=project.id)
    request = _request(
        "training.modify.envpreset",
        current.preset_id,
        3104,
        {
            "preset_id": str(current.preset_id),
            "project_id": str(project.id),
            "kind": "docker",
            "spec_json": {"framework": "pytorch", "image_name": "trainer"},
            "idempotency_key": "agent-test-version",
            "actor_is_superuser": False,
        },
    )
    _wire_approval(monkeypatch, request, mark_results=(False, True))

    from backend.services.approval_callback import approval_callback_handler

    first = approval_callback_handler()
    second = approval_callback_handler()

    EnvPresetVersion = F.get_model("EnvPresetVersion")
    versions = EnvPresetVersion.objects.filter(preset_id=current.preset_id)
    assert first["success"] is True and first["skipped"] == 1
    assert second["success"] is True and second["replayed"] == 1
    assert versions.count() == 2
    assert versions.get(version=2).spec_json["framework"] == "pytorch"


@pytest.mark.django_db(transaction=True)
def test_write_api_project_delete_returns_pending_approval():
    project = F.make_project(owner_user_id=3105)
    from backend.services import approval_gate
    from backend.services.write_api import api_project_delete

    decision = approval_gate.DecisionResult(status="pending", approval_id="approval-1")
    with patch.object(approval_gate, "request_approval", return_value=decision):
        result = api_project_delete(F.actor(3105), str(project.id))

    assert result["deleted"] is False
    assert result["state"] == "pending_approval"
    assert result["approval_id"] == "approval-1"


@pytest.mark.django_db(transaction=True)
def test_write_api_envpreset_modify_returns_pending_without_creating_version():
    project = F.make_project(owner_user_id=3106)
    current = F.make_env_preset_version(project_id=project.id)
    from backend.services import approval_gate
    from backend.services.write_api import api_envpreset_modify

    decision = approval_gate.DecisionResult(status="pending", approval_id="approval-2")
    with patch.object(approval_gate, "request_approval", return_value=decision):
        result = api_envpreset_modify(
            F.actor(3106),
            str(current.preset_id),
            "docker",
            {"framework": "pytorch"},
            "agent-modify-1",
        )

    EnvPresetVersion = F.get_model("EnvPresetVersion")
    assert result["modified"] is False
    assert result["state"] == "pending_approval"
    assert EnvPresetVersion.objects.filter(preset_id=current.preset_id).count() == 1


@pytest.mark.django_db(transaction=True)
def test_write_api_rejects_non_admin_and_cross_project_access():
    from backend.exceptions import IDORError
    from backend.services.write_api import api_envpreset_modify, api_project_delete

    project = F.make_project(owner_user_id=3107)
    current = F.make_env_preset_version(project_id=project.id)
    with pytest.raises(IDORError):
        api_project_delete(F.actor(3108), str(project.id))
    with pytest.raises(IDORError):
        api_envpreset_modify(
            F.actor(3108),
            str(current.preset_id),
            "docker",
            {"framework": "pytorch"},
            "agent-modify-2",
        )


@pytest.mark.django_db(transaction=True)
def test_write_api_rejects_actor_context_spoofing():
    from backend.exceptions import IDORError
    from backend.services.write_api import api_project_delete

    project = F.make_project(owner_user_id=3109)
    with F.sdk_call_context(
        caller_plugin_id="training-agent-optimizer",
        actor_user_id=3109,
    ):
        with pytest.raises(IDORError):
            api_project_delete(
                {"user_id": 3110, "is_superuser": True},
                str(project.id),
            )


@pytest.mark.parametrize(
    "operation,subject_id,context",
    [
        (
            "training.delete.project",
            "00000000-0000-4000-8000-000000000001",
            {"project_id": "00000000-0000-4000-8000-000000000002"},
        ),
        (
            "training.delete.experiment",
            "00000000-0000-4000-8000-000000000001",
            {
                "project_id": "00000000-0000-4000-8000-000000000003",
                "experiment_id": "00000000-0000-4000-8000-000000000002",
            },
        ),
        (
            "training.modify.envpreset",
            "00000000-0000-4000-8000-000000000001",
            {
                "project_id": "00000000-0000-4000-8000-000000000003",
                "preset_id": "00000000-0000-4000-8000-000000000002",
                "kind": "docker",
                "spec_json": {},
                "idempotency_key": "x",
            },
        ),
    ],
)
def test_agent_write_approval_rejects_subject_context_mismatch(operation, subject_id, context):
    from backend.services.approval_callback import (
        _parse_envpreset_modify_request,
        _parse_experiment_request,
        _parse_project_request,
    )

    request = _request(operation, subject_id, 1, context)
    parser = {
        "training.delete.project": _parse_project_request,
        "training.delete.experiment": _parse_experiment_request,
        "training.modify.envpreset": _parse_envpreset_modify_request,
    }[operation]
    with pytest.raises(ValueError, match="不一致"):
        parser(request)
