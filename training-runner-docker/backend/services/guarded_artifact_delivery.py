"""Controlled Docker output collection: exact signed manifest/chunks and Core receipts."""
from __future__ import annotations
import base64
import hashlib
import re
import time
from collections.abc import Mapping
from uuid import UUID

MAX_CHUNK=524288
MAX_FILES=128
MAX_FILE=1024**3
PROTOCOL="guarded_chunk_v1"
EXPANSION="guarded_artifact_expansion_v1"
EXPANSION_UPGRADE_REQUIRED="节点版本不支持目录压缩或多文件匹配产物，请升级节点后重试"
EXPANSION_PLATFORM_UNSUPPORTED="当前节点平台不支持目录压缩或多文件匹配产物"
_EXPANSION_DETAILS = frozenset({"输出目录扫描超过4096项","匹配文件数量超过上限","目录递归深度超过16层",
    "任务匹配产物总数超过128","多文件规则总大小超过4 GiB","匹配路径超过500字节","目录原始内容超过1 GiB",
    "压缩归档超过1 GiB或剩余空间上限","任务私有归档空间超过1 GiB","声明目录产物不可安全读取或超过限制",
    "节点私有归档空间已达4 GiB","节点归档计划数量超过上限",
    "产物不是稳定的工作负载普通文件","文件超过声明大小上限","未找到声明产物"})
_HEX64=re.compile(r"[a-f0-9]{64}\Z")
_HEX32=re.compile(r"[a-f0-9]{32}\Z")

def _uuid(value):
    if type(value) is not str or str(UUID(value))!=value:
        raise ValueError("invalid artifact identity")
    return value

def _invoke(dispatch,execution,action,payload):
    # HostOps recognizes these exact owner actions and decrypts collect_chunk
    # synchronously with no generic Redis response cache/debug/raw worker IPC.
    full_action=f"plugin:training-runner-docker:{action}"
    result=dispatch(dict(execution.get("actor_context") or {}),execution["node_uuid"],full_action,payload)
    if (not isinstance(result,Mapping) or result.get("status")!="completed"
            or result.get("action")!=full_action or result.get("request_id")!=payload["request_id"]):
        raise RuntimeError("signed Docker artifact operation failed")
    rpc=result.get("result")
    if (not isinstance(rpc,Mapping) or rpc.get("ok") is not True
            or rpc.get("plugin_id")!="training-runner-docker" or rpc.get("action")!=full_action
            or rpc.get("request_id")!=payload["request_id"] or type(rpc.get("result")) is not dict):
        raise RuntimeError("invalid signed Docker artifact operation response")
    return rpc["result"]

def _node(plugin,execution,action,payload):
    return _invoke(plugin.host_dispatch_node_action,execution,action,payload)

def probe_expansion(plugin,actor,node_uuid,request_id):
    try:
        reply=_node(plugin,{"actor_context":actor,"node_uuid":node_uuid},"collect_manifest",
                    {"request_id":request_id,"expansion_probe":EXPANSION})
    except Exception:
        raise ValueError(EXPANSION_UPGRADE_REQUIRED) from None
    if reply=={"expansion":EXPANSION,"supported":False,"reason":"platform_unsupported"}:
        raise ValueError(EXPANSION_PLATFORM_UNSUPPORTED)
    if reply!={"expansion":EXPANSION,"supported":True}:
        raise ValueError(EXPANSION_UPGRADE_REQUIRED)

def _common(execution,action,transfer="",index="-",offset="-"):
    handle=execution["handle_id"]
    if type(handle) is not str or re.fullmatch(r"dispatch-[0-9a-f]{64}",handle) is None:
        raise ValueError("formal Docker artifact capture requires reliable V3 execution")
    token=hashlib.sha256(f"{action}\0{transfer}\0{index}\0{offset}".encode()).hexdigest()[:24]
    container=execution["container_id"]
    if type(container) is not str or not _HEX64.fullmatch(container):
        raise ValueError("full Docker artifact container identity unavailable")
    return {"request_id":handle+"-artifact-"+token,"job_id":_uuid(execution["job_id"]),
            "handle_id":handle,"project_id":_uuid(execution["project_id"]),"container_id":container}

def _plan(plan):
    if not isinstance(plan,Mapping) or plan.get("protocol")!=PROTOCOL:
        raise RuntimeError("guarded artifact transfer protocol unavailable; no legacy upload fallback")
    transfer,attempt=plan.get("transfer_id"),_uuid(plan.get("attempt_id"))
    chunk=plan.get("max_chunk_bytes")
    if type(transfer) is not str or not _HEX32.fullmatch(transfer) or type(chunk) is not int or not 1<=chunk<=MAX_CHUNK:
        raise ValueError("invalid Core artifact transfer limits")
    files=plan.get("files")
    if type(files) is not list or not 0<=len(files)<=MAX_FILES:
        raise ValueError("invalid Core artifact output manifest")
    result=[]
    for index,item in enumerate(files):
        fields={"index","path","max_size_bytes","next_offset"}
        if (type(item) is not dict or set(item) not in (fields,fields|{"mode","pattern","pattern_kind"})
                or type(item["index"]) is not int or item["index"]!=index
                or type(item["path"]) is not str or not item["path"] or item["path"]=="outputs/"
                or type(item["max_size_bytes"]) is not int or not 1<=item["max_size_bytes"]<=MAX_FILE
                or type(item["next_offset"]) is not int or not 0<=item["next_offset"]<=item["max_size_bytes"]):
            raise ValueError("invalid Core artifact output")
        if "mode" in item and (plan.get("expansion")!=EXPANSION or item["mode"] not in ("files","directory")
                              or type(item["pattern"]) is not str or type(item["pattern_kind"]) is not str):
            raise ValueError("invalid Core artifact expansion rule")
        result.append({**item,"path":item["path"] if "mode" in item else item["path"].removeprefix("outputs/")})
    return transfer,attempt,chunk,result

def _scope(response,execution,transfer,attempt):
    if (response.get("job_id")!=execution["job_id"] or response.get("handle_id")!=execution["handle_id"]
            or response.get("transfer_id")!=transfer or response.get("artifact_attempt_id")!=attempt
            or response.get("protocol")!=PROTOCOL):
        raise PermissionError("signed Docker artifact scope mismatch")

def _body(response,length):
    body=response.get("body_b64")
    if type(body) is not str or len(body)>4*((length+2)//3):
        raise ValueError("invalid artifact chunk encoding")
    raw=base64.b64decode(body,validate=True)
    digest=response.get("chunk_sha256")
    if (len(raw)!=length or base64.b64encode(raw).decode("ascii")!=body
            or type(digest) is not str or hashlib.sha256(raw).hexdigest()!=digest):
        raise ValueError("Docker artifact chunk content digest mismatch")
    return body,digest

def _commit_one_chunk(plugin,execution,binding,transfer,attempt,index,offset,length):
    """Raw data never enters the caller frame or an escaping exception.

    Generic crash collection inspects normal string locals. Catch within this
    narrow raw boundary and return only a boolean (never an exception/cause).
    """
    response=None;body=None;stored=None
    try:
        common=_common(execution,"chunk",transfer,index,offset)
        response=_node(plugin,execution,"collect_chunk",{**common,"artifact_attempt_id":attempt,"transfer_id":transfer,
            "index":index,"offset":offset,"length":length})
        _scope(response,execution,transfer,attempt)
        if (type(response.get("index")) is not int or response["index"]!=index
                or type(response.get("offset")) is not int or response["offset"]!=offset
                or type(response.get("size_bytes")) is not int or response["size_bytes"]!=length):
            return False
        body,sha=_body(response,length)
        stored=plugin.call_plugin_api("training-core","training.artifacts.push_chunk",**binding,
            transfer_id=transfer,index=index,offset=offset,chunk_sha256=sha,body_b64=body)
        return (isinstance(stored,Mapping) and stored.get("accepted") is True
                and type(stored.get("next_offset")) is int and stored["next_offset"]==offset+length
                and stored.get("chunk_sha256")==sha)
    except BaseException:
        # Even unexpected cancellation/error objects may carry raw content in
        # args/tracebacks. No object from this boundary is rethrown or logged.
        return False
    finally:
        if isinstance(response,dict):
            response.pop("body_b64",None)
        response=None;body=None;stored=None


def _finish_metadata(plugin,binding,transfer,receipts):
    # Only verified metadata crosses this boundary. Never carry an arbitrary
    # host failure exception into the public crash collector.
    try:
        result=plugin.call_plugin_api("training-core","training.artifacts.finish",**binding,
                                      transfer_id=transfer,receipts=receipts)
        if not isinstance(result,Mapping) or type(result.get("failed_required")) is not list:
            return None
        return dict(result)
    except BaseException:
        return None


def _accept_expansion(plugin,binding,transfer,rows,sent,declared):
    if type(rows) is not list or not len(sent)<=len(rows)<=MAX_FILES:
        raise ValueError("invalid expanded artifact manifest count")
    safe=[]
    for index,row in enumerate(rows):
        fields={"index","rule_index","path","status"}
        if (type(row) is not dict or not fields<=set(row) or type(row["index"]) is not int or row["index"]!=index
                or type(row["rule_index"]) is not int or not 0<=row["rule_index"]<len(sent)
                or type(row["path"]) is not str or not 1<=len(row["path"])<=500
                or row["status"] not in ("ready","failed","missing")):
            raise ValueError("invalid expanded artifact manifest row")
        rule=sent[row["rule_index"]]
        item={k:row[k] for k in fields}
        if "mode" not in rule:
            if item["path"]!=rule["path"]:
                raise ValueError("legacy artifact path changed")
            item["path"]=declared[row["rule_index"]]["path"]
        if row["status"]=="ready":
            ready_fields=fields|{"size_bytes","sha256"}|({"member_count"} if rule.get("mode")=="directory" else set())
            if (set(row)!=ready_fields or type(row["size_bytes"]) is not int
                    or not 0<=row["size_bytes"]<=rule["max_size_bytes"] or type(row["sha256"]) is not str
                    or not _HEX64.fullmatch(row["sha256"])):
                raise ValueError("invalid expanded artifact size or hash")
            item.update(size_bytes=row["size_bytes"],sha256=row["sha256"])
            if rule.get("mode")=="directory":
                if type(row["member_count"]) is not int or not 1<=row["member_count"]<=1024:
                    raise ValueError("invalid directory artifact member count")
                item["member_count"]=row["member_count"]
        elif set(row)-fields-{"detail"}:
            raise ValueError("invalid expanded artifact failure")
        elif type(row.get("detail")) is str and row["detail"] in _EXPANSION_DETAILS:
            item["detail"]=row["detail"]
        safe.append(item)
    reply=plugin.call_plugin_api("training-core","training.artifacts.accept_manifest",**binding,
                                 transfer_id=transfer,files=safe)
    offsets=reply.get("offsets") if type(reply) is dict else None
    if (type(reply) is not dict or reply.get("accepted") is not True or reply.get("expansion")!=EXPANSION
            or type(offsets) is not list or len(offsets)!=len(rows)):
        raise ValueError("expanded artifact manifest was not frozen")
    for index,offset in enumerate(offsets):
        if (type(offset) is not dict or set(offset)!={"index","next_offset"} or type(offset["index"]) is not int
                or offset["index"]!=index or type(offset["next_offset"]) is not int
                or not 0<=offset["next_offset"]<=safe[index].get("size_bytes",0)):
            raise ValueError("invalid expanded artifact offset")
    return safe,[{**sent[row["rule_index"]],"index":i,"next_offset":offsets[i]["next_offset"]}
                 for i,row in enumerate(safe)]


def collect_batch(plugin,execution,plan,*,clock=time.monotonic,limit_seconds=18,max_chunks=64):
    """One bounded worker batch. Core committed offsets are authoritative."""
    transfer,attempt,chunk_limit,files=_plan(plan)
    expanded=plan.get("expansion")==EXPANSION
    frozen=plan.get("finalizing_receipts")
    if frozen is not None:
        if type(frozen) is not list or not (len(files)<=len(frozen)<=MAX_FILES if expanded else len(frozen)==len(files)):
            raise ValueError("invalid frozen artifact receipts")
        binding={"job_id":execution["job_id"],"exec_handle_id":execution["handle_id"],"node_uuid":execution["node_uuid"]}
        finish=_finish_metadata(plugin,binding,transfer,frozen)
        if finish is None:
            raise RuntimeError("Core artifact final receipt invalid")
        return {"pending":False,"finish":finish,"progress":False}
    common=_common(execution,"manifest",transfer)
    manifest=_node(plugin,execution,"collect_manifest",{**common,"artifact_attempt_id":attempt,"transfer_id":transfer,
        "files":[{k:v for k,v in item.items() if k!="next_offset"} for item in files]})
    _scope(manifest,execution,transfer,attempt)
    rows=manifest.get("files")
    binding={"job_id":execution["job_id"],"exec_handle_id":execution["handle_id"],"node_uuid":execution["node_uuid"]}
    if expanded:
        if manifest.get("expansion")!=EXPANSION:
            raise ValueError("node did not return expanded artifact manifest")
        rows,files=_accept_expansion(plugin,binding,transfer,rows,files,plan["files"])
    elif type(rows) is not list or len(rows)!=len(files) or "expansion" in manifest:
        raise ValueError("signed artifact manifest file count mismatch")
    deadline=clock()+limit_seconds;count=0;receipts=[]
    for item,row in zip(files,rows,strict=True):
        index=item["index"]
        if not isinstance(row,Mapping) or type(row.get("index")) is not int or row["index"]!=index:
            raise ValueError("signed artifact manifest index mismatch")
        status=row.get("status")
        if status in ("missing","failed"):
            # Keep details bounded and generic; no source host path or secret.
            receipts.append({"index":index,"status":status,"detail":"未找到声明产物" if status=="missing" else "声明产物不可安全读取"})
            continue
        size,digest=row.get("size_bytes"),row.get("sha256")
        offset=item["next_offset"]
        if (status!="ready" or type(size) is not int or not 0<=offset<=size<=item["max_size_bytes"]
                or type(digest) is not str or not _HEX64.fullmatch(digest)):
            raise ValueError("invalid signed artifact manifest size or SHA256")
        while offset<size:
            if count>=max_chunks or count and clock()>=deadline:
                return {"pending":True,"progress":count>0}
            length=min(chunk_limit,size-offset)
            if not _commit_one_chunk(plugin,execution,binding,transfer,attempt,index,offset,length):
                # Fixed error is raised outside the raw boundary.
                raise RuntimeError("受控 Docker 产物块未确认") from None
            offset+=length;count+=1
        receipts.append({"index":index,"status":"ready","size_bytes":size,"sha256":digest})
    finish=_finish_metadata(plugin,binding,transfer,receipts)
    if finish is None:
        raise RuntimeError("Core artifact final receipt invalid")
    return {"pending":False,"finish":finish,"progress":count>0}

def release_metadata(dispatch,execution):
    if not callable(dispatch):raise RuntimeError("signed Docker artifact release port unavailable")
    generation=execution.get("attempt_generation",1)
    if type(generation) is not int or not 1<=generation<=2**53-1:
        raise RuntimeError("Docker input release generation invalid")
    result=_invoke(dispatch,execution,"collect_release",{**_common(execution,"release"),"attempt_generation":generation})
    if (result.get("released") is not True or result.get("job_id")!=execution["job_id"]
            or result.get("handle_id")!=execution["handle_id"]):
        raise RuntimeError("Docker artifact plan metadata release unconfirmed")
    return result
