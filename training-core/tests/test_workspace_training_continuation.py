import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.errors import PluginPermissionError
from src.plugin_sdk.system.users import UserPermissionCheckResponse

from test_managed_repository_access import plugin as actor_plugin
from test_managed_repository_requests import environment

# All cases use a declared in-memory FakeHost; never provision a real DB.
pytestmark = pytest.mark.unit


def setup(monkeypatch, *, user_id=7, active=True):
    from backend.services import workspace_continuation as service

    host, _, project_id = environment()
    plugin = actor_plugin(host, user_id, active=active)
    monkeypatch.setattr(service, '_require_plugin', lambda: plugin)
    monkeypatch.setattr(service, 'get_caller_plugin_id', lambda: 'training-workspace')
    monkeypatch.setattr(service, 'get_actor_user_id', lambda default=None: user_id)
    monkeypatch.setattr(service, 'get_invocation_delegation_id', lambda: 'unit-delegation-id')
    monkeypatch.setattr(service, 'get_invocation_project_ids', lambda: (project_id,))
    monkeypatch.setattr('backend.services.managed_repository_access.get_actor_user_id', lambda default=None: user_id)
    monkeypatch.setattr('backend.services.managed_repository_access.get_invocation_project_ids', lambda: (project_id,))
    monkeypatch.setattr('backend.services.scm_membership._get_plugin', lambda: plugin)
    return service, host, project_id, plugin


def test_current_owner_can_continue_only_with_signed_user_and_project_context(monkeypatch):
    from backend.dtos import ActorContext

    service, _, project_id, _ = setup(monkeypatch)
    service.require_workspace_continuation(ActorContext(user_id=7), project_id, write=True)
    monkeypatch.setattr(service, 'get_invocation_delegation_id', lambda: '')
    with pytest.raises(PluginPermissionError):
        service.require_workspace_continuation(ActorContext(user_id=7), project_id, write=True)


@pytest.mark.parametrize('change', ['actor', 'scope', 'superuser'])
def test_continuation_rejects_actor_project_or_privilege_substitution(monkeypatch, change):
    from backend.dtos import ActorContext

    service, _, project_id, _ = setup(monkeypatch)
    actor = ActorContext(user_id=7, is_superuser=change == 'superuser')
    if change == 'actor':
        monkeypatch.setattr(service, 'get_actor_user_id', lambda default=None: 8)
    if change == 'scope':
        monkeypatch.setattr(service, 'get_invocation_project_ids', lambda: ())
    with pytest.raises(PluginPermissionError):
        service.require_workspace_continuation(actor, project_id, write=True)


def test_account_disable_and_current_submit_permission_revocation_are_enforced(monkeypatch):
    from backend.dtos import ActorContext

    service, _, project_id, plugin = setup(monkeypatch, active=False)
    with pytest.raises(PluginPermissionError):
        service.require_workspace_continuation(ActorContext(user_id=7), project_id, write=True)
    service, _, project_id, plugin = setup(monkeypatch)
    plugin.ctx.users.check_permission = lambda **kwargs: UserPermissionCheckResponse(kwargs['permissions'] != ('plugin.training-core.job.submit',))
    with pytest.raises(PluginPermissionError):
        service.require_workspace_continuation(ActorContext(user_id=7), project_id, write=True)


def test_viewer_can_read_existing_snapshot_but_cannot_create_or_submit(monkeypatch):
    from backend.dtos import ActorContext

    service, host, project_id, _ = setup(monkeypatch, user_id=8)
    host.context().data.repository('ProjectMember').create(CreateRecord({'project_id': project_id, 'user_id': 8, 'role': 'viewer'}), idempotency_key='viewer')
    service.require_workspace_continuation(ActorContext(user_id=8), project_id, write=False)
    with pytest.raises(PluginPermissionError):
        service.require_workspace_continuation(ActorContext(user_id=8), project_id, write=True)


def test_nonmember_system_admin_and_archived_project_cannot_use_private_continuation(monkeypatch):
    from backend.dtos import ActorContext
    from src.plugin_sdk.system.users import CurrentUserProfile

    service, host, project_id, plugin = setup(monkeypatch, user_id=8)
    plugin.ctx.users.get_current_profile = lambda *, identity_only=False: CurrentUserProfile(8, 'admin', '', '', '', None, True)
    with pytest.raises(PluginPermissionError):
        service.require_workspace_continuation(ActorContext(user_id=8), project_id, write=False)
    service, host, project_id, _ = setup(monkeypatch)
    host.gateway.declared_v3_models['Project'].rows[0]['archived'] = True
    with pytest.raises(PluginPermissionError):
        service.require_workspace_continuation(ActorContext(user_id=7), project_id, write=True)


def test_workspace_read_scopes_jobs_and_checks_current_permission(monkeypatch):
    import backend
    import training_core_test_factories as factories
    from uuid import uuid4
    from backend.services import workspace_reads as reads
    from src.plugin_sdk.errors import PluginValidationError

    _, host, project, plugin = setup(monkeypatch)
    monkeypatch.setattr(backend, "_get_plugin", lambda: plugin)
    monkeypatch.setattr(reads, "_require_plugin", lambda: plugin)
    workspace = str(uuid4())

    def query(kind="jobs", project_id=project, **extra):
        return reads.workspace_read({"user_id": 7}, project_id=project_id, workspace_id=workspace,
                                    query={"kind": kind, "page": 1, **extra})

    with factories.sdk_call_context(caller_plugin_id="training-workspace",
                                    callable_name="training.workspace.read", actor_user_id=7,
                                    delegation_id="test", project_ids=(project,)):
        for kind in ("jobs", "project_jobs"):
            assert query(kind) == {"items": [], "more": False,
                                   "project": {"id": project, "name": "Classifier"}}
        assert query("datasets") == {"items": [], "more": False}
        plugin.ctx.users.get_current_profile = actor_plugin(host, 7, superuser=True).ctx.users.get_current_profile
        assert query() == {"items": [], "more": False,
                           "project": {"id": project, "name": "Classifier"}}
        with pytest.raises(PluginPermissionError):
            query(project_id=str(uuid4()))
        with pytest.raises(PluginValidationError):
            query(user_id=8)
        plugin.ctx.users.check_permission = lambda **kwargs: UserPermissionCheckResponse(
            kwargs["permissions"] != ("plugin.training-core.job.read",))
        with pytest.raises(PluginPermissionError):
            query()
    with factories.sdk_call_context(caller_plugin_id="another-plugin",
                                    callable_name="training.workspace.read", actor_user_id=7):
        with pytest.raises(PluginPermissionError):
            query()


def test_workspace_capacity_requires_permission_and_project_scope(monkeypatch):
    import backend
    import training_core_test_factories as factories
    from uuid import uuid4
    from backend.scheduler.dtos import ClusterCapacityDTO, NodeCapacityDTO
    from backend.scheduler.services import plugin_apis_v3
    from backend.services import workspace_reads as reads

    _, _, project, plugin = setup(monkeypatch)
    monkeypatch.setattr(backend, "_get_plugin", lambda: plugin)
    monkeypatch.setattr(reads, "_require_plugin", lambda: plugin)
    node = str(uuid4())
    calls = []

    def capacity(actor, *, project_scoped, project_pool_slug):
        calls.append((actor, project_scoped, project_pool_slug))
        return ClusterCapacityDTO({}, {}, (NodeCapacityDTO(node, {}, {}, free_cpu_count=4),))

    monkeypatch.setattr(plugin_apis_v3, "api_cluster_capacity", capacity)
    with factories.sdk_call_context(caller_plugin_id="training-workspace",
                                    callable_name="training.workspace.read", actor_user_id=7,
                                    delegation_id="test", project_ids=(project,)):
        def query(pid):
            return reads.workspace_read({"user_id": 7}, project_id=pid, workspace_id=str(uuid4()),
                                        query={"kind": "capacity", "page": 1})

        assert query(project)["by_node"][0]["node_uuid"] == node
        assert calls == [({"user_id": 7, "permissions": ("training.scheduler.capacity.read",)}, True, "")]
        with pytest.raises(PluginPermissionError):
            query(str(uuid4()))
        plugin.ctx.users.check_permission = lambda **kwargs: UserPermissionCheckResponse(
            kwargs["permissions"] != ("plugin.training-core.training.scheduler.capacity.read",))
        with pytest.raises(PluginPermissionError):
            query(project)
        assert len(calls) == 1


def test_job_detail_uses_current_job_permission_and_never_projects_secrets(monkeypatch):
    import backend
    from src.apps.plugin.core.invocation import InvocationContextManager, create_invocation_context
    from types import SimpleNamespace
    from uuid import uuid4
    from datetime import datetime, timezone
    from backend.services import workspace_reads as reads, job_query
    from src.plugin_sdk.errors import PluginValidationError

    _, _, project, plugin = setup(monkeypatch)
    monkeypatch.setattr(backend, "_get_plugin", lambda: plugin)
    monkeypatch.setattr(reads, "_require_plugin", lambda: plugin)
    workspace, job_id = str(uuid4()), str(uuid4())
    row = SimpleNamespace(
        id=job_id, project_id=project, name="训练详情", state="running",
        entrypoint="train.py", priority=0, gpu_request_json={"kind": "gpu", "count": 2},
        submitted_at=datetime(2026, 12, 23, tzinfo=timezone.utc),
        started_at=None, finished_at=None, exit_code=None,
        env_vars={"SECRET": "fixture-private"}, args=("private-token",),
        secret_refs=("fixture-private",), runner_exec_handle="do-not-project",
    )
    seen = []
    def get_job(actor, requested):
        seen.append((actor.user_id, requested))
        return row
    monkeypatch.setattr(job_query, "get_job", get_job)
    monkeypatch.setattr(job_query, "job_gpu_allocation_summaries", lambda job, **_: [
        {"model": "Tesla P4", "vendor": "nvidia", "state": "active"},
        {"model": "Tesla P4", "vendor": "nvidia", "state": "reserved"},
        {"model": "V100", "vendor": "nvidia", "state": "released"},
    ])

    def query(**changes):
        return reads.workspace_read(
            {"user_id": 7}, project_id=project, workspace_id=workspace,
            query={"kind": "job_detail", "page": 1, "id": job_id, **changes},
        )

    invocation = create_invocation_context("training-workspace", "training-core", "plugin.api",
                                            "training.workspace.read", actor_user_id=7,
                                            delegation_id="test", project_ids=(project,))
    with InvocationContextManager(invocation):
        result = query()
        assert seen == [(7, job_id)]
        assert result == {
            "id": job_id, "name": "训练详情", "state": "running", "entrypoint": "train.py",
            "priority": 0, "priority_key": "normal", "gpu_count": 2, "compute": "gpu",
            "gpu_models": [{"model": "Tesla P4", "count": 2}], "gpu_request_model": "",
            "submitted_at": "2026-12-23T00:00:00+00:00", "started_at": None,
            "finished_at": None, "exit_code": None,
        }
        assert "fixture-private" not in str(result)
        row.priority = 5
        assert query()["priority_key"] == "high"
        row.priority = 10
        assert query()["priority_key"] == "urgent"
        row.priority = 6
        assert query()["priority_key"] is None
        monkeypatch.setattr(job_query, "job_gpu_allocation_summaries", lambda job, **_: [
            {"model": "Tesla P4", "vendor": "nvidia", "state": "released"},
        ])
        assert query()["gpu_models"] == [{"model": "Tesla P4", "count": 1}]
        monkeypatch.setattr(job_query, "job_gpu_allocation_summaries", lambda job, **_: [])
        row.gpu_request_json["model"] = "Tesla P4"
        assert query()["gpu_models"] == []
        assert query()["gpu_request_model"] == "Tesla P4"
        with pytest.raises(PluginValidationError):
            query(project_id=str(uuid4()))
        row.project_id = str(uuid4())
        with pytest.raises(PluginPermissionError):
            query()
        row.project_id = project
        plugin.ctx.users.check_permission = lambda **kwargs: UserPermissionCheckResponse(False)
        with pytest.raises(PluginPermissionError):
            query()

def test_workspace_reads_nonempty_two_projects_and_two_workspace_sources(monkeypatch):
    """Same user belongs to both projects: normal job access is not enough
    for workspace delegation to read another project's list, details or logs."""
    import backend
    import training_core_test_factories as factories
    from uuid import uuid4
    from backend.services import workspace_reads as reads, log_ingest
    from src.plugin_sdk.errors import PluginValidationError

    _, host, project, plugin = setup(monkeypatch)
    monkeypatch.setattr(backend, "_get_plugin", lambda: plugin)
    monkeypatch.setattr(reads, "_require_plugin", lambda: plugin)
    data = host.context().data
    other_project = data.repository("Project").create(CreateRecord({
        "name": "Other project", "owner_user_id": 7,
        "budget_source_user_id": 7, "created_by_id": 7,
    }), idempotency_key="other-project").key.id
    workspace, other_workspace, other_project_workspace = (str(uuid4()) for _ in range(3))

    def job(pid, source, name, state, index):
        return str(data.repository("TrainingJob").create(CreateRecord({
            "project_id": pid, "source_workspace_id": source,
            "experiment_id": str(uuid4()), "env_preset_version_id": str(uuid4()),
            "name": name, "submitted_by_user_id": 7, "state": state,
            "gpu_request_json": {"kind": "cpu", "count": 1},
            "node_constraint_json": {}, "env_vars_json": {}, "repro_bundle_json": {},
            "args_json": [], "secret_refs_json": [], "secret_bindings_json": [],
            "service_endpoints_json": [], "dataset_version_ids_json": [],
            "assigned_node_uuids_json": [], "assigned_gpu_alloc_ids_json": [],
            "auto_retry_failure_types_json": [],
        }), idempotency_key=f"scope-fixture-{index}").key.id)

    own = job(project, workspace, "Same workspace job", "running", 1)
    history = job(project, other_workspace, "Another workspace history", "completed", 2)
    manual = job(project, None, "Manual project job", "failed", 3)
    foreign = job(other_project, other_project_workspace, "Foreign project job", "completed", 4)
    log_calls = []
    def log_history(actor, job_id, *, stream, limit, max_bytes):
        log_calls.append((actor.user_id, job_id, stream))
        return {"chunks": [{"text": "scoped output"}]}
    monkeypatch.setattr(log_ingest, "read_job_log_history", log_history)

    def query(kind, page=1, pid=project, runtime_binding=None, **fields):
        return reads.workspace_read({"user_id": 7}, project_id=pid, workspace_id=workspace,
                                    query={"kind": kind, "page": page, **fields}, runtime_binding=runtime_binding)

    with factories.sdk_call_context(caller_plugin_id="training-workspace",
                                    callable_name="training.workspace.read", actor_user_id=7,
                                    delegation_id="scope-fixture", project_ids=(project,)):
        all_jobs = query("project_jobs")
        assert all_jobs["project"] == {"id": project, "name": "Classifier"}
        assert {item["id"] for item in all_jobs["items"]} == {own, history, manual}
        assert sum(item["state"] == "completed" for item in all_jobs["items"]) == 1
        assert not all_jobs["more"]
        assert [item["id"] for item in query("jobs")["items"]] == [own]
        assert query("project_jobs", page=2)["items"] == []

        # The owner is allowed to view the second project in Panel, but not
        # through this scoped workspace. Cross-project detail/log reads must
        # be refused before the log storage callback is reached.
        for kind in ("job_detail", "stdout", "stderr"):
            with pytest.raises(PluginPermissionError):
                query(kind, id=foreign)
        assert log_calls == []
        assert query("job_detail", id=own)["id"] == own
        assert query("stdout", id=history)["text"] == "scoped output"
        assert query("stderr", id=own)["text"] == "scoped output"
        assert log_calls == [(7, history, "stdout"), (7, own, "stderr")]
        # The same delegated scope protects new SSE tickets and cursor reads.
        from types import SimpleNamespace
        from backend.services import view_realtime_stream
        binding = {"workspace_id": workspace, "lease_id": str(uuid4()), "fencing_epoch": 3, "placement_version": 1}
        tickets = []
        monkeypatch.setattr(view_realtime_stream, "_ensure_stream", lambda *a, **k: None)
        def issue(local, actor, *, workspace_binding):
            tickets.append((local, actor, workspace_binding))
            return SimpleNamespace(url="/fixture-only")
        monkeypatch.setattr(plugin, "host_issue_stream_subscription_ticket", issue, raising=False)
        assert query("project_stream", runtime_binding=binding)["stream_id"] == f"projects/{project}/telemetry"
        assert query("job_log_stream", id=own, runtime_binding=binding)["stream_id"] == f"jobs/{own}/all"
        assert tickets[-1][2] == binding
        with pytest.raises(PluginPermissionError):
            query("job_log_stream", id=foreign, runtime_binding=binding)
        with pytest.raises(PluginPermissionError):
            query("project_stream", runtime_binding=dict(binding, workspace_id=other_workspace))
        with pytest.raises(PluginPermissionError):
            query("log_history", id=foreign, after_seq=-2, offset=0)
        assert len(tickets) == 2
        text = "中文𠮷\x1b[31m\r" + "a" * 18000
        def merged_history(actor, job_id, *, stream, limit, max_bytes, after_seq=None):
            assert job_id == own and stream == "all"
            return {"chunks": [{"seq": 20, "stream": "stdout", "text": text}], "has_more": False}
        monkeypatch.setattr(log_ingest, "read_job_log_history", merged_history)
        first = query("log_history", id=own, after_seq=-2, offset=0)
        assert first["chunk"]["seq"] == 20 and first["more"] and not first["chunk"]["done"]
        second = query("log_history", id=own, after_seq=19, offset=first["chunk"]["next_offset"])
        assert second["chunk"]["done"] and not second["more"]
        assert first["chunk"]["text"] + second["chunk"]["text"] == text
        with pytest.raises(PluginPermissionError):
            query("project_jobs", pid=other_project)
        with pytest.raises(PluginValidationError):
            query("project_jobs", project_id=other_project)


def test_workspace_priority_keys_match_panel_job_priority_options():
    """Prevent drift between the Panel and the workspace's safe display projection."""
    import re
    from pathlib import Path
    from backend.services.workspace_reads import _PRIORITY_KEYS

    panel = Path(__file__).resolve().parents[1] / "frontend" / "utils" / "jobPriority.ts"
    options = re.findall(r"'training_core\.jobSubmit\.priority\.(\w+)'.*?value:\s*(\d+)", panel.read_text())
    assert {int(value): key for key, value in options} == _PRIORITY_KEYS


def test_shared_gpu_summary_keeps_only_current_or_assigned_job_allocations(monkeypatch):
    from types import SimpleNamespace
    from backend.services.job_query import job_gpu_allocation_summaries
    from backend.scheduler.repositories import SchedulerDataRepository

    allocations = [
        SimpleNamespace(id="historic", state="released", gpu_device_id="unrelated"),
        SimpleNamespace(id="previously-assigned", state="released", gpu_device_id="p4"),
        SimpleNamespace(id="current", state="active", gpu_device_id="p4"),
        SimpleNamespace(id="current-reserved", state="reserved", gpu_device_id="a100"),
        SimpleNamespace(id="missing", state="active", gpu_device_id="removed"),
    ]
    seen = []
    def list_allocations(self, job_id):
        seen.append(job_id)
        return allocations
    devices = {
        "p4": SimpleNamespace(vendor="nvidia", model="Tesla P4", total_memory_bytes=8 * 1024**3, mig_profile=""),
        "a100": SimpleNamespace(vendor="nvidia", model="A100", total_memory_bytes=40 * 1024**3, mig_profile=""),
    }
    monkeypatch.setattr(SchedulerDataRepository, "list_job_gpu_allocations", list_allocations)
    monkeypatch.setattr(SchedulerDataRepository, "get_gpu_device", lambda self, ident: devices.get(ident))
    job = SimpleNamespace(id="authorized-job", assigned_gpu_alloc_ids=["previously-assigned"], state="running")
    result = job_gpu_allocation_summaries(job, data=object())
    assert seen == ["authorized-job"]
    assert [(row["model"], row["state"]) for row in result] == [
        ("Tesla P4", "released"), ("Tesla P4", "active"), ("A100", "reserved"),
    ]
    assert all(set(row) == {"vendor", "model", "memory_bytes", "state", "mig_profile"} for row in result)
