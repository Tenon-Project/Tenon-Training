"""只允许可信 Runtime Agent 发起的原生 Git SSH 会话授权。"""

from __future__ import annotations

import re
import ipaddress
import time
from collections.abc import Mapping
from urllib.parse import urlsplit
from uuid import UUID

from ..exceptions import WorkspaceForbidden, WorkspaceProtocolError
from .editor_repository import resolve_editor_repository

_HOST = re.compile(r"[a-z0-9](?:[a-z0-9.-]{0,251}[a-z0-9])?\Z")
_PATH = re.compile(r"/[A-Za-z0-9][A-Za-z0-9._-]{0,99}/[A-Za-z0-9][A-Za-z0-9._-]{0,95}\.git\Z")
SSH_ACTIONS = frozenset({"git_ssh_issue", "git_ssh_validate", "git_ssh_revoke"})


def _valid_host(value: object) -> bool:
    if type(value) is not str:
        return False
    try:
        return str(ipaddress.ip_address(value)) == value
    except ValueError:
        return bool(_HOST.fullmatch(value)) and ".." not in value


def _matches(remote: str, host: str, port: int, path: str) -> bool:
    """比较 SCM 记录的完整 SSH 用户、远端与仓库路径。"""
    parsed = urlsplit(remote)
    return (parsed.scheme == "ssh" and parsed.username == "git" and parsed.password is None
            and not parsed.query and not parsed.fragment and parsed.hostname == host
            and (parsed.port or 22) == port and parsed.path == path)


def _repository(plugin, context: Mapping[str, object], payload: Mapping[str, object]) -> str:
    """核对 SCM 归属和 Core 已授权仓库，禁止客户端指定内部 repository ID。"""
    host, port, path, operation = (payload[name] for name in ("host", "port", "path", "operation"))
    if (not _valid_host(host)
            or type(port) is not int or not 1 <= port <= 65535
            or type(path) is not str or not _PATH.fullmatch(path)
            or operation not in {"read", "write"}):
        raise WorkspaceForbidden("workspace Git SSH target is invalid")
    user_id = context["actor"]["user_id"]
    project_id = context["project_id"]
    values = plugin.host_call_scm_provider("repository.list", {
        "actor": {"user_id": user_id}, "project_id": project_id,
    })
    if type(values) is not list or len(values) > 10000:
        raise WorkspaceProtocolError("workspace Git SSH repository directory is invalid")
    candidates = []
    for value in values:
        if (type(value) is not dict or value.get("project_id") != project_id
                or value.get("owner_plugin_id") != "training-workspace"):
            raise WorkspaceForbidden("workspace Git SSH repository scope differs")
        if value.get("state") != "active":
            continue
        remote = value.get("ssh_clone_url")
        if type(remote) is str and _matches(remote, host, port, path):
            repository_id = value.get("code_repository_id")
            if type(repository_id) is not str or str(UUID(repository_id)) != repository_id:
                raise WorkspaceProtocolError("workspace Git SSH repository identity is invalid")
            candidates.append(repository_id)
    if len(candidates) != 1:
        raise WorkspaceForbidden("workspace Git SSH repository is unavailable")
    binding = resolve_editor_repository(plugin, project_id, user_id, repository_id=candidates[0])
    if not _matches(binding.url, host, port, path):
        raise WorkspaceForbidden("workspace Git SSH repository differs")
    return candidates[0]


def runtime_git_ssh_action(plugin, event: Mapping[str, object], context: Mapping[str, object],
                           value: Mapping[str, object]) -> dict[str, object]:
    """签发、复验或撤销由 Agent 保持私钥的实际用户 SSH 会话。"""
    name = event["payload"]["name"]
    actor = {"user_id": context["actor"]["user_id"]}
    if name == "git_ssh_revoke":
        if set(value) != {"key_id", "title"} or type(value["key_id"]) is not int or value["key_id"] <= 0 or type(value["title"]) is not str:
            raise WorkspaceForbidden("workspace Git SSH revocation is invalid")
        result = plugin.host_call_scm_provider("credential.workspace_ssh.revoke", {
            "actor": actor, "key_id": value["key_id"], "title": value["title"],
        })
        if result != {"revoked": True}:
            raise WorkspaceProtocolError("workspace Git SSH revocation is unconfirmed")
        return result
    expected = {"host", "port", "path", "operation"}
    if name == "git_ssh_issue":
        expected.add("public_key")
    if set(value) != expected or name not in {"git_ssh_issue", "git_ssh_validate"}:
        raise WorkspaceForbidden("workspace Git SSH action is invalid")
    repository_id = _repository(plugin, context, value)
    if name == "git_ssh_validate":
        result = plugin.host_call_scm_provider("repository.workspace_user_access", {
            "actor": actor, "project_id": context["project_id"], "repository_id": repository_id,
            "operation": value["operation"],
        })
        if result != {"authorized": True}:
            raise WorkspaceForbidden("workspace Git SSH repository permission is denied")
        return result
    public_key = value["public_key"]
    if type(public_key) is not str or not public_key.startswith("ssh-ed25519 ") or len(public_key) > 256:
        raise WorkspaceForbidden("workspace Git SSH public key is invalid")
    expiry = int(time.time()) + 120
    result = plugin.host_call_scm_provider("credential.workspace_ssh.issue", {
        "actor": actor, "project_id": context["project_id"], "repository_id": repository_id,
        "request_id": event["nonce"], "public_key": public_key, "expires_at": expiry,
        "operation": value["operation"],
    })
    if (type(result) is not dict or set(result) != {"key_id", "title", "expires_at", "ssh_known_hosts"}
            or type(result["key_id"]) is not int or result["key_id"] <= 0 or result["expires_at"] != expiry
            or type(result["title"]) is not str or type(result["ssh_known_hosts"]) is not str
            or not 1 <= len(result["ssh_known_hosts"]) <= 8192):
        raise WorkspaceProtocolError("workspace Git SSH grant is invalid")
    return result
