"""Actual declared-model contract and durable formal log receipt behavior."""
from __future__ import annotations

import base64
from hashlib import sha256
from uuid import uuid4

import pytest
from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost

from backend.model_definitions import DATABASE_MODELS_BY_NAME
from backend.repositories.log_ingest import LogIngestRepository
from backend.services.log_ingest_v3 import LogIngestDependencies
from backend.services.reliable_logs import ReliableFrame, ReliableLogStore, ReliableOutputScope, LOG_FRAME_EVENT
from backend.exceptions import Conflict, IDORError


class Ports:
    def __init__(self):
        self.objects={};self.writes=[];self.reads=[];self.pushes=[];self.fail=False;self.tombstones={};self.fail_after=None
        self.business_objects={};self.business_writes=[];self.business_reads=[]
    def write(self,key,data,content_type):
        if self.fail:
            raise RuntimeError('object store unavailable')
        self.objects[key]=bytes(data);self.writes.append(key)
    def immutable_write(self,key,data,digest):
        if self.fail or self.fail_after is not None and len(self.writes)>=self.fail_after:
            raise RuntimeError('object store unavailable')
        assert sha256(data).hexdigest()==digest
        if key in self.tombstones:
            return {'status':'tombstoned','size_bytes':len(data),'sha256':digest}
        if key in self.objects:
            if self.objects[key]!=data: raise RuntimeError('immutable conflict')
            return {'status':'exists_same','size_bytes':len(data),'sha256':digest}
        self.objects[key]=bytes(data);self.writes.append(key)
        return {'status':'committed','size_bytes':len(data),'sha256':digest}
    def immutable_read(self,key,digest,size):
        self.reads.append(key)
        if key in self.tombstones or key not in self.objects: raise RuntimeError('immutable object absent')
        data=self.objects[key]
        if len(data)!=size or sha256(data).hexdigest()!=digest: raise RuntimeError('immutable mismatch')
        return data
    def tombstone(self,key,digest,size):
        if key in self.tombstones:
            if self.tombstones[key]!=(digest,size): raise RuntimeError('tombstone conflict')
        elif key in self.objects:
            self.immutable_read(key,digest,size); del self.objects[key]
        self.tombstones[key]=(digest,size)
        return {'status':'tombstoned'}
    def business_commit(self,receipt_id,reference,body):
        if self.fail or self.fail_after is not None and len(self.business_writes)>=self.fail_after:
            raise RuntimeError('business log storage unavailable')
        if reference in self.business_objects:
            assert self.business_objects[reference]==body
            status='duplicate'
        else:
            self.business_objects[reference]=body
            self.business_writes.append(reference)
            status='accepted'
        return {'event_id':reference.removeprefix('business-log:'),'status':status}
    def business_read(self,job,reference):
        self.business_reads.append(reference)
        body=self.business_objects[reference]
        return {'body':body,'digest':sha256(body).hexdigest()}
    def deps(self, dependency_type=LogIngestDependencies):
        return dependency_type(
            storage_read=lambda key,limit:self.objects.get(key,b''),
            storage_write=self.write,storage_delete=lambda key:self.objects.pop(key,None),
            enqueue_observability=lambda *a:None,push_log=lambda *a:self.pushes.append(a),
            issue_ticket=lambda *a:{},
            immutable_write=self.immutable_write,immutable_read=self.immutable_read,
            business_commit_frame=self.business_commit,business_read_frame=self.business_read,
        )


def declared_host():
    host=FakeHost(plugin_id='training-core')
    names=('TrainingJob','TrainingJobLogChunk','TrainingJobMetric','JobOutboxEvent',
           'TrainingReliableOutputCursor','TrainingReliableOutputReceipt')
    for name in names:
        model=DATABASE_MODELS_BY_NAME[name];access=model['access']
        defaults={key: ([] if value['default']=='[]' else {} if value['default']=='{}' else value['default'])
                  for key,value in model['fields'].items() if 'default' in value}
        host.declare_model(name,fields={key:value['type'] for key,value in model['fields'].items()},
            operations=tuple(access['operations']),readable_fields=tuple(access['readable_fields']),
            writable_fields=tuple(access['writable_fields']),
            filters={key:tuple(value) for key,value in access['filters'].items()},
            ordering=tuple(access['ordering']),version_field=access['concurrency']['version_field'],
            idempotency_field=access['concurrency']['idempotency_field'], defaults=defaults,
            auto_now_fields=tuple(key for key,value in model['fields'].items() if value.get('auto_now')),
            auto_now_add_fields=tuple(key for key,value in model['fields'].items() if value.get('auto_now_add')),
            named_queries=tuple(access['named_queries']))
    project=str(uuid4());experiment=str(uuid4())
    data=host.context().data
    row=data.repository('TrainingJob').create(CreateRecord({
        'project_id':project,'experiment_id':experiment,'submitted_by_user_id':7,
        'runner_kind':'venv','runner_exec_handle':'execution-1','assigned_node_uuids_json':['node-1'],
        'state':'running',
    }),idempotency_key='job')
    return host,data,str(row.key.id)


def frame(job,seq,stream,offset,raw,prefix=b'',*,node='node-1'):
    return ReliableFrame.parse(job,'execution-1',node,'venv',sequence=seq,stream=stream,stream_offset=offset,
        prefix_length=len(prefix),prefix_digest=sha256(prefix).hexdigest(),
        tail_digest=sha256((prefix+raw)[-65536:]).hexdigest(),raw_digest=sha256(raw).hexdigest(),
        data_base64=base64.b64encode(raw).decode())


def test_receipt_before_ack_storage_retry_replay_and_metrics_split():
    host,data,job=declared_host()
    ports=Ports();store=ReliableLogStore(data,LogIngestRepository(data),ports.deps())
    store.open(ReliableOutputScope(job,"execution-1","node-1","venv"))
    part=b'{"step": 4, "metrics": {"loss": '
    end=b'0.2}}\n'
    f0=frame(job,0,'stdout',0,part)
    ports.fail=True
    with pytest.raises(RuntimeError):store.store(f0)
    receipts=host.gateway.declared_v3_models['TrainingReliableOutputReceipt'].rows
    assert len(receipts)==1 and receipts[0]['state']=='pending'
    assert not host.gateway.declared_v3_models['TrainingJobLogChunk'].rows
    assert not ports.pushes
    ports.fail=False
    ack=store.store(f0);assert ack['ack_global_seq']==0 and ack['stdout_offset']==len(part)
    assert not ports.pushes  # durable outbox owns push
    store.push_receipt(ack["receipt_id"])
    assert ports.pushes[0][4]==part
    assert store.store(f0)==ack and len(ports.business_writes)==1 and not ports.writes
    f1=frame(job,1,'stderr',0,b'\x1b[31mwarn\r')
    ack=store.store(f1);assert ack['ack_global_seq']==1 and ack['stderr_offset']==len(f1.redacted)
    f2=frame(job,2,'stdout',len(part),end,part)
    ack=store.store(f2);assert ack['ack_global_seq']==2 and ack['stdout_offset']==len(part+end)
    logs=host.gateway.declared_v3_models['TrainingJobLogChunk'].rows
    assert [row['seq'] for row in logs]==[0,1,2]
    metrics=host.gateway.declared_v3_models['TrainingJobMetric'].rows
    assert len(metrics)==1 and metrics[0]['name']=='loss'
    assert len(host.gateway.declared_v3_models['JobOutboxEvent'].rows)==3
    assert all(row['event_type']==LOG_FRAME_EVENT for row in host.gateway.declared_v3_models['JobOutboxEvent'].rows)
    assert len([row for row in receipts if row['state']=='committed'])==3
    store.push_receipt(ack['receipt_id'])
    assert ports.pushes[-1][4]==end


def test_reject_cross_node_gap_prefix_divergent_replay_before_external_write():
    host,data,job=declared_host()
    ports=Ports();store=ReliableLogStore(data,LogIngestRepository(data),ports.deps())
    store.open(ReliableOutputScope(job,"execution-1","node-1","venv"))
    with pytest.raises(IDORError):store.store(frame(job,0,'stdout',0,b'bad',node='other-node'))
    with pytest.raises(Conflict):store.store(frame(job,2,'stdout',0,b'bad'))
    assert not ports.writes and not ports.business_writes
    f0=frame(job,0,'stdout',0,b'first')
    store.store(f0)
    with pytest.raises(Conflict):store.store(frame(job,0,'stdout',0,b'other'))
    with pytest.raises(Conflict):store.store(frame(job,1,'stdout',5,b'next',b'wrong'))
    assert len(ports.business_writes)==1 and not ports.writes


def test_auth_api_requires_origin_and_correct_runner_action(monkeypatch):
    from backend.services import reliable_logs as mod
    from src.apps.plugin.core.invocation import InvocationContextManager, create_invocation_context
    invocation=create_invocation_context(caller_plugin_id='training-runner-venv',target_plugin_id='training-core',
        capability='plugin.api',callable_name='training.logs.commit_frame')
    args=dict(exec_handle_id='execution-1',sequence=0,stream='stdout',stream_offset=0,
              prefix_length=0,prefix_digest=sha256(b'').hexdigest(),tail_digest=sha256(b'x').hexdigest(),
              raw_digest=sha256(b'x').hexdigest(),data_base64='eA==')
    with InvocationContextManager(invocation):
        monkeypatch.setattr(mod,'get_node_action_origin',lambda:None)
        with pytest.raises(mod.IDORError):mod.api_commit_reliable_frame('job',**args)
        monkeypatch.setattr(mod,'get_node_action_origin',lambda:('node','plugin:training-runner-docker:output_frame'))
        with pytest.raises(mod.IDORError):mod.api_commit_reliable_frame('job',**args)


def test_store_and_inline_push_avoid_redundant_immutable_reads():
    host, data, job = declared_host()
    ports = Ports()
    inline_pushed = []

    def publish_event(event_id, inline_payloads=None):
        rows = host.gateway.declared_v3_models['JobOutboxEvent'].rows
        row = next(r for r in rows if str(r['id']) == str(event_id))
        receipt_id = str(row['payload_json']['receipt_id'])
        raw = inline_payloads.get(receipt_id) if inline_payloads else None
        store.push_receipt(receipt_id, raw_bytes=raw)
        inline_pushed.append(receipt_id)

    deps = LogIngestDependencies(
        storage_read=lambda key, limit: ports.objects.get(key, b''),
        storage_write=ports.write,
        storage_delete=lambda key: ports.objects.pop(key, None),
        enqueue_observability=lambda *a: None,
        push_log=lambda *a: ports.pushes.append(a),
        issue_ticket=lambda *a: {},
        immutable_write=ports.immutable_write,
        immutable_read=ports.immutable_read,
        business_commit_frame=ports.business_commit,business_read_frame=ports.business_read,
        publish_reliable_event_inline=publish_event,
    )
    store = ReliableLogStore(data, LogIngestRepository(data), deps)
    store.open(ReliableOutputScope(job, 'execution-1', 'node-1', 'venv'))
    payload = b'epoch 1 loss=0.42\n'
    ack = store.store(frame(job, 0, 'stdout', 0, payload))
    assert len(ports.business_writes) == 1 and not ports.writes
    assert not ports.reads and not ports.business_reads  # no normal write-after-read
    assert inline_pushed == [ack['receipt_id']]
    assert len(ports.pushes) == 1 and ports.pushes[0][4] == payload

    # Independent retry without inline payload must fall back to immutable_read.
    store.push_receipt(ack['receipt_id'])
    assert len(ports.business_reads) == 1 and not ports.reads
    assert len(ports.pushes) == 2 and ports.pushes[-1][4] == payload

    # Tampered inline payload must be rejected and verified via immutable_read.
    store.push_receipt(ack['receipt_id'], raw_bytes=b'tampered-payload!!')
    assert len(ports.business_reads) == 2 and not ports.reads
    assert ports.pushes[-1][4] == payload


def test_authenticated_unknown_job_is_deferred_without_ack_and_live_scope_still_works(monkeypatch):
    from types import SimpleNamespace
    from backend.services import reliable_logs as mod, workers_live_v3
    from src.apps.plugin.core.invocation import InvocationContextManager, create_invocation_context
    host, data, job = declared_host()
    ports = Ports()
    store = mod.ReliableLogStore(data, LogIngestRepository(data), ports.deps())
    store.open(mod.ReliableOutputScope(job, "execution-1", "node-1", "venv"))
    adapter = SimpleNamespace(store_reliable_frame=store.store, reliable_output_scope=store.output_scope)
    monkeypatch.setattr(workers_live_v3, "log_ingest_service_v3", lambda _plugin: adapter)
    origin = ("node-1", "plugin:training-runner-venv:output_frame")
    monkeypatch.setattr(mod, "get_node_action_origin", lambda: origin)
    invocation = create_invocation_context(caller_plugin_id="training-runner-venv",
        target_plugin_id="training-core", capability="plugin.api", callable_name="training.logs.commit_frame")
    unknown = str(uuid4())
    args = dict(exec_handle_id="execution-1", sequence=0, stream="stdout", stream_offset=0,
        prefix_length=0, prefix_digest=sha256(b"").hexdigest(), tail_digest=sha256(b"x").hexdigest(),
        raw_digest=sha256(b"x").hexdigest(), data_base64="eA==")
    with InvocationContextManager(invocation):
        assert mod.api_commit_reliable_frame(unknown, **args) == {"status": "deferred", "reason": "unknown_job"}
        assert mod.api_reliable_output_scope(unknown, exec_handle_id="dispatch-" + "a"*64,
            node_uuid="node-1") == {"status": "deferred", "reason": "unknown_job"}
        assert not ports.writes and not ports.business_writes
        assert not host.gateway.declared_v3_models["TrainingReliableOutputReceipt"].rows
        with pytest.raises(mod.IDORError):
            mod.api_reliable_output_scope(unknown, exec_handle_id="dispatch-" + "a"*64, node_uuid="wrong-node")
        monkeypatch.setattr(mod, "get_node_action_origin", lambda: None)
        with pytest.raises(mod.IDORError):
            mod.api_commit_reliable_frame(unknown, **args)
        monkeypatch.setattr(mod, "get_node_action_origin", lambda: origin)
        assert mod.api_commit_reliable_frame(job, **args)["ack_global_seq"] == 0
        assert len(ports.business_writes) == 1 and not ports.writes
