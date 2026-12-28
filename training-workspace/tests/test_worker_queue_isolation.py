"""Worker queue isolation: transport/concurrency regression using fake queues, no real runtime."""
import queue
import threading
from collections import defaultdict
from types import SimpleNamespace
from unittest.mock import patch
import pytest

from src.apps.plugin.core.port_adapters import SchedulerPortAdapter
from src.apps.plugin.core.worker_port import PluginWorkerPortAdapter
from src.apps.plugin.core.sdk_adapter import PluginCapabilityGateway
from src.apps.plugin.ports.scheduler import IntervalSchedule, SchedulerJobSpec
from src.apps.plugin.base import BasePlugin
from src.apps.workers.runner import WorkerRunner
from src.apps.workers.runtime import DEFAULT_STANDALONE_QUEUES, DEFAULT_EMBEDDED_QUEUES
from src.apps.workers.task_queue import TaskDelivery, TaskQueue


@pytest.fixture
def queue_grants(db):
    from src.apps.plugin.tests.host_grant_policy_support import install_test_policy
    from src.apps.plugin.models import PluginDedicatedQueueGrant
    PluginDedicatedQueueGrant.objects.all().delete()
    install_test_policy(queue=[
        {"owner_plugin_id": "training-workspace", "kind": kind, "queue": queue,
         "task_type": task_type, "job_id": job_id}
        for kind, queue, task_type, job_id in (
            ("worker", "workspace-renewals", "training_workspace.runtime_renewal", ""),
            ("worker", "workspace-preview-operations", "training_workspace.environment_preview_operation", ""),
            ("worker", "workspace-preview-renewals", "training_workspace.environment_preview_renewal", ""),
            ("scheduler", "workspace-renewals", "training_workspace.runtime_renewal_dispatch", "training-workspace-runtime-renewals"),
            ("scheduler", "workspace-previews", "training_workspace.environment_preview", "training-workspace-environment-preview"),
        )
    ])
    assert PluginDedicatedQueueGrant.objects.count() == 5
    return PluginDedicatedQueueGrant


def test_workspace_renewals_are_independent_of_two_queued_starts_and_preview(monkeypatch, queue_grants):
    from backend import _enqueue_runtime_renewal
    monkeypatch.setattr(SchedulerPortAdapter, "_default", SchedulerPortAdapter._default)
    assert {'workspace-renewals','workspace-previews','workspace-preview-operations','workspace-preview-renewals'} <= set(DEFAULT_STANDALONE_QUEUES)
    assert {'workspace-renewals','workspace-previews','workspace-preview-operations','workspace-preview-renewals'} <= set(DEFAULT_EMBEDDED_QUEUES)

    queues=defaultdict(queue.Queue);calls=[];guard=threading.Lock()
    def enqueue(name=None, task_type=None, payload=None, **kw):
        queue_name=kw.pop('queue',name)
        if payload is None:payload={}
        with guard: calls.append((queue_name,task_type,payload,kw));serial=len(calls)
        queues[queue_name].put(TaskDelivery(queue_name,str(serial).encode(),{'task_type':task_type,'payload':payload}))
        return str(serial)

    def claim(name,timeout):
        try:return queues[name].get(timeout=0.025)
        except queue.Empty:return None

    port=SchedulerPortAdapter(runner=object(),task_queue_cls=SimpleNamespace(enqueue=enqueue))
    renewal_spec=SchedulerJobSpec('training-workspace','training-workspace-runtime-renewals',IntervalSchedule(30),'training_workspace.runtime_renewal_dispatch',{})
    preview_spec=SchedulerJobSpec('training-workspace','training-workspace-environment-preview',IntervalSchedule(30),'training_workspace.environment_preview',{})
    spoof_spec=SchedulerJobSpec('not-training-workspace','training-workspace-runtime-renewals',IntervalSchedule(30),'training_workspace.runtime_renewal_dispatch',{})
    port._tick(spoof_spec, port._queue_grant_resolver(spoof_spec))
    assert calls[-1][0]=='plugin-scheduler' and 'coalesce_key' not in calls[-1][-1]
    port._tick(preview_spec, port._queue_grant_resolver(preview_spec))
    assert calls[-1][0]=='workspace-previews' and calls[-1][-1]['coalesce_key'].endswith('training-workspace-environment-preview')

    first_enter=threading.Event();second_enter=threading.Event();preview_enter=threading.Event()
    first_release=threading.Event();second_release=threading.Event();preview_release=threading.Event();renewed=threading.Event()
    clock={'now':0,'expires_at':180,'renew_count':0};errors=[]

    def work(task):
        kind=task['task_type'];value=task['payload']
        try:
            if kind=='start':
                (first_enter if value['number']==1 else second_enter).set()
                assert (first_release if value['number']==1 else second_release).wait(3)
            elif kind=='training_workspace.environment_preview':
                preview_enter.set();assert preview_release.wait(3)
            elif kind=='training_workspace.runtime_renewal_dispatch':
                _enqueue_runtime_renewal(SimpleNamespace(host_enqueue_task=enqueue),{'lease_id':'active-lease','binding_version':clock['renew_count']+1})
            elif kind=='training_workspace.runtime_renewal':
                assert clock['now'] < clock['expires_at'];clock['expires_at']=clock['now']+180;clock['renew_count']+=1;renewed.set()
        except BaseException as exc:errors.append(exc);raise

    for n in (1,2):enqueue('default','start',{'number':n})
    runners=[WorkerRunner(name,{},poll_timeout=0) for name in ('default','workspace-previews','workspace-renewals')]
    for runner in runners:runner._process=work
    threads=[threading.Thread(target=runner.run,daemon=True) for runner in runners]
    with patch.object(TaskQueue,'claim',side_effect=claim),patch.object(TaskQueue,'acknowledge',return_value=None),patch.object(TaskQueue,'renew',return_value=True):
        for thread in threads:thread.start()
        try:
            assert first_enter.wait(1) and preview_enter.wait(1) and not second_enter.is_set()
            clock['now']=150;port._tick(renewal_spec, port._queue_grant_resolver(renewal_spec));assert renewed.wait(1)
            assert clock['expires_at']==330 and clock['renew_count']==1 and not second_enter.is_set()
            assert calls[-2][0]=='workspace-renewals' and calls[-2][-1]['coalesce_key'].endswith('training-workspace-runtime-renewals')
            assert calls[-1][0]=='workspace-renewals' and calls[-1][1]=='training_workspace.runtime_renewal'
            first_release.set();assert second_enter.wait(1)
            renewed.clear();clock['now']=300;port._tick(renewal_spec, port._queue_grant_resolver(renewal_spec));assert renewed.wait(1)
            assert clock['expires_at']==480 and clock['renew_count']==2
            assert not preview_release.is_set() and not second_release.is_set()
            assert not errors
        finally:
            first_release.set();second_release.set();preview_release.set()
            for runner in runners:runner.stop()
            for thread in threads:thread.join(2)
    assert not errors and not any(t.is_alive() for t in threads)


def test_reserved_workspace_worker_queue_restricts_both_plugin_enqueue_paths(queue_grants):
    def verify(producer):
        accepted=[]
        for caller,qname,task,expected in [
            ('other-plugin','workspace-renewals','training_workspace.runtime_renewal',False),
            ('training-workspace','workspace-renewals','training_workspace.operation',False),
            ('training-workspace','workspace-previews','training_workspace.environment_preview',False),
            ('other-plugin',' workspace-renewals ','other.task',False),
            ('training-workspace','workspace-renewals:claimed','training_workspace.runtime_renewal',False),
            ('other-plugin','workspace-previews:delayed','other.task',False),
            ('training-workspace','workspace-renewals','training_workspace.runtime_renewal',True),
            ('other-plugin','workspace-preview-operations','training_workspace.environment_preview_operation',False),
            ('training-workspace','workspace-preview-operations','training_workspace.operation',False),
            ('training-workspace','workspace-preview-renewals:claimed','training_workspace.environment_preview_renewal',False),
            ('other-plugin','workspace-preview-renewals','training_workspace.environment_preview_renewal',False),
            ('training-workspace','workspace-preview-operations','training_workspace.environment_preview_operation',True),
            ('training-workspace','workspace-preview-renewals','training_workspace.environment_preview_renewal',True),
            ('other-plugin','old-arbitrary-queue','other.task',True),
        ]:
            try:producer(caller,qname,task)
            except PermissionError:assert not expected,(caller,qname,task)
            else:assert expected,(caller,qname,task);accepted.append(qname)
        assert accepted==['workspace-renewals','workspace-preview-operations','workspace-preview-renewals','old-arbitrary-queue']

    def direct(caller,qname,task):
        context=SimpleNamespace(plugin_id=caller,has_permission=lambda _:True)
        port=PluginWorkerPortAdapter(SimpleNamespace(plugin_id=caller),context)
        return port.enqueue(qname,task,{})

    def capability(caller,qname,task):
        return PluginCapabilityGateway._workers_enqueue(SimpleNamespace(_plugin=SimpleNamespace(plugin_id=caller)),qname,task,{})

    with patch.object(BasePlugin, '_require_permission', return_value=None), patch.object(TaskQueue, 'enqueue', return_value='fixture') as queue_enqueue:
        verify(direct);verify(capability)
        assert queue_enqueue.call_count==8


def test_registered_scheduler_lane_is_live_bound_and_revocation_does_not_fallback(queue_grants):
    from src.apps.plugin.core.dedicated_queue import scheduler_queue_grant
    calls, callbacks = [], {}
    runner = SimpleNamespace(add_interval_job=lambda tick, key, seconds, **kwargs: callbacks.update({key: tick}),
                             remove_job=lambda key: callbacks.pop(key, None))
    port = SchedulerPortAdapter(runner=runner, task_queue_cls=SimpleNamespace(enqueue=lambda **kw: calls.append(kw)))
    owner = "training-workspace"
    protected = SchedulerJobSpec(owner, "training-workspace-runtime-renewals", IntervalSchedule(30),
                                 "training_workspace.runtime_renewal_dispatch", {})
    foreign = SchedulerJobSpec("foreign-plugin", protected.job_id, protected.schedule, protected.task_type, {})
    assert scheduler_queue_grant(protected) == "workspace-renewals"
    assert scheduler_queue_grant(foreign) is None
    port.register_job(protected)
    port.register_job(foreign)
    callbacks[f"plugin:{owner}:{protected.job_id}"]()
    assert calls[-1]["queue"] == "workspace-renewals"
    callbacks[f"plugin:foreign-plugin:{protected.job_id}"]()
    assert calls[-1]["queue"] == "plugin-scheduler"
    queue_grants.objects.filter(kind="scheduler", job_id=protected.job_id).delete()
    with pytest.raises(PermissionError, match="grant changed"):
        callbacks[f"plugin:{owner}:{protected.job_id}"]()
    assert len(calls) == 2
    # Ordinary dispatch does not query the grant database after registration.
    with patch.object(port, "_queue_grant_resolver", side_effect=RuntimeError("database unavailable")):
        callbacks[f"plugin:foreign-plugin:{protected.job_id}"]()
    assert calls[-1]["queue"] == "plugin-scheduler"


def test_reserved_lane_fails_closed_without_grant_or_on_database_error(queue_grants):
    from src.apps.plugin.core.dedicated_queue import require_reserved_worker_queue_access
    owner, lane, task = "training-workspace", "workspace-renewals", "training_workspace.runtime_renewal"
    require_reserved_worker_queue_access(owner, lane, task)
    queue_grants.objects.filter(kind="worker", queue=lane).delete()
    with pytest.raises(PermissionError, match="reserved"):
        require_reserved_worker_queue_access(owner, lane, task)
    with patch("src.apps.plugin.core.dedicated_queue._grant_queue", side_effect=RuntimeError("database unavailable")):
        with pytest.raises(PermissionError, match="unavailable"):
            require_reserved_worker_queue_access(owner, lane, task)
        require_reserved_worker_queue_access("other", "ordinary", "other.task")
        with pytest.raises(PermissionError, match="reserved"):
            require_reserved_worker_queue_access(owner, lane+":claimed", task)
        with pytest.raises(PermissionError, match="reserved"):
            require_reserved_worker_queue_access(owner, "message-browser-push", task)


def test_host_can_allocate_lane_to_generic_owner_without_plugin_source_changes(queue_grants):
    from src.apps.plugin.core.dedicated_queue import require_reserved_worker_queue_access, scheduler_queue_grant
    owner = "host-test-plugin"
    lane = "workspace-renewals"
    task = "host_test_plugin.renew"
    with pytest.raises(PermissionError):
        require_reserved_worker_queue_access(owner, lane, task)
    queue_grants.objects.create(owner_plugin_id=owner, kind="worker", queue=lane, task_type=task, job_id="")
    require_reserved_worker_queue_access(owner, lane, task)
    with pytest.raises(PermissionError):
        require_reserved_worker_queue_access("other", lane, task)
    spec = SchedulerJobSpec(owner, "maintenance", IntervalSchedule(30), task, {})
    assert scheduler_queue_grant(spec) is None
    queue_grants.objects.create(owner_plugin_id=owner, kind="scheduler", queue=lane, task_type=task, job_id="maintenance")
    assert scheduler_queue_grant(spec) == lane
    assert scheduler_queue_grant(SchedulerJobSpec(owner, "wrong", spec.schedule, task, {})) is None
