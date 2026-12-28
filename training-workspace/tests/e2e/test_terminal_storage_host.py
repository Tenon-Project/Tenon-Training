"""Real plugin loader, SDK invocation, cross-plugin receipt and PostgreSQL accounting."""
from datetime import datetime, timedelta, timezone
from importlib import import_module
from uuid import uuid4

import pytest

from src.apps.plugin.core.invocation import InvocationContextManager, create_invocation_context
from src.plugin_sdk.runtime import bind_plugin, bind_context
from src.plugin_sdk.data import CreateRecord, DataFilter, DataQuery, RecordKey, UpdateRecord
from test_v3_lifecycle import _create_payload
def _enable_plugin(plugin_id):
    from src.apps.plugin.core.manager import plugin_manager, PermissionNotApprovedError
    from src.apps.plugin.permissions import get_manifest_approval_ids
    from src.tests.plugin_modules import resolve_plugin_dir

    path = resolve_plugin_dir(plugin_id)
    manifest = plugin_manager._loader.load_manifest(str(path))
    record = plugin_manager._sync_manifest_to_db(manifest, path.name, sandbox_disabled=False)
    record.approved_permissions = get_manifest_approval_ids(manifest)
    record.status = "enabled"
    record.sandbox_confirmed = True
    record.save(update_fields=["approved_permissions", "status", "sandbox_confirmed", "updated_at"])
    try:
        return plugin_manager.load_plugin(plugin_id)
    except PermissionNotApprovedError:
        record.refresh_from_db()
        record.approved_permissions = get_manifest_approval_ids(record.manifest)
        record.status = "enabled"
        record.save(update_fields=["approved_permissions", "status", "updated_at"])
        return plugin_manager.load_plugin(plugin_id)


pytestmark = [pytest.mark.e2e, pytest.mark.django_db(transaction=True)]


@pytest.mark.parametrize("expired", [False, True])
def test_terminal_storage_cross_plugin_sdk_round_trip(workspace_database, expired):
    core = _enable_plugin('training-core')
    ws = _enable_plugin('training-workspace')
    core_module = import_module('plugins.training-core.backend.repositories.storage_accounting')
    ws_module = import_module('plugins.training-workspace.backend.services.lifecycle')
    ws_repo = import_module('plugins.training-workspace.backend.repositories.lifecycle')
    ws_backend = import_module('plugins.training-workspace.backend')
    from src.apps.plugin.core.manager import plugin_manager
    def invoke(plugin, name):
        return InvocationContextManager(create_invocation_context(caller_plugin_id=plugin.plugin_id,
            target_plugin_id=plugin.plugin_id,capability='plugin.worker',callable_name=name))
    now = datetime.now(timezone.utc)
    suffix = 'expiry' if expired else 'explicit'
    payload = _create_payload(now)
    payload['idempotency_key'] += '-' + suffix
    try:
        with invoke(core,'terminal_fixture'), bind_plugin(core), bind_context(core._bound_sdk_context()):
            data=core._bound_sdk_context().data
            data.repository('UserResourcePool').create(CreateRecord({'user_id':7,'total_gpu_hours_per_month':'0',
                'cpu_cores_limit':2,'cpu_model':'','memory_gb_limit':'4','storage_gb_limit':'21',
                'runner_kind_limit':'','used_this_cycle':'0','reserved_this_cycle':'0'}), idempotency_key='terminal-host-pool')
            project=data.repository('Project').create(CreateRecord({'name':'terminal host','slug':'terminal-host-' + suffix,'description':'',
                'owner_user_id':7,'group_id':None,'budget_source_user_id':7,'pool_total_gpu_hours':'0','pool_used_gpu_hours':'0',
                'pool_reserved_gpu_hours':'0','agent_auto_approve_threshold_gpu_hours':None,'archived':False,'over_committed':False,
                'default_image':'','created_by_id':7}),idempotency_key='terminal-host-project-' + suffix)
            payload['project_id']=str(project.key.id)
            managed_repo=data.repository('CodeRepository').create(CreateRecord({'project_id':str(project.key.id),
                'external_id':str(uuid4()),'url':'ssh://git@git.example.test/terminal/repo.git',
                'status':'active','created_by_id':7}),idempotency_key='terminal-host-code-' + suffix)
            snapshot=data.repository('CodeSnapshot').create(CreateRecord({'project_id':str(project.key.id),
                'repository_id':str(managed_repo.key.id),'source_kind':'git','status':'ready',
                'commit_sha':'a'*40,'content_hash':'b'*64,'object_key':'private/independent-training-snapshot.tar.gz',
                'size_bytes':128,'created_by_id':7}),idempotency_key='terminal-host-snapshot-' + suffix)
            payload['code_repository_id']=str(managed_repo.fields['external_id'])
        with invoke(ws,'terminal_fixture'), bind_plugin(ws), bind_context(ws._bound_sdk_context()):
            data=ws._bound_sdk_context().data
            lifecycle=ws_module.WorkspaceLifecycleService(ws_repo.WorkspaceLifecycleRepository(data))
            created=lifecycle.create(payload)
            workspace=lifecycle.complete_create(operation_id=created['operation']['id'],workspace_id=created['workspace']['id'],
                 expected_version=created['workspace']['version'],result={'provisioned':True})['workspace']
            wid=workspace['id']
        with invoke(core,'terminal_fixture'), bind_plugin(core), bind_context(core._bound_sdk_context()):
            data=core._bound_sdk_context().data
            repo=core_module.StorageAccountingRepository(data)
            identity=core_module.StorageIdentity(owner_plugin_id='training-workspace',project_id=payload['project_id'],user_id=7,
                                                workspace_id=wid,resource_kind='workspace_volume')
            amount=core_module.StorageAmount(logical_bytes=4096,inodes=4096)
            rid=repo.reserve(identity,amount,idempotency_key='terminal-host-reserve-' + suffix)['reservation_id']
            aid=repo.commit(identity,rid,amount,idempotency_key='terminal-host-commit-' + suffix)['allocation_id']
            repo.publish(identity,core_module.UsageMeasurement(generation=1,logical_bytes=123,physical_bytes=456,inodes=7,
                accounting_complete=True,measured_at=now,allocation_id=aid), idempotency_key='terminal-host-usage-' + suffix)
        with invoke(ws,'terminal_fixture'), bind_plugin(ws), bind_context(ws._bound_sdk_context()):
            data=ws._bound_sdk_context().data
            reservation=data.repository('WorkspaceReservation').list(DataQuery(filters=(DataFilter('workspace_id','eq',wid),),page_size=1)).records[0]
            data.repository('WorkspaceReservation').update(reservation.key,UpdateRecord({'storage_reservation_id':rid,'storage_allocation_id':aid}),expected_version=reservation.version)
            row=data.repository('Workspace').get(key=RecordKey(wid))
            row=data.repository('Workspace').update(row.key,UpdateRecord({'storage_usage_generation':1,'storage_logical_bytes':123,'storage_physical_bytes':456,'storage_inodes':7}),expected_version=row.version)
            lifecycle=ws_module.WorkspaceLifecycleService(ws_repo.WorkspaceLifecycleRepository(data))
            if expired:
                maintenance_module=import_module('plugins.training-workspace.backend.services.maintenance')
                maintenance_repo=import_module('plugins.training-workspace.backend.repositories.maintenance')
                data.repository('Workspace').update(row.key,UpdateRecord({'state':'expired','desired_state':'stopped',
                    'stopped_at':now-timedelta(days=40),'expires_at':now-timedelta(days=1)}),expected_version=row.version)
                with pytest.raises(ws_module.WorkspaceConflict):
                    lifecycle.request_delete(workspace_id=wid,project_id=payload['project_id'],actor_user_id=0,
                        expected_version=row.version, operation_id=str(uuid4()), idempotency_key='terminal-host-stale-' + suffix,
                        system_reason='workspace_expired')
                tasks=[]
                lifecycle=ws_module.WorkspaceLifecycleService(ws_repo.WorkspaceLifecycleRepository(data),tasks.append)
                maintenance=maintenance_module.WorkspaceMaintenanceService(maintenance_repo.WorkspaceMaintenanceRepository(data),
                    lifecycle=lifecycle,dispatch_operation=tasks.append)
                maintenance.run(now=now)
                deletes=[task for task in tasks if task['kind']=='delete']
                assert len(deletes)==1 and deletes[0]['workspace_id']==wid
                oid=deletes[0]['operation_id']; version=deletes[0]['workspace_version']
                operation=data.repository('WorkspaceOperation').get(key=RecordKey(oid))
                assert operation.fields['actor_user_id']==0
            else:
                operation=lifecycle.request_delete(workspace_id=wid,project_id=payload['project_id'],actor_user_id=7,expected_version=row.version,
                    operation_id=str(uuid4()),idempotency_key='terminal-host-delete-' + suffix)
                oid=operation['operation']['id']; version=operation['workspace']['version']
            lifecycle.begin_operation(operation_id=oid,workspace_id=wid,expected_version=version)
            # Native volume receipt is represented by the same exact validated response used by the host worker.
            lifecycle.complete_delete(operation_id=oid,workspace_id=wid,expected_version=version,result={'volume_deleted':True})
            result=ws_backend.storage_accounting_worker_handler({})
            assert result == {'delivered':2,'failed':0}, result
        with invoke(core,'terminal_fixture'), bind_plugin(core), bind_context(core._bound_sdk_context()):
            data=core._bound_sdk_context().data
            repo=core_module.StorageAccountingRepository(data)
            result=repo.summary(identity)
            assert result['usage']['logical_bytes']==0 if result.get('usage') else result['user_scope']['unallocated_logical_bytes']==0
            for scope in ('project_scope','user_scope'):
                assert result[scope]['allocated_logical_bytes']==0 and result[scope]['unallocated_logical_bytes']==0 and result[scope]['physical_bytes']==0
            usage=data.repository('StorageUsageCurrent').list(DataQuery(filters=(DataFilter('workspace_id','eq',wid),),page_size=1)).records[0]
            assert usage.fields['generation']==2 and usage.fields['allocation_id'] is None and usage.fields['charged_logical_bytes']==0
            for name, before in (('CodeRepository', managed_repo), ('CodeSnapshot', snapshot)):
                current=data.repository(name).get(key=before.key)
                assert current.key==before.key and current.version==before.version and current.fields==before.fields
    finally:
        for plugin_id in ('training-workspace','training-core'):
            plugin_manager.unload_plugin(plugin_id)
