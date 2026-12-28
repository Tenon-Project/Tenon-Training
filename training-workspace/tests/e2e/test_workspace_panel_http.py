from __future__ import annotations
from src.tests.plugin_modules import REPOSITORY_ROOT

import json
import os
import urllib.error
import urllib.request
import uuid
from collections.abc import Mapping
from datetime import timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.mldsa import MLDSA87PrivateKey
from django.test import override_settings
from django.utils import timezone


pytestmark = [
    pytest.mark.e2e,
    pytest.mark.django_db(transaction=True),
    pytest.mark.skipif(
        os.environ.get("WORKSPACE_PANEL_HTTP_E2E") != "1",
        reason="set WORKSPACE_PANEL_HTTP_E2E=1 for the real Panel HTTP chain",
    ),
]

ROOT = REPOSITORY_ROOT


@pytest.fixture(autouse=True)
def _unload_test_plugins():
    yield
    from src.apps.plugin.core.manager import plugin_manager

    for plugin_id in ("training-workspace", "training-core"):
        plugin_manager.unload_plugin(plugin_id)


def _http_json(
    url: str,
    *,
    body: dict[str, object],
    token: str = "",
    extra_headers: Mapping[str, str] | None = None,
) -> tuple[int, dict[str, object], dict[str, str]]:
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = f"Bearer {token}"
    if extra_headers:
        headers.update(extra_headers)
    request = urllib.request.Request(
        url,
        data=json.dumps(body).encode("utf-8"),
        headers=headers,
        method="POST",
    )
    try:
        response = urllib.request.urlopen(request, timeout=30)
    except urllib.error.HTTPError as error:
        response = error
    payload = json.loads(response.read().decode("utf-8"))
    return int(response.status), payload, dict(response.headers.items())


def _load_enabled_plugin(plugin_id: str):
    from src.tests.plugin_modules import resolve_plugin_dir

    from src.apps.plugin.core.manager import PermissionNotApprovedError, plugin_manager
    from src.apps.plugin.permissions import get_manifest_approval_ids

    plugin_dir = resolve_plugin_dir(plugin_id)
    manifest = plugin_manager._loader.load_manifest(str(plugin_dir))
    record = plugin_manager._sync_manifest_to_db(
        manifest,
        plugin_dir.name,
        sandbox_disabled=False,
    )
    record.approved_permissions = get_manifest_approval_ids(manifest)
    record.status = "enabled"
    record.sandbox_confirmed = True
    record.save(
        update_fields=[
            "approved_permissions",
            "status",
            "sandbox_confirmed",
            "updated_at",
        ]
    )
    try:
        return plugin_manager.load_plugin(plugin_id)
    except PermissionNotApprovedError as error:
        # Python Hook 会补全 YAML 未显式列出的 API v2 数据能力。先让加载器
        # 持久化有效 manifest，再明确审批这一份契约后重试；不绕过运行时校验。
        record.refresh_from_db()
        effective_manifest = record.manifest
        if not isinstance(effective_manifest, dict):
            raise RuntimeError("effective plugin manifest is unavailable") from error
        effective_approvals = get_manifest_approval_ids(effective_manifest)
        if not set(error.unapproved).issubset(effective_approvals):
            raise RuntimeError(
                "plugin requested approvals outside its effective manifest"
            ) from error
        record.approved_permissions = effective_approvals
        record.status = "enabled"
        record.save(update_fields=["approved_permissions", "status", "updated_at"])
        return plugin_manager.load_plugin(plugin_id)


def _create_panel_user() -> tuple[object, str]:
    from src.apps.permission_manager.models import PermissionGroup, UserGroupMembership
    from src.apps.user_manager.models import User
    from src.util.passwordUtils import encrypt_password

    password = "WorkspacePanelE2E@123"
    password_hash, password_salt = encrypt_password(password)
    user = User.objects.create(
        userName="workspace_panel_e2e",
        realName="Workspace Panel E2E",
        email="workspace-panel-e2e@example.test",
        password=password_hash,
        passwordSalt=password_salt,
        disable=False,
        isNewUser=False,
    )
    role, _ = PermissionGroup.objects.get_or_create(
        key="super_admin",
        defaults={
            "name": "超级管理员(super_admin)",
            "name_key": "permission.group.superAdmin",
            "disable": False,
            "builtin": True,
        },
    )
    UserGroupMembership.objects.create(user=user, group=role)
    return user, password


def _create_running_workspace(*, plugin, user_id: int):
    from src.apps.plugin.core.database import PluginModelRegistry
    from src.apps.core.runtime_control.control_plane import RuntimeControlService
    from .runtime_test_support import (
        FakeGateway,
        create_runtime_inventory,
        runtime_spec_payload,
    )

    workspace_id = str(uuid.uuid4())
    project_id = str(uuid.uuid4())
    template_id = str(uuid.uuid4())
    pool, _host = create_runtime_inventory()
    Project = PluginModelRegistry.get("training-core", "Project")
    ProjectMember = PluginModelRegistry.get("training-core", "ProjectMember")
    project = Project.objects.create(
        id=project_id, name="Workspace Panel HTTP E2E", slug=f"panel-http-{project_id[:8]}",
        owner_user_id=user_id, budget_source_user_id=user_id, created_by_id=user_id,
    )
    ProjectMember.objects.create(project_id=project_id, user_id=user_id, role="owner")
    Workspace = PluginModelRegistry.get("training-workspace", "Workspace")
    now = timezone.now()
    Workspace.objects.create(
        id=workspace_id,
        project_id=project_id,
        owner_user_id=user_id,
        name=f"private-editor-{user_id}",
        state="running",
        desired_state="running",
        runtime_pool_id=pool.id,
        runtime_template_version_id=template_id,
        resource_class="private-editor-default",
        volume_ref=f"workspace-volume://{workspace_id}",
        version=3,
        last_activity_at=now,
        last_started_at=now,
        idle_deadline=now + timedelta(minutes=30),
        max_run_deadline=now + timedelta(hours=1),
    )
    Policy = PluginModelRegistry.get("training-workspace", "WorkspaceCodeAccessPolicy")
    Policy.objects.create(workspace_id=workspace_id, project_id=project_id,
        owner_user_id=user_id, source_version=project.membership_version,
        role="admin", applied_version=project.membership_version)
    spec = runtime_spec_payload(
        workspace_id=workspace_id,
        owner_user_id=user_id,
        project_id=project_id,
        image_digest="sha256:" + "a" * 64,
    )
    spec["volume"] = {
        **spec["volume"],
        "volume_ref": f"workspace-volume://{workspace_id}",
    }
    spec["base_path"] = "/"
    from workspace_runtime_contracts import to_host_runtime_identity

    host_spec = to_host_runtime_identity(spec)
    if not isinstance(host_spec, dict):
        raise RuntimeError("workspace runtime spec translation is invalid")
    binding = RuntimeControlService(gateway_client=FakeGateway()).start(
        owner_plugin_id="training-workspace",
        pool_id=str(pool.id),
        request_id=str(uuid.uuid4()),
        idempotency_key=f"panel-http-e2e:{workspace_id}",
        spec_value=host_spec,
        resolve_secret=lambda ref: ("e2e-fixture:" + ref).encode(),
    )
    return workspace_id, project_id, binding


def test_real_panel_login_and_plugin_route_issue_authoritative_ide_ticket(
    tmp_path,
    monkeypatch,
):
    private_key = MLDSA87PrivateKey.generate()
    private_key_path = tmp_path / "workspace-ticket-private-key.pem"
    private_key_path.write_bytes(
        private_key.private_bytes(
            encoding=serialization.Encoding.PEM,
            format=serialization.PrivateFormat.PKCS8,
            encryption_algorithm=serialization.NoEncryption(),
        )
    )
    private_key_path.chmod(0o600)
    trusted_ingress_secret = "A" * 48
    trusted_ingress_secret_path = tmp_path / "trusted-ingress-secret"
    trusted_ingress_secret_path.write_text(trusted_ingress_secret, encoding="ascii")
    trusted_ingress_secret_path.chmod(0o600)
    monkeypatch.setenv("TRUSTED_INGRESS_SECRET_FILE", str(trusted_ingress_secret_path))
    with override_settings(
        CACHES={
            "default": {
                "BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                "LOCATION": "workspace-panel-http-e2e",
            }
        },
        CHANNEL_LAYERS={
            "default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}
        },
        STATIC_URL="/static/",
        RUNTIME_TICKET_KEY_ID="panel-http-e2e-key",
        RUNTIME_TICKET_PRIVATE_KEY_FILE=str(private_key_path),
    ):
        _load_enabled_plugin("training-core")
        workspace_plugin = _load_enabled_plugin("training-workspace")
        from src.apps.plugin.core.definitions import update_plugin_settings

        update_plugin_settings(
            {
                "plugin.training-workspace": {
                    "workspace_public_origin": "https://workspaces.example.test",
                    "workspace_public_url_style": "subdomain",
                    "workspace_public_base_path": "/panel/plugins/training",
                }
            },
            require_enabled=False,
        )
        assert workspace_plugin.get_setting("workspace_public_origin") == (
            "https://workspaces.example.test"
        )
        assert workspace_plugin.get_setting("workspace_public_url_style") == "subdomain"
        user, password = _create_panel_user()
        workspace_id, project_id, binding = _create_running_workspace(
            plugin=workspace_plugin,
            user_id=user.id,
        )
        from src.tests.base import encrypt_transport_password
        from pytest_django.live_server_helper import LiveServer

        live_server = LiveServer("localhost")
        try:
            login_status, login, _headers = _http_json(
                f"{live_server.url}/api/auth/login",
                body={"username": user.userName, "encrypted_password": encrypt_transport_password(password)},
            )
            assert login_status == 200
            token = str(login["data"]["access"])

            ticket_url = (
                f"{live_server.url}/api/plugins/training-workspace/projects/"
                f"{project_id}/editor/ide-ticket"
            )
            ingress_headers = {
                "X-Runtime-Ingress-Workspace-Origin": "https://workspaces.example.test",
                "X-Runtime-Ingress-Workspace-Url-Style": "subdomain",
                "X-Runtime-Ingress-Workspace-Base-Path": "/panel/plugins/training",
            }
            for invalid_headers in (
                ingress_headers,
                {**ingress_headers, "X-Sm-Trusted-Ingress-Token": "forged"},
                {**ingress_headers, "X-Sm-Trusted-Ingress-Verified": "1"},
            ):
                rejected_status, rejected_response, _rejected_headers = _http_json(
                    ticket_url,
                    body={},
                    token=token,
                    extra_headers=invalid_headers,
                )
                assert rejected_status == 502, rejected_response
                assert rejected_response["code"] == "training_workspace.protocol_error"

            ticket_status, ticket_response, ticket_headers = _http_json(
                ticket_url,
                body={},
                token=token,
                extra_headers={
                    "X-Sm-Trusted-Ingress-Token": trusted_ingress_secret,
                    **ingress_headers,
                },
            )
        finally:
            live_server.stop()

    assert ticket_status == 200, ticket_response
    assert ticket_headers["Cache-Control"] == "no-store, max-age=0"
    ticket = ticket_response["data"]
    assert ticket["workspace_id"] == workspace_id
    origin = (
        f"https://ws-{workspace_id.replace('-', '')}.workspaces.example.test"
    )
    assert ticket["session_exchange_url"] == f"{origin}/_session"
    assert ticket["ide_url"] == f"{origin}/"

    from workspace_runtime_gateway.security import GatewayTicketVerifier

    claims = GatewayTicketVerifier(
        public_keys={"panel-http-e2e-key": private_key.public_key()},
        max_ttl_seconds=60,
    ).verify(ticket["ticket"])
    assert claims.workspace_id == workspace_id
    assert claims.user_id == user.id
    assert claims.lease_id == binding.lease_id
    assert claims.fencing_epoch == binding.fencing_epoch
    assert claims.placement_version == binding.placement_version
