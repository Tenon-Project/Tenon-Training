from __future__ import annotations

import json
import uuid
from types import SimpleNamespace

import pytest


def _request(method: str, data=None, *, user_id: int = 0, superuser: bool = False, headers=None):
    from django.test import RequestFactory

    factory = RequestFactory()
    if method == "GET":
        request = factory.get("/training-workspace", data=data or {}, headers=headers or {})
    else:
        request_builder = {
            "POST": factory.post,
            "PUT": factory.put,
            "PATCH": factory.patch,
            "DELETE": factory.delete,
        }[method]
        request = request_builder(
            "/training-workspace",
            data=json.dumps(data or {}),
            content_type="application/json",
            headers=headers or {},
        )
        request.data = data or {}
    request.context = SimpleNamespace(principal=None)
    request.jwt_payload = None
    if user_id:
        request.jwt_payload = SimpleNamespace(
            user_id=user_id,
            username=f"user-{user_id}",
            is_superuser=superuser,
        )
    return request


def _ticket_plugin(plugin, project_id: str, workspace_id: str, *, can_edit: bool = True,
                   role: str = 'write', applied_version: int = 1):
    """提供真实代码访问解析与本插件权限仓储所需的授权事实。"""
    from src.plugin_sdk.testing import FakeHost

    host = FakeHost(plugin_id='training-workspace')
    workspace_fields = {'id': 'uuid', 'project_id': 'uuid', 'owner_user_id': 'int',
        'state': 'str', 'deleted_at': 'datetime', 'version': 'int'}
    policy_fields = {'id': 'uuid', 'workspace_id': 'uuid', 'project_id': 'uuid', 'owner_user_id': 'int',
        'source_version': 'int', 'applied_version': 'int', 'role': 'str', 'version': 'int'}
    host.declare_model('Workspace', fields=workspace_fields, operations=('get',),
        readable_fields=tuple(workspace_fields), writable_fields=(), filters={}, ordering=())
    host.declare_model('WorkspaceCodeAccessPolicy', fields=policy_fields, operations=('list',),
        readable_fields=tuple(policy_fields), writable_fields=(), filters={'workspace_id': ('eq',)}, ordering=())
    host.gateway.declared_v3_models['Workspace'].rows.append({'id': workspace_id, 'project_id': project_id,
        'owner_user_id': 101, 'state': 'running', 'deleted_at': None, 'version': 1})
    host.gateway.declared_v3_models['WorkspaceCodeAccessPolicy'].rows.append({'id': str(uuid.uuid4()),
        'workspace_id': workspace_id, 'project_id': project_id, 'owner_user_id': 101,
        'source_version': 1, 'applied_version': applied_version, 'role': role, 'version': 1})

    def call_plugin_api(target, operation, payload):
        assert (target, operation, payload) == ('training-core', 'training.project.code_access',
            {'project_id': project_id, 'user_id': 101})
        return {'project_id': project_id, 'user_id': 101, 'can_edit': can_edit, 'membership_version': 1}

    plugin.ctx = SimpleNamespace(data=host.context().data)
    plugin.call_plugin_api = call_plugin_api
    return plugin


def test_http_rejects_anonymous_before_service_lookup(monkeypatch):
    from backend.api import _helpers as H
    from backend.api.workspaces import list_workspaces

    monkeypatch.setattr(
        H,
        "access_service",
        lambda: pytest.fail("anonymous request reached service"),
    )
    response = list_workspaces(_request("GET"), str(uuid.uuid4()))
    assert response.status_code == 403


def test_http_project_catalog_returns_only_the_current_users_active_projects(monkeypatch):
    from backend.api import _helpers as H
    from backend.api.workspaces import list_projects

    project_id = str(uuid.uuid4())
    called = []
    monkeypatch.setattr(
        H,
        "list_visible_projects",
        lambda actor: called.append(actor.user_id) or [{"id": project_id, "name": "Workspace E2E"}],
    )

    response = list_projects(_request("GET", user_id=101))

    assert response.status_code == 200
    assert json.loads(response.content) == {
        "status": 1,
        "data": {"items": [{"id": project_id, "name": "Workspace E2E"}]},
    }
    assert called == [101]


def test_http_diagnostics_rejects_unknown_query_fields_before_service_lookup(monkeypatch):
    from backend.api import _helpers as H
    from backend.api.workspaces import get_workspace_diagnostics

    monkeypatch.setattr(
        H,
        "access_service",
        lambda: pytest.fail("invalid diagnostic query reached service"),
    )
    response = get_workspace_diagnostics(
        _request("GET", {"include": "secrets"}, user_id=101),
        str(uuid.uuid4()),
        str(uuid.uuid4()),
    )
    assert response.status_code == 400
    assert json.loads(response.content)["status"] == 0


def test_http_admin_workspace_aggregate_is_strict_and_uses_visible_projects(monkeypatch):
    from backend.api import _helpers as H
    from backend.api.workspaces import list_admin_workspaces

    project_a, project_b = (str(uuid.uuid4()) for _ in range(2))
    calls = []

    class Access:
        def list_admin_workspaces(self, actor):
            calls.append(actor.user_id)
            return {
                "projects": H.list_visible_projects(actor, include_role=True),
                "templates": (),
                "runtime_pools": (),
                "items": (),
            }

    monkeypatch.setattr(
        H,
        "list_visible_projects",
        lambda actor, *, include_role: [
            {"id": project_a, "name": "Project A"},
            {"id": project_b, "name": "Project B"},
        ] if include_role else pytest.fail("unscoped catalog"),
    )
    monkeypatch.setattr(H, "access_service", lambda: Access())

    response = list_admin_workspaces(_request("GET", user_id=9))

    assert response.status_code == 200
    assert json.loads(response.content)["data"]["projects"] == [
        {"id": project_a, "name": "Project A"},
        {"id": project_b, "name": "Project B"},
    ]
    assert calls == [9]

    invalid = list_admin_workspaces(
        _request("GET", {"include": "secrets"}, user_id=9),
    )
    assert invalid.status_code == 400
    assert len(calls) == 1

    anonymous = list_admin_workspaces(_request("GET"))
    assert anonymous.status_code == 403


def test_workspace_project_identity_is_the_training_core_project_identity(monkeypatch):
    """工作区的 project_id 直接来自并持续由 training-core Project 校验。"""
    from backend.api import _helpers as H
    from backend.dtos import ActorContext

    project_id = str(uuid.uuid4())
    calls = []

    class Plugin:
        @staticmethod
        def call_plugin_api(plugin_id, operation, *args, **kwargs):
            calls.append((plugin_id, operation, args, kwargs))
            if operation == "training.project.list":
                return [{"id": project_id, "name": "Workspace Project", "archived": False,
                         **({"role": "member"} if kwargs == {"include_role": True} else {})}]
            if operation == "training.project.access":
                actor_payload, requested_project_id = args
                assert actor_payload["user_id"] == 101
                assert requested_project_id == project_id
                return {"project_id": project_id, "role": "member"}
            raise AssertionError(operation)

    monkeypatch.setattr(H, "plugin_service", lambda: Plugin())
    actor = ActorContext(user_id=101, username="workspace-user")

    assert H.list_visible_projects(actor) == [{"id": project_id, "name": "Workspace Project"}]
    assert H.list_visible_projects(actor, include_role=True) == [
        {"id": project_id, "name": "Workspace Project", "role": "member"},
    ]
    assert H._resolve_project_role(actor, project_id) == "member"
    assert [call[1] for call in calls] == [
        "training.project.list", "training.project.list", "training.project.access",
    ]


def test_http_project_catalog_rejects_query_parameters(monkeypatch):
    from backend.api import _helpers as H
    from backend.api.workspaces import list_projects

    monkeypatch.setattr(H, "list_visible_projects", lambda actor: pytest.fail("query reached catalog"))

    response = list_projects(_request("GET", {"user_id": "2"}, user_id=101))

    assert response.status_code == 400


def test_personal_credential_revocation_audits_only_credential_id(monkeypatch):
    from backend.api import _helpers as H
    from backend.api.inference import revoke_user_credential

    credential_id = str(uuid.uuid4())
    calls = []

    def revoke(actor, **kwargs):
        assert actor.user_id == 101 and not actor.is_superuser
        assert kwargs == {"credential_id": credential_id, "expected_version": 2}
        return {"id": credential_id, "state": "revoked"}

    def audit(user_id, action, module, content):
        calls.append((user_id, action, module, json.loads(content)))

    monkeypatch.setattr(H, "inference_service", lambda: SimpleNamespace(revoke_user_credential=revoke))
    monkeypatch.setattr(H, "plugin_service", lambda: SimpleNamespace(write_audit=audit))
    response = revoke_user_credential(_request("DELETE", {"expected_version": 2}, user_id=101), credential_id)
    assert response.status_code == 200
    assert calls == [(101, "training.workspace.inference.user_credential_revoked",
                      "WorkspaceInferenceCredential", {"credential_id": credential_id})]


def test_platform_credential_list_is_admin_only_and_never_returns_secret_ref(monkeypatch):
    from backend.api import _helpers as H
    from backend.api.inference import list_platform_credentials

    class Inference:
        @staticmethod
        def list_platform_credentials(actor, *, provider_id=None):
            assert actor.is_superuser is True
            assert provider_id is None
            return ({"id": str(uuid.uuid4()), "state": "active"},)

    monkeypatch.setattr(H, "inference_service", lambda: Inference())
    response = list_platform_credentials(_request("GET", user_id=101, superuser=True))

    assert response.status_code == 200
    assert "secret_ref" not in response.content.decode("utf-8")


def test_platform_credential_list_rejects_unexpected_query(monkeypatch):
    from backend.api import _helpers as H
    from backend.api.inference import list_platform_credentials

    monkeypatch.setattr(
        H,
        "inference_service",
        lambda: pytest.fail("invalid credential query reached service"),
    )
    response = list_platform_credentials(
        _request("GET", {"owner_user_id": "2"}, user_id=101, superuser=True)
    )

    assert response.status_code == 400


def test_extension_source_list_returns_only_safe_display_fields(monkeypatch):
    from backend.api import _helpers as H
    from backend.api.inference import list_extension_sources

    class Inference:
        @staticmethod
        def list_extension_sources(actor):
            assert actor.is_superuser is True
            return ({"name": "company-extensions", "state": "active", "version": 3},)

    monkeypatch.setattr(H, "inference_service", lambda: Inference())
    response = list_extension_sources(_request("GET", user_id=101, superuser=True))

    assert response.status_code == 200
    assert json.loads(response.content) == {
        "status": 1,
        "data": {"items": [{"name": "company-extensions", "state": "active", "version": 3}]},
    }
    for internal_field in ("id", "artifact_prefix", "public_key_ref"):
        assert internal_field not in response.content.decode("utf-8")


def test_http_project_scm_entry_uses_authenticated_project_service(monkeypatch):
    from backend.api import _helpers as H
    from backend.api.workspaces import get_project_scm_entry

    project_id = str(uuid.uuid4())
    calls = []

    class Access:
        @staticmethod
        def project_web_entry(actor, *, project_id):
            calls.append((actor.user_id, project_id))
            return {"url": f"/plugins/provider?project_id={project_id}"}

    monkeypatch.setattr(H, "access_service", Access)
    response = get_project_scm_entry(_request("GET", user_id=101), project_id)

    assert response.status_code == 200
    assert json.loads(response.content) == {
        "status": 1,
        "data": {"url": f"/plugins/provider?project_id={project_id}"},
    }
    assert calls == [(101, project_id)]


def test_http_project_scm_entry_rejects_query_parameters(monkeypatch):
    from backend.api import _helpers as H
    from backend.api.workspaces import get_project_scm_entry

    monkeypatch.setattr(
        H,
        "access_service",
        lambda: pytest.fail("invalid query reached service"),
    )
    response = get_project_scm_entry(
        _request("GET", {"next": "/admin"}, user_id=101),
        str(uuid.uuid4()),
    )

    assert response.status_code == 400


def test_http_private_editor_open_accepts_empty_body_and_idempotent_service_boundary(monkeypatch):
    from backend.api import _helpers as H
    from backend.api.workspaces import ensure_private_editor

    project_id = str(uuid.uuid4())
    calls = []

    class Access:
        @staticmethod
        def open_private_editor(actor, **kwargs):
            calls.append((actor.user_id, kwargs))
            return {"workspace": {"id": str(uuid.uuid4())}, "created": True}

    monkeypatch.setattr(H, "access_service", lambda: Access())
    response = ensure_private_editor(_request("POST", user_id=101), project_id)

    assert response.status_code == 201
    assert json.loads(response.content)["data"]["created"] is True
    assert calls == [(101, {"project_id": project_id, "repository_id": None})]

    invalid = ensure_private_editor(_request("POST", {"name": "must-not-be-client-defined"}, user_id=101), project_id)
    assert invalid.status_code == 400
    assert len(calls) == 1


def test_private_editor_recovery_resume_requires_exact_pair_and_never_calls_open(monkeypatch):
    from backend.api import _helpers as H
    from backend.api.workspaces import ensure_private_editor

    project_id, repository_id, workspace_id = (str(uuid.uuid4()) for _ in range(3))
    calls = []
    class Access:
        @staticmethod
        def open_private_editor(*args, **kwargs):
            raise AssertionError("guarded resume may not call normal create/open")
        @staticmethod
        def resume_recovered_private_editor(actor, **kwargs):
            calls.append((actor.user_id, kwargs))
            return {"workspace": {"id": workspace_id, "state": "queued"}, "created": False}

    monkeypatch.setattr(H, "access_service", lambda: Access())
    pair = {"resume_workspace_id": workspace_id, "expected_version": 4}
    for body in ({"resume_workspace_id": workspace_id}, {"expected_version": 4},
                 {"resume_workspace_id": "invalid", "expected_version": 4},
                 {**pair, "expected_version": True}, {**pair, "expected_version": 0},
                 {**pair, "stop_workspace_id": workspace_id}, {**pair, "owner_user_id": 101}):
        assert ensure_private_editor(_request("POST", body, user_id=101), project_id).status_code == 400
    assert not calls
    response = ensure_private_editor(_request("POST", {**pair, "repository_id": repository_id}, user_id=101), project_id)
    assert response.status_code == 201
    assert calls == [(101, {"project_id": project_id, "workspace_id": workspace_id,
                            "expected_version": 4, "repository_id": repository_id})]


def test_private_editor_selection_is_identical_for_read_prepare_and_ticket(monkeypatch):
    from backend.api import _helpers as H
    from backend.api import workspaces

    project_id, repository_id, workspace_id = (str(uuid.uuid4()) for _ in range(3))
    calls = []

    class Access:
        @staticmethod
        def get_private_editor(actor, *, project_id, repository_id):
            calls.append(('read', actor.user_id, project_id, repository_id))
            return {'workspace': {'id': workspace_id, 'state': 'running'}}

        @staticmethod
        def open_private_editor(actor, *, project_id, repository_id):
            calls.append(('open', actor.user_id, project_id, repository_id))
            return {'workspace': {'id': workspace_id}, 'created': False}

    monkeypatch.setattr(H, 'access_service', lambda: Access())
    monkeypatch.setattr(workspaces, '_issue_ide_ticket_for_workspace', lambda *_args, **_kwargs: H.success({'ticket': 'unit-ticket'}))
    assert workspaces.get_private_editor(_request('GET', {'repository_id': repository_id}, user_id=101), project_id).status_code == 200
    assert workspaces.ensure_private_editor(_request('POST', {'repository_id': repository_id}, user_id=101), project_id).status_code == 201
    assert workspaces.issue_private_editor_ticket(_request('POST', {'repository_id': repository_id}, user_id=101), project_id).status_code == 200
    assert calls == [('read', 101, project_id, repository_id), ('open', 101, project_id, repository_id), ('read', 101, project_id, repository_id)]
    for payload in ({'repository_id': None}, {'repository_id': True}, {'repository_id': 'bad'}, {'actor_user_id': 1}):
        assert workspaces.ensure_private_editor(_request('POST', payload, user_id=101), project_id).status_code == 400
    assert workspaces.get_private_editor(_request('GET', {'repository_id': [repository_id, repository_id]}, user_id=101), project_id).status_code == 400
    assert len(calls) == 3

    switch = {'repository_id': repository_id, 'stop_workspace_id': workspace_id, 'expected_version': 3}
    for change in ({'expected_version': True}, {'stop_workspace_id': 'invalid'}, {'owner_user_id': 101}):
        assert workspaces.ensure_private_editor(_request('POST', {**switch, **change}, user_id=101), project_id).status_code == 400
    monkeypatch.setattr(Access, 'stop_private_editor', staticmethod(lambda actor, **kwargs: {'stopping': True}), raising=False)
    assert workspaces.ensure_private_editor(_request('POST', switch, user_id=101), project_id).status_code == 202


def test_http_private_editor_read_is_write_scoped_and_does_not_create(monkeypatch):
    from backend.api import _helpers as H
    from backend.api.workspaces import get_private_editor

    project_id = str(uuid.uuid4())
    calls = []

    class Access:
        @staticmethod
        def get_private_editor(actor, **kwargs):
            calls.append((actor.user_id, kwargs))
            return {"workspace": None}

    monkeypatch.setattr(H, "access_service", lambda: Access())
    response = get_private_editor(_request("GET", user_id=101), project_id)

    assert response.status_code == 200
    assert json.loads(response.content) == {
        "status": 1,
        "data": {"workspace": None},
    }
    assert calls == [(101, {"project_id": project_id, "repository_id": None})]

    invalid = get_private_editor(
        _request("GET", {"workspace_id": str(uuid.uuid4())}, user_id=101),
        project_id,
    )
    assert invalid.status_code == 400
    assert len(calls) == 1


@pytest.mark.parametrize(
    ("view_name", "body", "expected_status"),
    (
        (
            "create_workspace",
            {
                "name": "workspace",
                "runtime_pool_id": "123e4567-e89b-12d3-a456-426614174001",
                "repository_name": "workspace",
                "idempotency_key": "http-create:unavailable",
            },
            503,
        ),
        (
            "start_workspace",
            {
                "expected_version": 2,
                "operation_id": "123e4567-e89b-12d3-a456-426614174003",
                "idempotency_key": "http-start:unavailable",
            },
            503,
        ),
        (
            "resize_workspace",
            {
                "expected_version": 2,
                "idempotency_key": "http-resize:unavailable",
                "disk_bytes": 8192,
                "disk_inodes": 8192,
                "reason": "capacity",
            },
            503,
        ),
    ),
)
def test_http_workspace_mutations_report_persistence_outages_as_503(
    monkeypatch,
    view_name,
    body,
    expected_status,
):
    from backend.api import _helpers as H
    from backend.api import workspaces
    from src.plugin_sdk.errors import PluginUnavailableError

    class Access:
        @staticmethod
        def create_configured_workspace(actor, **kwargs):
            raise PluginUnavailableError("database unavailable")

        @staticmethod
        def request_start(actor, **kwargs):
            raise PluginUnavailableError("database unavailable")

        request_stop = request_start
        request_delete = request_start

        @staticmethod
        def resize_workspace(actor, **kwargs):
            raise PluginUnavailableError("database unavailable")

    monkeypatch.setattr(H, "access_service", Access)
    project_id = "123e4567-e89b-12d3-a456-426614174004"
    workspace_id = "123e4567-e89b-12d3-a456-426614174005"
    view = {
        "create_workspace": workspaces.create_workspace,
        "start_workspace": workspaces.start_workspace,
        "resize_workspace": workspaces.resize_workspace,
    }[view_name]
    args = (project_id,) if view_name == "create_workspace" else (project_id, workspace_id)

    response = view(_request("POST", body, user_id=7), *args)

    assert response.status_code == expected_status
    assert json.loads(response.content) == {
        "status": 0,
        "code": "training_workspace.dependency_unavailable",
        "message": "workspace quota persistence is unavailable",
    }


def test_http_workspace_routes_are_strict_scoped_and_audited(monkeypatch):
    from backend.api import _helpers as H
    from backend.api.workspaces import (
        create_workspace,
        get_workspace,
        get_workspace_traffic,
        list_workspace_operations,
        resize_workspace,
        start_workspace,
    )
    from backend.exceptions import WorkspaceNotFound

    project_id, workspace_id, operation_id = (str(uuid.uuid4()) for _ in range(3))
    calls = []
    audits = []

    class Access:
        def create_configured_workspace(self, actor, **kwargs):
            calls.append(("create", actor.user_id, kwargs))
            return {"workspace": {"id": workspace_id}, "operation": {"id": operation_id}}

        def request_start(self, actor, **kwargs):
            calls.append(("start", actor.user_id, kwargs))
            return {"workspace": {"id": workspace_id}, "operation": {"id": operation_id}}

        request_stop = request_start
        request_delete = request_start

        def resize_workspace(self, actor, **kwargs):
            calls.append(("resize", actor.user_id, kwargs))
            return {
                "workspace": {"id": workspace_id, "disk_quota_bytes": kwargs["disk_bytes"]},
                "operation": {"id": operation_id}, "_replayed": False,
            }

        def list_operations(self, actor, **kwargs):
            calls.append(("operations", actor.user_id, kwargs))
            return ({"id": operation_id, "result": {}},)

        def traffic_summary(self, actor, **kwargs):
            calls.append(("traffic", actor.user_id, kwargs))
            return {"workspace_id": workspace_id, "window_count": 0}

        def get_workspace(self, actor, **kwargs):
            calls.append(("get", actor.user_id, kwargs))
            raise WorkspaceNotFound("workspace not found")

    class Plugin:
        @staticmethod
        def write_audit(user, action, module, content):
            audits.append((user, action, module, json.loads(content)))

    access = Access()
    monkeypatch.setattr(H, "access_service", lambda: access)
    monkeypatch.setattr(H, "plugin_service", lambda: Plugin())
    create_body = {
        "name": "workspace", "runtime_pool_id": str(uuid.uuid4()),
        "repository_name": "workspace", "idempotency_key": "http-create:workspace",
    }

    assert create_workspace(
        _request("POST", create_body, user_id=7), project_id
    ).status_code == 201
    before = len(calls)
    assert create_workspace(
        _request("POST", {**create_body, "owner_user_id": 1}, user_id=7), project_id
    ).status_code == 400
    assert len(calls) == before

    operation_body = {
        "expected_version": 2, "operation_id": str(uuid.uuid4()),
        "idempotency_key": "http-start:workspace",
    }
    assert start_workspace(
        _request("POST", operation_body, user_id=7), project_id, workspace_id
    ).status_code == 202
    assert start_workspace(
        _request("POST", {"expected_version": 2}, user_id=7), project_id, workspace_id
    ).status_code == 400

    assert resize_workspace(
        _request("POST", {
            "expected_version": 3, "idempotency_key": "http-resize:workspace",
            "disk_bytes": 8192, "disk_inodes": 8192, "reason": "capacity",
        }, user_id=9), project_id, workspace_id,
    ).status_code == 200
    assert audits[0][0:3] == (9, "training.workspace.resized", "TrainingWorkspace")

    operations = list_workspace_operations(
        _request("GET", {"limit": "10"}, user_id=7), project_id, workspace_id
    )
    assert operations.status_code == 200
    assert list_workspace_operations(
        _request("GET", {"owner": "8"}, user_id=7), project_id, workspace_id
    ).status_code == 400
    assert get_workspace_traffic(
        _request("GET", {"raw": "1"}, user_id=7), project_id, workspace_id
    ).status_code == 400
    assert get_workspace(
        _request("GET", user_id=7), project_id, workspace_id
    ).status_code == 404


def test_runtime_release_management_http_is_superuser_only_strict_and_audited(
    monkeypatch,
):
    from backend.api import _helpers as H
    from backend.api.runtime_releases import (
        list_runtime_releases,
        register_runtime_release,
        transition_runtime_release,
    )

    calls = []
    audits = []
    template_id = str(uuid.uuid4())
    rollback_id = str(uuid.uuid4())
    envelope = {
        "attestation": {"name": "code-server", "version": 9},
        "signature": "signed-envelope-secret",
    }

    class Service:
        def list_releases(self, actor):
            calls.append(("list", actor.user_id))
            return ({"id": template_id, "rollout_state": "draft"},)

        def create_draft(self, actor, value):
            calls.append(("create", actor.user_id, value))
            return {
                "id": template_id,
                "name": "code-server",
                "version": 9,
                "image_digest": "sha256:" + "a" * 64,
                "attestation_hash": "b" * 64,
                "rollout_state": "draft",
            }

        def transition(self, actor, **value):
            calls.append(("transition", actor.user_id, value))
            return {"id": template_id, "rollout_state": value["target_state"]}

    class Plugin:
        @staticmethod
        def write_audit(user, action, module, content):
            audits.append((user, action, module, json.loads(content)))

    monkeypatch.setattr(H, "image_rollout_service", Service)
    monkeypatch.setattr(H, "plugin_service", Plugin)

    denied = register_runtime_release(
        _request("POST", envelope, user_id=101),
    )
    assert denied.status_code == 403
    assert calls == []

    unknown = register_runtime_release(
        _request("POST", {**envelope, "trusted": True}, user_id=1, superuser=True),
    )
    assert unknown.status_code == 400
    assert calls == []

    listed = list_runtime_releases(_request("GET", user_id=1, superuser=True))
    assert listed.status_code == 200
    assert json.loads(listed.content)["data"]["items"] == [
        {"id": template_id, "rollout_state": "draft"}
    ]

    created = register_runtime_release(
        _request("POST", envelope, user_id=1, superuser=True),
    )
    assert created.status_code == 201
    assert calls[-1] == ("create", 1, {"attestation": envelope})

    transitioned = transition_runtime_release(
        _request(
            "POST",
            {
                "target_state": "canary",
                "canary_percent": 10,
                "rollback_target_id": rollback_id,
                "block_reason": "",
            },
            user_id=1,
            superuser=True,
        ),
        template_id,
    )
    assert transitioned.status_code == 200
    assert calls[-1] == (
        "transition",
        1,
        {
            "template_id": template_id,
            "target_state": "canary",
            "canary_percent": 10,
            "rollback_target_id": rollback_id,
            "block_reason": "",
        },
    )
    assert [item[1] for item in audits] == [
        "training.workspace.template.registered",
        "training.workspace.template.transitioned",
    ]
    assert "signed-envelope-secret" not in repr(audits)


def test_legacy_git_credential_endpoint_is_not_declared():
    from backend import hooks
    from src.plugin_sdk.hook_registry import HookRegistry

    manifest = HookRegistry.to_manifest_dict(HookRegistry.collect(hooks))
    paths = {str(item["path"]) for item in manifest["api_routes"]}
    assert not any(path.endswith("/git-credentials") for path in paths)


@pytest.mark.parametrize('can_edit,role,applied_version,status', [
    (False, 'write', 1, 403), (True, 'read', 1, 409), (True, 'write', 0, 409),
])
@pytest.mark.parametrize('superuser', [False, True])
def test_private_editor_ticket_rejects_denied_or_unapplied_code_access(monkeypatch, can_edit, role, applied_version, status, superuser):
    """系统管理员也不能越过项目代码访问和本地已应用版本门禁。"""
    from backend.api import _helpers as H
    from backend.api import workspaces

    project_id, workspace_id = str(uuid.uuid4()), str(uuid.uuid4())
    plugin = _ticket_plugin(SimpleNamespace(), project_id, workspace_id,
        can_edit=can_edit, role=role, applied_version=applied_version)
    monkeypatch.setattr(H, 'plugin_service', lambda: plugin)
    monkeypatch.setattr(H, 'access_service', lambda: SimpleNamespace(get_private_editor=lambda *_args, **_kwargs:
        {'workspace': {'id': workspace_id, 'project_id': project_id, 'owner_user_id': 101, 'state': 'running'}}))
    monkeypatch.setattr(workspaces, 'workspace_runtime_host', lambda _plugin: pytest.fail('denied actor reached ticket issuer'))
    response = workspaces.issue_private_editor_ticket(_request('POST', {}, user_id=101, superuser=superuser), project_id)
    assert response.status_code == status
    assert json.loads(response.content)['status'] == 0


def test_private_editor_ticket_requires_owned_running_workspace_and_is_no_store(monkeypatch):
    from backend.api import _helpers as H
    from backend.api import workspaces
    from backend.services.ide_public_endpoint import (
        TRUSTED_INGRESS_VERIFIED_HEADER,
        WORKSPACE_INGRESS_BASE_PATH_HEADER,
        WORKSPACE_INGRESS_ORIGIN_HEADER,
        WORKSPACE_INGRESS_URL_STYLE_HEADER,
    )

    project_id = str(uuid.uuid4())
    workspace_id = str(uuid.uuid4())
    calls = []

    class Access:
        @staticmethod
        def get_private_editor(actor, *, project_id, repository_id=None):
            assert actor.user_id == 101
            return {"workspace": {
                "id": workspace_id, "project_id": project_id,
                "owner_user_id": 101, "state": "running",
            }}

    class Plugin:
        @staticmethod
        def get_setting(key, default=None):
            return default

    class RuntimeHost:
        @staticmethod
        def issue_ticket(value):
            calls.append(value)
            return {
                "ticket": "wrt2.key.payload.signature",
                "workspace_id": workspace_id,
                "expires_at": 1_752_355_259,
            }

    monkeypatch.setattr(H, "access_service", lambda: Access())
    monkeypatch.setattr(H, "plugin_service", lambda: _ticket_plugin(Plugin(), project_id, workspace_id))
    monkeypatch.setattr(
        workspaces,
        "workspace_runtime_host",
        lambda plugin: RuntimeHost(),
    )
    response = workspaces.issue_private_editor_ticket(
        _request(
            "POST",
            {},
            user_id=101,
            headers={
                TRUSTED_INGRESS_VERIFIED_HEADER: "1",
                WORKSPACE_INGRESS_ORIGIN_HEADER: "https://workspaces.example.test",
                WORKSPACE_INGRESS_URL_STYLE_HEADER: "subdomain",
                WORKSPACE_INGRESS_BASE_PATH_HEADER: "/panel/plugins/training",
            },
        ),
        project_id,
    )

    assert response.status_code == 200
    assert response["Cache-Control"] == "no-store, max-age=0"
    assert calls == [{
        "workspace_id": workspace_id,
        "user_id": 101,
        "route_namespace": project_id,
    }]
    payload = json.loads(response.content)["data"]
    assert payload["ticket"].startswith("wrt2.")
    workspace_origin = (
        f"https://ws-{workspace_id.replace('-', '')}.workspaces.example.test"
    )
    assert payload["session_exchange_url"] == f"{workspace_origin}/_session"
    assert payload["ide_url"] == f"{workspace_origin}/"
    assert "host" not in repr(payload)


def test_private_editor_ticket_rejects_missing_session_and_client_workspace_ids(monkeypatch):
    from backend.api import _helpers as H
    from backend.api import workspaces

    project_id = str(uuid.uuid4())

    class Access:
        @staticmethod
        def get_private_editor(actor, *, project_id, repository_id=None):
            return {"workspace": None}

    monkeypatch.setattr(H, "access_service", lambda: Access())
    missing = workspaces.issue_private_editor_ticket(
        _request("POST", {}, user_id=101), project_id,
    )
    assert missing.status_code == 404
    assert json.loads(missing.content)["code"] == "training_workspace.not_found"

    malformed = workspaces.issue_private_editor_ticket(
        _request("POST", {"workspace_id": str(uuid.uuid4())}, user_id=101),
        project_id,
    )
    assert malformed.status_code == 400
    assert json.loads(malformed.content)["code"] == "training_workspace.validation_error"


def test_ide_ticket_rejects_mismatched_trusted_ingress_configuration(monkeypatch):
    from backend.api import _helpers as H
    from backend.api import workspaces
    from backend.services.ide_public_endpoint import (
        TRUSTED_INGRESS_VERIFIED_HEADER,
        WORKSPACE_INGRESS_BASE_PATH_HEADER,
        WORKSPACE_INGRESS_ORIGIN_HEADER,
        WORKSPACE_INGRESS_URL_STYLE_HEADER,
    )

    project_id = str(uuid.uuid4())
    workspace_id = str(uuid.uuid4())

    class Access:
        @staticmethod
        def get_private_editor(actor, *, project_id, repository_id=None):
            return {"workspace": {"id": workspace_id, "project_id": project_id, "state": "running"}}

    class Plugin:
        @staticmethod
        def get_setting(key, default=None):
            settings = {
                "workspace_public_origin": "https://panel.example.com",
                "workspace_public_url_style": "base_path",
                "workspace_public_base_path": "/panel/plugins/training",
            }
            return settings.get(key, default)

    class RuntimeHost:
        @staticmethod
        def issue_ticket(value):
            return {
                "ticket": "wrt2.key.payload.signature",
                "workspace_id": workspace_id,
                "expires_at": 1_752_355_259,
            }

    monkeypatch.setattr(H, "access_service", lambda: Access())
    monkeypatch.setattr(H, "plugin_service", lambda: _ticket_plugin(Plugin(), project_id, workspace_id))
    monkeypatch.setattr(workspaces, "workspace_runtime_host", lambda plugin: RuntimeHost())

    response = workspaces.issue_private_editor_ticket(
        _request(
            "POST",
            {},
            user_id=101,
            headers={
                TRUSTED_INGRESS_VERIFIED_HEADER: "1",
                WORKSPACE_INGRESS_ORIGIN_HEADER: "https://panel.example.com",
                WORKSPACE_INGRESS_URL_STYLE_HEADER: "base_path",
                WORKSPACE_INGRESS_BASE_PATH_HEADER: "/wrong-path",
            },
        ),
        project_id,
    )

    assert response.status_code == 502
    assert json.loads(response.content)["code"] == "training_workspace.protocol_error"


def test_ide_ticket_rejects_missing_trusted_ingress_configuration(monkeypatch):
    from backend.api import _helpers as H
    from backend.api import workspaces

    project_id = str(uuid.uuid4())
    workspace_id = str(uuid.uuid4())

    class Access:
        @staticmethod
        def get_private_editor(actor, *, project_id, repository_id=None):
            return {"workspace": {"id": workspace_id, "project_id": project_id, "state": "running"}}

    class Plugin:
        @staticmethod
        def get_setting(key, default=None):
            return default

    class RuntimeHost:
        @staticmethod
        def issue_ticket(value):
            return {
                "ticket": "wrt2.key.payload.signature",
                "workspace_id": workspace_id,
                "expires_at": 1_752_355_259,
            }

    monkeypatch.setattr(H, "access_service", lambda: Access())
    monkeypatch.setattr(H, "plugin_service", lambda: _ticket_plugin(Plugin(), project_id, workspace_id))
    monkeypatch.setattr(workspaces, "workspace_runtime_host", lambda plugin: RuntimeHost())

    response = workspaces.issue_private_editor_ticket(
        _request("POST", {}, user_id=101), project_id,
    )

    assert response.status_code == 502
    assert json.loads(response.content)["code"] == "training_workspace.protocol_error"


def test_ide_ticket_supports_plugin_owned_base_path_url_style(monkeypatch):
    from backend.api import _helpers as H
    from backend.api import workspaces

    project_id = str(uuid.uuid4())
    workspace_id = str(uuid.uuid4())

    class Access:
        @staticmethod
        def get_private_editor(actor, *, project_id, repository_id=None):
            return {"workspace": {
                "id": workspace_id, "project_id": project_id,
                "owner_user_id": 101, "state": "running",
            }}

    class Plugin:
        @staticmethod
        def get_setting(key, default=None):
            settings = {
                "workspace_public_origin": "https://panel.example.com",
                "workspace_public_url_style": "base_path",
                "workspace_public_base_path": "/api/plugin/training-workspace",
            }
            return settings.get(key, default)

    class RuntimeHost:
        @staticmethod
        def issue_ticket(value):
            return {
                "ticket": "wrt2.key.payload.signature",
                "workspace_id": workspace_id,
                "expires_at": 1_752_355_259,
            }

    monkeypatch.setattr(H, "access_service", lambda: Access())
    monkeypatch.setattr(H, "plugin_service", lambda: _ticket_plugin(Plugin(), project_id, workspace_id))
    monkeypatch.setattr(
        workspaces,
        "workspace_runtime_host",
        lambda plugin: RuntimeHost(),
    )

    response = workspaces.issue_private_editor_ticket(
        _request(
            "POST",
            {},
            user_id=101,
            headers={
                "X-Sm-Trusted-Ingress-Verified": "1",
                "X-Runtime-Ingress-Workspace-Origin": "https://panel.example.com",
                "X-Runtime-Ingress-Workspace-Url-Style": "base_path",
                "X-Runtime-Ingress-Workspace-Base-Path": "/api/plugin/training-workspace",
            },
        ),
        project_id,
    )

    payload = json.loads(response.content)["data"]
    base = (
        "https://panel.example.com/api/plugin/training-workspace/"
        f"{project_id}/workspaces/{workspace_id}/code-server"
    )
    assert payload["session_exchange_url"] == f"{base}/_session"
    assert payload["ide_url"] == base


def test_runtime_release_detail_and_pool_catalog_are_admin_only_and_strict(monkeypatch):
    from backend.api import _helpers as H
    from backend.api.runtime_releases import (
        get_runtime_release,
        list_runtime_release_catalog,
    )

    template_id = str(uuid.uuid4())
    pool_id = str(uuid.uuid4())
    calls = []

    class Rollout:
        @staticmethod
        def get_release(actor, *, template_id):
            calls.append(("detail", actor.user_id, template_id))
            return {
                "release": {"id": template_id, "name": "code-server", "version": 8},
                "history": (),
            }

        @staticmethod
        def list_runtime_pool_catalog(actor):
            calls.append(("catalog", actor.user_id))
            return {
                "items": ({
                    "id": pool_id,
                    "name": "GPU Pool",
                    "target_kind": "dedicated_hosts",
                    "storage_mode": "shared",
                    "architectures": ["x86_64"],
                    "health": "healthy",
                    "draining": False,
                    "available": True,
                },),
            }

    monkeypatch.setattr(H, "image_rollout_service", lambda: Rollout())

    detail = get_runtime_release(
        _request("GET", user_id=9, superuser=True), template_id,
    )
    assert detail.status_code == 200
    assert json.loads(detail.content)["data"]["release"]["id"] == template_id

    catalog = list_runtime_release_catalog(
        _request("GET", user_id=9, superuser=True),
    )
    assert catalog.status_code == 200
    assert json.loads(catalog.content)["data"]["items"][0]["id"] == pool_id
    assert calls == [("detail", 9, template_id), ("catalog", 9)]

    invalid = get_runtime_release(
        _request("GET", {"include": "secrets"}, user_id=9, superuser=True), template_id,
    )
    assert invalid.status_code == 400
    assert len(calls) == 2

    forbidden = list_runtime_release_catalog(
        _request("GET", user_id=9, superuser=False),
    )
    assert forbidden.status_code == 403
    assert len(calls) == 2


def test_runtime_release_detail_maps_missing_template_to_not_found(monkeypatch):
    from backend.api import _helpers as H
    from backend.api.runtime_releases import get_runtime_release
    from backend.exceptions import WorkspaceNotFound

    class Rollout:
        @staticmethod
        def get_release(actor, *, template_id):
            raise WorkspaceNotFound("runtime template is unavailable")

    monkeypatch.setattr(H, "image_rollout_service", lambda: Rollout())
    response = get_runtime_release(
        _request("GET", user_id=9, superuser=True), str(uuid.uuid4()),
    )

    assert response.status_code == 404
    assert json.loads(response.content)["code"] == "training_workspace.not_found"
