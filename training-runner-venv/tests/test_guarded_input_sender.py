from uuid import uuid4
import pytest
from backend.services.guarded_input_sender import stage_guarded_inputs,_transfer

def test_signed_sender_uses_only_metadata_and_exact_progress():
    owner='training-runner-venv';job,project,node,artifact=[str(uuid4()) for _ in range(4)]
    files=[{'path':'model.bin','size_bytes':524291,'sha256':'a'*64,'guarded_artifact_id':artifact,'transfer_protocol':'guarded_chunk_v1'}, {'path':'legacy','presigned_url':'https://example.test/legacy'}]
    class Plugin:
        def __init__(self):self.actions=[];self.offset=0;self.fail=False
        def host_dispatch_node_action(self,actor,node,action,payload):
            assert 'body_b64' not in payload and 'sealed_chunk' not in payload and 'public_key' not in payload
            self.actions.append(action);phase=action.rsplit('_',1)[-1];common={k:v for k,v in payload.items() if k not in ('request_id','offset')}
            if phase=='chunk' and not self.fail:self.offset=min(self.offset+524288,files[0]['size_bytes'])
            rid=payload['request_id'];p={'transfer_id':_transfer(owner,common),'size_bytes':files[0]['size_bytes'],'sha256':files[0]['sha256'],'ready':phase=='finish','next_offset':self.offset}
            return {'status':'completed','action':action,'request_id':rid,'result':{'ok':True,'plugin_id':owner,'action':action,'request_id':rid,'result':p}}
    kwargs={'job_id':job,'project_id':project,'node_uuid':node,'exec_handle_id':'dispatch-'+'a'*64,'attempt_generation':1,'files':files}
    p=Plugin();stage_guarded_inputs(p,{},owner,**kwargs);assert [a.rsplit('_',1)[-1] for a in p.actions]==['begin','chunk','chunk','finish']
    p=Plugin();p.fail=True
    with pytest.raises(RuntimeError):stage_guarded_inputs(p,{},owner,**kwargs)
