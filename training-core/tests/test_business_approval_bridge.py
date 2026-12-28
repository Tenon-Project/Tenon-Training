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


def test_project_assets_are_deleted_by_dispatch_without_a_second_request(monkeypatch):
    import training_core_test_factories as F
    from uuid import uuid4

    monkeypatch.setattr("src.apps.core.guard.services.policy.get_preset", lambda: "standard")
    monkeypatch.setattr("src.apps.core.guard.services.routing.get_preset", lambda: "standard")
    owner, _ = bootstrap_plain_user(username="project-delete-owner")
    reviewer, _ = bootstrap_plain_user(username="project-delete-reviewer")
    grant_permissions(owner, ("plugin.training-core.project.admin", "approval.review"))
    grant_permissions(reviewer, ("approval.review",))
    project = F.make_project(owner_user_id=owner.id)
    pid = str(project.id)
    assets = [
        F.get_model(model).objects.create(id=uuid4(), project_id=project.id, **fields)
        for model, fields in (
            ("RegisteredModel", {"name": "classifier"}),
            ("Pipeline", {"name": "evaluation", "created_by_user_id": owner.id}),
            ("ExperimentReport", {"title": "metrics", "created_by_user_id": owner.id}),
        )
    ]
    created = request_plugin_operation_approval(
        owner_plugin_id="training-core", requester_user_id=owner.id,
        operation="training.delete.project_assets", resource_id=pid, reason="delete project assets",
        context={"project_id": pid, "resource_name": project.name, "project_name": project.name,
                 "actor_is_superuser": False},
        idempotency_token=f"delete-assets-{pid}", kind="project_delete", risk="high",
    )
    host = GuardRequest.objects.get(id=created["approval_id"])
    from backend.services.project_deletion_saga import status
    from backend.dtos import ActorContext
    from backend.services.project_deletion_saga import NotFound
    from src.apps.plugin.core.invocation import create_invocation_context, InvocationContextManager

    def read_status(user_id, project_id):
        invocation = create_invocation_context(caller_plugin_id="system", target_plugin_id="training-core",
            capability="plugin.route", callable_name="project_delete_status", actor_user_id=user_id)
        with InvocationContextManager(invocation):
            return status(ActorContext(user_id), project_id, str(host.id))

    assert read_status(owner.id, pid)["state"] == "pending_approval"
    with pytest.raises(NotFound):
        read_status(reviewer.id, pid)
    with pytest.raises(NotFound):
        read_status(owner.id, str(uuid4()))
    stage = host.stages.get(revision=host.revision)
    GuardAssignment.objects.create(stage=stage, user_id=reviewer.id, kind="dynamic")
    decide_plugin_operation_approval(approval_id=str(host.id), owner_plugin_id="training-core",
                                     user_id=reviewer.id, approved=True)
    assert read_status(owner.id, pid)["state"] == "awaiting_execution"
    dispatch.dispatch_due(limit=5)
    host.refresh_from_db()
    assert host.status == "succeeded", host.result
    assert read_status(owner.id, pid) == {
        "state": "deleted", "deleted": True, "approval_id": str(host.id),
    }
    for row in [project, *assets]:
        assert not type(row).objects.filter(pk=row.pk).exists()
    # Prove the persisted event remains consumable by the deployed strict SCM
    # and workspace membership contracts, not simply that DB rows disappeared.
    from backend.services import scm_membership
    from backend.services.managed_native_repository import membership_event
    from src.plugin_sdk.events import PluginEvent
    from types import SimpleNamespace
    emitted = F.get_model("JobOutboxEvent").objects.get(project_id=project.id, event_type="training.project.deleted")
    payload = emitted.payload_json
    assert payload == {"project_id": pid, "name": project.name, "approval_id": str(host.id), "actor_user_id": owner.id}
    queued = []
    monkeypatch.setattr("backend.services.managed_native_repository._require_plugin",
                        lambda: SimpleNamespace(host_enqueue_task=lambda *args, **kwargs: queued.append((args, kwargs))))
    membership_event(PluginEvent("training.project.deleted", payload, "training-core"))
    assert len(queued) == 1 and queued[0][0][-1] == {"project_id": pid, "actor_user_id": owner.id}
    from backend import _get_plugin
    with _get_plugin().ctx.data.transaction() as transaction:
        assert scm_membership._deleted_membership_version(transaction, pid) == 2**63 - 1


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


def test_project_workspace_saga_waits_for_reclaim_and_guard_receipt(monkeypatch):
    from uuid import uuid4
    import training_core_test_factories as F
    from src.apps.plugin.core.invocation import InvocationContextManager, create_invocation_context
    from backend import _get_plugin
    from backend.services import project_deletion_saga as saga
    from backend.repositories.project_management import ProjectManagementRepository
    from backend.services.job_deletion import touch_project_scope, Conflict

    monkeypatch.setattr("src.apps.core.guard.services.policy.get_preset", lambda: "standard")
    monkeypatch.setattr("src.apps.core.guard.services.routing.get_preset", lambda: "standard")
    owner, _ = bootstrap_plain_user(username="ws-project-delete-owner")
    reviewer, _ = bootstrap_plain_user(username="ws-project-del-reviewer")
    grant_permissions(owner, ("plugin.training-core.project.admin", "approval.review"))
    grant_permissions(reviewer, ("approval.review",))
    project = F.make_project(owner_user_id=owner.id)
    pid = str(project.id)
    workspace = str(uuid4())
    scope = [{"id": workspace, "version": 5, "owner_user_id": owner.id, "state": "stopped", "recovery_points": []}]
    allocation = F.get_model("StorageAllocation").objects.create(
        id=uuid4(), reservation_id=uuid4(), idempotency_key=str(uuid4()),
        project_id=project.id, user_id=owner.id, workspace_id=workspace,
        owner_plugin_id="training-workspace", resource_kind="workspace_volume",
        logical_bytes=1024, state="active",
    )
    created = request_plugin_operation_approval(
        owner_plugin_id="training-core", requester_user_id=owner.id,
        operation=saga.OPERATION, resource_id=pid, reason="project assets and stopped workspace",
        context={"project_id": pid, "project_name": project.name, "resource_name": project.name,
                 "actor_is_superuser": False, "workspace_scope": scope},
        idempotency_token=f"delete-workspace-assets-{pid}", kind="project_delete", risk="high",
    )
    host = GuardRequest.objects.get(id=created["approval_id"])
    stage = host.stages.get(revision=host.revision)
    GuardAssignment.objects.create(stage=stage, user_id=reviewer.id, kind="dynamic")
    decide_plugin_operation_approval(approval_id=str(host.id), owner_plugin_id="training-core",
                                     user_id=reviewer.id, approved=True)
    dispatch.dispatch_due(limit=5)
    host.refresh_from_db()
    assert host.status == "dispatched", host.result
    intent_model = F.get_model("ProjectDeletionIntent")
    intent = intent_model.objects.get(approval_id=host.id)
    assert intent.scope_json == {"workspaces": scope, "repositories": []} and intent.state == "pending"

    plugin = _get_plugin()
    invocation = create_invocation_context(caller_plugin_id="system", target_plugin_id="training-core",
                                           capability="scheduler", callable_name="training_core.project_deletion_reconcile")
    result = {"state": "pending"}
    calls = []

    def reclaim(plugin_id, operation, request):
        assert plugin_id == "training-workspace"
        assert operation == "workspace.project_delete.reclaim"
        assert request == {"project_id": pid, "approval_id": str(host.id),
                           "actor_user_id": owner.id, "workspaces": scope}
        calls.append(request)
        return {"project_id": pid, "state": result["state"]}

    monkeypatch.setattr(plugin, "call_plugin_api", reclaim)
    with InvocationContextManager(invocation):
        with pytest.raises(Conflict, match="正在"):
            with plugin.ctx.data.transaction() as tx:
                touch_project_scope(tx, project_id=pid)
        saga.reconcile(plugin, {})
        intent.refresh_from_db()
        host.refresh_from_db()
        assert intent.state == "reclaiming"
        assert intent.progress_json["workspace_completed_ids"] == []
        assert host.status == "dispatched"
        assert type(project).objects.filter(pk=project.pk).exists()
        assert not F.get_model("JobOutboxEvent").objects.filter(
            project_id=project.id, event_type="training.project.deleted").exists()
        # Even a premature provider "complete" response cannot override the
        # independently active storage ledger.
        result["state"] = "complete"
        saga.reconcile(plugin, {})
        intent.refresh_from_db()
        host.refresh_from_db()
        assert intent.state == "reclaiming" and host.status == "dispatched"
        assert intent.progress_json["workspace_completed_ids"] == []
        assert intent.progress_json["workspace_details"][workspace]["step"] == "ledger"
        assert type(project).objects.filter(pk=project.pk).exists()
        # The independent storage ledger, not mere enqueue, proves release.
        allocation.state = "released"
        allocation.save(update_fields=["state"])
        result["state"] = "complete"
        # An older host could already have transitioned into SCM reclamation
        # while the released reservation became unallocated measured user usage.
        from datetime import datetime, timezone
        usage = F.get_model("StorageUsageCurrent").objects.create(
            id=uuid4(), usage_key=str(uuid4()), idempotency_key=str(uuid4()), project_id=project.id,
            user_id=owner.id, workspace_id=workspace, owner_plugin_id="training-workspace",
            resource_kind="workspace_volume", allocation_id=None, generation=2, logical_bytes=128,
            physical_bytes=256, inodes=1, charged_logical_bytes=128, charged_inodes=1,
            accounting_complete=True, measured_at=datetime.now(timezone.utc))
        intent.state = "reclaiming_repo"
        intent.save(update_fields=["state"])
        saga.reconcile(plugin, {})
        intent.refresh_from_db()
        assert intent.state == "reclaiming"
        assert intent.progress_json["workspace_completed_ids"] == []
        assert type(project).objects.filter(pk=project.pk).exists()
        # A later authenticated terminal zero accounting receipt permits finalization.
        usage.logical_bytes = usage.physical_bytes = usage.inodes = usage.charged_logical_bytes = usage.charged_inodes = 0
        usage.generation = 3
        usage.save(update_fields=["logical_bytes", "physical_bytes", "inodes", "charged_logical_bytes", "charged_inodes", "generation"])
        saga.reconcile(plugin, {})
    host.refresh_from_db()
    intent.refresh_from_db()
    assert host.status == "succeeded", host.result
    assert intent.state == "done_success"
    assert intent.progress_json["workspace_completed_ids"] == [workspace]
    assert len(calls) == 4
    assert not type(project).objects.filter(pk=project.pk).exists()
    assert F.get_model("JobOutboxEvent").objects.filter(
        project_id=project.id, event_type="training.project.deleted").exists()


@pytest.mark.parametrize("scenario", ["complete", "new_foreign_reference", "partial_resume", "workspace_first"])
def test_project_repository_saga_only_reclaims_approved_exclusive_repository(monkeypatch, scenario):
    from uuid import uuid4
    import training_core_test_factories as F
    from src.apps.plugin.core.invocation import InvocationContextManager, create_invocation_context
    from backend import _get_plugin
    from backend.services import project_deletion_saga as saga

    monkeypatch.setattr("src.apps.core.guard.services.policy.get_preset", lambda: "standard")
    monkeypatch.setattr("src.apps.core.guard.services.routing.get_preset", lambda: "standard")
    owner, _ = bootstrap_plain_user(username="repo-delete-owner")
    reviewer, _ = bootstrap_plain_user(username="repo-delete-reviewer")
    grant_permissions(owner, ("plugin.training-core.project.admin", "approval.review"))
    grant_permissions(reviewer, ("approval.review",))
    project = F.make_project(owner_user_id=owner.id)
    foreign = F.make_project(owner_user_id=reviewer.id)
    pid = str(project.id)
    org = "sm-p-" + project.id.hex
    provider_id = uuid4()
    Code = F.get_model("CodeRepository")
    owned = Code.objects.create(id=uuid4(), external_id=provider_id, project_id=project.id,
                                url=f"ssh://git@127.0.0.1:443/{org}/exclusive.git",
                                status="active", created_by_id=owner.id)
    shared_provider_id = uuid4()
    shared = Code.objects.create(id=uuid4(), external_id=shared_provider_id, project_id=project.id,
                                 url=f"ssh://git@127.0.0.1:443/{org}/shared.git",
                                 status="active", created_by_id=owner.id)
    foreign_shared = Code.objects.create(id=uuid4(), project_id=foreign.id,
                                        url=f"https://example.test/{org}/shared.git",
                                        status="active", created_by_id=reviewer.id)
    def snapshot(repoid, name, native_id):
        return {"id": str(uuid4()), "code_repository_id": str(repoid), "version": 7,
                "owner_plugin_id": "training-workspace", "organization_name": org,
                "organization_id": 1, "repository_name": name, "gitea_repository_id": native_id,
                "refs_sha256": "a" * 64}
    scope = [snapshot(provider_id, "exclusive", 2)]
    second = None
    if scenario == "partial_resume":
        second_id = uuid4()
        second = Code.objects.create(id=uuid4(), external_id=second_id, project_id=project.id,
                                     url=f"ssh://git@127.0.0.1:443/{org}/exclusive2.git",
                                     status="active", created_by_id=owner.id)
        scope += [snapshot(second_id, "exclusive2", 4)]
        scope.sort(key=lambda item: item["id"])
    shared_scope = snapshot(shared_provider_id, "shared", 3)
    plugin = _get_plugin()
    assert saga._repo_bindings(plugin.ctx.data, pid, tuple(scope + [shared_scope]), omit_shared=True) == tuple(scope)
    workspace_scope = ([{"id": str(uuid4()), "version": 5, "owner_user_id": owner.id,
                         "state": "stopped", "recovery_points": []}]
                       if scenario == "workspace_first" else [])
    created = request_plugin_operation_approval(
        owner_plugin_id="training-core", requester_user_id=owner.id,
        operation=saga.REPOSITORY_OPERATION, resource_id=pid, reason="delete exclusive managed repository",
        context={"project_id": pid, "project_name": project.name, "resource_name": project.name,
                 "actor_is_superuser": False, "workspace_scope": workspace_scope, "repository_scope": scope},
        idempotency_token=f"delete-repo-assets-{pid}", kind="project_delete", risk="high",
    )
    host = GuardRequest.objects.get(id=created["approval_id"])
    stage = host.stages.get(revision=host.revision)
    GuardAssignment.objects.create(stage=stage, user_id=reviewer.id, kind="dynamic")
    decide_plugin_operation_approval(approval_id=str(host.id), owner_plugin_id="training-core",
                                     user_id=reviewer.id, approved=True)
    dispatch.dispatch_due(limit=5)
    host.refresh_from_db()
    assert host.status == "dispatched", host.result
    if scenario == "new_foreign_reference":
        # Model an already-existing cross-project reference at final preflight.
        Code.objects.create(id=uuid4(), project_id=foreign.id,
                            url=f"https://elsewhere.test/{org}/exclusive.git",
                            status="active", created_by_id=reviewer.id)
    calls = []
    first_scope = list(scope)
    first_approval_id = str(host.id)
    resumed = False
    completed_first = next((item for item in scope if item["code_repository_id"] == str(provider_id)), None)
    workspace_calls = []
    def reclaim(plugin_id, operation, request):
        if plugin_id == "training-workspace":
            assert scenario == "workspace_first" and operation == "workspace.project_delete.reclaim"
            assert request == {"project_id": pid, "approval_id": str(host.id),
                               "actor_user_id": owner.id, "workspaces": workspace_scope}
            from backend.exceptions import IDORError
            invocation = create_invocation_context(caller_plugin_id="training-workspace",
                target_plugin_id="training-core", capability="plugin.api",
                callable_name="training.project_delete.verify_workspace_scope",
                actor_user_id=owner.id, project_ids=(pid,))
            with InvocationContextManager(invocation):
                assert saga.verify_workspace_scope(request)["approved"] is True
                with pytest.raises(IDORError):
                    saga.verify_workspace_scope(request | {"actor_user_id": reviewer.id})
                changed = [workspace_scope[0] | {"version": workspace_scope[0]["version"] + 1}]
                with pytest.raises(IDORError):
                    saga.verify_workspace_scope(request | {"workspaces": changed})
            workspace_calls.append(request)
            done = len(workspace_calls) >= 2
            return {"project_id": pid, "state": "complete" if done else "pending",
                    "completed_workspace_ids": [workspace_scope[0]["id"]] if done else []}
        assert plugin_id == "scm-gitea" and operation == "scm.project_delete.reclaim"
        if scenario == "workspace_first":
            assert len(workspace_calls) >= 2
        assert request == {"project_id": pid, "approval_id": str(host.id),
                           "actor_user_id": owner.id, "repositories": scope}
        invocation = create_invocation_context(caller_plugin_id="scm-gitea", target_plugin_id="training-core",
            capability="plugin.api", callable_name="training.project_delete.verify_repository_scope",
            actor_user_id=owner.id, project_ids=(pid,))
        with InvocationContextManager(invocation):
            assert saga.verify_repository_scope(request)["approved"] is True
        calls.append(request)
        if scenario == "partial_resume":
            if not resumed:
                return {"project_id": pid, "state": "blocked", "reason": "第二仓库引用变化，请重审批",
                        "completed_repository_ids": [completed_first["id"]],
                        "repository_progress": [{"id": completed_first["id"], "phase": "deleted"}]}
            return {"project_id": pid, "state": "complete", "completed_repository_ids": [item["id"] for item in scope]}
        return {"project_id": pid, "state": "pending" if len(calls) == 1 else "complete",
                "completed_repository_ids": [] if len(calls) == 1 else [scope[0]["id"]],
                "repository_progress": [{"id": scope[0]["id"], "phase": "archived" if len(calls) == 1 else "deleted"}]}
    monkeypatch.setattr(plugin, "call_plugin_api", reclaim)
    invocation = create_invocation_context(caller_plugin_id="system", target_plugin_id="training-core",
                                           capability="scheduler", callable_name="training_core.project_deletion_reconcile")
    with InvocationContextManager(invocation):
        saga.reconcile(plugin, {})
        host.refresh_from_db()
        owned.refresh_from_db()
        if scenario == "new_foreign_reference":
            assert host.status == "failed", host.result
            assert not calls and owned.status == "active"
            assert type(project).objects.filter(pk=project.pk).exists()
        elif scenario == "workspace_first":
            assert host.status == "dispatched" and owned.status == "active"
            assert len(workspace_calls) == 1 and not calls
            assert type(project).objects.filter(pk=project.pk).exists()
            saga.reconcile(plugin, {})
            host.refresh_from_db()
            owned.refresh_from_db()
            assert host.status == "dispatched" and owned.status == "active"
            assert len(workspace_calls) == 2 and len(calls) == 1
            saga.reconcile(plugin, {})
            host.refresh_from_db()
            owned.refresh_from_db()
            assert host.status == "succeeded" and owned.status == "deleted"
            assert len(calls) == 2
            assert not type(project).objects.filter(pk=project.pk).exists()
        elif scenario == "partial_resume":
            assert host.status == "failed", host.result
            assert owned.status == "deleted" and second is not None
            second.refresh_from_db()
            assert second.status == "active"
            assert type(project).objects.filter(pk=project.pk).exists()
            old_intent = F.get_model("ProjectDeletionIntent").objects.get(approval_id=host.id)
            assert old_intent.state == "partial_reported"
            assert old_intent.progress_json["repository_completed_ids"] == [completed_first["id"]]
            scope = [item for item in first_scope if item["id"] != completed_first["id"]]
            resumed = True
            created = request_plugin_operation_approval(
                owner_plugin_id="training-core", requester_user_id=owner.id,
                operation=saga.RESUME_OPERATION, resource_id=pid, reason="resume exclusive managed repository deletion",
                context={"project_id": pid, "project_name": project.name, "resource_name": project.name,
                         "actor_is_superuser": False, "workspace_scope": [], "repository_scope": scope,
                         "supersedes_approval_id": first_approval_id},
                idempotency_token=f"resume-repo-assets-{pid}", kind="project_delete", risk="high",
            )
            host = GuardRequest.objects.get(id=created["approval_id"])
            stage = host.stages.get(revision=host.revision)
            GuardAssignment.objects.create(stage=stage, user_id=reviewer.id, kind="dynamic")
            decide_plugin_operation_approval(approval_id=str(host.id), owner_plugin_id="training-core",
                                             user_id=reviewer.id, approved=True)
            dispatch.dispatch_due(limit=5)
            host.refresh_from_db()
            old_intent.refresh_from_db()
            assert host.status == "dispatched", host.result
            assert old_intent.state == "done_failure"
            saga.reconcile(plugin, {})
            host.refresh_from_db()
            second.refresh_from_db()
            assert host.status == "succeeded", host.result
            assert second.status == "deleted"
            assert not type(project).objects.filter(pk=project.pk).exists()
        else:
            assert host.status == "dispatched", host.result
            assert owned.status == "active"
            assert type(project).objects.filter(pk=project.pk).exists()
            saga.reconcile(plugin, {})
            host.refresh_from_db()
            owned.refresh_from_db()
            assert host.status == "succeeded", host.result
            assert owned.status == "deleted"
            assert not type(project).objects.filter(pk=project.pk).exists()
    shared.refresh_from_db()
    foreign_shared.refresh_from_db()
    assert shared.status == "active" and foreign_shared.status == "active"
