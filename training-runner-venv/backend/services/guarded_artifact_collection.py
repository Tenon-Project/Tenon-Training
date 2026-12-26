"""Venv runner adapter for attempt-bound immutable artifact chunks."""
from __future__ import annotations

import base64
import hashlib
import re
import time
import uuid
from collections.abc import Mapping
from collections import Counter

from src.plugin_sdk.runtime import CancelledError

from .venv_spec import _safe_working_dir
from .lifecycle import NODE_VENV_COLLECT_MANIFEST as _MANIFEST, NODE_VENV_COLLECT_CHUNK as _CHUNK

_OWNER = "training-runner-venv"
_MAX_CHUNK = 524288
_MAX_BATCH = 128
_MAX_SECONDS = 90.0
EXPANSION = "guarded_artifact_expansion_v1"
EXPANSION_UPGRADE_REQUIRED="节点版本不支持目录压缩或多文件匹配产物，请升级节点后重试"
EXPANSION_PLATFORM_UNSUPPORTED="当前节点平台不支持目录压缩或多文件匹配产物"
_EXPANSION_DETAILS = frozenset({"输出目录扫描超过4096项","匹配文件数量超过上限","目录递归深度超过16层",
    "任务匹配产物总数超过128","多文件规则总大小超过4 GiB","匹配路径超过500字节","目录原始内容超过1 GiB",
    "压缩归档超过1 GiB或剩余空间上限","任务私有归档空间超过1 GiB","声明目录产物不可安全读取或超过限制",
    "节点私有归档空间已达4 GiB","节点归档计划数量超过上限",
    "产物不是稳定的工作负载普通文件","文件超过声明大小上限","未找到声明产物"})



class GuardedArtifactCollectionError(RuntimeError):
    """Fixed diagnostic class; source bytes and exception details are never retained."""


class GuardedManifestUnavailable(GuardedArtifactCollectionError):
    pass


class GuardedNodeChunkUnavailable(GuardedArtifactCollectionError):
    pass


class GuardedChunkAuthenticationFailed(GuardedArtifactCollectionError):
    pass


class GuardedNodeReceiptInvalid(GuardedArtifactCollectionError):
    pass


class GuardedChunkIntegrityFailed(GuardedArtifactCollectionError):
    pass


class GuardedCoreChunkRejected(GuardedArtifactCollectionError):
    pass


class GuardedCoreReceiptInvalid(GuardedArtifactCollectionError):
    pass


class GuardedArtifactFinishRejected(GuardedArtifactCollectionError):
    pass


class GuardedNodeWorkloadNotStopped(GuardedArtifactCollectionError):
    pass


class GuardedNodeWorkloadClosed(GuardedArtifactCollectionError):
    pass


class GuardedNodeOutputRootMismatch(GuardedArtifactCollectionError):
    pass


class GuardedNodePlanChanged(GuardedArtifactCollectionError):
    pass


class GuardedNodeRangeRejected(GuardedArtifactCollectionError):
    pass


class GuardedNodeSourceChanged(GuardedArtifactCollectionError):
    pass


class GuardedNodeSourceUnavailable(GuardedArtifactCollectionError):
    pass


class GuardedNodeOwnerBusy(GuardedArtifactCollectionError):
    pass


class GuardedNodeOwnerRetired(GuardedArtifactCollectionError):
    pass


_NODE_FAILURE_TYPES = {
    "workload_not_stopped": GuardedNodeWorkloadNotStopped,
    "workload_closed": GuardedNodeWorkloadClosed,
    "output_root_mismatch": GuardedNodeOutputRootMismatch,
    "plan_changed": GuardedNodePlanChanged,
    "range_rejected": GuardedNodeRangeRejected,
    "source_changed": GuardedNodeSourceChanged,
    "source_unavailable": GuardedNodeSourceUnavailable,
    "owner_busy": GuardedNodeOwnerBusy,
    "owner_retired": GuardedNodeOwnerRetired,
}


def _node_result(deps, execution, action, payload):
    # Host error strings are untrusted. Recognize only the exact fixed
    # authentication error emitted by HostOpsPortAdapter; do not propagate them.
    missing = GuardedManifestUnavailable if action == _MANIFEST else GuardedNodeChunkUnavailable
    reply = deps.dispatch_node_action(execution["actor_context"], execution["node_uuid"], action, payload)
    if not isinstance(reply, Mapping) or reply.get("request_id") != payload["request_id"]:
        raise GuardedNodeReceiptInvalid("受控产物节点动作回执无效")
    if reply.get("status") != "completed":
        outer = reply.get("result")
        if (action == _CHUNK and type(outer) is dict
                and outer.get("error") == "guarded artifact response authentication failed"):
            raise GuardedChunkAuthenticationFailed("受控产物块认证失败")
        if (type(outer) is dict and type(outer.get("error")) is str and outer["error"] in
                {"guarded artifact manifest unavailable", "guarded artifact chunk unavailable"}):
            code = outer.get("error_code")
            if type(code) is str and code in _NODE_FAILURE_TYPES:
                raise _NODE_FAILURE_TYPES[code]("受控产物节点动作未完成")
        raise missing("受控产物节点动作未完成")
    outer = reply.get("result")
    if (not isinstance(outer, Mapping) or outer.get("ok") is not True
            or outer.get("plugin_id") != _OWNER or outer.get("action") != action
            or outer.get("request_id") != payload["request_id"] or not isinstance(outer.get("result"), dict)):
        raise GuardedNodeReceiptInvalid("受控产物节点动作回执无效")
    return outer["result"]


def _matches(result, identity):
    return isinstance(result, Mapping) and result.get("protocol") == "guarded_chunk_v1" and all(result.get(k) == v for k, v in identity.items())


def _hex(value):
    return type(value) is str and bool(re.fullmatch(r"[a-f0-9]{64}", value))


def _try_push_one(plugin, deps, execution, identity, binding, index, offset, length):
    """Raw scope never raises or returns raw content, even on malformed receipt."""
    chunk = raw = receipt = None
    stage = "node_unavailable"
    try:
        request = {**identity, "request_id": uuid.uuid4().hex, "index": index, "offset": offset, "length": length}
        chunk = _node_result(deps, execution, _CHUNK, request)
        stage = "receipt_invalid"
        if (type(chunk) is not dict or not _matches(chunk, identity) or chunk.get("index") != index or chunk.get("offset") != offset
                or type(chunk.get("size_bytes")) is not int or chunk["size_bytes"] != length
                or not _hex(chunk.get("chunk_sha256")) or type(chunk.get("body_b64")) is not str
                or len(chunk["body_b64"]) > 4*((_MAX_CHUNK+2)//3)):
            return "receipt_invalid"
        stage = "integrity_failed"
        raw = base64.b64decode(chunk["body_b64"], validate=True)
        if len(raw) != length or hashlib.sha256(raw).hexdigest() != chunk["chunk_sha256"] or base64.b64encode(raw).decode("ascii") != chunk["body_b64"]:
            return "integrity_failed"
        stage = "core_rejected"
        receipt = plugin.call_plugin_api("training-core", "training.artifacts.push_chunk", **binding,
            transfer_id=identity["transfer_id"], index=index, offset=offset,
            chunk_sha256=chunk["chunk_sha256"], body_b64=chunk["body_b64"])
        if (type(receipt) is not dict or receipt.get("accepted") is not True
                or type(receipt.get("next_offset")) is not int or receipt["next_offset"] != offset + length
                or receipt.get("chunk_sha256") != chunk["chunk_sha256"]):
            return "core_receipt_invalid"
        return "accepted"
    except CancelledError:
        return "cancelled"
    except KeyboardInterrupt:
        return "interrupt"
    except SystemExit:
        return "exit"
    except GuardedChunkAuthenticationFailed:
        return "authentication_failed"
    except GuardedNodeReceiptInvalid:
        return "receipt_invalid"
    except GuardedArtifactCollectionError as exc:
        for code, failure_type in _NODE_FAILURE_TYPES.items():
            if type(exc) is failure_type:
                return code
        return stage
    except BaseException:
        # The stage is a fixed constant, never the original exception, its
        # traceback, an arbitrary error message, a path or any source bytes.
        return stage
    finally:
        if type(chunk) is dict:
            chunk.pop("body_b64", None)
        raw = receipt = chunk = None


def _push_one(plugin, deps, execution, identity, binding, index, offset, length):
    outcome = _try_push_one(plugin,deps,execution,identity,binding,index,offset,length)
    if outcome=="accepted":return
    if outcome=="cancelled":raise CancelledError()
    if outcome=="interrupt":raise KeyboardInterrupt()
    if outcome=="exit":raise SystemExit()
    failure = {
        "node_unavailable": GuardedNodeChunkUnavailable,
        "authentication_failed": GuardedChunkAuthenticationFailed,
        "receipt_invalid": GuardedNodeReceiptInvalid,
        "integrity_failed": GuardedChunkIntegrityFailed,
        "core_rejected": GuardedCoreChunkRejected,
        "core_receipt_invalid": GuardedCoreReceiptInvalid,
        **_NODE_FAILURE_TYPES,
    }.get(outcome,GuardedArtifactCollectionError)
    # The raw frame and original exception are gone before constructing this error.
    raise failure("受控产物块未确认")


def _try_finish_metadata(plugin,binding,transfer,receipts,files):
    result=None
    try:
        result = plugin.call_plugin_api("training-core", "training.artifacts.finish", **binding, transfer_id=transfer, receipts=receipts)
        if (type(result) is not dict or result.get("finished",True) is not True
                or type(result.get("failed_required")) is not list or len(result["failed_required"])>128):
            return None
        failed=result["failed_required"]
        if not failed:return {"finished":True,"failed_required":[]}
        paths=result.get("failed_paths")
        declared=Counter(item["path"] for item in files if type(item) is dict and type(item.get("path")) is str)
        if (type(paths) is not list or len(paths)!=len(failed) or not declared
                or any(type(path) is not str or path not in declared for path in paths)
                or any(count>declared[path] for path,count in Counter(paths).items())):
            return None
        # User-facing failure detail comes from declared output paths, never
        # arbitrary API result values or exception-message text.
        return {"finished":True,"failed_required":list(paths),"failed_paths":list(paths)}
    except BaseException:
        return None
    finally:
        result=None


def finish_guarded_metadata(plugin,binding,transfer,receipts,files):
    result=_try_finish_metadata(plugin,binding,transfer,receipts,files)
    if result is None:raise GuardedArtifactFinishRejected("受控产物最终回执无效")
    return result


def probe_expansion(plugin, deps, actor, node_uuid, request_id):
    execution = {"actor_context":actor,"node_uuid":node_uuid}
    try:
        reply = _node_result(deps,execution,_MANIFEST,{"request_id":request_id,"expansion_probe":EXPANSION})
    except Exception:
        raise ValueError(EXPANSION_UPGRADE_REQUIRED) from None
    if reply=={"expansion":EXPANSION,"supported":False,"reason":"platform_unsupported"}:
        raise ValueError(EXPANSION_PLATFORM_UNSUPPORTED)
    if reply!={"expansion":EXPANSION,"supported":True}:
        raise ValueError(EXPANSION_UPGRADE_REQUIRED)


def _accept_expansion(plugin, binding, transfer, rows, sent, declared):
    if type(rows) is not list or not len(sent) <= len(rows) <= 128:
        raise RuntimeError("受控产物展开清单数量无效")
    safe = []
    for index,row in enumerate(rows):
        required = {"index","rule_index","path","status"}
        if (type(row) is not dict or not required <= set(row) or type(row["index"]) is not int or row["index"]!=index
                or type(row["rule_index"]) is not int or not 0<=row["rule_index"]<len(sent)
                or type(row["path"]) is not str or not 1<=len(row["path"])<=500
                or row["status"] not in {"ready","missing","failed"}):
            raise RuntimeError("受控产物展开清单索引无效")
        rule = sent[row["rule_index"]]
        item = {k:row[k] for k in required}
        if "mode" not in rule:
            if item["path"] != rule["path"]:
                raise RuntimeError("受控旧产物路径变更")
            item["path"] = declared[row["rule_index"]]["path"]
        if row["status"] == "ready":
            ready_fields=required|{"size_bytes","sha256"}|({"member_count"} if rule.get("mode")=="directory" else set())
            if (type(row.get("size_bytes")) is not int or not 0<=row["size_bytes"]<=rule["max_size_bytes"]
                    or not _hex(row.get("sha256")) or set(row)!=ready_fields):
                raise RuntimeError("受控产物展开大小或哈希无效")
            item.update(size_bytes=row["size_bytes"],sha256=row["sha256"])
            if rule.get("mode")=="directory":
                if type(row["member_count"]) is not int or not 1<=row["member_count"]<=1024:
                    raise RuntimeError("受控目录产物文件数量无效")
                item["member_count"]=row["member_count"]
        elif set(row)-required-{"detail"}:
            raise RuntimeError("受控产物失败清单无效")
        elif type(row.get("detail")) is str and row["detail"] in _EXPANSION_DETAILS:
            item["detail"]=row["detail"]
        safe.append(item)
    result=plugin.call_plugin_api("training-core","training.artifacts.accept_manifest",**binding,
                                  transfer_id=transfer,files=safe)
    offsets=result.get("offsets") if type(result) is dict else None
    if (type(result) is not dict or result.get("accepted") is not True or result.get("expansion")!=EXPANSION
            or type(offsets) is not list or len(offsets)!=len(safe)):
        raise RuntimeError("受控产物展开清单未冻结")
    indexed = {}
    for index,offset in enumerate(offsets):
        if (type(offset) is not dict or set(offset)!={"index","next_offset"} or type(offset["index"]) is not int
                or offset["index"]!=index or type(offset["next_offset"]) is not int
                or not 0<=offset["next_offset"]<=safe[index].get("size_bytes",0)):
            raise RuntimeError("受控产物展开分块偏移无效")
        indexed[index]=offset["next_offset"]
    return safe,indexed


def collect_guarded_batch(plugin, deps, execution, binding, plan) -> dict:
    """Resume from Core durable contiguous offsets, then return manifest receipts."""
    if plan.get("protocol") != "guarded_chunk_v1" or plan.get("max_chunk_bytes") != _MAX_CHUNK:
        raise RuntimeError("禁止永久训练产物使用直接上传地址")
    transfer, artifact_attempt = plan.get("transfer_id"), plan.get("attempt_id")
    generation = execution.get("attempt_generation") or plan.get("attempt_generation")
    handle = binding["exec_handle_id"]
    if (type(transfer) is not str or not re.fullmatch(r"[a-f0-9]{32}", transfer)
            or type(artifact_attempt) is not str or str(uuid.UUID(artifact_attempt)) != artifact_attempt
            or type(generation) is not int or generation <= 0
            or type(handle) is not str or not re.fullmatch(r"dispatch-[a-f0-9]{64}", handle)):
        raise RuntimeError("受控产物缺少持久派发世代与上传身份")
    if plan.get("attempt_generation") is not None and plan["attempt_generation"] != generation:
        raise RuntimeError("受控产物派发世代不一致")
    declared = plan.get("files")
    if type(declared) is not list or not declared or len(declared) > 128:
        raise RuntimeError("受控产物计划无效")
    files=[]; offsets={}
    expanded = plan.get("expansion") == EXPANSION
    for item in declared:
        fields={"index","path","max_size_bytes","next_offset"}
        if (type(item) is not dict or set(item) not in (fields,fields|{"mode","pattern","pattern_kind"})
                or type(item["index"]) is not int or not 0 <= item["index"] < 128 or item["index"] in offsets
                or type(item["path"]) is not str or not item["path"]
                or type(item["max_size_bytes"]) is not int or not 1 <= item["max_size_bytes"] <= 1024**3
                or type(item["next_offset"]) is not int or not 0 <= item["next_offset"] <= item["max_size_bytes"]):
            raise RuntimeError("受控产物文件计划无效")
        if "mode" in item and (not expanded or item["mode"] not in ("files","directory")
                or type(item["pattern"]) is not str or type(item["pattern_kind"]) is not str):
            raise RuntimeError("受控产物展开规则无效")
        files.append({"index":item["index"],
                      "path":item["path"] if "mode" in item else item["path"].removeprefix("outputs/"),
                      "max_size_bytes":item["max_size_bytes"],
                      **({k:item[k] for k in ("mode","pattern","pattern_kind")} if "mode" in item else {})})
        offsets[item["index"]]=item["next_offset"]
    identity={"job_id":binding["job_id"], "attempt_id":handle, "attempt_generation":generation,
              "artifact_attempt_id":artifact_attempt, "transfer_id":transfer}
    directory=_safe_working_dir(binding["job_id"],plan["working_dir"])+"/outputs"
    manifest_error = None
    try:
        manifest=_node_result(deps,execution,_MANIFEST,{**identity,"request_id":uuid.uuid4().hex,
                                                   "directory":directory,"files":files})
    except CancelledError:
        raise
    except GuardedArtifactCollectionError as exc:
        manifest_error = type(exc) if type(exc) in (
            GuardedNodeReceiptInvalid, GuardedManifestUnavailable, *_NODE_FAILURE_TYPES.values()
        ) else GuardedManifestUnavailable
    except Exception:
        manifest_error = GuardedManifestUnavailable
    if manifest_error is not None:
        raise manifest_error("受控产物清单未确认")
    rows=manifest.get("files")
    if not _matches(manifest,identity) or type(rows) is not list:
        raise RuntimeError("受控产物清单回执无效")
    if expanded:
        if manifest.get("expansion") != EXPANSION:
            raise RuntimeError("节点未返回受控产物展开清单")
        rows,offsets=_accept_expansion(plugin,binding,transfer,rows,files,declared)
    elif len(rows)!=len(files) or "expansion" in manifest:
        raise RuntimeError("受控产物清单数量无效")
    receipts=[]; progressed=False; chunks=0; deadline=time.monotonic()+_MAX_SECONDS
    for expected_index,row in enumerate(rows):
        index=row.get("index") if isinstance(row,Mapping) else None
        if type(index) is not int or index!=expected_index:
            raise RuntimeError("受控产物清单索引不匹配")
        declared_file=files[row["rule_index"]] if expanded else files[index]
        if not isinstance(row,Mapping) or row.get("index")!=index or row.get("status") not in {"ready","missing","failed"}:
            raise RuntimeError("受控产物清单索引不匹配")
        if row["status"] != "ready":
            receipts.append({"index":index,"status":row["status"]})
            continue
        size,digest=row.get("size_bytes"),row.get("sha256")
        offset=offsets[index]
        if type(size) is not int or not 0 <= offset <= size <= declared_file["max_size_bytes"] or not _hex(digest):
            raise RuntimeError("受控产物大小或哈希回执无效")
        while offset<size:
            if chunks>=_MAX_BATCH or time.monotonic()>=deadline:
                return {"pending":True,"progressed":progressed}
            length=min(_MAX_CHUNK,size-offset)
            _push_one(plugin,deps,execution,identity,binding,index,offset,length)
            offset+=length; chunks+=1; progressed=True
        receipts.append({"index":index,"status":"ready","size_bytes":size,"sha256":digest})
    finish=finish_guarded_metadata(plugin,binding,transfer,receipts,declared)
    return {"pending":False,"progressed":progressed,"finish":dict(finish)}
