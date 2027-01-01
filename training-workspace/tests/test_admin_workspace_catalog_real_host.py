from __future__ import annotations

from datetime import datetime, timezone
from uuid import uuid4

import pytest

from src.apps.core.plugin_services.contracts import PluginInvocationIdentity
from src.apps.plugin.core.manifest_v2 import normalize_api_v2_data_contract
from src.apps.plugin.core.plugin_data import PluginDataGateway
from src.plugin_sdk.data import DataClient
from workspace_test_manifest import load_test_manifest


pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]


class _CountingGateway:
    def __init__(self):
        self.calls = []
        self._gateway = PluginDataGateway(
            plugin_id="training-workspace",
            identity=PluginInvocationIdentity(
                caller_plugin_id="training-workspace", final_user_id=7, project_ids=(),
                invocation_id=str(uuid4()), source="worker",
            ),
            grants=normalize_api_v2_data_contract(load_test_manifest()).plugin_models,
        )

    def call_data(self, repository, operation, request):
        self.calls.append((repository, operation))
        return self._gateway.call(repository, operation, request)


def _workspace(Model, project_id, user_id, *, deleted=False):
    wid = uuid4()
    return Model(id=wid, project_id=project_id, owner_user_id=user_id,
                 name=f"workspace-{wid}", runtime_pool_id=uuid4(),
                 runtime_template_version_id=uuid4(), resource_class="cpu-small",
                 volume_ref=f"workspace-volume://{wid}",
                 deleted_at=datetime.now(timezone.utc) if deleted else None)


def test_admin_catalog_batches_actual_gateway_calls_without_expanding_scope(workspace_database):
    from backend.dtos import ActorContext
    from backend.repositories import WorkspaceAccessRepository
    from backend.services.access import WorkspaceAccessService
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    actor = ActorContext(user_id=7)
    roles = {str(uuid4()): "admin" for _ in range(12)}
    roles[str(uuid4())] = "member"
    member = next(project for project, role in roles.items() if role == "member")
    hidden = str(uuid4())
    workspace = workspace_database["Workspace"]
    fixtures = [_workspace(workspace, project, 8) for project in roles]
    fixtures.extend((_workspace(workspace, member, 7), _workspace(workspace, hidden, 7),
                     _workspace(workspace, next(iter(roles)), 8, deleted=True)))
    workspace.objects.bulk_create(fixtures)
    gateway = _CountingGateway()
    repository = WorkspaceAccessRepository(DataClient(gateway))
    role_calls, owner_calls, catalog_calls = [], [], []

    def project_role(_actor, project):
        role_calls.append(project)
        return roles[project]

    def role_catalog(_actor):
        catalog_calls.append(_actor.user_id)
        return [{"id": project, "name": project, "role": role} for project, role in roles.items()]

    def owners(ids):
        owner_calls.append(ids)
        return {}

    service = WorkspaceAccessService(
        repository, lifecycle=None, resolve_project_role=project_role,
        list_runtime_pools=lambda _: (), list_project_catalog_with_roles=role_catalog,
        list_user_summaries=owners,
    )
    first = next(iter(roles))
    with CaptureQueriesContext(connection) as previous:
        # Original endpoint's first role probe, per-catalog checks and per-project list.
        service._role(actor, first)
        service.list_runtime_templates(actor, project_id=first)
        service.list_pools(actor, project_id=first)
        expected = tuple(row for project in roles for row in service.list_workspaces(actor, project_id=project))
    previous_calls = len(gateway.calls)
    previous_roles = len(role_calls)
    previous_owners = len(owner_calls)
    gateway.calls.clear()
    role_calls.clear()
    owner_calls.clear()
    with CaptureQueriesContext(connection) as optimized:
        catalog = service.list_admin_workspaces(actor)
    observed = [{key: value for key, value in row.items() if key != "project_name"} for row in catalog["items"]]
    assert observed == list(expected)
    assert {row["id"] for row in observed} == {str(row.id) for row in fixtures if
        not row.deleted_at and str(row.project_id) != hidden and
        (str(row.project_id) != member or row.owner_user_id == 7)}
    assert previous_roles == len(roles)  # Per-request role cache deduplicates the first project.
    assert catalog_calls == [7] and not role_calls
    assert previous_owners == len(roles) and len(owner_calls) == 1
    assert len(gateway.calls) < previous_calls
    assert len(optimized) < len(previous)
    print(f"workspace catalog ({connection.vendor}): role round trips {previous_roles}->1, "
          f"owner summaries {previous_owners}->1, host data calls {previous_calls}->{len(gateway.calls)}, "
          f"SQL {len(previous)}->{len(optimized)}")


def test_batched_project_scope_paginates_and_never_issues_an_empty_or_invalid_query(workspace_database):
    from backend.repositories import WorkspaceAccessRepository

    a, b, hidden = (str(uuid4()) for _ in range(3))
    workspace = workspace_database["Workspace"]
    rows = [_workspace(workspace, a if index < 260 else b, 7) for index in range(501)]
    rows += [_workspace(workspace, hidden, 7), _workspace(workspace, a, 8)]
    workspace.objects.bulk_create(rows)
    gateway = _CountingGateway()
    repository = WorkspaceAccessRepository(DataClient(gateway))
    assert repository.list_workspaces_for_projects(project_ids=(), owner_user_id=None) == ()
    with pytest.raises(ValueError):
        repository.list_workspaces_for_projects(project_ids=("not-a-uuid",), owner_user_id=None)
    with pytest.raises(ValueError):
        repository.list_workspaces_for_projects(project_ids=(a, a), owner_user_id=None)
    assert gateway.calls == []
    observed = repository.list_workspaces_for_projects(project_ids=(a, b), owner_user_id=7)
    assert len(observed) == 501
    assert {row["id"] for row in observed} == {str(row.id) for row in rows[:501]}
    assert gateway.calls.count(("Workspace", "list")) == 2


def test_telemetry_batches_scoped_traffic_in_one_query(workspace_database):
    from backend.repositories import WorkspaceAccessRepository
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    model = workspace_database["WorkspaceTrafficUsage"]
    now = datetime.now(timezone.utc)
    pairs = tuple((str(uuid4()), str(uuid4())) for _ in range(25))
    def usage(pair, amount):
        return model(id=uuid4(), workspace_id=pair[0], project_id=pair[1], owner_user_id=7,
                     pool_id=uuid4(), lease_id=uuid4(), fencing_epoch=1, placement_version=1,
                     protocol="https", window_started_at=now, window_ended_at=now,
                     ingress_bytes=amount, egress_bytes=4, peak_connections=amount)

    model.objects.bulk_create([usage(pair, 1) for pair in pairs] + [
        usage(pairs[0], 3), usage((pairs[0][0], pairs[1][1]), 999),
    ])
    gateway = _CountingGateway()
    repository = WorkspaceAccessRepository(DataClient(gateway))
    with CaptureQueriesContext(connection) as sql:
        result = repository.traffic_by_workspace(pairs)
    assert len(sql) == 1
    assert gateway.calls == [("WorkspaceTrafficUsage", "query_grouped")]
    assert set(result) == set(pairs)
    assert result[pairs[0]] == {"ingress_bytes": 4, "egress_bytes": 8, "peak_connections": 3}
    assert repository.traffic_summary(workspace_id=pairs[0][0], project_id=pairs[0][1])["window_count"] == 2


def test_workspace_project_predicate_does_not_add_approval_capability():
    from copy import deepcopy
    from src.apps.plugin.permissions import get_manifest_approval_ids

    manifest = load_test_manifest()
    previous = deepcopy(manifest)
    workspace = next(model for model in previous["database_models"] if model["name"] == "Workspace")
    workspace["access"]["filters"]["project_id"].remove("in")
    assert set(get_manifest_approval_ids(manifest)) == set(get_manifest_approval_ids(previous))


def test_unsigned_runtime_template_targets_respect_declared_page_limit(workspace_database, monkeypatch):
    from backend.repositories import WorkspaceAccessRepository
    from backend.repositories.environment import EnvironmentRepository
    from test_v3_image_rollout import _template_row

    templates = workspace_database["WorkspaceRuntimeTemplateVersion"]
    targets = workspace_database["WorkspaceEnvTarget"]
    sources = {}
    template_rows, target_rows = [], []
    for version in range(1, 106):
        artifact_id, revision_id = str(uuid4()), str(uuid4())
        fields = _template_row(template_id=artifact_id, version=version, state="active")
        fields.update(signature_ref="", release_key_id="", attestation_hash=None)
        template_rows.append(templates(**fields))
        sources[artifact_id] = revision_id
        target_rows.append(targets(
            id=uuid4(), revision_id=revision_id, arch="x86_64",
            artifact_id=artifact_id, source_revision_id=revision_id, selection="built",
            image_digest=fields["image_digest"], idempotency_key=f"page-limit:{version}",
        ))
    templates.objects.bulk_create(template_rows)
    targets.objects.bulk_create(target_rows)

    def verify_digest(data, target):
        assert target.source_revision_id == sources[target.artifact_id]
        return "sha256:" + "a" * 64

    monkeypatch.setattr(EnvironmentRepository, "_target_digest", staticmethod(verify_digest))
    gateway = _CountingGateway()
    result = WorkspaceAccessRepository(DataClient(gateway)).list_runtime_templates()
    assert {row["id"] for row in result} == set(sources)
    assert gateway.calls.count(("WorkspaceEnvTarget", "list")) == 2
