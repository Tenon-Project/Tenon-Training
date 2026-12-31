import hashlib
import re
import secrets
import time

from src.plugin_sdk.cache_namespace import CacheKey


def _key(token, purpose):
    return CacheKey({"digest": hashlib.sha256(f"{purpose}:{token}".encode()).hexdigest()})


def _request_digest(method, uri):
    if method not in {"GET", "POST", "HEAD", "PUT", "DELETE"} or not uri.startswith("/") or len(uri) > 4096:
        raise ValueError("Invalid Git request")
    return hashlib.sha256(f"{method}\n{uri}".encode()).hexdigest()


def issue_transit(cache, user_id, method, uri):
    if type(user_id) is not int or user_id <= 0:
        raise ValueError("Invalid Git user")
    token = secrets.token_urlsafe(32)
    record = {"user": user_id, "request": _request_digest(method, uri), "expires": int(time.time()) + 30}
    if not cache.add(key=_key(token, "grant"), value=record, ttl_seconds=30):
        raise PermissionError("Git authorization unavailable")
    return token


def consume_transit(cache, token, method, uri):
    if not re.fullmatch(r"[A-Za-z0-9_-]{43}", token):
        raise PermissionError("Invalid Git authorization")
    key = _key(token, "grant")
    record = cache.get(key=key)
    if (not isinstance(record, dict) or type(record.get("user")) is not int or record["user"] <= 0
            or type(record.get("expires")) is not int or record["expires"] <= time.time()
            or record.get("request") != _request_digest(method, uri)):
        raise PermissionError("Git authorization expired")
    if not cache.add(key=_key(token, "used"), value=True, ttl_seconds=60):
        raise PermissionError("Git authorization consumed")
    cache.delete(key=key)
    return record["user"]
