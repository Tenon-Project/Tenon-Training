from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.test import RequestFactory


def uid():
    return str(uuid4())


def test_preview_is_admin_and_owner_only(monkeypatch):
    from backend.api.environment_preview import previews, preview, ticket, H
    req = RequestFactory()
    for verb, view, args in (
            ("GET", previews, ()), ("POST", previews, ()),
            ("GET", preview, (uid(),)), ("DELETE", preview, (uid(),)),
            ("POST", ticket, (uid(),))):
        request = req.generic(verb, "/")
        request.context = None
        request.jwt_payload = SimpleNamespace(user_id=10, username="normal", is_superuser=False)
        request.data = {"is_superuser": True}
        assert view(request, *args).status_code == 403


@pytest.fixture
def setup(monkeypatch):
    import test_v3_lifecycle as lifecycle
    from test_environment import config
    from test_v3_image_rollout import _template_row
    from backend.services.environment_preview import PreviewRepository
    monkeypatch.setattr(lifecycle, "_LIFECYCLE_MODELS", (
        "WorkspaceEnvPreview", "WorkspaceEnvAttempt", "WorkspaceEnvBuild",
        "WorkspaceRuntimeTemplateVersion"))
    host = lifecycle._host()
    data = host.context().data
    artifact, bid, attempt = uid(), uid(), uid()
    row = _template_row(template_id=artifact, version=2, state="active")
    from backend.services.environment import EnvironmentRecipe
    row["architectures_json"] = ["arm64"]
    row["origin"] = "environment_builder"
    row["recipe_hash"] = EnvironmentRecipe.parse(config()).digest
    models = host.gateway.declared_v3_models
    models["WorkspaceRuntimeTemplateVersion"].rows.append(row)
    models["WorkspaceEnvBuild"].rows.append({"id": bid, "version": 1, "input_json": config()})
    models["WorkspaceEnvAttempt"].rows.append({"id": attempt, "version": 1,
        "build_id": bid, "arch": "arm64", "state": "succeeded", "artifact_id": artifact,
        "image_digest": row["image_digest"]})
    return PreviewRepository(data), attempt, models


def test_create_idempotency_and_owner(setup):
    from backend.exceptions import WorkspaceForbidden, WorkspaceConflictError, WorkspaceValidationError
    repo, attempt, models = setup
    now = datetime.now(timezone.utc)
    key = uid()
    first = repo.create(1, attempt, key, now=now)
    assert first == repo.create(1, attempt, key, now=now)
    assert first["state"] == "queued"
    assert len(repo.list(2)) == 0
    for method in (repo.owned, repo.view, repo.stop):
        with pytest.raises(WorkspaceForbidden):
            method(2, first["id"])
    with pytest.raises(WorkspaceConflictError):
        repo.create(1, uid(), key, now=now)
    with pytest.raises(WorkspaceValidationError):
        repo.create(1, "../workspace", key, now=now)
    assert repo.stop(1, first["id"])["state"] == "deleting"
    assert repo.stop(1, first["id"])["state"] == "deleting"


def test_preview_rejects_failed_and_mismatching_build(setup):
    from backend.exceptions import WorkspaceConflictError
    repo, attempt, models = setup
    row = models["WorkspaceEnvAttempt"].rows[0]
    for patch in ({"state": "failed"}, {"state": "succeeded", "image_digest": "sha256:" + "0" * 64}):
        row.update(patch)
        with pytest.raises(WorkspaceConflictError):
            repo.create(1, attempt, uid(), now=datetime.now(timezone.utc))


def test_preview_spec_disallows_secrets_and_network_and_wrong_arch(setup):
    from backend.services.environment_preview import _attempt, _pool, _runtime_request
    from backend.runtime_identity import to_host_runtime_identity
    from backend.exceptions import WorkspaceConflictError
    from src.apps.core.runtime_control.contracts import parse_runtime_spec
    repo, attempt, _ = setup
    created = repo.create(1, attempt, uid(), now=datetime.now(timezone.utc))
    row = repo.owned(1, created["id"])
    fields, artifact, recipe = _attempt(repo.data, attempt)
    pool = {"id": uid(), "architectures": ["arm64"], "available": True,
            "draining": False, "storage_mode": "node_local"}
    fake = SimpleNamespace(list_pools=lambda actor: [dict(pool, architectures=["x86_64"])])
    with pytest.raises(WorkspaceConflictError):
        _pool(fake, row.fields, "arm64")
    spec = _runtime_request(row.fields, artifact, recipe, pool)["spec"]
    assert spec["project_id"] == spec["workspace_id"] == row.fields["runtime_resource_id"]
    assert spec["secret_files"] == []
    assert spec["network"]["dns_policy"] == "deny_all"
    assert spec["network"]["allowed_hosts"] == []
    assert spec["plugin_environment"] == {"SM_WORKSPACE_ENV_PREVIEW": "1"}
    assert spec["volume"]["volume_ref"] == "workspace-volume://" + spec["workspace_id"]
    # Validate against the actual host's strict wire schema, not a fixture DTO.
    parsed = parse_runtime_spec(to_host_runtime_identity(spec))
    assert parsed.resource_id == spec["workspace_id"]


class Host:
    def __init__(self):
        self.pool = uid()
        self.lease = uid()
        self.placement = uid()
        self.calls = []
        self.absent = False

    def list_pools(self, _):
        return [{"id": self.pool, "architectures": ["arm64"], "available": True,
                 "draining": False, "storage_mode": "node_local"}]

    def summary(self, rid, state="active"):
        return {"workspace_id": rid, "lease_id": self.lease, "placement_id": self.placement,
                "state": state, "fencing_epoch": 1, "placement_version": 1,
                "expires_at": (datetime.now(timezone.utc) + timedelta(seconds=180)).isoformat()}

    def prepare_runtime(self, request):
        self.calls.append(("prepare", request))
        return self.summary(request["spec"]["workspace_id"], "acquiring")

    def resolve_runtime_placement(self, rid):
        return {"workspace_id": rid, "pool_id": self.pool, "architecture": "arm64", "disk_hard_quota": True}

    def start_runtime(self, request):
        self.calls.append(("start", request))
        return self.summary(request["spec"]["workspace_id"])

    def cancel_runtime_start(self, request):
        self.calls.append(("cancel", request))
        self.absent = True
        return {"workspace_id": request["workspace_id"], "request_id": request["request_id"],
                "state": "cancelled", "lease_id": self.lease, "fencing_epoch": 1,
                "placement_version": 1, "forced_with_unsaved_risk": False}

    def resolve_runtime_absence(self, rid):
        return {"workspace_id": rid, "absent": self.absent}

    def delete_volume(self, request):
        assert self.absent
        self.calls.append(("delete", request))
        return {"workspace_id": request["workspace_id"], "volume_ref": request["volume_ref"], "deleted": True}

    def resolve_runtime_lease(self, rid):
        return {"workspace_id": rid, "active": not self.absent, "lease_id": self.lease,
                "fencing_epoch": 1, "placement_version": 1,
                "expires_at": (datetime.now(timezone.utc) + timedelta(seconds=20)).isoformat()}

    def renew_runtime(self, request):
        self.calls.append(("renew", request))
        return self.summary(request["workspace_id"])


def test_preview_worker_start_renew_expire_and_cleanup(setup, monkeypatch):
    from backend.services import environment_preview as module
    repo, attempt, _ = setup
    created = repo.create(1, attempt, uid(), now=datetime.now(timezone.utc))
    plugin = SimpleNamespace(ctx=SimpleNamespace(data=repo.data))
    host = Host()
    monkeypatch.setattr(module, "workspace_runtime_host", lambda _: host)
    module.reconcile_previews(plugin, {})
    row = repo.owned(1, created["id"])
    assert row.fields["state"] == "running"
    rid = row.fields["runtime_resource_id"]
    with pytest.raises(module.WorkspaceForbidden):
        module.preview_runtime_event(plugin, {"workspace_id": rid, "lease_id": host.lease,
                                              "event_type": "action", "payload": {"name": "submit_training"}})
    assert module.preview_runtime_event(plugin, {"workspace_id": rid, "lease_id": host.lease,
                                                "event_type": "volume_usage"})["accepted"]
    with pytest.raises(module.WorkspaceForbidden):
        module.preview_runtime_event(plugin, {"workspace_id": rid, "lease_id": uid(), "event_type": "volume_usage"})
    module.reconcile_previews(plugin, {})
    assert [kind for kind, _ in host.calls] == ["prepare", "start", "renew"]
    repo.update(row, {"expires_at": datetime.now(timezone.utc) - timedelta(seconds=1)})
    module.reconcile_previews(plugin, {})
    assert repo.view(1, created["id"])["state"] == "deleted"
    assert [kind for kind, _ in host.calls][-2:] == ["cancel", "delete"]
    assert host.calls[-1][1]["volume_ref"] == f"workspace-volume://{rid}"


def test_preview_uncertain_start_reclaims_before_delete(setup, monkeypatch):
    from backend.services import environment_preview as module
    repo, attempt, _ = setup
    created = repo.create(1, attempt, uid(), now=datetime.now(timezone.utc))
    plugin = SimpleNamespace(ctx=SimpleNamespace(data=repo.data))
    host = Host()
    monkeypatch.setattr(module, "workspace_runtime_host", lambda _: host)
    def failed(request):
        host.calls.append(("start", request))
        raise RuntimeError("uncertain external side effect")
    host.start_runtime = failed
    module.reconcile_previews(plugin, {})
    assert repo.view(1, created["id"])["state"] == "deleting"
    module.reconcile_previews(plugin, {})
    assert repo.view(1, created["id"])["state"] == "deleted"
    assert [kind for kind, _ in host.calls] == ["prepare", "start", "cancel", "delete"]

def test_preview_wrong_placement_never_dispatches(setup, monkeypatch):
    from backend.services import environment_preview as module
    repo, attempt, _ = setup
    created = repo.create(1, attempt, uid(), now=datetime.now(timezone.utc))
    plugin = SimpleNamespace(ctx=SimpleNamespace(data=repo.data))
    host = Host()
    host.resolve_runtime_placement = lambda rid: {"workspace_id": rid, "pool_id": host.pool, "architecture": "x86_64"}
    monkeypatch.setattr(module, "workspace_runtime_host", lambda _: host)
    module.reconcile_previews(plugin, {})
    assert repo.view(1, created["id"])["state"] == "deleting"
    assert [kind for kind, _ in host.calls] == ["prepare"]
    module.reconcile_previews(plugin, {})
    assert [kind for kind, _ in host.calls] == ["prepare", "cancel", "delete"]


def test_preview_ticket_owner_state_lease_and_namespace(setup, monkeypatch):
    from backend.api import environment_preview as api
    from backend.services.ide_public_endpoint import WorkspaceIdePublicEndpoint
    import json
    repo, attempt, _ = setup
    now = datetime.now(timezone.utc)
    created = repo.create(1, attempt, uid(), now=now)
    row = repo.owned(1, created["id"])
    rid = row.fields["runtime_resource_id"]
    audits = []
    plugin = SimpleNamespace(ctx=SimpleNamespace(data=repo.data), write_audit=lambda *args: audits.append(args))
    host = Host()
    issued = []
    def issue(request):
        issued.append(request)
        return {"workspace_id": rid, "ticket": "wrt2.test", "expires_at": int((now + timedelta(seconds=30)).timestamp())}
    host.issue_ticket = issue
    monkeypatch.setattr(api.H, "plugin_service", lambda: plugin)
    monkeypatch.setattr(api, "workspace_runtime_host", lambda proc: host)
    monkeypatch.setattr(api, "workspace_ide_public_endpoint", lambda *args, **kwargs:
        WorkspaceIdePublicEndpoint("https://ide.example.test", url_style="subdomain"))
    request = RequestFactory().post("/")
    request.context = None
    request.data = {}
    request.jwt_payload = SimpleNamespace(user_id=1, username="admin", is_superuser=True)
    assert api.ticket(request, created["id"]).status_code == 409
    row = repo.update(row, {"state": "running", "lease_id": host.lease})
    request.jwt_payload.user_id = 2
    assert api.ticket(request, created["id"]).status_code == 403
    request.jwt_payload.user_id = 1
    response = api.ticket(request, created["id"])
    assert response.status_code == 200
    value = json.loads(response.content)["data"]
    assert "wrt2" not in value["ide_url"]
    assert issued == [{"workspace_id": rid, "user_id": 1, "route_namespace": rid}]
    assert response["Cache-Control"] == "no-store, max-age=0"
    repo.update(row, {"expires_at": now - timedelta(seconds=1)})
    assert api.ticket(request, created["id"]).status_code == 409
    assert len(issued) == 1
    assert len(audits) == 1 and "wrt2" not in str(audits)


@pytest.mark.django_db(transaction=True)
def test_preview_real_plugin_data_transactions_and_worker(setup_real_preview, monkeypatch):
    """Real PluginDataGateway/model contract, not the in-memory SDK emulator."""
    repo, attempt, models = setup_real_preview
    from backend.services import environment_preview as module
    from backend.api import environment_preview as api

    host = Host()
    audits = []
    plugin = SimpleNamespace(ctx=SimpleNamespace(data=repo.data), write_audit=lambda *args: audits.append(args))
    monkeypatch.setattr(module, "workspace_runtime_host", lambda _: host)
    monkeypatch.setattr(api.H, "plugin_service", lambda: plugin)
    request = RequestFactory().post("/")
    request.context = None
    request.jwt_payload = SimpleNamespace(user_id=7, username="admin", is_superuser=True)
    request.data = {"attempt_id": attempt, "request_id": uid()}
    import json
    response = api.previews(request)
    assert response.status_code == 202
    result = json.loads(response.content)["data"]
    assert json.loads(api.previews(request).content)["data"]["id"] == result["id"]
    assert models["WorkspaceEnvPreview"].objects.count() == 1
    assert models["Workspace"].objects.count() == 0
    module.reconcile_previews(plugin, {})
    assert repo.view(7, result["id"])["state"] == "running"
    request.method = "DELETE"
    request.data = {}
    assert api.preview(request, result["id"]).status_code == 202
    module.reconcile_previews(plugin, {})
    assert repo.view(7, result["id"])["state"] == "deleted"
    assert models["WorkspaceEnvPreview"].objects.count() == 1
    assert models["Workspace"].objects.count() == 0
    assert not models["WorkspaceCapabilityGrant"].objects.exists()
    assert not models["WorkspaceGitBinding"].objects.exists()


@pytest.fixture
def setup_real_preview(workspace_database):
    from src.plugin_sdk.data import DataClient
    from test_v3_lifecycle_real_host import _Gateway
    from test_environment import config
    from test_v3_image_rollout import _runtime_defaults
    from backend.services.environment import EnvironmentRecipe
    from backend.services.environment_preview import PreviewRepository
    models = workspace_database
    for name in ("WorkspaceEnvPreview", "WorkspaceEnvAttempt", "WorkspaceEnvBuild"):
        models[name].objects.all().delete()
    bid, artifact, attempt = uid(), uid(), uid()
    recipe = config()
    models["WorkspaceRuntimeTemplateVersion"].objects.create(
        id=artifact, name="preview-test-artifact", version=1, image_digest="sha256:"+"a"*64,
        extension_digest="sha256:"+"b"*64, architectures_json=["arm64"],
        runtime_defaults_json=_runtime_defaults(), origin="environment_builder",
        recipe_hash=EnvironmentRecipe.parse(recipe).digest,
        sbom_ref="minio-object://test/preview", verified_at=datetime.now(timezone.utc),
        vulnerability_state="clean", rollout_state="draft",
    )
    models["WorkspaceEnvBuild"].objects.create(id=bid, draft_seq=1, input_json=recipe,
        input_hash="a"*64, architectures_json=recipe["architectures"], actor_id=7,
        state="partial", request_id=uid(), idempotency_key=uid())
    models["WorkspaceEnvAttempt"].objects.create(id=attempt, build_id=bid, arch="arm64",
        attempt=1, state="succeeded", image_digest="sha256:"+"a"*64,
        builder_job_id="test", last_event_seq=1, artifact_id=artifact, idempotency_key=uid())
    try:
        yield PreviewRepository(DataClient(_Gateway())), attempt, models
    finally:
        for name in ("WorkspaceEnvPreview", "WorkspaceEnvAttempt", "WorkspaceEnvBuild"):
            models[name].objects.all().delete()

def test_preview_refuses_unenforceable_disk_quota(setup, monkeypatch):
    from backend.services import environment_preview as module
    repo, attempt, _ = setup
    created = repo.create(1, attempt, uid(), now=datetime.now(timezone.utc))
    plugin = SimpleNamespace(ctx=SimpleNamespace(data=repo.data))
    host = Host()
    host.resolve_runtime_placement = lambda rid: {
        "workspace_id": rid, "pool_id": host.pool, "architecture": "arm64", "disk_hard_quota": False,
    }
    monkeypatch.setattr(module, "workspace_runtime_host", lambda _: host)
    module.reconcile_previews(plugin, {})
    assert [kind for kind, _ in host.calls] == ["prepare"]
    assert "容量" in repo.view(1, created["id"])["error"]
    module.reconcile_previews(plugin, {})
    assert repo.view(1, created["id"])["state"] == "deleted"
    assert [kind for kind, _ in host.calls] == ["prepare", "cancel", "delete"]
