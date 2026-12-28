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


@pytest.mark.parametrize("automatic", [False, True])
def test_v3_runtime_start_retry_stop_and_delete_run_external_calls_between_cas_stages(
    monkeypatch, automatic,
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
        {
            "secret_ref": f"resource-secret://package-proxy/{operation_id}",
            "mount_path": "/run/secrets/workspace-pip-netrc", "mode": 0o400,
        },
    ]
    runtime_spec = prepare_calls[-1]["spec"]
    assert runtime_spec["environment"] == {
        "SM_PANEL_PUBLIC_URL": "https://panel.example.test",
        "SM_RUNTIME_IDLE_TIMEOUT_SECONDS": "1800",
    }
    assert runtime_spec["plugin_environment"] == {
        "SM_WORKSPACE_PUBLIC_WEB_EGRESS": "1",
        "SM_WORKSPACE_PROJECT_ID": stopped["workspace"]["project_id"],
        "SM_WORKSPACE_GIT_REPOSITORY_ID": git["code_repository_id"],
        "SM_WORKSPACE_GIT_DEFAULT_BRANCH": "main",
        "SM_WORKSPACE_GIT_CHECKOUT_COMMIT": "a" * 40,
        "SM_WORKSPACE_GIT_REMOTE_URL": "ssh://git@git.example.test:2222/team/repo.git",
        "SM_WORKSPACE_GIT_HTTPS_REMOTE_URL": "https://git.example.test/team/repo.git",
        "SM_WORKSPACE_GIT_AUTHOR_NAME": "Tenon User 7",
        "SM_WORKSPACE_GIT_AUTHOR_EMAIL": "user-7@users.noreply.localhost",
    }

    initial_stop = lifecycle.request_stop(
        workspace_id=workspace_id, project_id=stopped["workspace"]["project_id"],
        actor_user_id=7, expected_version=result["workspace"]["version"], operation_id=str(uuid4()),
        idempotency_key="workspace-stop:save-blocked",
    )
    initial_task = {"operation_id": initial_stop["operation"]["id"], "workspace_id": workspace_id,
                    "kind": "stop", "workspace_version": initial_stop["workspace"]["version"]}
    stop_callback = service._stop_runtime
    stop_calls = []
    def refuse_stop(request):
        stop_calls.append(request)
        return {**summary, "state": "running", "forced_with_unsaved_risk": False,
                "error_code": "runtime_stop_save_blocked"}
    monkeypatch.setattr(service, "_stop_runtime", refuse_stop)
    blocked = service.process(initial_task)
    assert blocked["workspace"]["state"] == blocked["workspace"]["desired_state"] == "running"
    assert blocked["operation"]["state"] == "failed"
    assert blocked["operation"]["error_code"] == "runtime_stop_save_blocked"
    assert capabilities.revoked == []
    assert host.gateway.declared_v3_models["WorkspaceRuntimeBinding"].rows[0]["runtime_state"] == "active"
    assert service.process(initial_task)["operation"]["id"] == blocked["operation"]["id"]
    assert len(stop_calls) == 1
    monkeypatch.setattr(service, "_stop_runtime", stop_callback)
    stopping = lifecycle.request_stop(
        workspace_id=workspace_id, project_id=stopped["workspace"]["project_id"],
        actor_user_id=7, expected_version=blocked["workspace"]["version"], operation_id=str(uuid4()),
        idempotency_key="workspace-stop:runtime",
    )
    stopped_result = service.process({
        "operation_id": stopping["operation"]["id"], "workspace_id": workspace_id,
        "kind": "stop", "workspace_version": stopping["workspace"]["version"],
    })
    if automatic:
        from backend.repositories import WorkspaceMaintenanceRepository
        from backend.services.maintenance import WorkspaceMaintenanceService

        tasks = []
        now += timedelta(days=31)
        maintenance = WorkspaceMaintenanceService(
            WorkspaceMaintenanceRepository(host.context().data),
            lifecycle=WorkspaceLifecycleService(
                WorkspaceLifecycleRepository(host.context().data), tasks.append, clock=lambda: now,
            ),
        )
        maintenance.run(now=now)
        maintenance.run(now=now)
        assert len(tasks) == 1 and tasks[0]["kind"] == "delete"
        delete_task = tasks[0]
    else:
        deleting = lifecycle.request_delete(
            workspace_id=workspace_id, project_id=stopped["workspace"]["project_id"],
            actor_user_id=7, expected_version=stopped_result["workspace"]["version"], operation_id=str(uuid4()),
            idempotency_key="workspace-delete:runtime",
        )
        delete_task = {
            "operation_id": deleting["operation"]["id"], "workspace_id": workspace_id,
            "kind": "delete", "workspace_version": deleting["workspace"]["version"],
        }
    deleted_result = service.process(delete_task)
    assert service.process(delete_task)["workspace"]["state"] == "deleted"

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


def test_v3_runtime_delete_revocation_pending_raises_retryable_conflict() -> None:
    """SCM 吊销处于瞬态 revoking 时应抛可重试错误，供 worker 退避重试而非终态失败。"""
    from src.plugin_sdk.errors import PluginConflictError, PluginError
    from backend.services.runtime_operations import WorkspaceRuntimeOperationService

    workspace_id, project_id, repository_id = str(uuid4()), str(uuid4()), str(uuid4())
    operation_id = str(uuid4())
    git = {
        "deploy_key_state": "active",
        "code_repository_id": repository_id,
        "interactive_public_key": "ssh-ed25519 AAAA",
        "snapshot_public_key": "ssh-ed25519 BBBB",
        "interactive_private_key_secret_ref": (
            f"plugin-secret://training-workspace/workspace-git/{workspace_id}-interactive"
        ),
        "snapshot_private_key_secret_ref": (
            f"plugin-secret://training-workspace/workspace-git/{workspace_id}-snapshot"
        ),
        "ssh_known_hosts_secret_ref": (
            f"plugin-secret://training-workspace/workspace-git/{workspace_id}-known-hosts"
        ),
    }
    revoked_keys: list[dict[str, object]] = []

    class Repository:
        def begin_git_key_cleanup(self, workspace):
            assert workspace["id"] == workspace_id
            return dict(git)

    def revoke_deploy_key(value):
        revoked_keys.append(value)
        # 第一个用途返回瞬态 revoking，第二个返回终态 revoked。
        state = "revoking" if value["purpose"] == "interactive_git" else "revoked"
        return {
            "grant_id": str(uuid4()),
            "code_repository_id": repository_id,
            "consumer_resource_id": workspace_id,
            "purpose": value["purpose"],
            "access": value["access"],
            "fingerprint": "SHA256:public",
            "ssh_known_hosts": "pinned-host-key",
            "state": state,
        }

    service = object.__new__(WorkspaceRuntimeOperationService)
    service._repository = Repository()
    service._revoke_deploy_key = revoke_deploy_key
    service._delete_secret = lambda _namespace, _key: True

    workspace = {"id": workspace_id, "project_id": project_id}
    operation = {"id": operation_id, "actor_user_id": 7}

    with pytest.raises(PluginConflictError) as excinfo:
        service._delete_deploy_keys(workspace, operation)

    error = excinfo.value
    assert isinstance(error, PluginError)
    assert error.retryable is True
    assert error.retry_after == 2
    assert "revocation is pending" in str(error)
    assert len(revoked_keys) == 2


def test_v3_runtime_delete_revocation_confirmed_completes_without_error() -> None:
    """吊销已确认（revoked）时删除正常收尾，不抛错。"""
    from backend.services.runtime_operations import WorkspaceRuntimeOperationService

    workspace_id, project_id, repository_id = str(uuid4()), str(uuid4()), str(uuid4())
    operation_id = str(uuid4())
    git = {
        "deploy_key_state": "revoking",
        "code_repository_id": repository_id,
        "interactive_public_key": "ssh-ed25519 AAAA",
        "snapshot_public_key": "ssh-ed25519 BBBB",
        "interactive_private_key_secret_ref": (
            f"plugin-secret://training-workspace/workspace-git/{workspace_id}-interactive"
        ),
        "snapshot_private_key_secret_ref": (
            f"plugin-secret://training-workspace/workspace-git/{workspace_id}-snapshot"
        ),
        "ssh_known_hosts_secret_ref": (
            f"plugin-secret://training-workspace/workspace-git/{workspace_id}-known-hosts"
        ),
    }
    revoked_keys: list[dict[str, object]] = []

    class Repository:
        def begin_git_key_cleanup(self, workspace):
            assert workspace["id"] == workspace_id
            return dict(git)

    def revoke_deploy_key(value):
        revoked_keys.append(value)
        return {
            "grant_id": str(uuid4()),
            "code_repository_id": repository_id,
            "consumer_resource_id": workspace_id,
            "purpose": value["purpose"],
            "access": value["access"],
            "fingerprint": "SHA256:public",
            "ssh_known_hosts": "pinned-host-key",
            "state": "revoked",
        }

    service = object.__new__(WorkspaceRuntimeOperationService)
    service._repository = Repository()
    service._revoke_deploy_key = revoke_deploy_key
    service._delete_secret = lambda _namespace, _key: True

    workspace = {"id": workspace_id, "project_id": project_id}
    operation = {"id": operation_id, "actor_user_id": 7}

    service._delete_deploy_keys(workspace, operation)
    assert len(revoked_keys) == 2


def _delete_fixture() -> tuple[object, object, dict[str, object], dict[str, object], list[str]]:
    """构造 _delete 的最小依赖夹具，返回 (service, events, workspace, operation, git)。"""
    from backend.services.runtime_operations import WorkspaceRuntimeOperationService

    workspace_id, operation_id, repository_id = str(uuid4()), str(uuid4()), str(uuid4())
    git = {
        "deploy_key_state": "active",
        "code_repository_id": repository_id,
        "interactive_public_key": "ssh-ed25519 AAAA",
        "snapshot_public_key": "ssh-ed25519 BBBB",
        "interactive_private_key_secret_ref": (
            f"plugin-secret://training-workspace/workspace-git/{workspace_id}-interactive"
        ),
        "snapshot_private_key_secret_ref": (
            f"plugin-secret://training-workspace/workspace-git/{workspace_id}-snapshot"
        ),
        "ssh_known_hosts_secret_ref": (
            f"plugin-secret://training-workspace/workspace-git/{workspace_id}-known-hosts"
        ),
    }
    workspace = {
        "id": workspace_id, "project_id": str(uuid4()),
        "volume_ref": f"workspace-volume://{workspace_id}", "version": 3,
        "state": "deleting", "desired_state": "deleted",
    }
    operation = {"id": operation_id, "actor_user_id": 7, "state": "running"}
    events: list[str] = []

    class Repository:
        def begin_git_key_cleanup(self, _workspace):
            return dict(git)

    service = object.__new__(WorkspaceRuntimeOperationService)
    service._repository = Repository()
    service._facts = lambda _data: (dict(workspace), dict(operation))
    service._assert_runtime_absent = lambda _workspace_id: None
    service._revoke_deploy_key = lambda value: (
        events.append(f"revoke:{value['purpose']}"),
        {
            "grant_id": str(uuid4()), "code_repository_id": repository_id,
            "consumer_resource_id": workspace_id, "purpose": value["purpose"],
            "access": value["access"], "fingerprint": "SHA256:public",
            "ssh_known_hosts": "pinned-host-key", "state": "revoked",
        },
    )[1]
    service._delete_secret = lambda namespace, key: (
        events.append(f"secret:{namespace}/{key}"), True
    )[1]
    service._reclaim_private_points = lambda _workspace: events.append("recovery")
    service._delete_volume = lambda request: (
        events.append("volume"),
        {
            "workspace_id": request["workspace_id"],
            "volume_ref": request["volume_ref"], "deleted": True,
        },
    )[1]

    class Lifecycle:
        def begin_operation(self, **_kwargs):
            events.append("begin")

        def complete_delete(self, **_kwargs):
            events.append("complete")
            return {"workspace": dict(workspace), "operation": dict(operation)}

    service._lifecycle = Lifecycle()
    return service, events, workspace, operation, git


def test_v3_delete_revokes_git_credentials_before_deleting_volume() -> None:
    """删除顺序：先吊销 Git 凭据与密钥材料，后删卷，最后收尾。"""
    service, events, workspace, operation, _git = _delete_fixture()

    result = service._delete({
        "operation_id": operation["id"], "workspace_id": workspace["id"],
        "workspace_version": 2,
    })

    assert events == [
        "begin",
        "revoke:interactive_git",
        "revoke:training_snapshot",
        f"secret:workspace-git/{workspace['id']}-interactive",
        f"secret:workspace-git/{workspace['id']}-snapshot",
        f"secret:workspace-git/{workspace['id']}-known-hosts",
        "recovery",
        "volume",
        "complete",
    ]
    assert result["operation"]["state"] == "running"


def test_v3_delete_revocation_pending_does_not_consume_volume_budget() -> None:
    """吊销处于瞬态 revoking 时抛可重试冲突，且不触碰卷删除速率预算。

    回归场景：旧顺序先删卷后吊销，吊销等待期（SCM outbox 数十秒排空）内每次
    重试重调 volume.delete，10 次/60s 预算耗尽后任务进死信，删除永久卡死。
    """
    from src.plugin_sdk.errors import PluginConflictError

    service, events, workspace, operation, _git = _delete_fixture()
    repository_id = _git["code_repository_id"]
    service._revoke_deploy_key = lambda value: (
        events.append(f"revoke:{value['purpose']}"),
        {
            "grant_id": str(uuid4()), "code_repository_id": repository_id,
            "consumer_resource_id": workspace["id"], "purpose": value["purpose"],
            "access": value["access"], "fingerprint": "SHA256:public",
            "ssh_known_hosts": "pinned-host-key", "state": "revoking",
        },
    )[1]

    with pytest.raises(PluginConflictError) as excinfo:
        service._delete({
            "operation_id": operation["id"], "workspace_id": workspace["id"],
            "workspace_version": 2,
        })

    assert excinfo.value.retryable is True
    # 密钥材料随吊销等待一起回收（幂等，重试安全），但卷删除速率预算不得被消耗
    assert "volume" not in events
    assert "complete" not in events
    assert events[1:3] == ["revoke:interactive_git", "revoke:training_snapshot"]


def test_v3_delete_invalid_volume_result_fails_after_key_cleanup() -> None:
    """卷删除结果非法时以协议错误终态失败，但凭据吊销已先行完成。"""
    from backend.exceptions import WorkspaceProtocolError

    service, events, workspace, operation, _git = _delete_fixture()
    service._delete_volume = lambda _request: (events.append("volume"), {"workspace_id": "other"})[1]

    with pytest.raises(WorkspaceProtocolError, match="volume deletion result is invalid"):
        service._delete({
            "operation_id": operation["id"], "workspace_id": workspace["id"],
            "workspace_version": 2,
        })

    assert events.index("revoke:interactive_git") < events.index("volume")
    assert "complete" not in events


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
        # IP 部署的面板没有域名：回环 IP 与任意 IPv4 主机都必须与 DNS 主机名
        # 一样被 allowlist 与 Panel URL 校验接受。
        ("http://127.0.0.1:8000", ["127.0.0.1"], [8000], True),
        ("https://192.168.1.112:18443", ["192.168.1.112"], [18443], True),
        ("https://10.20.30.40:8443", ["10.20.30.40"], [8443], True),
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


def _start_task_with_policy_gate(host, *, deny_policy) -> tuple:
    """构造 create→stopped→start(pending) 的最小夹具，策略校验由 deny_policy 注入。"""
    from backend.repositories import (
        WorkspaceImageRolloutRepository,
        WorkspaceLifecycleRepository,
        WorkspaceRuntimeOperationRepository,
    )
    from backend.services.image_rollout import WorkspaceImageRolloutService
    from backend.services.lifecycle import WorkspaceLifecycleService
    from backend.services.runtime_operations import WorkspaceRuntimeOperationService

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
        "published_at": now, "idempotency_key": "template:code-access-gate",
    })
    lifecycle = WorkspaceLifecycleService(
        WorkspaceLifecycleRepository(host.context().data), clock=lambda: now
    )
    payload = _create_payload(now)
    payload["runtime_template_version_id"] = template_id
    created = lifecycle.create(payload)
    workspace_id = created["workspace"]["id"]
    stopped = lifecycle.complete_create(
        operation_id=created["operation"]["id"], workspace_id=workspace_id,
        expected_version=created["workspace"]["version"], result={"provisioned": True},
    )
    requested = lifecycle.request_start(
        workspace_id=workspace_id, project_id=stopped["workspace"]["project_id"],
        actor_user_id=9, expected_version=stopped["workspace"]["version"],
        operation_id=str(uuid4()), idempotency_key="workspace-start:code-access-gate",
        allow_project_admin=True,
    )
    task = {
        "operation_id": requested["operation"]["id"], "workspace_id": workspace_id,
        "kind": "start", "workspace_version": requested["workspace"]["version"],
    }
    external_calls: list[str] = []
    service = WorkspaceRuntimeOperationService(
        WorkspaceRuntimeOperationRepository(host.context().data),
        lifecycle=lifecycle,
        image_rollout=WorkspaceImageRolloutService(
            WorkspaceImageRolloutRepository(host.context().data)
        ),
        list_runtime_pools=lambda _actor: [],
        resolve_runtime_lease=lambda _workspace: {
            "workspace_id": workspace_id, "lease_id": None, "fencing_epoch": 0,
            "placement_version": 0, "active": False, "expires_at": None,
        },
        resolve_runtime_absence=lambda candidate: {"workspace_id": candidate, "absent": True},
        prepare_runtime=lambda request: external_calls.append("prepare") or request,
        start_runtime=lambda request: external_calls.append("start") or request,
        stop_runtime=lambda _request: None,
        cancel_runtime_start=lambda request: request,
        capability_service=object(),
        start_cleanup_repository=_start_cleanup(host),
        now=lambda: now,
        require_code_access=lambda _project, _user: 1,
        require_code_policy=deny_policy,
    )
    return service, task, external_calls


def test_v3_runtime_start_defers_when_code_access_reconciliation_is_pending() -> None:
    """策略未应用是瞬态竞态，start 必须转为可重试错误交给 worker 重入队。

    代码访问策略由成员同步任务异步应用，create 与 start 之间存在竞态窗口。
    窗口内的校验失败必须退避重试直至同步收敛，而不是终态失败成用户可见的
    failed 工作区（R7：3 次秒级内联重试耗尽后直接 fail_operation）。
    """
    from src.plugin_sdk.errors import PluginConflictError
    from backend.exceptions import WorkspaceCodeAccessPending

    def deny_policy(_workspace_id: str, _version: int) -> None:
        raise WorkspaceCodeAccessPending(
            "workspace code access reconciliation is pending"
        )

    host = _host()
    service, task, external_calls = _start_task_with_policy_gate(
        host, deny_policy=deny_policy
    )
    with pytest.raises(PluginConflictError) as excinfo:
        service.process(task)
    error = excinfo.value
    assert error.retryable is True
    assert error.retry_after == 5
    assert str(error) == "workspace code access reconciliation is pending"
    # 瞬态失败不得产生任何外部副作用，start 操作保持 pending 等待重入队
    assert external_calls == []
    start_ops = [
        row for row in host.gateway.declared_v3_models["WorkspaceOperation"].rows
        if row["kind"] == "start"
    ]
    assert len(start_ops) == 1
    assert start_ops[0]["state"] == "pending"


def test_v3_runtime_start_keeps_terminal_conflict_for_non_pending_code_access() -> None:
    """非瞬态的代码访问冲突（如工作区不存在）必须保持终态，不得转可重试。"""
    from src.plugin_sdk.errors import PluginConflictError
    from backend.exceptions import WorkspaceConflictError

    def deny_policy(_workspace_id: str, _version: int) -> None:
        raise WorkspaceConflictError("workspace code access is unavailable")

    host = _host()
    service, task, external_calls = _start_task_with_policy_gate(
        host, deny_policy=deny_policy
    )
    with pytest.raises(WorkspaceConflictError, match="unavailable") as excinfo:
        service.process(task)
    assert not isinstance(excinfo.value, PluginConflictError)
    assert external_calls == []


def _spec_service_with_git(
    *,
    ssh_host: str = "git.example.test",
    ssh_port: int = 2222,
    allowed_hosts: tuple[str, ...] = ("panel.example.test",),
    allowed_ports: tuple[int, ...] = (443,),
):
    """构造 _runtime_spec 的最小夹具：模板白名单与 git 远端可分别配置。"""
    from backend.services.runtime_operations import WorkspaceRuntimeOperationService

    workspace_id, project_id = str(uuid4()), str(uuid4())
    defaults = _defaults()
    defaults["network"]["allowed_hosts"] = list(allowed_hosts)
    defaults["network"]["allowed_ports"] = list(allowed_ports)
    template = {
        "rollout_state": "active", "vulnerability_state": "clean",
        "image_digest": "sha256:" + "a" * 64, "extension_digest": "sha256:" + "b" * 64,
        "sbom_ref": "minio-object://sbom/t", "signature_ref": "resource-release://sig/t",
        "architectures_json": ["x86_64"], "runtime_defaults_json": defaults,
    }
    reservation = {
        "released_at": None, "cpu_millicores": 500, "memory_bytes": 1024**3,
        "disk_bytes": 10 * 1024**3, "disk_inodes": 20000,
    }
    git = {
        "ssh_clone_url": f"ssh://git@{ssh_host}:{ssh_port}/team/repo.git",
        "default_branch": "main", "deploy_key_state": "active",
        "code_repository_id": str(uuid4()),
        "interactive_private_key_secret_ref": (
            "plugin-secret://training-workspace/workspace-git/x-interactive"
        ),
        "snapshot_private_key_secret_ref": (
            "plugin-secret://training-workspace/workspace-git/x-snapshot"
        ),
        "ssh_known_hosts_secret_ref": (
            "plugin-secret://training-workspace/workspace-git/x-known-hosts"
        ),
        "initial_commit": "a" * 40, "last_push_commit": "a" * 40,
    }

    class Repository:
        def runtime_spec_facts(self, workspace, *, operation_id=None):
            assert workspace["id"] == workspace_id
            return {
                "template": template, "reservation": reservation,
                "git": git, "inference_providers": (),
            }

    service = object.__new__(WorkspaceRuntimeOperationService)
    service._repository = Repository()
    service._presign_extension_artifact = None
    workspace = {
        "id": workspace_id, "project_id": project_id, "owner_user_id": 9,
        "runtime_pool_id": "pool-1", "volume_ref": "workspace-volume://" + workspace_id,
        "max_runtime_seconds": 3600, "idle_timeout_seconds": 600,
    }
    pool = {
        "id": "pool-1", "name": "pool", "target_kind": "panel_local",
        "storage_mode": "shared", "architectures": ["x86_64"],
        "health": "healthy", "draining": False, "available": True,
    }
    return service, workspace, pool, git


def test_v3_runtime_spec_merges_git_ssh_remote_into_egress_allowlist() -> None:
    """spec 网络白名单必须并入 panel 自己注入的 git ssh 远端 host:port。

    模板通常只声明 panel/回环端点；若远端不在白名单内，spec 与自身网络
    策略矛盾，网关会以「Git remote URL 无效」拒绝整个 start（R12：
    ssh://git@gitea-ssh:443 撞上 allowed_hosts=["localhost"]:80 的 400）。
    远端取自已验证的 SCM 绑定，并入不会把出口扩大到未受信端点。
    """
    service, workspace, pool, git = _spec_service_with_git()
    spec = service._runtime_spec(workspace, pool, operation_id=str(uuid4()))
    network = spec["network"]
    assert "git.example.test" in network["allowed_hosts"]
    assert 2222 in network["allowed_ports"]
    # 模板原有 panel 端点不得丢失
    assert "panel.example.test" in network["allowed_hosts"]
    assert 443 in network["allowed_ports"]
    # 注入的远端 URL 与并入的白名单条目一致
    assert spec["plugin_environment"]["SM_WORKSPACE_GIT_REMOTE_URL"] == git["ssh_clone_url"]
    # 模板默认值本身不被污染（spec 网络是合并后的独立副本）
    assert "git.example.test" not in service._repository.runtime_spec_facts(workspace)["template"]["runtime_defaults_json"]["network"]["allowed_hosts"]


def test_v3_runtime_spec_git_ssh_remote_without_port_defaults_to_22() -> None:
    from urllib.parse import urlsplit

    service, workspace, pool, git = _spec_service_with_git(ssh_host="git.example.test")
    git["ssh_clone_url"] = "ssh://git@git.example.test/team/repo.git"
    spec = service._runtime_spec(workspace, pool, operation_id=str(uuid4()))
    assert spec["network"]["allowed_ports"] == [443, urlsplit(git["ssh_clone_url"]).port or 22]
    assert 22 in spec["network"]["allowed_ports"]


def test_v3_runtime_spec_adds_authorized_git_https_origin():
    service, workspace, pool, git = _spec_service_with_git()
    git["https_clone_url"] = "https://git-http.example.test:8443/team/repo.git"
    spec = service._runtime_spec(workspace, pool, operation_id=str(uuid4()))
    assert spec["plugin_environment"]["SM_WORKSPACE_GIT_HTTPS_REMOTE_URL"] == git["https_clone_url"]
    assert "git-http.example.test" in spec["network"]["allowed_hosts"]
    assert 8443 in spec["network"]["allowed_ports"]


def test_v3_runtime_spec_git_ssh_remote_already_allowlisted_is_not_duplicated() -> None:
    service, workspace, pool, git = _spec_service_with_git(
        allowed_hosts=("panel.example.test", "git.example.test"),
    )
    spec = service._runtime_spec(workspace, pool, operation_id=str(uuid4()))
    assert spec["network"]["allowed_hosts"].count("git.example.test") == 1
    assert spec["network"]["allowed_ports"] == [443, 2222]


def test_v3_runtime_spec_rejects_git_ssh_remote_when_allowlist_is_full() -> None:
    from backend.exceptions import WorkspaceProtocolError

    full_hosts = ("panel.example.test",) + tuple(
        f"h{i:03d}.example.test" for i in range(127)
    )
    service, workspace, pool, git = _spec_service_with_git(
        ssh_host="remote.example.test", allowed_hosts=full_hosts,
    )
    with pytest.raises(WorkspaceProtocolError, match="allowlist is full"):
        service._runtime_spec(workspace, pool, operation_id=str(uuid4()))


def test_v3_runtime_assert_absent_unconfirmed_is_retryable_defer() -> None:
    """start 租约排空窗口内的 absence 未确认是瞬态等待，必须转可重试。

    start 失败后租约由 start 清理任务或 TTL 排空（秒级到分钟级）；撞上窗口
    的 delete/stop 必须沿 worker defer 链重入队直至租约排空。普通冲突异常
    不进入 defer 链，会把可自愈的等待变成终态 failed 且无人重驱（R12b：
    delete 17:03:51 终态失败，租约 17:03:55 才释放）。
    """
    from src.plugin_sdk.errors import PluginConflictError
    from backend.services.runtime_operations import WorkspaceRuntimeOperationService

    workspace_id = str(uuid4())
    service = object.__new__(WorkspaceRuntimeOperationService)
    service._resolve_absence = lambda candidate: {"workspace_id": candidate, "absent": False}
    with pytest.raises(PluginConflictError) as excinfo:
        service._assert_runtime_absent(workspace_id)
    assert excinfo.value.retryable is True
    assert excinfo.value.retry_after == 5
    assert str(excinfo.value) == "workspace Runtime absence is not confirmed"


def test_v3_runtime_assert_absent_confirmed_passes_and_invalid_shape_stays_protocol() -> None:
    from backend.exceptions import WorkspaceProtocolError
    from backend.services.runtime_operations import WorkspaceRuntimeOperationService

    workspace_id = str(uuid4())
    service = object.__new__(WorkspaceRuntimeOperationService)
    service._resolve_absence = lambda candidate: {"workspace_id": candidate, "absent": True}
    service._assert_runtime_absent(workspace_id)
    service._resolve_absence = lambda candidate: {"workspace_id": candidate, "absent": "yes"}
    with pytest.raises(WorkspaceProtocolError, match="absence response is invalid"):
        service._assert_runtime_absent(workspace_id)
    service._resolve_absence = lambda candidate: {"workspace_id": str(uuid4()), "absent": False}
    with pytest.raises(WorkspaceProtocolError, match="absence response is invalid"):
        service._assert_runtime_absent(workspace_id)


def test_normal_workspace_public_web_grant_does_not_expand_signed_network_matrix():
    service, workspace, pool, _ = _spec_service_with_git(
        allowed_hosts=("panel.example.test",), allowed_ports=(18443,)
    )
    defaults = service._repository.runtime_spec_facts(workspace)["template"]["runtime_defaults_json"]
    defaults["panel_public_url"] = "https://panel.example.test:18443"
    spec = service._runtime_spec(workspace, pool, operation_id=str(uuid4()))
    assert spec["plugin_environment"]["SM_WORKSPACE_PUBLIC_WEB_EGRESS"] == "1"
    assert set(spec["network"]["allowed_hosts"]) == {"panel.example.test", "git.example.test"}
    assert set(spec["network"]["allowed_ports"]) == {18443, 2222}
