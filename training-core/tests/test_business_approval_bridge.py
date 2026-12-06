"""训练插件自有 Guard 类型的正向与反向回归。"""

from __future__ import annotations

import pytest

from src.apps.core.guard.models import GuardAssignment, GuardRequest, GuardVote
from src.apps.core.guard.services import dispatch
from src.apps.plugin.guard_delegation import (
    decide_plugin_operation_approval,
    get_plugin_operation_decision,
    request_plugin_operation_approval,
)
from src.plugin_sdk.errors import PluginPermissionError
from training_core_test_security import bootstrap_plain_user, grant_permissions

pytestmark = pytest.mark.django_db(transaction=True)


def _request(token: str, requester_id: int, *, kind: str = "project_delete") -> dict:
    """发起一条训练项目自有 Guard 类型审批。"""
    return request_plugin_operation_approval(
        owner_plugin_id="training-core",
        requester_user_id=requester_id,
        operation="training.delete.project",
        resource_id="project-2",
        reason="delete",
        context={"project_id": "project-2"},
        idempotency_token=token,
        kind=kind,
        risk="high",
    )


def test_training_project_delete_uses_plugin_owned_kind_and_executor(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """高风险审批落到插件自有 kind，执行器结果写回 Guard。"""
    monkeypatch.setattr("src.apps.core.guard.services.policy.get_preset", lambda: "standard")
    monkeypatch.setattr("src.apps.core.guard.services.routing.get_preset", lambda: "standard")
    requester, _ = bootstrap_plain_user(username="bridge-requester")
    reviewer, _ = bootstrap_plain_user(username="bridge-reviewer")
    grant_permissions(requester, ("approval.review",))
    grant_permissions(reviewer, ("approval.review",))

    created = _request("bridge-1", requester.id)
    host = GuardRequest.objects.get(id=created["approval_id"])
    assert host.kind_id == "plugin:training-core/project_delete"
    assert host.status == "pending"
    assert host.policy_snapshot["outcome"] == "approval"
    stage = host.stages.get(revision=host.revision)
    assert stage.sources == [{"kind": "permission", "value": "approval.review"}], stage.sources
    GuardAssignment.objects.create(stage=stage, user_id=reviewer.id, kind="dynamic")

    with pytest.raises(PluginPermissionError):
        decide_plugin_operation_approval(
            approval_id=str(host.id),
            owner_plugin_id="training-core",
            user_id=requester.id,
            approved=True,
        )
    decided = decide_plugin_operation_approval(
        approval_id=str(host.id),
        owner_plugin_id="training-core",
        user_id=reviewer.id,
        approved=True,
    )
    assert decided["status"] == "approved"
    assert GuardVote.objects.filter(stage=stage, decision="approve").count() == 1

    dispatch.dispatch_due(limit=5)

    host.refresh_from_db()
    assert host.status == "failed"
    assert host.result.get("error") == "project_delete_failed"

    with pytest.raises(PluginPermissionError):
        get_plugin_operation_decision(
            approval_id=str(host.id),
            owner_plugin_id="other-plugin",
        )


def test_foreign_owner_cannot_decide() -> None:
    """其他插件不能对当前插件的审批投票。"""
    requester, _ = bootstrap_plain_user(username="bridge-owner-2")
    reviewer, _ = bootstrap_plain_user(username="bridge-reviewer-2")
    created = _request("bridge-2", requester.id)
    host = GuardRequest.objects.filter(id=created["approval_id"]).first()
    with pytest.raises(PluginPermissionError):
        decide_plugin_operation_approval(
            approval_id=str(created["approval_id"]),
            owner_plugin_id="other-plugin",
            user_id=reviewer.id,
            approved=True,
        )
    if host is not None:
        assert host.status == "pending"
