"""有界分块的不可变可靠归档：构建写入计划与逐块校验重建。"""
from __future__ import annotations
import hashlib
import json
from ..exceptions import Conflict, IDORError
from ..reliable_log_keys import (
    ARCHIVE_PART_LIMIT, ARCHIVE_TOTAL_LIMIT, archive_manifest_key, archive_part_key,
    parse_archive_key,
)
from ..repositories.reliable_output_retention import validate_archive_intent


def _hash(data):
    """计算字节的 SHA-256 十六进制摘要。"""
    return hashlib.sha256(data).hexdigest()
def _wire(value):
    """序列化为规范 JSON 字节（ASCII、键排序、紧凑分隔符）。"""
    return json.dumps(value,ensure_ascii=True,sort_keys=True,separators=(',',':'),allow_nan=False).encode('ascii')


def build_archive_plan(*,job,project,experiment,claim_id,claim_version,data):
    """构建可靠归档的分块写入计划与清单。

    把整包数据切分为有界分块，计算各块与整包的 SHA-256，生成清单与
    全部待写对象；返回清单键、意图与写入元组供上层落库。

    Args:
        job: 任务 ID。
        project: 项目 ID。
        experiment: 实验 ID。
        claim_id: 认领 ID。
        claim_version: 认领版本号。
        data: 整包数据字节。

    Returns:
        ``(manifest_key, intent, writes)`` 三元组。

    Raises:
        Conflict: 数据超过有界保护存储上限。
    """
    if type(data) is not bytes or not 1<=len(data)<=ARCHIVE_TOTAL_LIMIT:
        raise Conflict('可靠归档压缩包超过有界保护存储上限')
    digest=_hash(data); parts=[]; writes=[]
    for index,start in enumerate(range(0,len(data),ARCHIVE_PART_LIMIT)):
        piece=data[start:start+ARCHIVE_PART_LIMIT]; d=_hash(piece)
        item={'key':archive_part_key(job,experiment,digest,claim_version,index,d),'digest':d,'size':len(piece)}
        parts.append(item); writes.append((item,piece))
    manifest={'version':1,'job_id':job,'project_id':project,'experiment_id':experiment,'claim_id':claim_id,
              'claim_version':claim_version,'bundle_sha256':digest,'bundle_size':len(data),'parts':parts}
    manifest_bytes=_wire(manifest); md=_hash(manifest_bytes)
    record={'key':archive_manifest_key(job,experiment,digest,claim_version,md,len(manifest_bytes)),
            'digest':md,'size':len(manifest_bytes)}
    intent={'job_id':job,'project_id':project,'experiment_id':experiment,'claim_id':claim_id,'claim_version':claim_version,
            'bundle_sha256':digest,'bundle_size':len(data),'objects':[*parts,record]}
    validate_archive_intent(intent,job=job,project=project,experiment=experiment)
    return record['key'],intent,tuple(writes+[(record,manifest_bytes)])


def restore_archive_bundle(*,key,job,project,experiment,digest,size,read):
    """按键读取并逐块校验，重建完整归档包。

    先读取并校验清单对象，再逐块读取校验各分块，最后核对总长度与
    整包摘要，任何一步不符即抛错。

    Args:
        key: 清单对象键。
        job: 任务 ID。
        project: 项目 ID。
        experiment: 实验 ID。
        digest: 整包 SHA-256。
        size: 整包字节数。
        read: 读取回调 ``read(key, digest, size) -> bytes``。

    Returns:
        完整归档包字节。

    Raises:
        IDORError: 读取身份与键不匹配。
        Conflict: 清单或分块校验失败。
    """
    j,e,b,claim_version,kind,_index,md,msize=parse_archive_key(key)
    if (j,e,b,kind)!=(job,experiment,digest,'manifest') or type(size) is not int or not 1<=size<=ARCHIVE_TOTAL_LIMIT:
        raise IDORError('保护归档读取身份不匹配')
    raw=read(key,md,msize)
    if type(raw) is not bytes or len(raw)!=msize or _hash(raw)!=md:
        raise Conflict('保护归档清单校验失败')
    try:
        manifest=json.loads(raw)
        if (type(manifest) is not dict or set(manifest)!={'version','job_id','project_id','experiment_id','claim_id',
                'claim_version','bundle_sha256','bundle_size','parts'} or manifest['version']!=1 or _wire(manifest)!=raw
                or manifest['claim_version']!=claim_version or manifest['bundle_sha256']!=digest or manifest['bundle_size']!=size
                or type(manifest['parts']) is not list):
            raise ValueError()
    except (ValueError,TypeError) as exc:
        raise Conflict('保护归档清单非法') from exc
    intent={'job_id':manifest['job_id'],'project_id':manifest['project_id'],'experiment_id':manifest['experiment_id'],
            'claim_id':manifest['claim_id'],'claim_version':claim_version,'bundle_sha256':digest,'bundle_size':size,
            'objects':[*manifest['parts'],{'key':key,'digest':md,'size':msize}]}
    _,parts=validate_archive_intent(intent,job=job,project=project,experiment=experiment)
    result=bytearray()
    for item in parts:
        data=read(item['key'],item['digest'],item['size'])
        if type(data) is not bytes or len(data)!=item['size'] or _hash(data)!=item['digest']:
            raise Conflict('保护归档分块校验失败')
        result.extend(data)
    if len(result)!=size or _hash(result)!=digest:
        raise Conflict('保护归档压缩包校验失败')
    return bytes(result)
