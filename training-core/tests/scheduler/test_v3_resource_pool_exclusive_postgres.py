"""Resource-pool membership admission through real PostgreSQL and SDK CAS."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Event, local
from uuid import uuid4

import pytest
from django.db import close_old_connections, connection

from src.plugin_sdk.errors import PluginConflictError
from test_v3_job_allocation_guard_postgres import _repository
from test_v3_plugin_api_facade import _device

pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]


def _pool(repo, slug, nodes=(), devices=(), **kwargs):
    return repo.upsert_resource_pool_with_members(
        slug=slug, name=slug,
        node_members=tuple((n, "") for n in nodes),
        device_members=tuple((n, gpu, "") for n, gpu in devices),
        created_by_user_id=7, **kwargs,
    )


def _repo():
    return _repository(calls=[])


def _make_device(repo, node, name):
    return repo.save_gpu_device(_device(node_uuid=node, accelerator_id=name))


def _race_before_guard(monkeypatch, functions):
    from backend.scheduler.repositories import SchedulerDataRepository
    assert connection.vendor == "postgresql"
    barrier = Barrier(len(functions))
    thread_state = local()
    original = SchedulerDataRepository._pool_edit_state
    def synchronized(self, *args, **kwargs):
        snapshot = original(self, *args, **kwargs)
        if not getattr(thread_state, "checked", False):
            thread_state.checked = True
            barrier.wait(8)
        return snapshot
    def call(function):
        close_old_connections()
        try:
            return ("ok", function(_repo()))
        except (ValueError, PluginConflictError) as exc:
            return ("rejected", exc)
        finally:
            close_old_connections()
    with monkeypatch.context() as patch:
        patch.setattr(SchedulerDataRepository, "_pool_edit_state", synchronized)
        with ThreadPoolExecutor(max_workers=len(functions)) as executor:
            futures=[executor.submit(call, fn) for fn in functions]
            return [f.result(timeout=25) for f in futures]


@pytest.mark.parametrize("whole", [False, True])
def test_same_device_or_whole_node_race_canonical_alias_exclusive(monkeypatch, whole):
    repo = _repo(); node = str(uuid4()); alias = node.replace("-", "").upper()
    gpu = "GPU-a"
    _make_device(repo, node, gpu)
    requests = [
        lambda r: _pool(r, "pool-a", devices=((node,gpu),), expected_pool=None),
        lambda r: _pool(r, "pool-b", nodes=(alias,) if whole else (),
                        devices=() if whole else ((alias,gpu),), expected_pool=None),
    ]
    result = _race_before_guard(monkeypatch, requests)
    assert sorted(status for status,_ in result)==["ok","rejected"]
    errors=[error for status,error in result if status=="rejected"]
    assert "其他资源池" in str(errors[0])
    assert len(repo.list_resource_pools(include_disabled=True))==1


def test_concurrent_distinct_gpu_same_node_disjoint_valid(monkeypatch):
    repo=_repo(); node=str(uuid4()); alias=node.replace("-","").upper()
    _make_device(repo,node,"gpu-0"); _make_device(repo,node,"gpu-1")
    outcomes=_race_before_guard(monkeypatch,[
      lambda r:_pool(r,"first",devices=((node,"gpu-0"),)),
      lambda r:_pool(r,"second",devices=((alias,"gpu-1"),)),
    ])
    assert [status for status,_ in outcomes]==["ok","ok"]
    assert len(repo.list_resource_pools(include_disabled=True))==2


def test_sorted_old_and_new_locks_prevent_cross_edits_and_rollback(monkeypatch):
    repo=_repo();a,b=sorted((str(uuid4()),str(uuid4())))
    _make_device(repo,a,"gpu-0");_make_device(repo,b,"gpu-0")
    left=_pool(repo,"left",devices=((a,"gpu-0"),))
    right=_pool(repo,"right",devices=((b,"gpu-0"),))
    result=_race_before_guard(monkeypatch,[
      lambda r:_pool(r,"left",devices=((b,"gpu-0"),),expected_pool=(left.pool.id,left.pool.version)),
      lambda r:_pool(r,"right",devices=((a,"gpu-0"),),expected_pool=(right.pool.id,right.pool.version)),
    ])
    assert [status for status,_ in result]==["rejected","rejected"]
    assert repo.get_resource_pool_by_slug("left").version==left.pool.version
    assert repo.get_resource_pool_by_slug("right").version==right.pool.version
    assert repo.list_resource_pool_devices(left.pool.id)==((a,"gpu-0",""),)
    assert repo.list_resource_pool_devices(right.pool.id)==((b,"gpu-0",""),)


def test_delete_releases_member_for_waiting_create_only_after_commit(monkeypatch):
    from backend.scheduler import repositories as module
    repo=_repo();node=str(uuid4());_make_device(repo,node,"gpu-0")
    initial=_pool(repo,"old",devices=((node,"gpu-0"),))
    locked=Event();release=Event();other_waiting=Event()
    original=module._lock_node
    def lock(transaction,identity):
        if not locked.is_set():
            original(transaction,identity)
            locked.set()
            assert release.wait(8)
        else:
            other_waiting.set()
            original(transaction,identity)
    monkeypatch.setattr(module,"_lock_node",lock)
    def delete():
        close_old_connections()
        try:return _repo().delete_resource_pool_by_slug("old",expected_pool=(initial.pool.id,initial.pool.version))
        finally:close_old_connections()
    def create():
        close_old_connections()
        try:return _pool(_repo(),"new",devices=((node,"gpu-0"),),expected_pool=None)
        finally:close_old_connections()
    with ThreadPoolExecutor(max_workers=2) as workers:
        first=workers.submit(delete)
        assert locked.wait(5)
        second=workers.submit(create)
        assert other_waiting.wait(5)
        assert not second.done()
        release.set()
        assert first.result(timeout=15) is True
        replacement=second.result(timeout=15)
    assert repo.get_resource_pool_by_slug("old") is None
    assert repo.list_resource_pool_devices(replacement.pool.id)==((node,"gpu-0",""),)


def test_stale_authorized_scope_or_absence_conflicts_and_preserves_actual_members():
    repo=_repo();a,b=str(uuid4()),str(uuid4());_make_device(repo,a,"gpu");_make_device(repo,b,"gpu")
    initial=_pool(repo,"scope",devices=((a,"gpu"),),expected_pool=None)
    modified=_pool(repo,"scope",devices=((b,"gpu"),),expected_pool=(initial.pool.id,initial.pool.version))
    with pytest.raises(PluginConflictError, match="并发变更"):
        _pool(repo,"scope",devices=((a,"gpu"),),expected_pool=(initial.pool.id,initial.pool.version))
    with pytest.raises(PluginConflictError, match="并发变更"):
        repo.delete_resource_pool_by_slug("scope",expected_pool=(initial.pool.id,initial.pool.version))
    with pytest.raises(PluginConflictError, match="并发变更"):
        _pool(repo,"scope",devices=((a,"gpu"),),expected_pool=None)
    assert repo.get_resource_pool_by_slug("scope").version==modified.pool.version
    assert repo.list_resource_pool_devices(modified.pool.id)==((b,"gpu",""),)


def test_membership_edits_leave_existing_compute_and_gpu_allocation_until_normal_release():
    from backend.scheduler.compute_resources import ComputePlacement, ComputeResources
    from test_v3_compute_resources import _claim
    repo=_repo();node=str(uuid4());device=_make_device(repo,node,"gpu-0")
    initial=_pool(repo,"members",devices=((node,"gpu-0"),))
    entry=repo.enqueue_queue_entry(job_id=str(uuid4()),priority=0)
    resources=ComputeResources(4,8*1024**3)
    placement=ComputePlacement(resources,((node,resources),))
    claimed=_claim(repo,entry,placement)
    gpu_job=str(uuid4())
    allocation=repo.reserve_gpu_allocation(job_id=gpu_job,gpu_device_id=device.id,mig_slice_id="")
    before=repo.list_job_gpu_allocations(gpu_job)
    assert before and repo.reserved_compute_nodes(entry.job_id)==(node,)
    updated=_pool(repo,"members",nodes=(node,),expected_pool=(initial.pool.id,initial.pool.version))
    assert repo.reserved_compute(entry.job_id)=={node:resources}
    assert repo.list_job_gpu_allocations(gpu_job)==before
    assert repo.delete_resource_pool_by_slug("members",expected_pool=(updated.pool.id,updated.pool.version))
    assert repo.reserved_compute(entry.job_id)=={node:resources}
    assert repo.list_job_gpu_allocations(gpu_job)==before
    repo.mark_queue_entry_dispatched(claimed.entry.id)
    repo.complete_terminal_queue_entry(job_id=entry.job_id)
    assert repo.reserved_compute(entry.job_id)=={}
    assert repo.list_job_gpu_allocations(gpu_job)==before

@pytest.mark.parametrize("action",["upsert","delete","create"])
def test_real_api_pre_authorized_scope_cannot_overwrite_new_hidden_members(monkeypatch,action):
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3
    from src.plugin_sdk import PluginPermissionError
    from test_v3_plugin_api_facade import _visible_nodes,_admin
    repo=_repo();a,b=str(uuid4()),str(uuid4())
    _make_device(repo,a,"gpu");_make_device(repo,b,"gpu")
    if action!="create":
        original=_pool(repo,"scope",devices=((a,"gpu"),))
    api=SchedulerPluginApiV3(repo,call_training_core=lambda *_args,**_kwargs:None,
                             list_visible_nodes=lambda:_visible_nodes(a))
    method="delete_resource_pool_by_slug" if action=="delete" else "upsert_resource_pool_with_members"
    original_method=getattr(SchedulerDataRepository,method)
    changed=[]
    def concurrent_change():
        close_old_connections()
        try:
            other=_repo()
            changed.append(_pool(other,"scope",devices=((b,"gpu"),)))
        finally:close_old_connections()
    def race(self,*args,**kwargs):
        # Between API authorization and mutation, another authorized actor
        # changes the pool to a node outside this caller's catalog.
        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(concurrent_change).result(timeout=10)
        return original_method(self,*args,**kwargs)
    # Avoid recursively calling the wrapper from the other actor's upsert.
    if action!="delete":
        original_upsert=original_method
        def concurrent_change():
            close_old_connections()
            try:changed.append(original_upsert(_repo(),slug="scope",name="scope",
                node_members=(),device_members=((b,"gpu",""),),created_by_user_id=11))
            finally:close_old_connections()
    monkeypatch.setattr(SchedulerDataRepository,method,race)
    with pytest.raises(PluginConflictError,match="并发变更"):
        if action=="delete":
            api.delete_resource_pool(_admin(),slug="scope")
        else:
            api.upsert_resource_pool(_admin(),slug="scope",name="attempt",node_uuids=(a,))
    stored=repo.get_resource_pool_by_slug("scope")
    assert stored.id==changed[0].pool.id and stored.version==changed[0].pool.version
    assert repo.list_resource_pool_devices(stored.id)==((b,"gpu",""),)
    monkeypatch.setattr(SchedulerDataRepository,method,original_method)
    with pytest.raises(PluginPermissionError,match="授权范围"):
        if action=="delete":api.delete_resource_pool(_admin(),slug="scope")
        else:api.upsert_resource_pool(_admin(),slug="scope",name="attempt",node_uuids=(a,))

def test_same_slug_concurrent_create_from_distinct_nodes_requires_fresh_authorization(monkeypatch):
    repo = _repo()
    a, b = str(uuid4()), str(uuid4())
    _make_device(repo, a, "gpu")
    _make_device(repo, b, "gpu")
    outcomes = _race_before_guard(monkeypatch, [
        lambda r: _pool(r, "same-slug", devices=((a, "gpu"),), expected_pool=None),
        lambda r: _pool(r, "same-slug", devices=((b, "gpu"),), expected_pool=None),
    ])
    assert sorted(status for status, _ in outcomes) == ["ok", "rejected"]
    winner = next(value for status, value in outcomes if status == "ok")
    stored = repo.get_resource_pool_by_slug("same-slug")
    assert stored.id == winner.pool.id and stored.version == winner.pool.version
    assert repo.list_resource_pool_devices(stored.id) in (((a, "gpu", ""),), ((b, "gpu", ""),))


def test_hidden_pool_membership_conflict_does_not_expose_pool_or_hidden_node():
    from backend.scheduler.services.plugin_apis_v3 import SchedulerPluginApiV3
    from test_v3_plugin_api_facade import _visible_nodes, _admin

    repo = _repo()
    a, hidden = str(uuid4()), str(uuid4())
    _make_device(repo, a, "gpu")
    _make_device(repo, hidden, "gpu")
    existing = _pool(repo, "secret-pool-identity", devices=((a, "gpu"), (hidden, "gpu")))
    api = SchedulerPluginApiV3(repo, call_training_core=lambda *_args, **_kwargs: None,
                               list_visible_nodes=lambda: _visible_nodes(a))
    with pytest.raises(ValueError, match="其他资源池") as raised:
        api.upsert_resource_pool(_admin(), slug="new", name="new", node_uuids=(a,))
    for private in (existing.pool.slug, existing.pool.name, str(existing.pool.id), hidden):
        assert private not in str(raised.value)
    assert repo.get_resource_pool_by_slug("new") is None
    assert repo.get_resource_pool_by_slug(existing.pool.slug).version == existing.pool.version
