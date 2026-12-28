"""Check the actual plugin declarations against current protected stream contracts."""
from pathlib import Path

import pytest
import yaml

from src.apps.plugin.core.realtime_stream_policy import compile_stream_policies, StreamPolicyError

ROOT = Path(__file__).resolve().parents[1]
ID = "123e4567-e89b-12d3-a456-426614174000"
APIS = frozenset({
    "training.job.telemetry.authorized",
    "training.experiment.telemetry.authorized",
    "training.project.telemetry.authorized",
    "training.projects.telemetry.authorized",
    "training.queue.user.telemetry.authorized",
    "training.queue.admin.telemetry.authorized",
})


def test_declared_stream_policy_matches_training_api_scope_and_lease_constraints():
    manifest = yaml.safe_load((ROOT / "plugin.yaml").read_text())
    rules = compile_stream_policies(manifest["id"], manifest["stream_authorization"],
                                    allowed_api_names=APIS,
                                    allowed_lease_owners=frozenset({"training-workspace"}))
    for path, api, args in (
        (f"jobs/{ID}/telemetry", "training.job.telemetry.authorized", {"job_id": ID}),
        (f"experiments/{ID}/telemetry", "training.experiment.telemetry.authorized", {"experiment_id": ID}),
        (f"projects/{ID}/telemetry", "training.project.telemetry.authorized", {"project_id": ID}),
        ("users/35/projects-telemetry", "training.projects.telemetry.authorized", {"user_id": 35}),
    ):
        match = rules.resolve(path)
        assert match.api_name == api and dict(match.api_kwargs) == args
        assert match.lease_owner_plugin_id is None
    for stream in ("all", "stdout", "stderr"):
        match = rules.resolve(f"jobs/{ID}/{stream}")
        assert match.api_name == "training.job.telemetry.authorized"
        assert dict(match.api_kwargs) == {"job_id": ID}
        assert match.lease_owner_plugin_id is None
    for path in (f"jobs/{ID}/all", f"projects/{ID}/telemetry"):
        assert rules.resolve(path, has_binding=True).lease_owner_plugin_id == "training-workspace"
    for path in (f"jobs/{ID}/telemetry", f"jobs/{ID}/stdout", f"jobs/{ID}/stderr", f"experiments/{ID}/telemetry", "users/35/projects-telemetry"):
        with pytest.raises(StreamPolicyError):
            rules.resolve(path, has_binding=True)


@pytest.fixture
def running_log_stream(monkeypatch, settings):
    """Real ticket adapter/view/guard and the training-core live ACL authorizer.

    Only the persistence/user-service boundary and the event source are
    injected. No database, existing workspace or network is contacted.
    """
    from types import SimpleNamespace
    from django.http import StreamingHttpResponse
    from src.apps.plugin.core.manager import plugin_manager
    from src.apps.plugin.core.realtime_stream_policy import compile_effective_stream_policies
    from src.apps.plugin.core.invocation import get_current_invocation
    from src.apps.plugin.core import realtime_stream_authorization as authority
    from src.plugin_sdk.system.users import CurrentUserProfile, UserPermissionCheckResponse
    from backend import hooks
    from backend.services import job_telemetry_stream
    import backend
    import django_eventstream.views
    from training_core_manifest_utils import effective_manifest

    # Local cache/channel layer retain production ticket and stream contracts
    # without sharing any user's live Redis or channel registry.
    settings.CACHES = {"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache",
                                   "LOCATION": "training-log-stream-contract"}}
    settings.CHANNEL_LAYERS = {"default": {"BACKEND": "channels.layers.InMemoryChannelLayer"}}
    user_id = 19
    project_id = "123e4567-e89b-12d3-a456-426614174001"
    state = {"permission": True, "member": True, "lease": True}

    def current_user():
        return CurrentUserProfile(user_id, "fixture", "", "", "", None, False)

    def permission(*, user_id, permissions):
        assert user_id == 19
        assert permissions == ("plugin.training-core.job.read",)
        return UserPermissionCheckResponse(state["permission"])

    def job(_repo, job_id):
        assert job_id == ID
        return SimpleNamespace(id=ID, project_id=project_id, submitted_by_user_id=7)

    def member(_repo, pid, *, user_id):
        assert pid == project_id and user_id == 19
        if not state["member"]:
            raise PermissionError("membership revoked")

    plugin = SimpleNamespace(ctx=SimpleNamespace(data=object(), users=SimpleNamespace(
        get_current_profile=current_user, check_permission=permission)))
    monkeypatch.setattr(backend, "_get_plugin", lambda: plugin)
    monkeypatch.setattr(job_telemetry_stream.JobQueryRepository, "get", job)
    monkeypatch.setattr(job_telemetry_stream.ProjectAccessRepository, "require_member", member)

    manifest = effective_manifest()
    permissions = frozenset(
        entry["permission"] if isinstance(entry, dict) else entry
        for entry in manifest["permissions"]
    )
    apis = frozenset(entry["name"] for entry in manifest["plugin_apis"])
    pinned = compile_effective_stream_policies("training-core", manifest,
        effective_permissions=permissions, registered_api_names=apis)
    registry = plugin_manager.registry
    context = SimpleNamespace(manifest=manifest, permissions=permissions)
    monkeypatch.setattr(registry, "get_context", lambda name: context if name == "training-core" else None)
    monkeypatch.setattr(registry, "get_stream_authorization", lambda name: pinned if name == "training-core" else None)
    monkeypatch.setattr(registry, "get_plugin_api_names", lambda owner: apis if owner == "training-core" else frozenset())
    from src.apps.plugin import startup
    monkeypatch.setattr(startup, "_plugins_loaded", False)

    # The real host invocation context and actual training-core hook enforce
    # system-only authorization, final principal, job.read and membership.
    def call(caller, target, api, **kwargs):
        invocation = get_current_invocation()
        assert (caller, target, api) == ("system", "training-core", "training.job.telemetry.authorized")
        assert invocation.actor_user_id == user_id
        assert kwargs == {"job_id": ID}
        return hooks._api_telemetry_subscription_authorized(**kwargs)

    monkeypatch.setattr(registry, "call_plugin_api", call)
    monkeypatch.setattr(django_eventstream.views, "events",
        lambda *_args, **_kw: StreamingHttpResponse([b"data: first\n\n", b"data: denied\n\n"]))
    binding = {"workspace_id": ID, "lease_id": ID, "fencing_epoch": 1, "placement_version": 1}

    def lease_active(value, *, owner_plugin_id):
        assert value == binding and owner_plugin_id == "training-workspace"
        return state["lease"]

    monkeypatch.setattr(authority, "runtime_stream_lease_active", lease_active)

    from urllib.parse import parse_qs, urlsplit
    from django.test import RequestFactory
    from src.apps.plugin.ports.command import ActorContext
    from src.apps.plugin.ports.realtime import StreamSpec
    from src.apps.plugin.core.realtime_stream_adapter import RealtimeStreamPortAdapter
    from src.apps.plugin.realtime_stream import PluginStreamSSEView
    from src.apps.plugin.core.invocation import InvocationContextManager, create_invocation_context

    adapter = RealtimeStreamPortAdapter()
    actor = ActorContext(user_id=user_id)
    view = PluginStreamSSEView.as_view()
    opened = set()

    def make_ticket(level, *, bound=False):
        path = f"jobs/{ID}/{level}"
        stream_id = "plugin/training-core/" + path
        if stream_id not in opened:
            adapter.open_stream("training-core", StreamSpec(stream_id,
                ActorContext(user_id=7), transport="sse", shared=True))
            opened.add(stream_id)
        if not bound:
            return adapter.issue_subscription_ticket("training-core", stream_id, actor)
        invocation = create_invocation_context(caller_plugin_id="training-workspace",
            target_plugin_id="training-core", capability="plugin.api",
            callable_name="training.workspace.read", actor_user_id=user_id)
        with InvocationContextManager(invocation):
            return adapter.issue_subscription_ticket("training-core", stream_id, actor,
                workspace_binding=binding)

    def connect(level, ticket):
        path = f"jobs/{ID}/{level}"
        args = {"ws_ticket": parse_qs(urlsplit(ticket.url).query)["ws_ticket"][0]}
        return view(RequestFactory().get(f"/api/plugins/training-core/streams/{path}/sse", args),
                    plugin_id="training-core", stream_id_local=path)

    try:
        yield state, make_ticket, connect
    finally:
        for stream_id in opened:
            adapter.close_stream("training-core", stream_id)


@pytest.mark.parametrize("level", ["all", "stdout", "stderr"])
@pytest.mark.parametrize("revoked", ["permission", "member"])
def test_unbound_log_stream_live_revocation(running_log_stream, level, revoked):
    state, ticket, connect = running_log_stream
    response = connect(level, ticket(level))
    assert response.status_code == 200
    iterator = iter(response.streaming_content)
    assert next(iterator) == b"data: first\n\n"
    unconsumed = ticket(level)
    state[revoked] = False
    assert list(iterator) == []  # no unauthorized data after live revocation
    assert connect(level, unconsumed).status_code == 403
    state[revoked] = True
    authorized = ticket(level)
    restored = connect(level, authorized)
    assert restored.status_code == 200
    assert list(restored.streaming_content) == [b"data: first\n\n", b"data: denied\n\n"]
    assert connect(level, authorized).status_code == 403  # cannot replay consumed ticket


def test_bound_log_stream_still_requires_active_workspace_lease(running_log_stream):
    state, ticket, connect = running_log_stream
    # Workspace remains distinct from ordinary authorized Panel access. Its
    # signed ticket is lease-bound at consumption PLUS every emitted batch.
    bound = ticket("all", bound=True)
    response = connect("all", bound)
    assert response.status_code == 200
    iterator = iter(response.streaming_content)
    assert next(iterator) == b"data: first\n\n"
    stale = ticket("all", bound=True)
    state["lease"] = False
    assert list(iterator) == []
    assert connect("all", stale).status_code == 403
    from src.apps.plugin.ports.realtime import StreamAccessDenied
    with pytest.raises(StreamAccessDenied):
        ticket("all", bound=True)
    ordinary = connect("all", ticket("all"))
    assert ordinary.status_code == 200
    assert list(ordinary.streaming_content) == [b"data: first\n\n", b"data: denied\n\n"]
