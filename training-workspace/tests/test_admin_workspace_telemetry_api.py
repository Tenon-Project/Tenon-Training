from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import patch

from src.tests.plugin_modules import load_plugin_module

_API_HELPERS = load_plugin_module("training-workspace", "api/_helpers")
_API_WORKSPACES = load_plugin_module("training-workspace", "api/workspaces")
_DTOS = load_plugin_module("training-workspace", "dtos")
_EXCEPTIONS = load_plugin_module("training-workspace", "exceptions")
_TELEMETRY_STREAM = load_plugin_module("training-workspace", "services/telemetry_stream")


def _make_request(*, data=None, query=None):
    return SimpleNamespace(
        GET=dict(query or {}),
        data=data if data is not None else {},
        body=b"{}",
    )


def test_coerce_preserves_finite_floats_in_json_response():
    response = _API_HELPERS.success(
        {
            "sampled_at": "2026-12-25T12:00:00+00:00",
            "items": [
                {
                    "workspace_id": "76805f10-386a-46b1-b94e-eddf28a813b4",
                    "storage_percent": 42.5,
                    "cpu_percent": 38.4,
                    "nan_value": float("nan"),
                }
            ],
        }
    )
    payload = json.loads(response.content.decode("utf-8"))
    item = payload["data"]["items"][0]
    assert item["storage_percent"] == 42.5
    assert isinstance(item["storage_percent"], float)
    assert item["cpu_percent"] == 38.4
    assert isinstance(item["cpu_percent"], float)
    assert item["nan_value"] is None


def test_telemetry_ticket_rejects_unknown_body_fields_and_query_params():
    actor = _DTOS.ActorContext(user_id=7, username="ops-admin", is_superuser=False)

    req_bad_body = _make_request(data={"unexpected": 1})
    with patch.object(_API_HELPERS, "require_actor", return_value=actor):
        resp_body = _API_WORKSPACES.get_admin_telemetry_stream_ticket(req_bad_body)
    assert resp_body.status_code == 400

    req_bad_query = _make_request(query={"foo": "bar"})
    with patch.object(_API_HELPERS, "require_actor", return_value=actor):
        resp_query = _API_WORKSPACES.get_admin_telemetry_stream_ticket(req_bad_query)
    assert resp_query.status_code == 400


def test_telemetry_ticket_enforces_admin_access_and_preserves_real_is_superuser():
    # A real plugin lifecycle integration test can reload the namespace after
    # collection. Use the active module generation for all four participants,
    # including the service imported lazily by the API.
    _API_WORKSPACES = load_plugin_module("training-workspace", "api/workspaces")
    _API_HELPERS = _API_WORKSPACES.H
    _TELEMETRY_STREAM = load_plugin_module("training-workspace", "services/telemetry_stream")
    _DTOS = load_plugin_module("training-workspace", "dtos")
    _EXCEPTIONS = load_plugin_module("training-workspace", "exceptions")
    assert issubclass(_TELEMETRY_STREAM.WorkspaceForbidden, _API_WORKSPACES.TrainingWorkspaceError)
    actor = _DTOS.ActorContext(user_id=19, username="project-admin", is_superuser=False)
    req = _make_request()

    class FakeAccessDenied:
        def require_admin_access(self, _actor, *, projects):
            raise _EXCEPTIONS.WorkspaceForbidden("workspace administration required")

    with (
        patch.object(_API_HELPERS, "require_actor", return_value=actor),
        patch.object(_API_HELPERS, "list_visible_projects", return_value=[]),
        patch.object(_API_HELPERS, "access_service", return_value=FakeAccessDenied()),
    ):
        denied = _API_WORKSPACES.get_admin_telemetry_stream_ticket(req)
    assert denied.status_code == 403

    captured: list[tuple[str, dict[str, object]]] = []

    class FakePlugin:
        def host_open_realtime_stream(self, stream_id, **kwargs):
            return stream_id

        def host_issue_stream_subscription_ticket(self, stream_id, subscriber):
            captured.append((stream_id, dict(subscriber)))
            return SimpleNamespace(url="/api/plugins/training-workspace/streams/sse?ticket=ok", expires_at=9999999999)

    class FakeAccessAllowed:
        def require_admin_access(self, _actor, *, projects):
            return None

    with (
        patch.object(_API_HELPERS, "require_actor", return_value=actor),
        patch.object(_API_HELPERS, "list_visible_projects", return_value=[{"id": "90fd3c0f-a3cb-41da-b07c-25e0e06629bb", "name": "Demo"}]),
        patch.object(_API_HELPERS, "access_service", return_value=FakeAccessAllowed()),
        patch.object(_TELEMETRY_STREAM, "get_plugin", return_value=FakePlugin()),
    ):
        denied_scoped = _API_WORKSPACES.get_admin_telemetry_stream_ticket(req)
    assert denied_scoped.status_code == 403
    assert captured == []
    admin = _DTOS.ActorContext(user_id=19, username="global-admin", is_superuser=True)
    with (
        patch.object(_API_HELPERS, "require_actor", return_value=admin),
        patch.object(_API_HELPERS, "list_visible_projects", return_value=[]),
        patch.object(_API_HELPERS, "access_service", return_value=FakeAccessAllowed()),
        patch.object(_TELEMETRY_STREAM, "get_plugin", return_value=FakePlugin()),
    ):
        allowed = _API_WORKSPACES.get_admin_telemetry_stream_ticket(req)
    assert allowed.status_code == 200
    body = json.loads(allowed.content.decode("utf-8"))
    assert body["data"]["stream_id"] == "admin/workspaces/telemetry"
    assert captured == [("admin/workspaces/telemetry", {"user_id": 19, "is_superuser": True})]

def test_global_invalidation_contains_no_workspace_identity_or_event_metadata():
    captured = []
    plugin = SimpleNamespace(host_open_realtime_stream=lambda *a, **k: None,
                             host_push_realtime_event=lambda *a: captured.append(a))
    with patch.object(_TELEMETRY_STREAM, "get_plugin", return_value=plugin):
        _TELEMETRY_STREAM.publish_admin_workspace_telemetry(
            "76805f10-386a-46b1-b94e-eddf28a813b4", kind="storage", ts_ms=123)
    assert captured == [("admin/workspaces/telemetry", "workspace.telemetry.updated", {})]

def test_scoped_snapshot_only_queries_catalog_workspaces_and_preserves_zero_vs_unknown():
    access = load_plugin_module("training-workspace", "services/access")
    actor = _DTOS.ActorContext(user_id=19, username="scoped-admin")
    project = "90fd3c0f-a3cb-41da-b07c-25e0e06629bb"
    known = "76805f10-386a-46b1-b94e-eddf28a813b4"
    unknown = "b7e6a5f4-0c1d-4e2f-9a3b-5c6d7e8f9a0b"
    calls = []
    class Repo:
        def reservation_limits_by_workspace(self, ids):
            assert ids == (known, unknown)
            return {}
        def traffic_summary(self, *, workspace_id, project_id):
            calls.append((workspace_id, project_id))
            if workspace_id == unknown:
                raise ValueError("fixture unavailable")
            return {"ingress_bytes": 0, "egress_bytes": 0, "peak_connections": 0, "window_count": 1}
    service = access.WorkspaceAccessService(None, lifecycle=None,
        resolve_project_role=lambda _a, _p: "admin", list_runtime_pools=lambda _a: [],
        require_code_access=lambda _p, _u: 1)
    allowed = ({"id": project, "name": "Scoped project"},)
    def scoped_catalog(current, *, projects):
        assert current == actor and projects == allowed
        return {"items": [{"id": known, "project_id": project}, {"id": unknown, "project_id": project}]}
    with patch.object(service, "_repo", return_value=Repo()), patch.object(service, "list_admin_workspaces", side_effect=scoped_catalog):
        result = service.list_admin_workspace_telemetry(actor, projects=allowed)
    assert calls == [(known, project), (unknown, project)]
    first, second = result["items"]
    assert first["network_ingress_bytes"] == first["network_egress_bytes"] == first["network_peak_connections"] == 0
    assert second["network_ingress_bytes"] is None and second["network_egress_bytes"] is None and second["network_peak_connections"] is None
