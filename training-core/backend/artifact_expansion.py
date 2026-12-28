"""校验并冻结运行器清单展开后的确切输出路径。"""
from __future__ import annotations

import re

from .artifact_delivery import _path
from .artifact_filter import compile_path_filter
from .exceptions import ValidationError

EXPANSION_PROTOCOL = "guarded_artifact_expansion_v1"
MAX_FILES = 128
MAX_FILE_BYTES = 1024**3
MAX_MATCH_BYTES = 4 * MAX_FILE_BYTES
_DIGEST = re.compile(r"[a-f0-9]{64}\Z")
SAFE_EXPANSION_DETAILS = frozenset({"输出目录扫描超过4096项","匹配文件数量超过上限","目录递归深度超过16层",
    "任务匹配产物总数超过128","多文件规则总大小超过4 GiB","匹配路径超过500字节","目录原始内容超过1 GiB",
    "压缩归档超过1 GiB或剩余空间上限","任务私有归档空间超过1 GiB","声明目录产物不可安全读取或超过限制",
    "节点私有归档空间已达4 GiB","节点归档计划数量超过上限",
    "产物不是稳定的工作负载普通文件","文件超过声明大小上限","未找到声明产物"})


def expanded_outputs(outputs) -> bool:
    """判断输出声明中是否存在需要展开的目录或多文件产物。"""
    return any(output.mode != "file" for output in outputs)


def validate_expansion(outputs, rows: object) -> list[dict]:
    """校验展开清单：每条传输索引恰好对应一条声明规则和一个不可变路径。

    Args:
        outputs: 已解析的产物输出声明序列。
        rows: 运行器上报的展开清单。

    Returns:
        归一后的清单条目列表。

    Raises:
        ValidationError: 数量、索引、大小、摘要、路径或匹配规则不合法。
    """
    if type(rows) is not list or not len(outputs) <= len(rows) <= MAX_FILES:
        raise ValidationError("产物展开清单数量非法")
    result = []
    grouped = [[] for _ in outputs]
    previous = -1
    for index, row in enumerate(rows):
        required = {"index", "rule_index", "path", "status"}
        if (type(row) is not dict or not required <= set(row)
                or type(row["index"]) is not int or row["index"] != index
                or type(row["rule_index"]) is not int or not previous <= row["rule_index"] < len(outputs)
                or row["rule_index"] < 0 or type(row["status"]) is not str):
            raise ValidationError("产物展开清单索引非法")
        previous = row["rule_index"]
        output = outputs[previous]
        path, status = row["path"], row["status"]
        item = {key: row[key] for key in required}
        if status == "ready":
            ready_fields = required | {"size_bytes", "sha256"} | ({"member_count"} if output.mode == "directory" else set())
            if (set(row) != ready_fields or type(row["size_bytes"]) is not int
                    or not 0 <= row["size_bytes"] <= MAX_FILE_BYTES
                    or type(row["sha256"]) is not str or not _DIGEST.fullmatch(row["sha256"])):
                raise ValidationError("产物展开清单大小或摘要非法")
            item.update(size_bytes=row["size_bytes"], sha256=row["sha256"])
            if output.mode == "directory":
                if type(row["member_count"]) is not int or not 1<=row["member_count"]<=1024:
                    raise ValidationError("目录产物归档文件数量非法")
                item["member_count"]=row["member_count"]
        elif status in {"missing", "failed"}:
            if set(row) - (required | {"detail"}) or ("detail" in row and
                    (type(row["detail"]) is not str or len(row["detail"]) > 500)):
                raise ValidationError("产物展开失败清单非法")
            # 只透传白名单内的失败原因，避免回传节点内部细节
            if row.get("detail") in SAFE_EXPANSION_DETAILS:
                item["detail"]=row["detail"]
        else:
            raise ValidationError("产物展开状态非法")
        if output.mode != "files":
            if path != output.path:
                raise ValidationError("产物展开超出声明路径")
        elif status in {"missing", "failed"} and path == output.path:
            pass  # 匹配目录为空或不安全时，用声明路径本身作为唯一哨兵条目
        else:
            canonical = _path(path, "expanded.path")
            prefix = "" if output.path == "." else output.path + "/"
            if not canonical.startswith(prefix) or canonical == output.path:
                raise ValidationError("多文件产物超出声明目录")
            relative = canonical[len(prefix):]
            pattern = compile_path_filter(output.pattern_kind, output.pattern)
            if not pattern or not pattern.fullmatch(relative):
                raise ValidationError("产物展开路径不匹配声明规则")
        grouped[previous].append(item)
        result.append(item)
    for output, items in zip(outputs, grouped, strict=True):
        if not items or (output.mode != "files" and len(items) != 1):
            raise ValidationError("产物展开声明缺失或重复")
        if output.mode == "files":
            if any(row["path"] == output.path for row in items):
                if len(items) != 1 or items[0]["status"] == "ready":
                    raise ValidationError("多文件产物空清单无效")
            else:
                paths = [row["path"] for row in items]
                if len(paths) > 64 or paths != sorted(set(paths)) or sum(row.get("size_bytes",0) for row in items)>MAX_MATCH_BYTES:
                    raise ValidationError("多文件产物路径重复或无序")
    return result
