import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.errors import PluginPermissionError
from src.plugin_sdk.system.users import UserPermissionCheckResponse

from test_managed_repository_access import plugin as actor_plugin
from test_managed_repository_requests import environment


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
    plugin.ctx.users.get_current_profile = lambda: CurrentUserProfile(8, 'admin', '', '', '', None, True)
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
        for kind in ("jobs", "project_jobs", "datasets"):
            assert query(kind) == {"items": [], "more": False}
        plugin.ctx.users.get_current_profile = actor_plugin(host, 7, superuser=True).ctx.users.get_current_profile
        assert query() == {"items": [], "more": False}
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
