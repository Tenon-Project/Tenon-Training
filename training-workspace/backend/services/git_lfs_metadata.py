"""严格限制 LFS 控制面 JSON；大文件始终由数据面流式传输。"""

from __future__ import annotations

import json
import re

MAX_BODY = 128 * 1024
MEDIA = "application/vnd.git-lfs+json"
OID = re.compile(r"[0-9a-f]{64}\Z")


def _unique(pairs):
    value = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("duplicate JSON field")
        value[key] = item
    return value


def _pointer(value: object) -> dict:
    if (type(value) is not dict or set(value) != {"oid", "size"}
            or type(value["oid"]) is not str or not OID.fullmatch(value["oid"])
            or type(value["size"]) is not int or not 0 <= value["size"] < 2**63):
        raise ValueError("invalid LFS pointer")
    return value


def parse_metadata(body: bytes, *, verify: bool = False) -> tuple[str, dict]:
    if not body or len(body) > MAX_BODY:
        raise ValueError("invalid LFS metadata length")
    value = json.loads(body, object_pairs_hook=_unique)
    if verify:
        return "verify", _pointer(value)
    if (type(value) is not dict or not {"operation", "objects"} <= set(value)
            or set(value) - {"operation", "objects", "transfers", "ref", "hash_algo"}
            or value["operation"] not in {"download", "upload"}
            or type(value["objects"]) is not list or not 1 <= len(value["objects"]) <= 256
            or value.get("hash_algo", "sha256") != "sha256"):
        raise ValueError("invalid LFS batch")
    transfers = value.get("transfers", ["basic"])
    if type(transfers) is not list or len(transfers) > 16 or "basic" not in transfers or any(type(x) is not str or len(x) > 64 for x in transfers):
        raise ValueError("LFS basic transfer is required")
    ref = value.get("ref")
    if ref is not None and (type(ref) is not dict or set(ref) != {"name"} or type(ref["name"]) is not str
                            or not 1 <= len(ref["name"]) <= 1024 or any(ord(c) < 32 for c in ref["name"])):
        raise ValueError("invalid LFS reference")
    pointers = [_pointer(item) for item in value["objects"]]
    if len({item["oid"] for item in pointers}) != len(pointers):
        raise ValueError("duplicate LFS pointer")
    # Do not pass arbitrary or optional fields to Gitea.
    return value["operation"], {"operation": value["operation"], "objects": pointers, "transfers": ["basic"]}


def rewrite_batch(result: object, *, body: dict, target_url: str) -> dict:
    """仅重建基本协议动作；绝不返回原生签名 URL、Authorization 或任意 header。"""
    if type(result) is not dict or set(result) != {"objects"} or type(result["objects"]) is not list:
        raise ValueError("invalid LFS provider response")
    expected = {x["oid"]: x["size"] for x in body["objects"]}
    objects = []
    for row in result["objects"]:
        if (type(row) is not dict or type(row.get("oid")) is not str or row["oid"] not in expected
                or type(row.get("size")) is not int or row["size"] != expected.pop(row["oid"])):
            raise ValueError("LFS provider pointer differs")
        oid, size = row["oid"], row["size"]
        item = {"oid": oid, "size": size, "authenticated": False}
        if "error" in row:
            if type(row["error"]) is not dict or type(row["error"].get("code")) is not int:
                raise ValueError("invalid LFS object error")
            code = row["error"]["code"]
            if code not in {400, 403, 404, 409, 410, 422, 429, 500, 503}:
                raise ValueError("invalid LFS object error")
            item["error"] = {"code": code, "message": "LFS object is unavailable"}
        else:
            actions = row.get("actions", [])
            allowed = {"download"} if body["operation"] == "download" else {"upload", "verify"}
            if (type(actions) is not list or any(type(x) is not str or x not in allowed for x in actions)
                    or len(set(actions)) != len(actions)):
                raise ValueError("invalid LFS action")
            paths = {"download": f"objects/{oid}", "upload": f"objects/{oid}/{size}", "verify": "verify"}
            item["actions"] = {name: {"href": f"{target_url}/info/lfs/{paths[name]}"} for name in actions}
        objects.append(item)
    if expected:
        raise ValueError("LFS provider response incomplete")
    return {"transfer": "basic", "objects": objects, "hash_algo": "sha256"}
