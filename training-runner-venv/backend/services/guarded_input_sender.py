"""Metadata-only signed guarded input staging. Host fetches and encrypts bytes."""
from __future__ import annotations
import hashlib
import json
from collections.abc import Mapping

CHUNK_BYTES=524288


def _transfer(owner,common):
    return hashlib.sha256(json.dumps({'owner':owner,**common},sort_keys=True,separators=(',',':'),ensure_ascii=True,allow_nan=False).encode('ascii')).hexdigest()


def _dispatch(plugin,actor,owner,common,phase,offset=None):
    token=_transfer(owner,common)
    rid=f'gi-{token}-{phase}'+(f'-{offset}' if phase=='chunk' else '')
    action=f'plugin:{owner}:stage_input_{phase}'
    payload={**common,'request_id':rid}
    if phase=='chunk':payload['offset']=offset
    result=plugin.host_dispatch_node_action(actor,common['node_uuid'],action,payload)
    rpc=result.get('result') if isinstance(result,Mapping) else None
    proof=rpc.get('result') if isinstance(rpc,Mapping) else None
    if (not isinstance(result,Mapping) or result.get('status')!='completed' or result.get('action')!=action or result.get('request_id')!=rid
            or not isinstance(rpc,Mapping) or rpc.get('ok') is not True or rpc.get('plugin_id')!=owner or rpc.get('action')!=action or rpc.get('request_id')!=rid
            or not isinstance(proof,Mapping) or proof.get('transfer_id')!=token or proof.get('size_bytes')!=common['size_bytes'] or proof.get('sha256')!=common['sha256']
            or type(proof.get('next_offset')) is not int or not 0<=proof['next_offset']<=common['size_bytes']
            or (proof['next_offset']!=common['size_bytes'] and proof['next_offset']%CHUNK_BYTES) or type(proof.get('ready')) is not bool
            or proof['ready'] and proof['next_offset']!=common['size_bytes']):
        raise RuntimeError('guarded input staging acknowledgement invalid')
    return proof


def stage_guarded_inputs(plugin,actor,owner,*,job_id,project_id,node_uuid,exec_handle_id,attempt_generation,files,check_cancel=lambda **_:None):
    for entry in files:
        if entry.get('transfer_protocol')!='guarded_chunk_v1':continue
        if set(entry)!={'path','size_bytes','sha256','guarded_artifact_id','transfer_protocol'}:
            raise RuntimeError('guarded input descriptor invalid')
        common={'job_id':str(job_id),'project_id':str(project_id),'node_uuid':str(node_uuid),'exec_handle_id':exec_handle_id,
                'attempt_generation':attempt_generation,'artifact_id':entry['guarded_artifact_id'],'path':entry['path'],
                'size_bytes':entry['size_bytes'],'sha256':entry['sha256']}
        check_cancel(force=True)
        begin=_dispatch(plugin,actor,owner,common,'begin')
        offset=begin['next_offset']
        while offset<common['size_bytes']:
            check_cancel()
            reply=_dispatch(plugin,actor,owner,common,'chunk',offset)
            if reply['next_offset']<min(offset+CHUNK_BYTES,common['size_bytes']):
                raise RuntimeError('guarded input chunk was not durably staged')
            offset=reply['next_offset']
        check_cancel(force=True)
        finish=_dispatch(plugin,actor,owner,common,'finish')
        if finish['ready'] is not True or finish['next_offset']!=common['size_bytes']:
            raise RuntimeError('guarded input final digest was not verified')
