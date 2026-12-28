from types import SimpleNamespace
from uuid import uuid4
import base64
import hashlib
import pytest
from django.test import RequestFactory
from backend.services import artifact_delivery,artifacts,model_registry,guarded_artifacts as G
from backend.services.guarded_artifact_read import response,verified_chunk
from backend.exceptions import Forbidden,IDORError,ValidationError,Conflict,NotFound
from test_runner_artifact_collection import _runner_job,_wire
from test_guarded_artifact_db import Storage
import training_core_test_factories as F
pytestmark=pytest.mark.django_db(transaction=True)

@pytest.fixture(autouse=True)
def plugin(monkeypatch):return F.bind_declared_worker_plugin(monkeypatch)

def make_guarded(storage,job,handle,node,raw):
    parts=[];transfer=uuid4().hex
    for offset in range(0,len(raw),G.CHUNK_LIMIT):
        bytes_=raw[offset:offset+G.CHUNK_LIMIT];sha=G.hash_bytes(bytes_)
        key=G.artifact_chunk_key(str(job.id),handle,transfer,0,offset,sha)
        storage.write_immutable(key,bytes_,expected_sha256=sha)
        parts.append({'offset':offset,'size':len(bytes_),'sha256':sha})
    manifest={'job_id':str(job.id),'project_id':str(job.project_id),'experiment_id':str(job.experiment_id),'attempt_id':str(uuid4()),'exec_handle_id':handle,'node_uuid':node,'transfer_id':transfer,'index':0,'version':1,'sha256':G.hash_bytes(raw),'size_bytes':len(raw),'parts':parts}
    data=G.canonical_json(manifest);digest=G.hash_bytes(data)
    key=G.artifact_manifest_key(str(job.id),handle,transfer,0,G.hash_bytes(raw),len(raw),digest,len(data))
    storage.write_immutable(key,data,expected_sha256=digest)
    a=F.make_artifact(job=job,artifact_type='model',object_key=key,created_by_user_id=7401)
    a.sha256=G.hash_bytes(raw);a.size_bytes=len(raw);a.name='模型.bin';a.save(update_fields=['sha256','size_bytes','name'])
    return a

def test_real_db_guarded_artifact_model_and_consuming_job(monkeypatch):
    from importlib import import_module
    model_registry = import_module('backend.services.model_registry')
    artifacts = import_module('backend.services.artifacts')
    errors = import_module('backend.exceptions')
    IDORError, Forbidden, ValidationError, NotFound = errors.IDORError, errors.Forbidden, errors.ValidationError, errors.NotFound
    source,h,n=_runner_job(outputs=[],runner_kind='venv')
    consumer,handle,node=_runner_job(outputs=[],state='allocating',runner_kind='venv')
    storage=Storage();D=_wire(monkeypatch,storage);monkeypatch.setattr(artifacts,'_artifact_storage',lambda:storage)
    raw=b'a'*G.CHUNK_LIMIT+b'guarded canary';a=make_guarded(storage,source,h,n,raw)
    member=F.actor(7401)
    download=artifacts.get_artifact_download_url(member,str(a.id))
    assert download['download_mode']=='guarded_stream' and download['download_url'].endswith(f'/{a.id}/download')
    with pytest.raises(IDORError):artifacts.get_artifact_download_url(F.actor(8888),str(a.id))
    r=response(storage,a,RequestFactory().get('/download'))
    assert r['Content-Length']==str(len(raw)) and r['Cache-Control'].startswith('private, no-store')
    assert b''.join(r.streaming_content)==raw
    r=response(storage,a,RequestFactory().get('/download',HTTP_RANGE=f'bytes={G.CHUNK_LIMIT-2}-{G.CHUNK_LIMIT+2}'))
    assert r.status_code==206 and r['Content-Length']=='5' and b''.join(r.streaming_content)==raw[G.CHUNK_LIMIT-2:G.CHUNK_LIMIT+3]
    assert response(storage,a,RequestFactory().get('/download',HTTP_RANGE='bytes=0-1,2-3')).status_code==416
    model=model_registry.create_registered_model(member,str(source.project_id),name='guarded-model')
    version=model_registry.create_model_version(member,str(source.project_id),model['id'],source_job_id=str(source.id),source_artifact_id=str(a.id))
    md=model_registry.get_model_version_download_url(member,str(source.project_id),version['id'])
    assert md['download_mode']=='guarded_stream' and md['download_url'].endswith(f"/{version['id']}/download")
    with pytest.raises(IDORError):model_registry.create_model_version(member,str(source.project_id),model['id'],object_key=a.object_key)
    r={**consumer.repro_bundle_json,'artifact_inputs':[{'artifact_id':str(a.id),'path':'model.bin'}]}
    F.get_model('TrainingJob').objects.filter(id=consumer.id).update(project_id=source.project_id,experiment_id=source.experiment_id,repro_bundle_json=r)
    binding={'job_id':str(consumer.id),'exec_handle_id':handle,'node_uuid':node}
    desc=D.api_runner_artifact_inputs(**binding)
    assert desc['project_id']==str(source.project_id) and desc['files'][0]['guarded_artifact_id']==str(a.id) and 'presigned_url' not in desc['files'][0]
    args={**binding,'artifact_id':str(a.id),'path':'model.bin','offset':G.CHUNK_LIMIT}
    frame=D.api_read_runner_artifact_chunk(**args)
    assert frame['project_id']==str(source.project_id) and frame['eof'] and base64.b64decode(frame['body_b64'])==raw[G.CHUNK_LIMIT:]
    for invalid in ({'path':'other.bin'},{'node_uuid':str(uuid4())},{'artifact_id':str(uuid4())},{'exec_handle_id':'wrong'}):
        with pytest.raises(Forbidden):D.api_read_runner_artifact_chunk(**{**args,**invalid})
    with pytest.raises(ValidationError):D.api_read_runner_artifact_chunk(**{**args,'offset':1})
    F.get_model('TrainingJob').objects.filter(id=consumer.id).update(project_id=consumer.project_id)
    with pytest.raises(NotFound):D.api_read_runner_artifact_chunk(**args)

def test_empty_and_corrupt_guarded_bytes_fail_closed(monkeypatch):
    source,h,n=_runner_job(outputs=[],runner_kind='venv')
    storage=Storage();_wire(monkeypatch,storage)
    empty=make_guarded(storage,source,h,n,b'')
    out=verified_chunk(storage,empty,0);assert out['body_b64']=='' and out['eof'] and out['offset']==out['next_offset']==0
    assert b''.join(response(storage,empty,RequestFactory().get('/')).streaming_content)==b''
    raw=b'valid model';a=make_guarded(storage,source,h,n,raw)
    part=next(k for k,v in storage.data.items() if v==raw);storage.data[part]=b'wrong'
    with pytest.raises((Conflict,AssertionError)):list(response(storage,a,RequestFactory().get('/')).streaming_content)
    with pytest.raises((Conflict,AssertionError)):verified_chunk(storage,a,0)


def test_actual_authenticated_http_guarded_download_ticket_and_sandbox(monkeypatch):
    from importlib import import_module
    model_registry = import_module('backend.services.model_registry')
    from django.test import Client
    from training_core_test_security import bootstrap_super_admin,bootstrap_plain_user,grant_permissions,post_json,get_with_token
    from src.apps.plugin.core import guarded_object_factory
    from src.apps.plugin.core.manager import plugin_manager
    from src.apps.plugin.core.invocation import get_current_invocation
    source,h,n=_runner_job(outputs=[],runner_kind='venv')
    raw=b'x'*G.CHUNK_LIMIT+b'HTTP protected canary';storage=Storage();a=make_guarded(storage,source,h,n,raw)
    a.artifact_type='checkpoint';a.save(update_fields=['artifact_type']);checkpoint=F.make_checkpoint(artifact=a,step=128,is_latest=True)
    user,token=bootstrap_super_admin('guarded-download-admin');other,other_token=bootstrap_plain_user('guarded-download-outsider')
    grant_permissions(other,('plugin.training-core.artifact.read',))
    seen=[]
    class Port:
        def read_immutable(self,key,*,expected_sha256,expected_size):
            inv=get_current_invocation();assert inv and inv.actor_user_id==user.id
            seen.append(key);return storage.read_immutable(key,expected_sha256=expected_sha256,expected_size=expected_size)
    monkeypatch.setattr(guarded_object_factory,'guarded_storage_for_owner',lambda owner:Port())
    assert plugin_manager.registry.get_context('training-core').sandbox_disabled is False
    client=Client();path=f'/api/plugins/training-core/artifacts/{a.id}/download'
    issued=post_json(client,path+'-url',{'expires_seconds':600},token=token)
    assert issued.status_code==200,issued.content
    body=issued.json()['data'];assert body['download_mode']=='guarded_stream' and body['download_url'].startswith(path+'?download_ticket=')
    denied=get_with_token(client,path,token=other_token);assert denied.status_code in (401,403,404),denied.content
    denied_role, denied_role_token=bootstrap_plain_user('guarded-download-member-without-read')
    F.get_model('ProjectMember').objects.create(project_id=source.project_id,user_id=denied_role.id,role='viewer')
    assert get_with_token(client,path,token=denied_role_token).status_code==403
    assert post_json(client,path+'-url',{'expires_seconds':600},token=denied_role_token).status_code==403

    r=client.get(body['download_url'])
    assert r.status_code==200, getattr(r,'content',None)
    assert r.streaming and r['Content-Length']==str(len(raw)) and b''.join(r.streaming_content)==raw
    r.close()
    assert client.get(body['download_url']).status_code in (401,403)
    ranged=get_with_token(client,path,token=token) # fresh Bearer request is still authorized
    assert ranged.status_code==200 and b''.join(ranged.streaming_content)==raw
    ranged.close()
    ranged=client.get(path,HTTP_AUTHORIZATION=f'Bearer {token}',HTTP_RANGE='bytes=1-9')
    assert ranged.status_code==206 and b''.join(ranged.streaming_content)==raw[1:10]
    ranged.close()
    assert len(seen)>=7
    # The production checkpoint table downloads by its nested TrainingArtifact
    # identity. Registered model versions use their separate authorized route.
    checkpoint_list=get_with_token(client,f'/api/plugins/training-core/jobs/{source.id}/checkpoints',token=token)
    assert checkpoint_list.status_code==200 and str(checkpoint.id) in str(checkpoint_list.json()) and str(a.id) in str(checkpoint_list.json())
    actor=F.actor(user.id,is_superuser=True)
    model=model_registry.create_registered_model(actor,str(source.project_id),name='HTTP-guarded-model')
    version=model_registry.create_model_version(actor,str(source.project_id),model['id'],source_job_id=str(source.id),source_artifact_id=str(a.id))
    model_path=f"/api/plugins/training-core/model-versions/{version['id']}/download"
    issued_model=post_json(client,model_path+'-url',{'expires_seconds':600},token=token)
    assert issued_model.status_code==200,issued_model.content
    model_url=issued_model.json()['data']['download_url'];assert model_url.startswith(model_path+'?download_ticket=')
    assert get_with_token(client,model_path,token=denied_role_token).status_code==403
    grant_permissions(other,('plugin.training-core.model.read',))
    assert get_with_token(client,model_path,token=other_token).status_code in (403,404)

    model_result=client.get(model_url);assert model_result.status_code==200
    assert b''.join(model_result.streaming_content)==raw
    model_result.close()
