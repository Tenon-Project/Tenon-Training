"""读取已校验的受保护产物，不暴露底层对象键与直链地址。"""
from __future__ import annotations
import base64
import re
from src.plugin_sdk.download import stream_response
from src.plugin_sdk.response import empty_response
from ..exceptions import Conflict, Forbidden, ValidationError
from .guarded_artifacts import (CHUNK_LIMIT, PROTOCOL, artifact_chunk_key, hash_bytes, manifest_from_key, iter_artifact)


def is_guarded(key):
    """判断对象键是否属于受保护产物前缀。"""
    return isinstance(key, str) and key.startswith('guarded/')


def manifest(storage, artifact):
    """读取并校验产物清单，要求对象键为受保护前缀。

    Args:
        storage: 不可变对象存储客户端。
        artifact: 产物记录。

    Returns:
        已校验的清单字典。

    Raises:
        Forbidden: 对象键不是受保护清单。
    """
    if not is_guarded(artifact.object_key):
        raise Forbidden('产物不是受保护的清单')
    return manifest_from_key(storage, artifact.object_key, job=str(artifact.job_id),
        project=str(artifact.project_id), full_digest=artifact.sha256, full_size=artifact.size_bytes)


def verified_chunk(storage, artifact, offset):
    """按分块偏移读取受保护产物分块并逐块校验。

    偏移必须是分块大小的整数倍；空产物只允许偏移 0。返回 base64
    编码的分块及续读游标，供 Runner 逐块拉取。

    Args:
        storage: 不可变对象存储客户端。
        artifact: 产物记录。
        offset: 分块起始偏移。

    Returns:
        含 ``body_b64``、``next_offset`` 与 ``eof`` 的分块字典。

    Raises:
        ValidationError: 偏移非法或超出范围。
        Conflict: 分块位置或校验失败。
    """
    m=manifest(storage, artifact)
    if type(offset) is not int or offset < 0 or offset % CHUNK_LIMIT:
        raise ValidationError('输入产物偏移无效')
    total=artifact.size_bytes
    if total==0 and offset==0:
        raw=b''
    elif offset>=total:
        raise ValidationError('输入产物偏移超出范围')
    else:
        part=m['parts'][offset//CHUNK_LIMIT]
        if part['offset']!=offset:
            raise Conflict('输入产物分块位置无效')
        key=artifact_chunk_key(str(artifact.job_id),m['exec_handle_id'],m['transfer_id'],m['index'],offset,part['sha256'])
        raw=storage.read_immutable(key,expected_sha256=part['sha256'],expected_size=part['size'])
        if type(raw) is not bytes or len(raw)!=part['size'] or hash_bytes(raw)!=part['sha256']:
            raise Conflict('输入产物分块校验失败')
    return {'offset':offset,'next_offset':offset+len(raw),'size_bytes':total,'sha256':artifact.sha256,
            'chunk_sha256':hash_bytes(raw),'body_b64':base64.b64encode(raw).decode('ascii'),
            'eof':offset+len(raw)==total}


def download_path(kind, resource_id):
    """构造受保护产物的下载 API 路径。

    Args:
        kind: 资源类型（``artifacts`` 或 ``model-versions``）。
        resource_id: 资源 UUID。

    Returns:
        插件下载端点路径。

    Raises:
        ValueError: 资源类型不受支持。
    """
    from uuid import UUID
    resource=str(UUID(str(resource_id)))
    if kind not in ('artifacts','model-versions'):
        raise ValueError('unsupported protected artifact download')
    return f'/api/plugins/training-core/{kind}/{resource}/download'


def _verified_stream(storage, artifact):
    """产出经整包摘要校验的受保护产物分块流（单分块前瞻）。"""
    # 最多保留一个前瞻分块；放行末尾字节前先完成整包摘要校验，
    # 空产物同样处理。各分块均已独立校验。
    source=iter(iter_artifact(storage, artifact.object_key,job=str(artifact.job_id),project=str(artifact.project_id),
                            full_digest=artifact.sha256,full_size=artifact.size_bytes))
    previous=next(source,None)
    for current in source:
        if previous is not None:
            yield previous
        previous=current
    if previous is not None:
        yield previous


def _range(value, total):
    """解析单段 ``bytes=`` Range 头为闭区间 ``(start, end)``。"""
    match=re.fullmatch(r'bytes=([0-9]{0,20})-([0-9]{0,20})',value)
    if not match or total<=0 or not any(match.groups()):
        raise ValueError('invalid range')
    first,last=match.groups()
    if not first:
        count=int(last)
        if count<=0:raise ValueError('invalid range')
        return max(0,total-count),total-1
    start=int(first);end=min(int(last),total-1) if last else total-1
    if start> end:raise ValueError('invalid range')
    return start,end


def _range_stream(storage,artifact,m,start,end):
    """逐分块读取并产出 ``[start, end]`` 闭区间对应的字节片段。"""
    for part in m['parts'][start//CHUNK_LIMIT:end//CHUNK_LIMIT+1]:
        offset=part['offset']
        key=artifact_chunk_key(str(artifact.job_id),m['exec_handle_id'],m['transfer_id'],m['index'],offset,part['sha256'])
        raw=storage.read_immutable(key,expected_sha256=part['sha256'],expected_size=part['size'])
        if type(raw) is not bytes or len(raw)!=part['size'] or hash_bytes(raw)!=part['sha256']:
            raise Conflict('产物分块校验失败')
        yield raw[max(0,start-offset):min(len(raw),end-offset+1)]


def response(storage, artifact, request):
    """构造受保护产物的 HTTP 下载响应。

    先校验产物清单身份再设置响应头；支持 If-Range/Range 断点续传，
    非法范围返回 416，并附带防嗅探、防缓存等安全响应头。

    Args:
        storage: 不可变对象存储客户端。
        artifact: 产物记录。
        request: 传入的 HTTP 请求。

    Returns:
        带安全头的流式下载响应。
    """
    m=manifest(storage, artifact)  # 先校验身份再设置 HTTP 响应头
    etag='"'+artifact.sha256+'"'
    range_header=request.headers.get('Range')
    name=str(artifact.name or 'artifact').replace('\\','/').rsplit('/',1)[-1]
    name=''.join(c for c in name if ord(c)>=32 and ord(c)!=127)[:200] or 'artifact'
    if artifact.metadata_json.get("archive_format") == "zip" and artifact.content_type == "application/zip":
        if not name.lower().endswith(".zip"):
            name = name[:196] + ".zip"
    if range_header and (not request.headers.get('If-Range') or request.headers['If-Range']==etag):
        try:
            start,end=_range(range_header, artifact.size_bytes)
        except ValueError:
            return empty_response(status=416,headers={'Content-Range':f'bytes */{artifact.size_bytes}','Cache-Control':'private, no-store, max-age=0'})
        result=stream_response(_range_stream(storage,artifact,m,start,end),filename=name,size=end-start+1,
                               byte_range=(start,end,artifact.size_bytes))
    else:
        result=stream_response(_verified_stream(storage,artifact),filename=name,size=artifact.size_bytes)
    result['Cache-Control']='private, no-store, max-age=0'
    result['X-Content-Type-Options']='nosniff'
    result['Referrer-Policy']='no-referrer'
    result['Cross-Origin-Resource-Policy']='same-origin'
    result['Accept-Ranges']='bytes'
    result['ETag']=etag
    result['X-Accel-Buffering']='no'
    return result
