from datetime import datetime, timezone
from uuid import uuid4
import pytest
from test_v3_access import _actor
from test_v3_lifecycle import _host, _create_payload

def test_my_running_workspace_slots_are_owner_scoped_even_for_admin():
    from backend.repositories import WorkspaceAccessRepository, WorkspaceLifecycleRepository
    from backend.services.access import WorkspaceAccessService
    from backend.services.lifecycle import WorkspaceLifecycleService
    from backend.exceptions import WorkspaceNotFound, WorkspaceConflictError, WorkspaceStopIntentStale
    host = _host()
    now = datetime.now(timezone.utc)
    life = WorkspaceLifecycleService(WorkspaceLifecycleRepository(host.context().data), max_workspaces_per_user=20, max_running_workspaces_per_user=2)
    repo = WorkspaceAccessRepository(host.context().data)
    access = WorkspaceAccessService(repo, lifecycle=life, resolve_project_role=lambda a,p:"admin",
        list_project_catalog_with_roles=lambda actor: [
            {"id": p, "name": "project " + p, "role": "admin"} for p in projects[:2]
        ], list_runtime_pools=lambda a: [], require_code_access=lambda p,u:1)
    projects = [str(uuid4()) for _ in range(3)]
    def add(owner, state, project, desired='running'):
        payload = _create_payload(now)
        payload.update(owner_user_id=owner, project_id=project, name=str(uuid4()), idempotency_key='workspace-create:'+str(uuid4()))
        ws = life.create(payload)['workspace']
        row = next(x for x in host.gateway.declared_v3_models['Workspace'].rows if str(x['id'])==ws['id'])
        row.update(state=state, desired_state=desired)
        return ws
    a=add(7,'queued',projects[0]); b=add(7,'running',projects[1]); c=add(7,'stopping',projects[1])
    hidden=add(7,'starting',projects[2]); other=add(8,'running',projects[0]); stopped=add(7,'stopped',projects[0])
    add(7,'failed',projects[0])
    pending=add(7,'failed',projects[0])
    operation = next(x for x in host.gateway.declared_v3_models['WorkspaceOperation'].rows if str(x['workspace_id'])==pending['id'])
    operation.update(kind='start', state='failed', runtime_start_cleanup_state='pending')
    rows=access.list_my_running_workspaces(_actor(7,superuser=True))
    assert rows['limit']==2
    by_id = {x['id']:x for x in rows['items']}
    assert set(by_id)=={a['id'],b['id'],c['id'],hidden['id'],pending['id']}
    assert by_id[pending['id']]['state']=='failed' and not by_id[pending['id']]['can_stop']
    assert by_id[a['id']]['can_stop'] and by_id[b['id']]['can_stop'] and not by_id[c['id']]['can_stop']
    assert by_id[hidden['id']]['project_id'] is None and by_id[hidden['id']]['name'] is None
    args={'operation_id':str(uuid4()),'idempotency_key':'workspace-stop:'+str(uuid4()), 'expected_version':other['version']}
    with pytest.raises(WorkspaceNotFound):
        access.request_stop(_actor(7),project_id=projects[0],workspace_id=other['id'],owner_only=True,**args)
    with pytest.raises(WorkspaceNotFound):
        access.request_stop(_actor(7),project_id=projects[0],workspace_id=b['id'],owner_only=True,**args)
    with pytest.raises(WorkspaceStopIntentStale):
        access.request_stop(_actor(7),project_id=projects[1],workspace_id=b['id'],owner_only=True,**args)
    with pytest.raises(WorkspaceConflictError):
        access.request_stop(_actor(7),project_id=projects[0],workspace_id=stopped['id'],owner_only=True,**args)
    with pytest.raises(WorkspaceConflictError,match='version'):
        access.request_stop(_actor(7),project_id=projects[0],workspace_id=a['id'],owner_only=True,**{**args,'expected_version':1})
    result=access.request_stop(_actor(7),project_id=projects[0],workspace_id=a['id'],owner_only=True,**{**args,'expected_version':a['version']})
    assert result['workspace']['state']=='stopping'
    with pytest.raises(WorkspaceConflictError):
        access.request_stop(_actor(7),project_id=projects[0],workspace_id=a['id'],owner_only=True,**{**args,'expected_version':a['version'],'idempotency_key':'workspace-stop:'+str(uuid4()),'operation_id':str(uuid4())})
