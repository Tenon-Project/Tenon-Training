"""Real Django plugin route + database + Guard dispatch integration (no Docker)."""
from __future__ import annotations

import json
from uuid import uuid4
import pytest

pytestmark = [pytest.mark.e2e, pytest.mark.django_db(transaction=True)]


def _enable_plugin(plugin_id):
    from src.apps.plugin.core.manager import plugin_manager, PermissionNotApprovedError
    from src.apps.plugin.permissions import get_manifest_approval_ids
    from src.tests.plugin_modules import resolve_plugin_dir

    path = resolve_plugin_dir(plugin_id)
    manifest = plugin_manager._loader.load_manifest(str(path))
    record = plugin_manager._sync_manifest_to_db(manifest, path.name, sandbox_disabled=False)
    record.approved_permissions = get_manifest_approval_ids(manifest)
    record.status = "enabled"
    record.sandbox_confirmed = True
    record.save(update_fields=["approved_permissions", "status", "sandbox_confirmed", "updated_at"])
    try:
        return plugin_manager.load_plugin(plugin_id)
    except PermissionNotApprovedError:
        record.refresh_from_db()
        record.approved_permissions = get_manifest_approval_ids(record.manifest)
        record.status = "enabled"
        record.save(update_fields=["approved_permissions", "status", "updated_at"])
        return plugin_manager.load_plugin(plugin_id)


def _user(admin):
    from src.apps.permission_manager.models import PermissionGroup, UserGroupMembership
    from src.apps.user_manager.models import User
    from src.util.jwtUtils import generate_access_token
    suffix = uuid4().hex[:8]
    from src.util.passwordUtils import encrypt_password
    password, salt = encrypt_password("EnvironmentFixture@2026")
    user = User.objects.create(userName="env-http-"+suffix, realName="Env fixture "+suffix,
                               email=suffix+"@example.test", disable=False, isNewUser=False,
                               password=password, passwordSalt=salt)
    if admin:
        role, _ = PermissionGroup.objects.get_or_create(key="super_admin", defaults={
            "name": "超级管理员", "name_key":"permission.group.superAdmin", "disable":False, "builtin":True})
        UserGroupMembership.objects.create(user=user, group=role)
    return user, {"HTTP_AUTHORIZATION": "Bearer "+generate_access_token(user.id, user.userName)}


def test_environment_live_http_guard_and_role_gate(client, workspace_database, monkeypatch):
    from backend.services.environment_legacy import LEGACY_GLOBAL_RESOURCES
    from test_environment import config
    from test_v3_image_rollout import _runtime_defaults
    from src.apps.core.guard.models import GuardConfirmation, GuardPolicyOverride, GuardOutbox
    from src.apps.core.guard.services.dispatch import dispatch_due
    from django.utils import timezone
    from src.apps.plugin.core.manager import plugin_manager
    from src.plugin_sdk.runtime import bind_plugin, bind_context
    from src.apps.plugin.core.invocation import InvocationContextManager, create_invocation_context

    _enable_plugin("training-core")
    plugin = _enable_plugin("training-workspace")
    admin, headers = _user(True)
    viewer, viewer_headers = _user(False)
    # Simulate a pre-existing *already verified* signed release on the isolated
    # database. Signing/authenticity itself is exercised by separate legacy
    # release verifier tests, not synthesized as a new managed build here.
    legacy = workspace_database["WorkspaceRuntimeTemplateVersion"].objects.create(
        name="signed-e2e", version=1, image_digest="sha256:"+"a"*64,
        extension_digest="sha256:"+"b"*64, architectures_json=["x86_64"],
        runtime_defaults_json=_runtime_defaults(),
        sbom_ref="minio-object://fixture/sbom.json", signature_ref="resource-release://fixture/signed-e2e",
        release_key_id="fixture", attestation_hash="3"*64, verified_at=timezone.now(),
        vulnerability_state="clean", rollout_state="active",
    )
    path="/api/plugins/training-workspace/admin/environment/"
    try:
        assert client.get(path+"draft", **viewer_headers).status_code == 403
        # Trigger normal worker's import entry via its own plugin context.
        from importlib import import_module
        legacy_service = import_module("plugins.training-workspace.backend.services.environment_legacy")
        invocation = create_invocation_context(caller_plugin_id="training-workspace",
            target_plugin_id="training-workspace", capability="plugin.worker",
            callable_name="training_workspace.environment_legacy", actor_user_id=admin.id)
        with InvocationContextManager(invocation), bind_plugin(plugin), bind_context(plugin._bound_sdk_context()):
            revision = legacy_service.seed_legacy_environment(plugin._bound_sdk_context().data, admin.id)
        assert revision
        snapshot=client.get(path+"draft", **headers)
        assert snapshot.status_code==200, snapshot.content
        baseline=snapshot.json()["data"]
        assert baseline["active_revision_id"]==revision
        assert baseline["history"][0]["resources"]==LEGACY_GLOBAL_RESOURCES
        assert baseline["targets"][0]["image_digest"]==legacy.image_digest
        response=client.put(path+"draft", data=json.dumps(config()), content_type="application/json",
                            HTTP_IF_MATCH=str(baseline["draft_seq"]), **headers)
        assert response.status_code==200,response.content
        saved=response.json()["data"]
        # Personal preset's actual MEDIUM build policy requires a real click,
        # not a password/MFA step-up. For apply/rollback only, the isolated test
        # uses an explicit fixture override to exercise the same real outbox.
        from src.apps.core.guard.services import policy as guard_policy
        from src.apps.core.guard.services import routing as guard_routing
        monkeypatch.setattr(guard_policy, "get_preset", lambda: "personal")
        monkeypatch.setattr(guard_routing, "get_preset", lambda: "personal")
        kind="plugin:training-workspace/environment_change"
        for risk in (1,2,3,4):
            GuardPolicyOverride.objects.create(kind_id=kind, risk=risk, policy={
                "outcome":"confirm", "confirm_strength":"click", "cooldown_seconds":0,
                "step_up_required":False,
            })
        body={"action":"build","request_id":str(uuid4()),"draft_hash":saved["draft_hash"],
              "base_revision_id":revision,"options":{}}
        response=client.post(path+"changes", data=json.dumps(body), content_type="application/json",
                              HTTP_IDEMPOTENCY_KEY=body["request_id"], **headers)
        assert response.status_code==202,response.content
        state=response.json()["data"]
        assert state["state"]=="challenged"
        assert not workspace_database["WorkspaceEnvBuild"].objects.exists()
        confirmation_row = GuardConfirmation.objects.get(id=state["guard_id"], actor_user_id=admin.id)
        assert confirmation_row.kind_id == "plugin:training-workspace/environment_build"
        assert not confirmation_row.step_up_required and confirmation_row.mfa_required is False
        assert workspace_database["WorkspaceEnvRequest"].objects.get(key=body["request_id"]).guard_kind == confirmation_row.kind_id
        # The HTTP API must enforce ownership and request permission independently.
        assert client.get(path+"requests/"+body["request_id"], **viewer_headers).status_code == 403
        confirmation=client.post("/api/guard/confirm/"+state["guard_id"], data="{}",
                                 content_type="application/json", **headers)
        assert confirmation.status_code==200,confirmation.content
        assert GuardOutbox.objects.filter(guard_id=state["guard_id"]).exists()
        dispatch_due()
        result=client.get(path+"requests/"+body["request_id"], **headers)
        assert result.status_code==200,result.content
        assert result.json()["data"]["state"]=="succeeded",result.content
        build=workspace_database["WorkspaceEnvBuild"].objects.get(request_id=body["request_id"])
        assert build.state=="running" and str(build.base_revision_id)==revision
        assert workspace_database["WorkspaceEnvAttempt"].objects.filter(build_id=build.id).count()==2
        # Freeze a *fixture* equivalent to a checked managed partial build, then
        # exercise actual HTTP, Guard, transactions, revision pointer and history.
        # Live builder/registry verification is independently tested by the host
        # admission and isolated builder suites; we substitute that sole I/O
        # boundary here, not the Guard, repository or route.
        from backend.services.environment import EnvironmentRecipe
        recipe=EnvironmentRecipe.parse(config())
        managed=workspace_database["WorkspaceRuntimeTemplateVersion"].objects.create(
            name="managed-e2e",version=1,image_digest="sha256:"+"c"*64,
            extension_digest="sha256:"+"d"*64,architectures_json=["arm64"],
            runtime_defaults_json=_runtime_defaults(), origin="environment_builder",
            recipe_hash=recipe.digest,base_image_digest="sha256:"+"b"*64,
            lock_ref="minio-object://fixture/packages",scan_ref="minio-object://fixture/scan",
            startup_digest="sha256:"+"e"*64,sbom_ref="minio-object://fixture/sbom",
            vulnerability_state="clean",rollout_state="draft",verified_at=timezone.now(),
        )
        attempts=workspace_database["WorkspaceEnvAttempt"].objects.filter(build_id=build.id)
        attempts.filter(arch="arm64").update(state="succeeded",artifact_id=managed.id,image_digest=managed.image_digest)
        attempts.filter(arch="loongarch64").update(state="failed")
        build.state="partial";build.save(update_fields=["state"])
        observed=[]
        from types import SimpleNamespace
        runtime_port=import_module("plugins.training-workspace.backend.runtime_host")
        monkeypatch.setattr(runtime_port,"workspace_runtime_host",lambda _plugin:SimpleNamespace(
            check_runtime_image=lambda value:{"admitted":True,**value},
            verify_runtime_image=lambda value:observed.append(value) or {"verified":True,**value},
        ))
        def guarded(action,base,options):
            current=client.get(path+"draft",**headers).json()["data"]
            command={"action":action,"base_revision_id":base,"draft_hash":current["draft_hash"],
                     "request_id":str(uuid4()),"options":options}
            response=client.post(path+"changes",data=json.dumps(command),content_type="application/json",
                                 HTTP_IDEMPOTENCY_KEY=command["request_id"],**headers)
            assert response.status_code==202,response.content
            challenge=response.json()["data"]["guard_id"]
            assert client.post("/api/guard/confirm/"+challenge,data="{}",content_type="application/json",
                              **headers).status_code==200
            dispatch_due()
            result=client.get(path+"requests/"+command["request_id"],**headers)
            assert result.status_code==200,result.content
            assert result.json()["data"]["state"]=="succeeded",result.content
            return result.json()["data"]["result_id"]
        applied=guarded("apply",revision,{"build_id":str(build.id),"accepted":["arm64"],"confirm_partial":True})
        assert observed==[{"architecture":"arm64","image_digest":managed.image_digest}]
        applied_details=client.get(path+"revisions/"+applied,**headers)
        assert applied_details.status_code==200,applied_details.content
        mapped={t["arch"]:t["image_digest"] for t in applied_details.json()["data"]["targets"]}
        assert mapped=={"x86_64":legacy.image_digest,"arm64":managed.image_digest}
        restored=guarded("rollback",applied,{"target_id":revision})
        current=client.get(path+"draft",**headers).json()["data"]
        assert current["active_revision_id"]==restored and current["draft"] is None
        assert current["history"][0]["resources"]==LEGACY_GLOBAL_RESOURCES
        assert len(current["targets"])==1 and current["targets"][0]["image_digest"]==legacy.image_digest
    finally:
        # Only unload the isolated fixture's plugins; never alter a deployed host.
        plugin_manager.unload_plugin("training-workspace")
        plugin_manager.unload_plugin("training-core")
