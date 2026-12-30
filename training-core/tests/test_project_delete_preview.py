"""Real Guard and declared-data preview, durable progress and stale scope checks."""
from __future__ import annotations

from uuid import uuid4

import pytest
from django.test import Client

import training_core_test_factories as F
from training_core_test_security import bootstrap_plain_user, grant_permissions, get_with_token, post_json
from src.apps.core.guard.models import GuardAssignment, GuardRequest
from src.apps.core.guard.services import dispatch
from src.apps.plugin.guard_delegation import decide_plugin_operation_approval

pytestmark = pytest.mark.django_db(transaction=True)


def test_reconcile_reaches_review_after_first_hundred(monkeypatch):
    from types import SimpleNamespace
    from backend.services import project_deletion_saga as saga

    def read(query):
        start = (query.page - 1) * query.page_size
        return SimpleNamespace(total=101, records=list(range(start, min(101, start + query.page_size))))

    data = SimpleNamespace(repository=lambda model: SimpleNamespace(list=read))
    condition = saga.DataFilter("state", "eq", saga.REVIEW)
    monkeypatch.setattr(saga, "time", SimpleNamespace(time=lambda: 10))
    assert saga._reconcile_page(data, condition) == [100]


def _configure(monkeypatch):
    from backend import _get_plugin
    plugin = _get_plugin()
    original_call = plugin.call_plugin_api
    def provider(plugin_id, api_name, payload, *args, **kwargs):
        if plugin_id == "training-workspace" and api_name == "workspace.project_delete.inspect":
            data = {"project_id": payload["project_id"], "workspaces": []}
            if payload.get("include_details"): data["display"] = []
            return data
        if plugin_id == "scm-gitea" and api_name == "scm.project_delete.inspect":
            return {"project_id": payload["project_id"], "repositories": []}
        return original_call(plugin_id, api_name, payload, *args, **kwargs)
    monkeypatch.setattr(plugin, "call_plugin_api", provider)
    monkeypatch.setattr("src.apps.core.guard.services.policy.get_preset", lambda: "standard")
    monkeypatch.setattr("src.apps.core.guard.services.routing.get_preset", lambda: "standard")
    return plugin


def _users():
    owner, token = bootstrap_plain_user(username="preview-owner")
    reviewer, _ = bootstrap_plain_user(username="preview-reviewer")
    outsider, outsider_token = bootstrap_plain_user(username="preview-outsider")
    grant_permissions(owner, ("plugin.training-core.project.read", "plugin.training-core.project.admin", "approval.review"))
    grant_permissions(reviewer, ("approval.review",))
    grant_permissions(outsider, ("plugin.training-core.project.read", "plugin.training-core.project.admin"))
    return owner, token, reviewer, outsider, outsider_token


def _approve(approval_id, reviewer):
    host = GuardRequest.objects.get(id=approval_id)
    stage = host.stages.get(revision=host.revision)
    GuardAssignment.objects.create(stage=stage, user_id=reviewer.id, kind="dynamic")
    decide_plugin_operation_approval(approval_id=str(host.id), owner_plugin_id="training-core",
                                     user_id=reviewer.id, approved=True)
    dispatch.dispatch_due(limit=5)
    host.refresh_from_db()
    return host


def _body(response):
    assert response.status_code in {200, 202}, response.content
    return response.json()["data"]


def test_preview_read_only_scope_and_stale_review_rejected(monkeypatch):
    _configure(monkeypatch)
    owner, token, reviewer, outsider, outsider_token = _users()
    project = F.make_project(owner_user_id=owner.id)
    exp = F.make_experiment(project_id=project.id, name="具体实验")
    foreign = F.make_project(owner_user_id=outsider.id)
    F.make_experiment(project_id=foreign.id, name="不应泄露")
    pid = str(project.id)
    url = f"/api/plugins/training-core/projects/{pid}"
    client = Client()
    assert get_with_token(client, url + "/delete-preview", token=outsider_token).status_code in {403, 404}
    initial_version = project.version
    preview = _body(get_with_token(client, url + "/delete-preview", token=token))
    groups = {g["key"]: g for g in preview["groups"]}
    assert groups["experiments"]["count"] == 1
    assert groups["experiments"]["items"] == [{"id": str(exp.id), "name": "具体实验"}]
    assert "不应泄露" not in str(preview)
    assert preview["blockers"] == [] and len(preview["preview_token"]) == 64
    assert preview["storage"]["logical_bytes"] == "0" and preview["storage"]["physical_release_known"] is False
    Intent = F.get_model("ProjectDeletionIntent")
    assert not Intent.objects.filter(project_id=project.id).exists()
    project.refresh_from_db()
    assert project.version == initial_version
    # A changed catalogue cannot submit the old preview token.
    F.make_experiment(project_id=project.id, name="后来新增")
    stale = post_json(client, url + "/delete", {"preview_token": preview["preview_token"]}, token=token)
    assert stale.status_code == 409, stale.content
    assert not Intent.objects.filter(project_id=project.id).exists()
    renewed = _body(get_with_token(client, url + "/delete-preview", token=token))
    request = _body(post_json(client, url + "/delete", {"preview_token": renewed["preview_token"]}, token=token))
    aid = request["approval_id"]
    intent = Intent.objects.get(approval_id=aid)
    assert intent.state == "review_pending"
    assert intent.scope_json["asset_digest"]
    assert "实验2个" in GuardRequest.objects.get(id=aid).summary
    assert "预计可释放用户存储配额 0 B" in GuardRequest.objects.get(id=aid).summary
    assert _body(get_with_token(client, url + f"/delete-status?approval_id={aid}", token=token))["state"] == "pending_approval"
    assert _body(get_with_token(client, url, token=token))["deletion_state"] == "pending_approval"
    progress = _body(get_with_token(client, url, token=token))["deletion_progress"]
    assert progress["phase"] == "awaiting_approval"
    assert progress["workspaces"] == {"total": 0, "completed": 0}
    assert "items" not in progress
    assert project.version == initial_version
    # Change after requesting approval, but before the execution CAS.
    F.make_experiment(project_id=project.id, name="确认后新增")
    host = _approve(aid, reviewer)
    assert host.status == "failed", host.result
    intent.refresh_from_db()
    assert intent.state == "done_failure"
    assert "变化" in intent.reason
    assert type(project).objects.filter(pk=project.pk).exists()
    assert type(project).objects.filter(pk=foreign.pk).exists()
    assert _body(get_with_token(client, url, token=token))["deletion_state"] == "failed"


def test_request_new_project_delete_preview_after_cache_loss(monkeypatch):
    from src.apps.plugin.core.plugin_cache import PluginCacheGateway, cache

    _configure(monkeypatch)
    owner, token, _, _, _ = _users()
    project = F.make_project(owner_user_id=owner.id)
    captured = set()
    original = PluginCacheGateway._canonical_key

    def capture_key(gateway, grant, request):
        key = original(gateway, grant, request)
        if gateway._plugin_id == "training-core" and grant.name == "project_delete_preview":
            captured.add(key)
        return key

    monkeypatch.setattr(PluginCacheGateway, "_canonical_key", capture_key)
    url = f"/api/plugins/training-core/projects/{project.id}"
    client = Client()
    confirmed = _body(get_with_token(client, url + "/delete-preview", token=token))
    assert len(captured) == 1
    key = captured.pop()
    assert cache.get(key) is not None
    cache.delete(key)
    assert cache.get(key) is None
    rejected = post_json(client, url + "/delete", {"preview_token": confirmed["preview_token"]}, token=token)
    assert rejected.status_code == 409
    assert not F.get_model("ProjectDeletionIntent").objects.filter(project_id=project.id).exists()
    assert type(project).objects.filter(pk=project.pk).exists()
    # Reissue a verified preview rather than using the lost cached fact.
    renewed = _body(get_with_token(client, url + "/delete-preview", token=token))
    accepted = post_json(client, url + "/delete", {"preview_token": renewed["preview_token"]}, token=token)
    assert accepted.status_code in {200, 202}, accepted.content
    assert F.get_model("ProjectDeletionIntent").objects.filter(project_id=project.id).count() == 1


def test_approved_preview_runs_pure_assets_in_background(monkeypatch):
    plugin = _configure(monkeypatch)
    owner, token, reviewer, outsider, outsider_token = _users()
    project = F.make_project(owner_user_id=owner.id)
    exp = F.make_experiment(project_id=project.id, name="背景删除")
    F.add_member(project.id, outsider.id, role="viewer")
    project_id = str(project.id)
    url = f"/api/plugins/training-core/projects/{project_id}"
    client = Client()
    preview = _body(get_with_token(client, url + "/delete-preview", token=token))
    request = _body(post_json(client, url + "/delete", {"preview_token": preview["preview_token"]}, token=token))
    aid = request["approval_id"]
    unread = _body(get_with_token(client, url, token=outsider_token))
    assert unread["deletion_state"] is None and "deletion_approval_id" not in unread
    host = _approve(aid, reviewer)
    Intent = F.get_model("ProjectDeletionIntent")
    intent = Intent.objects.get(approval_id=aid)
    assert intent.state == "pending" and host.status == "dispatched", (intent.state, host.status)
    assert _body(get_with_token(client, url, token=token))["deletion_state"] == "awaiting_execution"
    member_view = _body(get_with_token(client, url, token=outsider_token))
    assert member_view["deletion_progress"]["phase"] == "awaiting_execution"
    assert "deletion_approval_id" not in member_view and "items" not in member_view["deletion_progress"]
    status_url = url + f"/delete-status?approval_id={aid}"
    assert _body(get_with_token(client, status_url, token=token))["state"] == "awaiting_execution"
    assert get_with_token(client, status_url, token=outsider_token).status_code == 404
    assert _body(get_with_token(client, status_url, token=token))["deletion_progress"]["phase"] == "awaiting_execution"
    from src.apps.plugin.core.invocation import InvocationContextManager, create_invocation_context
    from backend.services import project_deletion_saga as saga
    invocation = create_invocation_context(caller_plugin_id="system", target_plugin_id="training-core",
        capability="scheduler", callable_name="training_core.project_deletion_reconcile")
    with InvocationContextManager(invocation):
        saga.reconcile(plugin, {})
    host.refresh_from_db()
    intent.refresh_from_db()
    assert intent.state == "done_success" and host.status == "succeeded", (intent.state, intent.reason,host.result)
    assert not type(project).objects.filter(pk=project.pk).exists()
    assert not type(exp).objects.filter(pk=exp.pk).exists()
    assert _body(get_with_token(client, status_url, token=token))["state"] == "deleted"


@pytest.mark.postgresql
def test_progress_additive_database_default_allows_previous_release_insert():
    from django.db import connection
    Intent = F.get_model("ProjectDeletionIntent")
    pid, aid, rid = uuid4(), uuid4(), uuid4()
    # Simulate the previous release issuing its original INSERT column set.
    table = connection.ops.quote_name(Intent._meta.db_table)
    rid_value, aid_value, pid_value = (
        Intent._meta.get_field(name).get_db_prep_value(value, connection)
        for name, value in (("id", rid), ("approval_id", aid), ("project_id", pid))
    )
    with connection.cursor() as cursor:
        cursor.execute(f"INSERT INTO {table} (id, version, approval_id, idempotency_key, project_id, actor_user_id, scope_json, state, reason, created_at, updated_at) "
                       "VALUES (%s, 1, %s, %s, %s, 1, %s, 'reclaiming_repo', '', CURRENT_TIMESTAMP, CURRENT_TIMESTAMP)",
                       [rid_value, aid_value, str(aid), pid_value, '{"workspaces":[],"repositories":[]}'])
    assert Intent.objects.get(pk=rid).progress_json == {}


def test_progress_refuses_foreign_receipts_and_does_not_infer_completion():
    from types import SimpleNamespace
    from backend.services import project_deletion_saga as saga
    from backend.exceptions import Conflict
    wid, rid, point, foreign = [str(uuid4()) for _ in range(4)]
    scope = [{"id": wid, "version": 2, "owner_user_id": 1, "state": "stopped",
              "recovery_points": [{"id": point, "version": 1}]}]
    repositories = [{"id": rid, "code_repository_id": str(uuid4()), "version": 1,
                     "owner_plugin_id": "training-workspace", "organization_name": "sm-p-test",
                     "organization_id": 1, "repository_name": "test-repo", "gitea_repository_id": 1,
                     "refs_sha256": "1" * 64}]
    row = SimpleNamespace(fields={"scope_json": {"workspaces": scope, "repositories": repositories},
                                 "progress_json": {}, "state": "reclaiming"})
    with pytest.raises(Conflict):
        saga._record_workspace_progress(None, row, scope, {"state": "pending", "completed_workspace_ids": [foreign]}, "project")
    with pytest.raises(Conflict):
        saga._record_workspace_progress(None, row, scope, {"state": "pending", "workspace_progress": [
            {"id": wid, "name": "workspace", "phase": "completed", "completed_recovery_ids": []}]}, "project")
    with pytest.raises(Conflict):
        saga._record_repository_progress(None, row, repositories, {"repository_progress": [
            {"id": rid, "phase": "deleted"}]}, set())
    with pytest.raises(Conflict):
        saga._record_repository_progress(None, row, repositories, {"repository_progress": [
            {"id": foreign, "phase": "checked"}]}, set())
    result = saga._build_progress(row, "reclaiming", detailed=True)
    assert result["workspaces"] == result["recovery_points"] == result["repositories"] == {"total": 1, "completed": 0}
    assert {item["step"] for item in result["items"]} == {"waiting"}
    assert "items" not in saga._build_progress(row, "reclaiming")


def test_preview_uses_scoped_ledger_and_provider_once_until_submit(monkeypatch):
    from datetime import datetime, timezone
    plugin = _configure(monkeypatch)
    owner, token, reviewer, outsider, outsider_token = _users()
    project = F.make_project(owner_user_id=owner.id)
    foreign = F.make_project(owner_user_id=outsider.id)
    project_id = str(project.id)
    workspace_id = str(uuid4())
    point_id = str(uuid4())
    workspace = {"id": workspace_id, "version": 5, "owner_user_id": owner.id,
                 "state": "stopped", "recovery_points": [{"id": point_id, "version": 2}]}
    old = plugin.call_plugin_api
    calls = []
    def scope_provider(plugin_id, api_name, payload, *args, **kwargs):
        if api_name in {"workspace.project_delete.inspect", "scm.project_delete.inspect"}:
            calls.append(api_name)
        if api_name == "workspace.project_delete.inspect" and payload["project_id"] == project_id:
            return {"project_id": project_id, "workspaces": [workspace],
                    "display": [{"id": workspace_id, "name": "实际工作区", "observed_physical_bytes": "1073"}]}
        return old(plugin_id, api_name, payload, *args, **kwargs)
    monkeypatch.setattr(plugin, "call_plugin_api", scope_provider)
    common = dict(owner_plugin_id="training-workspace", user_id=owner.id, workspace_id=workspace_id,
                  resource_kind="workspace_volume")
    alloc = F.get_model("StorageAllocation").objects.create(id=uuid4(), reservation_id=uuid4(), idempotency_key=str(uuid4()),
                      project_id=project.id, logical_bytes=20 << 30, state="active", **common)
    F.get_model("StorageAllocation").objects.create(id=uuid4(), reservation_id=uuid4(), idempotency_key=str(uuid4()),
                      project_id=foreign.id, logical_bytes=100 << 30, state="active", **common)
    F.get_model("StorageUsageCurrent").objects.create(id=uuid4(), idempotency_key=str(uuid4()), usage_key=str(uuid4()),
        project_id=project.id, allocation_id=alloc.id, generation=2, logical_bytes=1 << 30, physical_bytes=1073,
        charged_logical_bytes=0, charged_inodes=0, accounting_complete=True, measured_at=datetime.now(timezone.utc), **common)
    client = Client()
    url = f"/api/plugins/training-core/projects/{project_id}"
    preview = _body(get_with_token(client, url + "/delete-preview", token=token))
    assert preview["blockers"] == []
    groups = {group["key"]: group for group in preview["groups"]}
    assert groups["workspaces"]["items"] == [{"id": workspace_id, "name": "实际工作区"}]
    assert groups["recovery_points"]["count"] == 1
    assert preview["storage"] == {"logical_bytes": str(20 << 30), "allocated_bytes": str(20 << 30),
         "reserved_bytes": "0", "unallocated_usage_bytes": "0", "uncertain_usage_bytes": "0",
         "physical_release_known": False, "observed_physical_bytes": "1073", "scope_confirmed": True, "workspace_count": 1}
    request = _body(post_json(client, url + "/delete", {"preview_token": preview["preview_token"]}, token=token))
    intent = F.get_model("ProjectDeletionIntent").objects.get(approval_id=request["approval_id"])
    assert intent.scope_json["workspaces"] == [workspace]
    assert calls == ["workspace.project_delete.inspect", "scm.project_delete.inspect"]
    assert type(alloc).objects.get(pk=alloc.pk).state == "active"
    assert intent.state == "review_pending"
    host = GuardRequest.objects.get(id=request["approval_id"])
    GuardAssignment.objects.create(stage=host.stages.get(revision=host.revision), user_id=reviewer.id, kind="dynamic")
    decide_plugin_operation_approval(approval_id=str(host.id), owner_plugin_id="training-core",
                                    user_id=reviewer.id, approved=False)
    from backend.services import project_deletion_saga as saga
    from src.apps.plugin.core.invocation import InvocationContextManager, create_invocation_context
    invocation = create_invocation_context(caller_plugin_id="system", target_plugin_id="training-core",
        capability="scheduler", callable_name="training_core.project_deletion_reconcile")
    with InvocationContextManager(invocation):
        saga.reconcile(plugin, {})
    intent.refresh_from_db()
    assert intent.state == "done_failure"
    assert type(alloc).objects.get(pk=alloc.pk).state == "active"


def test_preview_does_not_broaden_native_reclaim_for_nonmember_superuser(monkeypatch):
    from training_core_test_security import bootstrap_super_admin
    plugin = _configure(monkeypatch)
    owner, _, _, _, _ = _users()
    administrator, token = bootstrap_super_admin(username="preview-global-admin")
    assert administrator.id != owner.id
    project = F.make_project(owner_user_id=owner.id)
    project_id = str(project.id)
    url = f"/api/plugins/training-core/projects/{project_id}/delete-preview"
    client = Client()
    plain = _body(get_with_token(client, url, token=token))
    assert plain["preview_token"] and plain["blockers"] == []
    old = plugin.call_plugin_api
    workspace_id = str(uuid4())
    def scope_provider(plugin_id, api_name, payload, *args, **kwargs):
        if api_name == "workspace.project_delete.inspect":
            return {"project_id": project_id, "workspaces": [{"id": workspace_id, "version": 1,
                     "owner_user_id": owner.id, "state": "stopped", "recovery_points": []}],
                    "display": [{"id": workspace_id, "name": "用户工作区", "observed_physical_bytes": None}]}
        return old(plugin_id, api_name, payload, *args, **kwargs)
    monkeypatch.setattr(plugin, "call_plugin_api", scope_provider)
    physical = _body(get_with_token(client, url, token=token))
    assert physical["preview_token"] is None and physical["blockers"]
    assert not F.get_model("ProjectDeletionIntent").objects.filter(project_id=project.id).exists()
