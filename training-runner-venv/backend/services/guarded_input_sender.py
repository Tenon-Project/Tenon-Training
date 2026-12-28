"""仅元数据的签名 guarded 输入暂存：宿主负责拉取并加密字节。"""
from __future__ import annotations
import hashlib
import json
from collections.abc import Mapping

CHUNK_BYTES=524288


def _transfer(owner,common):
    """派生传输 ID：owner 与公共字段的规范化 JSON 摘要。"""
    return hashlib.sha256(json.dumps({'owner':owner,**common},sort_keys=True,separators=(',',':'),ensure_ascii=True,allow_nan=False).encode('ascii')).hexdigest()


def _dispatch(plugin,actor,owner,common,phase,offset=None):
    """向节点发起一次 guarded 输入暂存 action 并核验三层回执。

    begin/chunk/finish 三阶段共用；chunk 阶段带 offset。逐层校验
    status/action/request_id、RPC ok 与身份、以及凭证中的传输 ID、
    大小、哈希与偏移一致性。

    Raises:
        RuntimeError: 任一回执层级不合法时。
    """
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
    """按 begin → chunk* → finish 三阶段暂存全部 guarded 输入文件。

    仅处理 guarded_chunk_v1 协议条目；每个文件先经强制取消检查，
    循环按节点返回的 next_offset 推进并要求持久化确认，最终要求
    ready 且偏移完整。

    Args:
        plugin: 插件服务对象。
        actor: 操作主体上下文。
        owner: 插件 owner ID（action 前缀）。
        job_id: 任务 ID。
        project_id: 项目 ID。
        node_uuid: 节点 UUID。
        exec_handle_id: 执行句柄 ID。
        attempt_generation: 尝试代际。
        files: guarded 输入描述符列表。
        check_cancel: 取消检查回调（chunk 间常规、关键节点强制）。

    Raises:
        RuntimeError: 描述符非法、暂存未持久确认或终态摘要未核验时。
    """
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
