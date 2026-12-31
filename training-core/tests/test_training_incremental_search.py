from contextlib import nullcontext
from types import SimpleNamespace
from uuid import uuid4
from datetime import timedelta
import json

import pytest
from django.core.cache import cache
from django.utils import timezone
from django.test import RequestFactory

from src.apps.core.business_logs import execution_search as search
from src.apps.core.business_logs.contracts import LogScope, LogEventV1, LogPage
from src.apps.plugin.core.invocation import PluginInvocationContext, InvocationContextManager, get_current_invocation


@pytest.fixture
def harness(monkeypatch, settings):
    settings.CACHES = {"default":{"BACKEND":"django.core.cache.backends.locmem.LocMemCache","LOCATION":str(uuid4())}}
    job = str(uuid4())
    project = str(uuid4())
    model = SimpleNamespace(epoch=7, version="p1", rev=0, denied=False, reads=0, watermark=3)
    def auth(owner, jid, route, execution_id=""):
        inv = get_current_invocation()
        if owner != "training-core" or str(jid)!=job or inv is None or inv.callable_name != route or model.denied:
            raise PermissionError
        if execution_id not in ("", "run"):
            raise PermissionError
        uid=inv.actor_user_id
        return job,uid,LogScope(owner,project,("output",),actor_ref=str(uid),
            allowed_resource_ids=(job,),allowed_execution_ids=("run",)),["run"],False
    monkeypatch.setattr(search,"execution_bounds",lambda *args:({"run":model.watermark},set()))
    monkeypatch.setattr(search,"_auth",auth)
    monkeypatch.setattr(search,"_check_permission",lambda uid:None)
    monkeypatch.setattr(search,"_permission_version",lambda uid:model.version)
    monkeypatch.setattr(search,"get_routing_snapshot",lambda:SimpleNamespace(epoch=model.epoch))
    monkeypatch.setattr(search,"current_deletion_revision",lambda *a:model.rev)
    monkeypatch.setattr(search,"_coverage",lambda *a:"full")
    monkeypatch.setattr(search,"_lock",lambda key:nullcontext())
    events=[]
    def ev(seq,off,body):
        return LogEventV1(event_id=str(uuid4()),owner="training-core",scope_id=project,kind="output",
            occurred_at=timezone.now()-timedelta(minutes=1),accepted_at=timezone.now()-timedelta(minutes=1),
            resource_type="training_job",resource_id=job,execution_id="run",stream="stdout",seq=seq,
            stored_offset=off,source_offset=off,body=body,record_type="fragment")
    events.extend([ev(0,0,b"se"),ev(1,2,b"cret keyword\n"),ev(2,15,b"second keyword\n")])
    def pages(self, scope, qf, size):
        assert qf.accepted_before is not None
        assert scope.scope_id==project
        for event in events:
            if event.seq >= qf.seq_to:
                continue
            model.reads+=1
            yield LogPage((event,),None,"complete",7,qf.accepted_before)
    monkeypatch.setattr(search.BusinessLogService,"_pages",pages)
    def invocation(route,user=1):
        return PluginInvocationContext("system","training-core","plugin.route",route,actor_user_id=user)
    def action(action, user=1, **kwargs):
        route={"create":search._CREATE,"events":search._EVENTS,"cancel":search._CANCEL}[action]
        with InvocationContextManager(invocation(route,user)):
            return search.dispatch("training-core",action=action,job_id=job,**kwargs)
    def create(**changes):
        body={"keyword":"keyword","stream":"stdout","execution_id":"run","direction":"newer","limit":2,**changes}
        return action("create",idempotency_key="idempotent",body=body)
    def stream(search_id,last=0,user=1):
        return search._stream("training-core",job,search_id,last,invocation(search._EVENTS,user))
    return SimpleNamespace(job=job,project=project,model=model,create=create,stream=stream,
                           action=action,invocation=invocation,events=events)


def parse(raw):
    rows=raw.decode().splitlines()
    return int(rows[0][4:]),rows[1][7:],json.loads(rows[2][6:])


def test_incremental_real_cross_fragment_and_replay_no_body_cache(harness):
    created=harness.create()
    assert created["http_status"]==202
    sid=created["data"]["search_id"]
    assert harness.create()["data"]["search_id"]==sid
    assert harness.create(keyword="different")["http_status"]==409
    stream=harness.stream(sid)
    first=parse(next(stream))
    assert first[1]=="progress" and first[2]["scanned_bytes"]=="2"
    match=parse(next(stream))
    assert match[1]=="matches" and match[2]["items"][0]["text"]=="secret keyword"
    stream.close()
    resumed=[parse(x) for x in harness.stream(sid,last=first[0])]
    assert resumed[0]==match
    assert resumed[-1][1]=="done"
    assert resumed[-1][2]["matched"]=="2"
    assert resumed[-1][2]["coverage"]=="complete"
    assert resumed[-1][2]["scanned_bytes"]==str(sum(e.byte_len for e in harness.events))
    assert [row[0] for row in resumed]==list(range(2,len(resumed)+2))
    state=search._state(sid)
    assert "secret keyword" not in repr(state)
    assert all(isinstance(x,str) and len(x)==64 for x in state["frames"])
    assert list(harness.stream(sid,last=len(state["frames"])))==[]


def test_cancel_is_atomic_idempotent_and_no_new_matches(harness):
    sid=harness.create()["data"]["search_id"]
    stream=harness.stream(sid)
    first=parse(next(stream))
    stopped=harness.action("cancel",search_id=sid)
    assert stopped["data"]["state"]=="cancelled"
    terminal=parse(next(stream))
    assert terminal[1]=="done" and terminal[2]["state"]=="cancelled" and terminal[2]["items"]==[]
    assert list(stream)==[]
    assert harness.action("cancel",search_id=sid)==stopped
    assert search._state(sid)["matched"]==0


def test_actor_version_and_idle_revalidation(harness,monkeypatch):
    sid=harness.create()["data"]["search_id"]
    assert harness.action("events",user=2,search_id=sid)["http_status"]==403
    assert harness.action("cancel",user=2,search_id=sid)["http_status"]==403
    assert harness.action("events",search_id=sid,last_event_id="99")["http_status"]==409
    stream=harness.stream(sid)
    next(stream)
    harness.model.denied=True
    assert list(stream)==[]
    harness.model.denied=False
    harness.model.rev=1
    assert harness.action("events",search_id=sid)["http_status"]==409
    harness.model.rev=0
    state=search._state(sid)
    state["idle_until"]=0;search._save(state)
    terminal=[parse(x) for x in harness.stream(sid)]
    assert terminal[-1][2]["state"]=="cancelled"


@pytest.mark.django_db(transaction=True)
def test_resume_and_materialized_sse_exact_route(harness):
    scope=LogScope("training-core",harness.project,("output",),actor_ref="1",
                   allowed_resource_ids=(harness.job,),allowed_execution_ids=("run",))
    as_of=timezone.now()
    token=search.create_resume_token(scope,job_id=harness.job,execution_id="run",stream="stdout",
                                   keyword="keyword",limit=2,as_of=as_of,epoch=7)
    created=harness.create(resume_token=token)
    assert created["data"]["as_of"]==as_of.isoformat()
    sid=created["data"]["search_id"]
    marker=harness.action("events",search_id=sid)
    assert isinstance(marker,search.SearchStreamRequest)
    request=RequestFactory().get("/events")
    inv=harness.invocation(search._EVENTS)
    response=search.materialize_search_stream(marker,registry=None,owner="training-core",
        invocation=inv,request=request,route_kwargs={"job_id":harness.job,"search_id":sid})
    assert response["Content-Type"]=="text/event-stream" and response["Cache-Control"]=="no-store"
    assert parse(next(iter(response.streaming_content)))[1]=="progress"
    response.close()
    with pytest.raises(PermissionError):
        search.materialize_search_stream(marker,registry=None,owner="training-core",
            invocation=harness.invocation(search._CREATE),request=request,
            route_kwargs={"job_id":harness.job,"search_id":sid})


def test_scan_budget_marks_partial_not_fake_no_match(harness,monkeypatch):
    monkeypatch.setattr(search,"_MAX_BYTES",3)
    sid=harness.create()["data"]["search_id"]
    events=[parse(x) for x in harness.stream(sid)]
    assert events[-1][2]["coverage"]=="partial"
    assert events[-1][2]["total_bytes"] is None
    assert events[-1][2]["scanned_bytes"]=="2"
    assert events[-1][2]["matched"]=="0"


def test_trusted_route_binding_ignores_sdk_wrapper_name_and_rejects_wrong_permission(harness):
    def sync_handler(*a,**kw):
        pass
    route = dict(path="jobs/<uuid:job_id>/logs/searches", methods=["POST"],
                 required_permission="plugin.training-core.job.read", authentication="user",
                 handler=sync_handler, resource_scope="")
    request=RequestFactory().post(f"/api/plugins/training-core/jobs/{harness.job}/logs/searches")
    assert search.trusted_execution_log_route_name([route],sync_handler,request,{"job_id":harness.job}) == search._CREATE
    assert search.trusted_execution_log_route_name([dict(route,required_permission="allowAny")],
        sync_handler,request,{"job_id":harness.job}) is None
    assert search.trusted_execution_log_route_name([route],lambda:None,request,{"job_id":harness.job}) is None
    assert search.trusted_execution_log_route_name([route],sync_handler,request,{"job_id":str(uuid4())}) is None
    export_route = dict(route, methods=["GET"], path="jobs/<uuid:job_id>/logs/export")
    export_path = f"/api/plugins/training-core/jobs/{harness.job}/logs/export"
    assert search.trusted_execution_log_route_name([export_route],sync_handler,RequestFactory().get(export_path),
                                                 {"job_id":harness.job}) == "_r_job_log_export"
    assert search.trusted_execution_log_route_name([export_route],sync_handler,RequestFactory().post(export_path),
                                                 {"job_id":harness.job}) is None



def test_cancelled_reconnect_replays_only_published_frames(harness):
    sid=harness.create()["data"]["search_id"]
    live=harness.stream(sid)
    first=parse(next(live))
    second=parse(next(live))
    assert second[1]=="matches"
    assert harness.action("cancel",search_id=sid)["data"]["matched"]=="1"
    terminal=parse(next(live))
    assert terminal[2]["state"]=="cancelled"
    live.close()
    replay=[parse(x) for x in harness.stream(sid)]
    assert replay==[first,second,terminal]


def test_real_redis_admission_idempotency_under_50_concurrent_creates(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from django.core.exceptions import ImproperlyConfigured
    from src.util.redis_client import get_redis_client
    try:
        get_redis_client(write=True)
    except ImproperlyConfigured:
        pytest.skip("requires isolated Redis")
    original_key=search._key
    namespace=uuid4().hex+":"
    monkeypatch.setattr(search,"_key",lambda suffix:original_key(namespace+suffix))
    jid=str(uuid4());project=str(uuid4())
    scope=LogScope("training-core",project,("output",),actor_ref="1",
                   allowed_resource_ids=(jid,),allowed_execution_ids=("run",))
    monkeypatch.setattr(search,"execution_bounds",lambda *a:({"run":3},set()))
    monkeypatch.setattr(search,"_auth",lambda *a,**k:(jid,1,scope,["run"],False))
    monkeypatch.setattr(search,"_check_permission",lambda uid:None)
    monkeypatch.setattr(search,"_permission_version",lambda uid:"1")
    monkeypatch.setattr(search,"current_deletion_revision",lambda *a:0)
    monkeypatch.setattr(search,"get_routing_snapshot",lambda:SimpleNamespace(epoch=7))
    monkeypatch.setattr(search,"_coverage",lambda *a:"full")
    body={"execution_id":"run","keyword":"x"}
    with ThreadPoolExecutor(max_workers=16) as pool:
        responses=list(pool.map(lambda _:search.dispatch("training-core",action="create",job_id=jid,
                                    idempotency_key="same",body=body),range(50)))
    assert all(r["http_status"]==202 for r in responses), responses
    ids={r["data"]["search_id"] for r in responses}
    assert len(ids)==1
    sid=ids.pop()
    assert search.dispatch("training-core",action="create",job_id=jid,
                           idempotency_key="different",body=body)["http_status"]==429
    assert search.dispatch("training-core",action="cancel",job_id=jid,search_id=sid)["data"]["state"]=="cancelled"


def test_replay_and_live_scans_share_bounded_global_slots(harness,monkeypatch):
    monkeypatch.setattr(search,"_MAX_ACTIVE",2)
    search._stream_slot("a","1")
    search._stream_slot("b","2")
    with pytest.raises(search.SearchError,match="SEARCH_BUSY"):
        search._stream_slot("c","3")
    with pytest.raises(search.SearchError,match="SEARCH_BUSY"):
        search._stream_slot("d","1")
    search._stream_slot("a","1",release=True)
    search._stream_slot("c","3")
    search._stream_slot("b","2",renew=True)
    search._stream_slot("c","3",release=True)
    search._stream_slot("b","2",release=True)

def test_frozen_ack_prefix_survives_resume_and_replay(harness):
    h = harness
    scope = LogScope("training-core", h.project, ("output",), actor_ref="1",
                     allowed_resource_ids=(h.job,), allowed_execution_ids=("run",))
    h.model.watermark = 2
    token = search.create_resume_token(scope, job_id=h.job, execution_id="run", stream="stdout",
                                      keyword="keyword", limit=2, as_of=timezone.now(), epoch=7)
    h.model.watermark = 3
    sid = h.create(resume_token=token)["data"]["search_id"]
    frames = [parse(x) for x in h.stream(sid)]
    hits = [hit for _, _, frame in frames for hit in frame["items"]]
    assert len(hits) == 1 and hits[0]["seq_end"] == "1"
    assert [parse(x) for x in h.stream(sid)] == frames
    h.model.watermark = 1
    assert h.action("events", search_id=sid)["http_status"] == 409
