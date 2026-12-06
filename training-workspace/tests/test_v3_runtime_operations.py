from __future__ import annotations

from datetime import datetime, timedelta, timezone
import json
from uuid import uuid4

import pytest

from test_v3_lifecycle import _create_payload, _host


def _start_cleanup(host):
    from backend.repositories.runtime_start_cleanup import WorkspaceRuntimeStartCleanupRepository
    return WorkspaceRuntimeStartCleanupRepository(host.context().data)


def test_active_enterprise_provider_alone_enables_managed_broker_models() -> None:
    """Provider Base URL is the managed enterprise endpoint; no inert global switch."""
    from backend.services.runtime_operations import _inference_models

    workspace_id = "123e4567-e89b-12d3-a456-426614174000"
    models = _inference_models(
        ({
            "protocol": "openai_chat",
            "base_url": "https://ai.company.example/v1",
            "models_json": ["company-gpt"],
        },),
        workspace_id=workspace_id,
    )

    assert models is not None
    assert models["SM_WORKSPACE_INFERENCE_ENDPOINT"] == (
        f"http://sm-inference-broker:8181/v1/workspaces/{workspace_id}"
    )
    assert models["SM_WORKSPACE_INFERENCE_EGRESS_HOSTS"] == "ai.company.example"

pytestmark = pytest.mark.unit


def _defaults() -> dict[str, object]:
    return {
        "cpu_weight": 100, "memory_high_percent": 80, "memory_swap_max_bytes": 0,
        "pids_max": 256, "nofile_max": 1024, "inodes_logical_limit": 10000,
        "single_file_bytes": 1024**3, "tmpfs_bytes": 1024**2, "uid": 1000, "gid": 1000,
        "io": {
            "read_bps": 104857600,
            "write_bps": 52428800,
            "read_iops": 5000,
            "write_iops": 2500,
        },
        "network": {
            "egress_bps": 20971520,
            "max_connections": 64,
            "dns_policy": "allowlist",
            "allowed_hosts": ["panel.example.test"],
            "allowed_ports": [443],
        },
        "container_port": 8080, "image_pull_policy": "if_not_present",
        "panel_public_url": "https://panel.example.test",
        "panel_ca_secret_ref": "plugin-secret://training-workspace/panel/ca",
    }


def test_runtime_extension_manifest_uses_only_signed_plugin_objects_and_allowlisted_downloads() -> None:
    from backend.services.runtime_operations import WorkspaceRuntimeOperationService

    workspace_id, project_id = str(uuid4()), str(uuid4())

    class Repository:
        def extension_runtime_facts(self, workspace):
            assert workspace["id"] == workspace_id
            return {
                "sources": ({
                    "id": str(uuid4()), "name": "company-extensions", "state": "active",
                    "artifact_prefix": "minio-object://training-workspace/extensions",
                    "public_key_ref": "plugin-secret://training-workspace/extension-signing/company",
                },),
                "policies": ({
                    "id": str(uuid4()), "project_id": None, "state": "active", "revision": 1,
                    "extensions_json": [{
                        "extension_id": "vendor.safe", "version": "1.2.3", "sha256": "a" * 64,
                        "artifact_ref": "minio-object://training-workspace/extensions/vendor.safe.vsix",
                        "signature_ref": "minio-object://training-workspace/extensions/vendor.safe.vsix.sig",
                        "capabilities": ["chat"],
                    }],
                },),
                "installations": (),
            }

    service = object.__new__(WorkspaceRuntimeOperationService)
    service._repository = Repository()
    service._presign_extension_artifact = lambda key: f"https://objects.example.test/{key}?ticket=one"
    service._extension_artifact_is_verified = lambda key: key in {
        "managed-extensions/company-extensions/" + "a" * 64 + ".vsix",
        "managed-extensions/company-extensions/" + "a" * 64 + ".sig",
    }
    environment, secret_files = service._extension_environment(
        workspace={"id": workspace_id, "project_id": project_id},
        allowed_hosts=("objects.example.test",), allowed_ports=(443,),
    )

    import json
    entries = json.loads(environment["SM_WORKSPACE_EXTENSION_MANIFEST_JSON"])
    assert entries == [{
        "artifact_url": "https://objects.example.test/managed-extensions/company-extensions/" + "a" * 64 + ".vsix?ticket=one",
        "extension_id": "vendor.safe", "public_key_path": "/run/secrets/workspace-extension-keys/company-extensions.pem",
        "sha256": "a" * 64, "signature_url": "https://objects.example.test/managed-extensions/company-extensions/" + "a" * 64 + ".sig?ticket=one",
        "version": "1.2.3",
    }]
    assert secret_files == [{
        "secret_ref": "plugin-secret://training-workspace/extension-signing/company",
        "mount_path": "/run/secrets/workspace-extension-keys/company-extensions.pem",
        "mode": 0o400,
    }]


def test_runtime_extension_manifest_rejects_presigned_url_outside_runtime_egress_allowlist() -> None:
    from backend.exceptions import WorkspaceProtocolError
    from backend.services.runtime_operations import WorkspaceRuntimeOperationService

    service = object.__new__(WorkspaceRuntimeOperationService)
    service._presign_extension_artifact = lambda _key: "https://objects.example.test/file?ticket=one"
    with pytest.raises(WorkspaceProtocolError, match="outside egress"):
        service._presigned_extension_url("extensions/file", ("panel.example.test",), (443,))


def test_runtime_extension_manifest_applies_default_allow_and_deny_semantics() -> None:
    from backend.services.runtime_operations import WorkspaceRuntimeOperationService

    workspace_id, project_id = str(uuid4()), str(uuid4())
    def descriptor(extension_id: str, digest: str, mode: str) -> dict[str, object]:
        return {
            "extension_id": extension_id, "version": "1.2.3", "sha256": digest,
            "artifact_ref": f"minio-object://training-workspace/extensions/{extension_id}.vsix",
            "signature_ref": f"minio-object://training-workspace/extensions/{extension_id}.vsix.sig",
            "capabilities": ["chat"], "mode": mode,
        }

    default = descriptor("vendor.default", "a" * 64, "default")
    allowed = descriptor("vendor.allowed", "b" * 64, "allow")
    denied = descriptor("vendor.denied", "c" * 64, "deny")

    class Repository:
        def extension_runtime_facts(self, workspace):
            return {
                "sources": ({
                    "name": "company-extensions", "state": "active",
                    "artifact_prefix": "minio-object://training-workspace/extensions",
                    "public_key_ref": "plugin-secret://training-workspace/extension-signing/company",
                },),
                "policies": ({
                    "project_id": project_id, "state": "active", "revision": 7,
                    "extensions_json": [default, allowed, denied],
                },),
                "installations": ({
                    "id": str(uuid4()), "workspace_id": workspace_id,
                    "extension_id": allowed["extension_id"], "version": allowed["version"],
                    "sha256": allowed["sha256"], "artifact_ref": allowed["artifact_ref"],
                    "signature_ref": allowed["signature_ref"], "state": "pending_restart",
                },),
            }

    service = object.__new__(WorkspaceRuntimeOperationService)
    service._repository = Repository()
    service._presign_extension_artifact = lambda key: f"https://objects.example.test/{key}?ticket=one"
    service._extension_artifact_is_verified = lambda _key: True
    environment, _secret_files = service._extension_environment(
        workspace={"id": workspace_id, "project_id": project_id},
        allowed_hosts=("objects.example.test",), allowed_ports=(443,),
    )

    import json
    entries = json.loads(environment["SM_WORKSPACE_EXTENSION_MANIFEST_JSON"])
    assert [item["extension_id"] for item in entries] == ["vendor.allowed", "vendor.default"]
    assert entries[0]["installation_id"]
    assert "installation_id" not in entries[1]
    assert entries[0]["manifest_revision"] == "7"


def test_runtime_extension_manifest_removes_revoked_and_stale_desired_entries() -> None:
    from backend.services.runtime_operations import WorkspaceRuntimeOperationService

    workspace_id, project_id = str(uuid4()), str(uuid4())
    class Repository:
        def extension_runtime_facts(self, workspace):
            return {"sources": (), "policies": ({
                "project_id": project_id, "state": "active", "revision": 3,
                "extensions_json": [],
            },), "installations": ({
                "id": str(uuid4()), "extension_id": "vendor.old", "version": "1.0.0",
                "sha256": "a" * 64, "artifact_ref": "minio-object://training-workspace/extensions/old.vsix",
                "signature_ref": "minio-object://training-workspace/extensions/old.vsix.sig",
                "state": "revoked",
            },)}

    service = object.__new__(WorkspaceRuntimeOperationService)
    service._repository = Repository()
    environment, secret_files = service._extension_environment(
        workspace={"id": workspace_id, "project_id": project_id},
        allowed_hosts=(), allowed_ports=(),
    )
    assert json.loads(environment["SM_WORKSPACE_EXTENSION_MANIFEST_JSON"]) == []
    assert secret_files == []


@pytest.mark.parametrize('risk', [False, True])
def test_v3_runtime_stop_recovers_after_reconcile_released_the_binding(risk) -> None:
    from backend.repositories import (
        WorkspaceImageRolloutRepository,
        WorkspaceLifecycleRepository,
        WorkspaceRuntimeOperationRepository,
    )
    from backend.services.image_rollout import WorkspaceImageRolloutService
    from backend.services.lifecycle import WorkspaceLifecycleService
    from backend.services.runtime_operations import WorkspaceRuntimeOperationService

    host = _host()
    now = datetime(2026, 7, 17, 1, tzinfo=timezone.utc)
    workspace_id = str(uuid4())
    project_id = str(uuid4())
    pool_id = str(uuid4())
    previous_operation_id = str(uuid4())
    operation_id = str(uuid4())
    start_id, released_lease = str(uuid4()), str(uuid4())
    rows = host.gateway.declared_v3_models
    rows["Workspace"].rows.append({
        "id": workspace_id,
        "project_id": project_id,
        "owner_user_id": 7,
        "name": "released-stop-recovery",
        "state": "stopping",
        "desired_state": "stopped",
        "runtime_pool_id": pool_id,
        "runtime_template_version_id": str(uuid4()),
        "deleted_at": None,
        "version": 4,
    })
    rows["WorkspaceOperation"].rows.extend([
        {'id': start_id, 'workspace_id': workspace_id, 'actor_user_id': 7, 'kind': 'start',
            'state': 'succeeded', 'expected_workspace_version': 1, 'version': 1, 'result_json': {}},
        {
            "id": previous_operation_id,
            "workspace_id": workspace_id,
            "actor_user_id": 7,
            "kind": "stop",
            "state": "failed",
            "expected_workspace_version": 2,
            "attempts": 1,
            "version": 1,
            "updated_at": now - timedelta(minutes=1),
        },
        {
            "id": operation_id,
            "workspace_id": workspace_id,
            "actor_user_id": 7,
            "kind": "stop",
            "state": "pending",
            "expected_workspace_version": 3,
            "request_json": {"workspace_version": 3},
            "result_json": {},
            "attempts": 0,
            "version": 1,
            "updated_at": now,
        },
    ])
    rows["WorkspaceRuntimeBinding"].rows.append({
        "id": str(uuid4()),
        "workspace_id": workspace_id,
        "pool_id": pool_id,
        "placement_id": None,
        "lease_id": None,
        "runtime_operation_id": None,
        "runtime_state": "released",
        "sync_version": 2,
        "synced_at": now,
    })
    rows['WorkspaceReservation'].rows.append({'id': str(uuid4()), 'workspace_id': workspace_id,
        'operation_id': start_id, 'state': 'released', 'released_at': now, 'version': 1})

    class Capabilities:
        def __init__(self) -> None:
            self.revoked: list[tuple[str, str]] = []

        def revoke_workspace(self, candidate: str, *, reason: str, **_guard) -> None:
            self.revoked.append((candidate, reason))

    capabilities = Capabilities()
    stop_calls: list[dict[str, object]] = []
    service = WorkspaceRuntimeOperationService(
        WorkspaceRuntimeOperationRepository(host.context().data),
        lifecycle=WorkspaceLifecycleService(
            WorkspaceLifecycleRepository(host.context().data),
            clock=lambda: now,
        ),
        image_rollout=WorkspaceImageRolloutService(
            WorkspaceImageRolloutRepository(host.context().data)
        ),
        list_runtime_pools=lambda _actor: [],
        resolve_runtime_lease=lambda _workspace: {'workspace_id': workspace_id, 'lease_id': None,
            'fencing_epoch': 0, 'placement_version': 0, 'active': False, 'expires_at': None},
        resolve_runtime_absence=lambda candidate: {'workspace_id': candidate, 'absent': True},
        prepare_runtime=lambda request: request,
        start_runtime=lambda request: request,
        stop_runtime=lambda request: stop_calls.append(request) or request,
        cancel_runtime_start=lambda request: {'workspace_id': workspace_id, 'request_id': start_id,
            'state': 'cancelled', 'lease_id': released_lease, 'fencing_epoch': 1, 'placement_version': 1,
            'forced_with_unsaved_risk': risk},
        capability_service=capabilities,
        start_cleanup_repository=_start_cleanup(host),
        now=lambda: now,
        require_code_access=lambda _project, _user: 1,
        require_code_policy=lambda _workspace, _version: None,
    )

    result = service.process({
        "operation_id": operation_id,
        "workspace_id": workspace_id,
        "kind": "stop",
        "workspace_version": 4,
    })

    assert result["workspace"]["state"] == "stopped"
    assert result["operation"]["state"] == "succeeded"
    assert result["operation"]["result_json"] == {
        "runtime_absent": True,
        "forced_with_unsaved_risk": risk,
    }
    assert stop_calls == []
    assert capabilities.revoked == [(workspace_id, "workspace_stopped")]


def test_v3_runtime_start_retry_stop_and_delete_run_external_calls_between_cas_stages(
    monkeypatch,
) -> None:
    from backend.exceptions import WorkspaceConflictError
    from backend.repositories import (
        WorkspaceImageRolloutRepository,
        WorkspaceLifecycleRepository,
        WorkspaceRuntimeOperationRepository,
        WorkspaceStorageAccountingRepository,
    )
    from backend.services.capability import (
        workspace_capability_secret_ref,
        workspace_inference_capability_secret_ref,
    )
    from backend.services.image_rollout import WorkspaceImageRolloutService
    from backend.services.lifecycle import WorkspaceLifecycleService
    from backend.services.runtime_operations import WorkspaceRuntimeOperationService
    from backend.services.storage_accounting import WorkspaceStorageAccountingService

    host = _host()
    now = datetime(2026, 7, 17, 1, tzinfo=timezone.utc)
    template_id = str(uuid4())
    host.gateway.declared_v3_models["WorkspaceRuntimeTemplateVersion"].rows.append({
        "id": template_id, "name": "code-server", "version": 1, "repository_version": 1,
        "image_digest": "sha256:" + "a" * 64, "extension_digest": "sha256:" + "b" * 64,
        "architectures_json": ["x86_64"], "runtime_defaults_json": _defaults(),
        "config_schema_version": 1, "volume_schema_version": 1,
        "min_gateway_version": "1.0.0", "min_agent_version": "1.0.0", "min_protocol_version": 1,
        "sbom_ref": "minio-object://sbom/test", "signature_ref": "resource-release://sig/test",
        "release_key_id": "release-key", "attestation_hash": "c" * 64, "verified_at": now,
        "vulnerability_state": "clean", "rollout_state": "active", "canary_percent": 0,
        "rollback_target_id": None, "block_reason": "", "blocked_at": None,
        "published_at": now, "idempotency_key": "template:start",
    })
    lifecycle = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(host.context().data), clock=lambda: now
    )
    payload = _create_payload(now)
    payload["runtime_template_version_id"] = template_id
    created = lifecycle.create(payload)
    workspace_id, create_operation_id = created["workspace"]["id"], created["operation"]["id"]
    stopped = lifecycle.complete_create(
        operation_id=create_operation_id, workspace_id=workspace_id,
        expected_version=created["workspace"]["version"], result={"provisioned": True},
    )
    git = host.gateway.declared_v3_models["WorkspaceGitBinding"].rows[0]
    git.update({
        "state": "active", "https_clone_url": "https://git.example.test/team/repo.git",
        "ssh_clone_url": "ssh://git@git.example.test:2222/team/repo.git",
        "interactive_private_key_secret_ref": (
            f"plugin-secret://training-workspace/workspace-git/{workspace_id}-interactive"
        ),
        "snapshot_private_key_secret_ref": (
            f"plugin-secret://training-workspace/workspace-git/{workspace_id}-snapshot"
        ),
        "ssh_known_hosts_secret_ref": (
            f"plugin-secret://training-workspace/workspace-git/{workspace_id}-known-hosts"
        ),
            "deploy_key_state": "active",
            "default_branch": "main",
            "initial_commit": "a" * 40,
            "last_push_commit": "a" * 40,
    })
    legacy_provider_grant_id = str(uuid4())
    host.gateway.declared_v3_models["WorkspaceCredentialGrant"].rows.append({
        "id": str(uuid4()),
        "version": 1,
        "workspace_id": workspace_id,
        "project_id": stopped["workspace"]["project_id"],
        "user_id": 9,
        "code_repository_id": git["code_repository_id"],
        "provider_grant_id": legacy_provider_grant_id,
        "grant_kind": "oauth_shared",
        "scope": "write:repository",
        "token_hash": "d" * 64,
        "token_hash_prefix": "d" * 16,
        "refresh_secret_ref": "",
        "lease_id": str(uuid4()),
        "fencing_epoch": 1,
        "expires_at": now + timedelta(minutes=5),
        "residual_until": None,
        "revoked_at": None,
        "revoke_reason": "",
        "idempotency_key": "credential:legacy-runtime-test",
        "created_at": now,
        "updated_at": now,
    })
    requested = lifecycle.request_start(
        workspace_id=workspace_id, project_id=stopped["workspace"]["project_id"],
        actor_user_id=9, expected_version=stopped["workspace"]["version"], operation_id=str(uuid4()),
        idempotency_key="workspace-start:runtime",
        allow_project_admin=True,
    )
    task = {
        "operation_id": requested["operation"]["id"], "workspace_id": workspace_id,
        "kind": "start", "workspace_version": requested["workspace"]["version"],
    }
    operation_id = task['operation_id']
    pool = {
        "id": stopped["workspace"]["runtime_pool_id"], "name": "pool",
        "target_kind": "panel_local", "storage_mode": "shared",
        "architectures": ["x86_64"], "health": "healthy", "draining": False, "available": True,
    }
    placement_id, lease_id = str(uuid4()), str(uuid4())
    summary = {
        "workspace_id": workspace_id, "placement_id": placement_id, "lease_id": lease_id,
        "fencing_epoch": 2, "placement_version": 3, "state": "active",
        "expires_at": (now + timedelta(hours=1)).isoformat(),
    }

    class Capabilities:
        def __init__(self):
            self.revoked: list[tuple[str, str]] = []
            self.issue_attempts = 0

        def issue(self, **kwargs):
            self.issue_attempts += 1
            if self.issue_attempts == 1:
                raise RuntimeError("secret backend unavailable")
            secret_ref = (
                workspace_inference_capability_secret_ref(workspace_id, operation_id)
                if kwargs.get("audience") == "inference"
                else workspace_capability_secret_ref(workspace_id, operation_id)
            )
            return {
                "secret_ref": secret_ref,
                "lease_id": lease_id, "fencing_epoch": 2,
            }

        def revoke_workspace(self, *_args, **_kwargs):
            self.revoked.append((_args[0], _kwargs["reason"]))
            return None

    capabilities = Capabilities()
    prepare_calls: list[dict[str, object]] = []
    delete_calls: list[dict[str, object]] = []
    revoked_keys: list[dict[str, object]] = []
    legacy_revokes: list[dict[str, object]] = []
    deleted_secrets: list[tuple[str, str]] = []
    storage_actors: list[dict[str, object]] = []
    storage_accounting = WorkspaceStorageAccountingService(
        WorkspaceStorageAccountingRepository(host.context().data),
        reserve=lambda *_args: {},
        commit=lambda *_args: {},
        release=lambda *_args: {},
        publish=lambda *_args: {},
        summary=lambda *_args: {},
        clock=lambda: now,
    )
    monkeypatch.setattr(
        storage_accounting,
        "assert_writable",
        lambda _facts, *, actor, allow_pristine, allow_stale_volume_recheck: (
            storage_actors.append({
                **dict(actor),
                "allow_pristine": allow_pristine,
                "allow_stale_volume_recheck": allow_stale_volume_recheck,
            })
        ),
    )

    def prepare_runtime(request):
        prepare_calls.append(request)
        return {**summary, "state": "acquiring"}

    def delete_volume(request):
        delete_calls.append(request)
        return {
            "workspace_id": request["workspace_id"],
            "volume_ref": request["volume_ref"],
            "deleted": True,
        }

    service = WorkspaceRuntimeOperationService(
        WorkspaceRuntimeOperationRepository(host.context().data),
        lifecycle=lifecycle,
        image_rollout=WorkspaceImageRolloutService(
            WorkspaceImageRolloutRepository(host.context().data)
        ),
        list_runtime_pools=lambda _actor: [pool],
        resolve_runtime_lease=lambda _workspace: {
            "workspace_id": workspace_id, "lease_id": lease_id, "fencing_epoch": 2,
            "placement_version": 3, "active": True,
            "expires_at": (now + timedelta(hours=1)).isoformat(),
        },
        prepare_runtime=prepare_runtime,
        resolve_runtime_absence=lambda candidate: {'workspace_id': candidate, 'absent': True},
        start_runtime=lambda request: dict(summary),
        stop_runtime=lambda _request: {
            **summary, "state": "stopped", "forced_with_unsaved_risk": False,
        },
        cancel_runtime_start=lambda request: request,
        capability_service=capabilities,
        start_cleanup_repository=_start_cleanup(host),
            delete_volume=delete_volume,
                revoke_deploy_key=lambda value: revoked_keys.append(value) or {
                    'grant_id': str(uuid4()),
                    'code_repository_id': value['code_repository_id'],
                    'consumer_resource_id': value['consumer_resource_id'],
                    "purpose": value["purpose"],
                    'access': 'write' if value['purpose'] == 'interactive_git' else 'read',
                    'fingerprint': 'SHA256:public', 'ssh_known_hosts': 'pinned-host-key',
                    "state": "revoked",
                },
                revoke_legacy_credential=lambda value: (
                    legacy_revokes.append(value)
                    or {
                        "grant_id": value["grant_id"],
                        "revoked": True,
                        "revoked_at": now,
                        "residual_until": now,
                    }
                ),
            delete_secret=lambda namespace, key: deleted_secrets.append((namespace, key)) or True,
        storage_accounting=storage_accounting,
        now=lambda: now,
        require_code_access=lambda _project, _user: 1,
        require_code_policy=lambda _workspace, _version: None,
    )

    template = host.gateway.declared_v3_models["WorkspaceRuntimeTemplateVersion"].rows[0]
    template["vulnerability_state"] = "critical"
    with pytest.raises(WorkspaceConflictError, match="verification"):
        service.process(task)
    assert prepare_calls == []
    host.gateway.declared_v3_models["WorkspaceRuntimeTemplateVersion"].rows[0][
        "vulnerability_state"
    ] = "clean"
    with pytest.raises(RuntimeError, match="secret backend unavailable"):
        service.process(task)
    binding = host.gateway.declared_v3_models["WorkspaceRuntimeBinding"].rows[0]
    assert binding["runtime_state"] == "acquiring"
    pool["available"] = False
    result = service.process(task)

    assert result["workspace"]["state"] == "running"
    assert result["operation"]["state"] == "succeeded"
    assert legacy_revokes == [{
        "actor": {"user_id": 9},
        "project_id": stopped["workspace"]["project_id"],
        "workspace_id": workspace_id,
        "grant_id": legacy_provider_grant_id,
        "fencing_epoch": 1,
        "reason": "workspace migrated to SSH deploy keys",
    }]
    verified_git = host.gateway.declared_v3_models[
        "WorkspaceGitBinding"
    ].rows[0]
    assert verified_git["deploy_key_state"] == "verified"
    legacy_grant = host.gateway.declared_v3_models[
        "WorkspaceCredentialGrant"
    ].rows[0]
    assert legacy_grant["revoked_at"] == now
    assert legacy_grant["revoke_reason"] == "migrated_to_ssh_deploy_key"
    assert storage_actors
    assert all(actor["user_id"] == 9 for actor in storage_actors)
    assert all(actor["allow_pristine"] is True for actor in storage_actors)
    assert all(
        actor["allow_stale_volume_recheck"] is True
        for actor in storage_actors
    )
    binding = host.gateway.declared_v3_models["WorkspaceRuntimeBinding"].rows[0]
    assert binding["runtime_state"] == "active"
    assert binding["sync_version"] == 3
    assert binding["runtime_operation_id"] == task["operation_id"]
    assert prepare_calls[-1]["spec"]["secret_files"] == [
        {
            "secret_ref": workspace_capability_secret_ref(workspace_id, operation_id),
            "mount_path": "/run/secrets/workspace-capability", "mode": 0o400,
        },
        {
            "secret_ref": workspace_inference_capability_secret_ref(workspace_id, operation_id),
            "mount_path": "/run/secrets/workspace-inference-capability", "mode": 0o400,
        },
        {
            "secret_ref": (
                f"plugin-secret://training-workspace/workspace-git/{workspace_id}-interactive"
            ),
            "mount_path": "/run/secrets/workspace-git/id_ed25519", "mode": 0o400,
        },
        {
            "secret_ref": (
                f"plugin-secret://training-workspace/workspace-git/{workspace_id}-known-hosts"
            ),
            "mount_path": "/run/secrets/workspace-git/known_hosts", "mode": 0o400,
        },
        {
            "secret_ref": "plugin-secret://training-workspace/panel/ca",
            "mount_path": "/run/secrets/panel-public-ca.pem", "mode": 0o400,
        },
    ]
    runtime_spec = prepare_calls[-1]["spec"]
    assert runtime_spec["environment"] == {
        "SM_PANEL_PUBLIC_URL": "https://panel.example.test",
        "SM_RUNTIME_IDLE_TIMEOUT_SECONDS": "1800",
    }
    assert runtime_spec["plugin_environment"] == {
        "SM_WORKSPACE_PROJECT_ID": stopped["workspace"]["project_id"],
        "SM_WORKSPACE_GIT_REPOSITORY_ID": git["code_repository_id"],
        "SM_WORKSPACE_GIT_DEFAULT_BRANCH": "main",
        "SM_WORKSPACE_GIT_CHECKOUT_COMMIT": "a" * 40,
        "SM_WORKSPACE_GIT_REMOTE_URL": "ssh://git@git.example.test:2222/team/repo.git",
        "SM_WORKSPACE_GIT_AUTHOR_NAME": "Tenon User 7",
        "SM_WORKSPACE_GIT_AUTHOR_EMAIL": "user-7@users.noreply.localhost",
    }

    stopping = lifecycle.request_stop(
        workspace_id=workspace_id, project_id=stopped["workspace"]["project_id"],
        actor_user_id=7, expected_version=result["workspace"]["version"], operation_id=str(uuid4()),
        idempotency_key="workspace-stop:runtime",
    )
    stopped_result = service.process({
        "operation_id": stopping["operation"]["id"], "workspace_id": workspace_id,
        "kind": "stop", "workspace_version": stopping["workspace"]["version"],
    })
    deleting = lifecycle.request_delete(
        workspace_id=workspace_id, project_id=stopped["workspace"]["project_id"],
        actor_user_id=7, expected_version=stopped_result["workspace"]["version"], operation_id=str(uuid4()),
        idempotency_key="workspace-delete:runtime",
    )
    deleted_result = service.process({
        "operation_id": deleting["operation"]["id"], "workspace_id": workspace_id,
        "kind": "delete", "workspace_version": deleting["workspace"]["version"],
    })

    assert stopped_result["workspace"]["state"] == "stopped"
    assert deleted_result["workspace"]["state"] == "deleted"
    assert capabilities.revoked == [(workspace_id, "workspace_stopped")]
    assert len(delete_calls) == 1
    assert {item["purpose"] for item in revoked_keys} == {
        "interactive_git",
        "training_snapshot",
    }
    assert deleted_secrets == [
        ("workspace-git", f"{workspace_id}-interactive"),
        ("workspace-git", f"{workspace_id}-snapshot"),
        ("workspace-git", f"{workspace_id}-known-hosts"),
    ]
    assert delete_calls[0]["volume_ref"] == created["workspace"]["volume_ref"]
    assert host.gateway.declared_v3_models["WorkspaceRuntimeBinding"].rows[0][
        "runtime_state"
    ] == "released"


def test_v3_runtime_renewal_and_dispatch_use_binding_sync_version() -> None:
    from backend.repositories import WorkspaceRuntimeOperationRepository
    from backend.services.runtime_operations import (
        WorkspaceRuntimeRenewalDispatchService,
        WorkspaceRuntimeRenewalService,
    )

    host = _host()
    now = datetime(2026, 7, 17, 1, tzinfo=timezone.utc)
    workspace_id, pool_id, lease_id, placement_id = (str(uuid4()) for _ in range(4))
    host.gateway.declared_v3_models["Workspace"].rows.append({
        "id": workspace_id, "project_id": str(uuid4()), "owner_user_id": 7, "name": "workspace",
        "state": "running", "desired_state": "running", "runtime_pool_id": pool_id,
        "runtime_template_version_id": str(uuid4()), "resource_class": "cpu-small",
        "idle_timeout_seconds": 1800, "max_runtime_seconds": 43200,
        "volume_ref": f"workspace-volume://{workspace_id}", "storage_logical_bytes": 0,
        "last_activity_at": now, "last_started_at": now, "idle_deadline": now + timedelta(minutes=30),
        "max_run_deadline": now + timedelta(hours=12), "stopped_at": None, "deleted_at": None,
        "version": 1, "idempotency_key": "workspace:renewal",
    })
    host.gateway.declared_v3_models["WorkspaceRuntimeBinding"].rows.append({
        "id": str(uuid4()), "workspace_id": workspace_id, "pool_id": pool_id,
        "placement_id": placement_id, "lease_id": lease_id, "runtime_operation_id": str(uuid4()),
        "pool_name": "pool", "pool_target_kind": "panel_local", "pool_storage_mode": "shared",
        "placement_version": 3, "runtime_state": "active", "sync_version": 4,
        "synced_at": now, "idempotency_key": "binding:renewal",
    })
    repository = WorkspaceRuntimeOperationRepository(host.context().data)
    dispatched: list[dict[str, object]] = []
    assert WorkspaceRuntimeRenewalDispatchService(
        repository, dispatch_renewal=dispatched.append
    ).run() == 1
    expires_at = (now + timedelta(hours=1)).isoformat()
    result = WorkspaceRuntimeRenewalService(
        repository,
        resolve_runtime_lease=lambda _workspace: {
            "workspace_id": workspace_id, "lease_id": lease_id, "fencing_epoch": 2,
            "placement_version": 3, "active": True, "expires_at": expires_at,
        },
        renew_runtime=lambda _request: {
            "workspace_id": workspace_id, "placement_id": placement_id, "lease_id": lease_id,
            "fencing_epoch": 2, "placement_version": 3, "state": "active", "expires_at": expires_at,
        },
        now=lambda: now,
    ).process(dispatched[0])

    assert result["state"] == "renewed"
    assert host.gateway.declared_v3_models["WorkspaceRuntimeBinding"].rows[0]["sync_version"] == 5


@pytest.mark.parametrize(
    ("panel_url", "allowed_hosts", "allowed_ports", "accepted"),
    (
        ("https://panel.example.test:8443", ["panel.example.test"], [8443], True),
        ("http://127.0.0.1:8000", ["127.0.0.1"], [8000], True),
        ("http://localhost", ["localhost"], [80], True),
        ("http://panel.example.test", ["panel.example.test"], [80], False),
        ("https://panel.example.test", ["other.example.test"], [443], False),
    ),
)
def test_v3_runtime_template_panel_url_is_explicitly_allowlisted(
    panel_url, allowed_hosts, allowed_ports, accepted,
) -> None:
    from backend.exceptions import WorkspaceProtocolError
    from backend.services.runtime_operations import _template

    defaults = _defaults()
    defaults["panel_public_url"] = panel_url
    defaults["network"] = {
        "egress_bps": 20971520,
        "max_connections": 64,
        "dns_policy": "allowlist",
        "allowed_hosts": allowed_hosts,
        "allowed_ports": allowed_ports,
    }
    template = {
        "rollout_state": "active", "vulnerability_state": "clean",
        "image_digest": "sha256:" + "a" * 64,
        "extension_digest": "sha256:" + "b" * 64,
        "sbom_ref": "minio-object://sbom/test",
        "signature_ref": "resource-release://sig/test",
        "architectures_json": ["x86_64"], "runtime_defaults_json": defaults,
    }
    pool = {"architectures": ["x86_64"]}

    if accepted:
        _template(template, pool)
    else:
        with pytest.raises(WorkspaceProtocolError, match="Panel URL"):
            _template(template, pool)


def test_v3_runtime_panel_origin_explicitly_uses_stable_http_port() -> None:
    from backend.services.runtime_operations import _runtime_panel_origin

    assert _runtime_panel_origin("http://localhost") == "http://localhost:80"
    assert _runtime_panel_origin("http://localhost:80") == "http://localhost:80"
    assert _runtime_panel_origin("https://panel.example.test") == "https://panel.example.test"


@pytest.mark.parametrize(
    "panel_url",
    (
        "https://panel.example.test/untrusted/path",
        "https://panel.example.test/?next=https://evil.example.test",
        "https://user:password@panel.example.test",
        "ftp://panel.example.test",
    ),
)
def test_v3_runtime_panel_origin_rejects_non_origin_values(panel_url: str) -> None:
    from backend.exceptions import WorkspaceProtocolError
    from backend.services.runtime_operations import _runtime_panel_origin

    with pytest.raises(WorkspaceProtocolError, match="Panel URL"):
        _runtime_panel_origin(panel_url)
