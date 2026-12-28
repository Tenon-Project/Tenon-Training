"""工作区 Git 认证边界回归测试。"""

from __future__ import annotations

import base64
import json
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import pytest

from backend.repositories.capability import WorkspaceCapabilityGrantRecord
from backend.services.git_http_auth import WorkspaceGitHttpAuthenticator, workspace_password
from backend.services.git_http_protocol import clone_target, credential_fields, git_operation, issue_token, verify_token


REMOTE = "https://git.example.test:8443/api/plugins/scm-gitea/projects/team/repo.git"
OTHER = "https://git.example.test:8443/api/plugins/scm-gitea/projects/team/other.git"
NOW = 1_900_000_000
CAPABILITY = "c" * 64


def grant() -> WorkspaceCapabilityGrantRecord:
    """构造一条绑定读写作用域且未过期的工作区能力授权记录。"""
    workspace_id, project_id, operation_id = (str(uuid4()) for _ in range(3))
    digest = sha256(CAPABILITY.encode()).hexdigest()
    return WorkspaceCapabilityGrantRecord(
        grant_id=str(uuid4()), workspace_id=workspace_id, project_id=project_id, user_id=17,
        scopes=("git:read", "git:write"), token_hash=digest, token_hash_prefix=digest[:16],
        secret_ref=f"plugin-secret://training-workspace/runtime-capability/workspace-{workspace_id}-{operation_id}-active",
        secret_claim_id=str(uuid4()), secret_claim_generation=1, idempotency_key=None,
        lease_id=str(uuid4()), fencing_epoch=1,
        expires_at=datetime.fromtimestamp(NOW, timezone.utc) + timedelta(hours=1), version=1,
    )


def binding(g: WorkspaceCapabilityGrantRecord, target: str) -> dict[str, object]:
    """构造一条指向指定克隆地址的活动仓库绑定。"""
    return {"project_id": g.project_id, "owner_plugin_id": "training-workspace",
            "code_repository_id": str(uuid4()), "https_clone_url": target, "state": "active"}


def auth_fixture():
    """搭建可逐项开关的 Git HTTP 认证夹具：授权记录、绑定列表与作用域检查记录。

    Returns:
        认证服务实例与可变状态字典的二元组。
    """
    g = grant()
    state = {"grant": g, "active": True, "write": True, "authorized": True,
             "bindings": [binding(g, REMOTE), binding(g, OTHER)], "checks": []}

    def check_active(current, capability, scope):
        """校验授权与能力一致，并按开关决定是否放行该作用域。"""
        assert current is g and capability == CAPABILITY
        state["checks"].append(scope)
        if not state["active"] or scope == "git:write" and not state["write"]:
            raise PermissionError("denied")

    def authorize(current, repository_id, operation):
        """校验成员资格与仓库归属，未授权或仓库不在绑定列表时拒绝。"""
        assert current is g
        if not state["authorized"]:
            raise PermissionError("no membership")
        assert repository_id in {b["code_repository_id"] for b in state["bindings"]}

    service = WorkspaceGitHttpAuthenticator(
        get_grant=lambda digest: state["grant"] if digest == g.token_hash else None,
        resolve_capability=lambda _grant: CAPABILITY, check_active=check_active,
        repositories=lambda _grant: state["bindings"], authorize_repository=authorize, now=lambda: NOW,
    )
    return service, state


def request(service, remote, service_name, *, token=None):
    """对指定远端发起一次 Git 智能 HTTP 认证请求，可替换为外部提供的令牌。"""
    target = clone_target(remote)
    return service.authenticate(token or issue_token(CAPABILITY, target, NOW),
                                authority=target.authority, uri=f"{target.path}/info/refs?service={service_name}", method="GET")


def test_workspace_git_distinct_repositories_and_read_write():
    """验证不同仓库各自独立鉴权，写作用域关闭时读仍可用而写被拒。"""
    service, state = auth_fixture()
    assert request(service, REMOTE, "git-upload-pack").user_id == 17
    assert request(service, OTHER, "git-receive-pack").user_id == 17
    state["write"] = False
    assert request(service, OTHER, "git-upload-pack").user_id == 17
    with pytest.raises(PermissionError):
        request(service, OTHER, "git-receive-pack")
    assert state["checks"] == ["git:read", "git:read", "git:write", "git:write", "git:read", "git:read", "git:write"]


def test_scope_token_wrong_repository_wrong_project_and_stopped_lease():
    """验证令牌跨仓库失效、跨项目与租约停止、成员资格撤销及授权失效均被拒。"""
    service, state = auth_fixture()
    stolen = issue_token(CAPABILITY, clone_target(REMOTE), NOW)
    with pytest.raises(ValueError):
        request(service, OTHER, "git-upload-pack", token=stolen)
    state["bindings"][1]["project_id"] = str(uuid4())
    with pytest.raises(PermissionError):
        request(service, OTHER, "git-upload-pack")
    state["bindings"].pop()
    state["active"] = False
    with pytest.raises(PermissionError):
        request(service, REMOTE, "git-upload-pack")
    state["active"] = True
    state["authorized"] = False
    with pytest.raises(PermissionError):
        request(service, REMOTE, "git-upload-pack")
    state["authorized"] = True
    state["grant"] = None
    with pytest.raises(PermissionError):
        request(service, REMOTE, "git-upload-pack")


def test_expiry_and_new_credentials():
    """验证令牌在有效期边界内可用、到期即失效，且新凭据与旧值不同并按能力绑定。"""
    target = clone_target(REMOTE)
    old = issue_token(CAPABILITY, target, NOW)
    verify_token(old, CAPABILITY, target, NOW + 119)
    with pytest.raises(ValueError):
        verify_token(old, CAPABILITY, target, NOW + 120)
    new = issue_token(CAPABILITY, target, NOW + 120)
    assert old != new
    verify_token(new, CAPABILITY, target, NOW + 120)
    with pytest.raises(ValueError):
        verify_token(new, "x" * 64, target, NOW + 120)


def test_native_basic_credentials_unchanged():
    """验证仅工作区专用前缀的 Basic 凭据被解析，普通与 Bearer 凭据不受影响。"""
    ordinary = "Basic " + base64.b64encode(b"developer:password").decode()
    temporary = "Basic " + base64.b64encode(b"tenon-ws:temporary-proof").decode()
    assert workspace_password(ordinary) is None
    assert workspace_password("Bearer native-token") is None
    assert workspace_password(temporary) == "temporary-proof"
    with pytest.raises(PermissionError):
        workspace_password("Basic dGVub24td3M6!")


@pytest.mark.parametrize("uri", [
    "/team/repo.git/info/refs?service=git-upload-pack&service=git-receive-pack",
    "/team/repo.git/info/refs?service=git-receive-pack%00",
    "/team/repo.git/../other.git/git-upload-pack",
    "/team//repo.git/git-upload-pack",
    "/team/%72epo.git/git-upload-pack",
    "/team/repo.git/config",
    "/team/repo.git/info/lfs/../../other",
])
def test_ambiguous_request_target_denied(uri):
    """验证重复 service 参数、空字节、路径穿越、空段、百分号编码与越界路径均被拒。"""
    with pytest.raises(ValueError):
        git_operation("git.example.test", uri, "POST")


def test_credential_helper_only_https_matching_project_namespace():
    """验证凭据助手只接受 HTTPS 且项目命名空间完全匹配的输入，多余主机、明文与越界路径被拒。"""
    target = clone_target(OTHER)
    assert credential_fields(["protocol=https", f"host={target.authority}", f"path={target.path[1:]}"], REMOTE) == target
    assert credential_fields(["protocol=https", f"host={target.authority}", f"path={target.path[1:]}", "username="], REMOTE) == target
    assert credential_fields(["protocol=https", f"host={target.authority}", f"path={target.path[1:]}", "username=git"], REMOTE) is None
    assert credential_fields(["protocol=https", f"host={target.authority}", f"path={target.path[1:]}",
                              "capability[]=authtype", "capability[]=state", "wwwauth[]=Basic", "wwwauth[]=Bearer"], REMOTE) == target
    assert credential_fields(["protocol=https", f"host={target.authority}", "host=other.example",
                              f"path={target.path[1:]}"], REMOTE) is None
    assert credential_fields(["protocol=https", f"host={target.authority}", f"path={target.path[1:]}/"], REMOTE) == target
    assert credential_fields(["protocol=https", f"host={target.authority}", f"path={target.path[1:]}/info/lfs/"], REMOTE) == target
    assert credential_fields(["protocol=https", f"host={target.authority}", f"path=/{target.path}"], REMOTE) is None
    assert credential_fields(["protocol=http", f"host={target.authority}", f"path={target.path[1:]}"], REMOTE) is None
    assert credential_fields(["protocol=https", "host=attacker.example", f"path={target.path[1:]}"], REMOTE) is None
    assert credential_fields(["protocol=https", f"host={target.authority}", "path=other/project.git"], REMOTE) is None


@pytest.mark.parametrize(("method", "suffix"), [
    ("POST", "objects/batch"),
    ("POST", "verify"),
    ("PUT", "objects/deadbeef"),
    ("GET", "objects/deadbeef"),
])
def test_lfs_metadata_not_allowed_without_validated_json_or_malformed_data_path(method, suffix):
    """验证 LFS 元数据路径不能经通用操作解析器通过，凭据助手仅对批处理与校验放行。"""
    target = clone_target(REMOTE)
    with pytest.raises(ValueError):
        git_operation(target.authority, f"{target.path}/info/lfs/{suffix}", method)
    candidate = credential_fields(["protocol=https", f"host={target.authority}", f"path={target.path[1:]}/info/lfs/{suffix}"], REMOTE)
    assert candidate == (target if suffix in {"objects/batch", "verify"} else None)


@pytest.mark.parametrize(("method", "suffix", "scope"), [
    ("GET", "locks", "git:read"),
    ("GET", "locks?path=folder%2F%E6%9D%83%E9%87%8D+v2.bin&limit=100&cursor=2", "git:read"),
    ("GET", "locks?id=123&refspec=refs%2Fheads%2Fmain", "git:read"),
    ("POST", "locks", "git:write"),
    ("POST", "locks/verify", "git:write"),
    ("POST", "locks/123/unlock", "git:write"),
])
def test_workspace_lfs_locks_live_repository_scope(method, suffix, scope):
    """验证 LFS 锁接口按活仓库作用域鉴权，跨仓库、写权限关闭、撤权与令牌过期均被拒。"""
    service, state = auth_fixture()
    target = clone_target(REMOTE)
    other = clone_target(OTHER)
    proof = issue_token(CAPABILITY, target, NOW)
    def access(token=proof, repo=target):
        """以给定令牌与仓库发起一次 LFS 锁路径认证。"""
        return service.authenticate(token, authority=repo.authority,
                                    uri=f"{repo.path}/info/lfs/{suffix}", method=method)
    assert access().repository_id == state["bindings"][0]["code_repository_id"]
    assert state["checks"] == [scope, scope]
    with pytest.raises(ValueError):
        access(repo=other)
    assert access(token=issue_token(CAPABILITY, other, NOW), repo=other).repository_id == state["bindings"][1]["code_repository_id"]
    state["write"] = False
    if scope == "git:write":
        with pytest.raises(PermissionError):
            access()
    else:
        assert access().user_id == 17
    state["write"] = True
    state["authorized"] = False
    with pytest.raises(PermissionError):
        access()
    state["authorized"] = True
    state["active"] = False
    with pytest.raises(PermissionError):
        access()
    state["active"] = True
    with pytest.raises(ValueError):
        access(token=issue_token(CAPABILITY, target, NOW - 120))
    state["grant"] = None
    with pytest.raises(PermissionError):
        access()


@pytest.mark.parametrize(("method", "suffix"), [
    ("GET", "locks/verify"), ("GET", "locks/1/unlock"), ("DELETE", "locks/1/unlock"),
    ("POST", "locks/1/unlock?force=true"), ("POST", "locks/verify?limit=10"),
    ("POST", "locks/0/unlock"), ("POST", "locks/01/unlock"),
    ("POST", "locks/9223372036854775808/unlock"), ("POST", "locks/%31/unlock"),
    ("POST", "locks/1/../unlock"), ("POST", "locks/1/unlock/"),
    ("GET", "locks?path=a&path=b"), ("GET", "locks?path=%ZZ"),
    ("GET", "locks?path=%00"), ("GET", "locks?limit=999999999"),
    ("GET", "locks?id=-1"), ("GET", "locks?repository=other"), ("GET", "locks?path=a;id=1"),
])
def test_lfs_lock_unrecognized_or_ambiguous_operation_denied(method, suffix):
    """验证方法不匹配、锁 id 非规范（前导零、零、溢出、编码）、路径歧义与重复/非法查询参数均被拒。"""
    target = clone_target(REMOTE)
    with pytest.raises(ValueError):
        git_operation(target.authority, f"{target.path}/info/lfs/{suffix}", method)


@pytest.mark.parametrize(("suffix", "allowed"), [
    ("/locks", True), ("/locks/verify", True), ("/locks/123/unlock", True),
    ("locks/123/unlock", False), ("/locks/0/unlock", False),
    ("/locks/9223372036854775808/unlock", False), ("/locks/123/force", False),
    ("/locks/123/unlock/../", False),
])
def test_lfs_lock_credential_helper_target_scope(suffix, allowed):
    """验证凭据助手只对规范加锁路径放行，非规范锁 id、多余动作与尾部歧义被拒。"""
    target = clone_target(REMOTE)
    candidate = credential_fields(["protocol=https", f"host={target.authority}",
                                  f"path={target.path[1:]}/info/lfs{suffix}"], REMOTE)
    assert candidate == (target if allowed else None)


def test_internal_http_callback_checks_live_scope_and_returns_only_identity(monkeypatch):
    """验证内部 HTTP 回调逐步检查活作用域与仓库授权，且响应只回传用户身份头。"""
    from backend.api import git_http

    g = grant()
    now = int(time.time())
    g = replace(g, expires_at=datetime.fromtimestamp(now, timezone.utc) + timedelta(hours=1))
    state = {"active": True, "repo": True, "revoked": False, "write": True, "revoke_on_batch": False}
    target = clone_target(REMOTE)
    b = binding(g, REMOTE)

    class FakeRepository:
        """假能力仓库：按令牌摘要返回授权记录，并按开关决定运行时是否活跃。"""

        def get_active_grant_by_token_hash(self, digest):
            """按令牌摘要返回未撤权的授权记录，否则返回 None。"""
            return g if digest == g.token_hash and not state["revoked"] else None

        def git_runtime_is_active(self, value):
            """断言入参为同一条授权记录，并按开关返回运行时活跃状态。"""
            assert value == g
            return state["active"]

    def resolve(namespace, key):
        """按命名空间与键解析密钥引用，返回带能力值的假密钥对象。"""
        return SimpleNamespace(plugin_id="training-workspace", namespace=namespace, key=key,
                               secret_ref=g.secret_ref, claim_id=g.secret_claim_id,
                               claim_generation=g.secret_claim_generation, value=CAPABILITY)

    def authorize(plugin, project_id, user_id, repository_id):
        """断言项目、用户与仓库归属一致，并按开关决定仓库授权是否通过。"""
        assert project_id == g.project_id and user_id == g.user_id and repository_id == b["code_repository_id"]
        if not state["repo"]:
            raise PermissionError
        return SimpleNamespace(web_url=REMOTE.removesuffix(".git"))

    def provider(name, payload):
        """假 SCM 提供方：按名称分派仓库列表、LFS 元数据与用户访问校验。"""
        if name == "repository.list":
            return [b]
        if name == "repository.workspace_lfs_metadata":
            assert payload["repository_id"] == b["code_repository_id"]
            if state["revoke_on_batch"]:
                state["revoked"] = True
            if payload["operation"] == "verify":
                return {"verified": True}
            actions = ["download"] if payload["operation"] == "download" else ["upload", "verify"]
            return {"objects": [{**payload["metadata"]["objects"][0], "actions": actions}]}
        assert name == "repository.workspace_user_access"
        assert payload["repository_id"] == b["code_repository_id"]
        return {"authorized": state["write"] or payload["operation"] == "read"}

    plugin = SimpleNamespace(ctx=SimpleNamespace(data=None), host_resolve_secret=resolve,
                             host_call_scm_provider=provider)
    monkeypatch.setattr(git_http.H, "plugin_service", lambda: plugin)
    monkeypatch.setattr(git_http.H, "capability_service", lambda: SimpleNamespace(
        authenticate=lambda *args, **kwargs: SimpleNamespace(user_id=g.user_id)))
    monkeypatch.setattr(git_http, "WorkspaceCapabilityRepository", lambda _: FakeRepository())
    monkeypatch.setattr(git_http, "require_code_access", lambda *_: 2)
    monkeypatch.setattr(git_http, "resolve_editor_repository", authorize)
    monkeypatch.setattr(git_http, "empty_response", lambda *, status, headers=None: (status, headers))
    monkeypatch.setattr(git_http, "JsonResponse", lambda body, **kwargs: (200, body))
    token = issue_token(CAPABILITY, target, now)
    encoded = base64.b64encode(f"tenon-ws:{token}".encode()).decode()
    request = SimpleNamespace(headers={"Authorization": f"Basic {encoded}", "X-Original-Host": target.authority,
                                         "X-Original-URI": f"{target.path}/git-receive-pack", "X-Original-Method": "POST"})
    assert git_http.authenticate_git_http(request) == (204, {"X-Tenon-Git-User-Id": str(g.user_id)})
    state["write"] = False
    assert git_http.authenticate_git_http(request) == (403, None)
    request.headers["X-Original-URI"] = f"{target.path}/git-upload-pack"
    assert git_http.authenticate_git_http(request) == (204, {"X-Tenon-Git-User-Id": str(g.user_id)})
    request.headers["X-Original-URI"] = f"{target.path}/git-receive-pack"
    state["write"] = True
    state["active"] = False
    assert git_http.authenticate_git_http(request) == (403, None)
    state["active"] = True
    state["repo"] = False
    assert git_http.authenticate_git_http(request) == (403, None)
    state["repo"] = True
    state["revoked"] = True
    assert git_http.authenticate_git_http(request) == (403, None)
    state["revoked"] = False
    state["write"] = False
    request.headers["X-Original-URI"] = f"{target.path}/info/lfs/objects/batch"
    request.headers["Content-Type"] = "application/json"
    request.headers["X-Original-LFS-Content-Type"] = "application/vnd.git-lfs+json"
    pointer = {"oid": "a" * 64, "size": 42}
    request.body = json.dumps({"operation": "download", "objects": [pointer]}).encode()
    code, result = git_http.git_lfs_metadata(request)
    assert code == 200 and result["objects"][0]["actions"]["download"]["href"] == REMOTE + "/info/lfs/objects/" + pointer["oid"]
    request.body = json.dumps({"operation": "upload", "objects": [pointer]}).encode()
    assert git_http.git_lfs_metadata(request) == (403, None)
    request.headers.update({"X-Original-Method": "GET", "X-Original-URI": f"{target.path}/info/lfs/objects/{pointer['oid']}"})
    assert git_http.authenticate_git_http(request)[0] == 204
    request.headers.update({"X-Original-Method": "PUT", "X-Original-URI": f"{target.path}/info/lfs/objects/{pointer['oid']}/42"})
    assert git_http.authenticate_git_http(request) == (403, None)
    request.headers.update({"X-Original-Method": "POST", "X-Original-URI": f"{target.path}/info/lfs/verify"})
    request.body = json.dumps(pointer).encode()
    assert git_http.git_lfs_metadata(request) == (403, None)
    state["write"] = True
    assert git_http.git_lfs_metadata(request) == (200, None)
    request.headers.update({"X-Original-Method": "POST", "X-Original-URI": f"{target.path}/info/lfs/objects/batch"})
    request.body = json.dumps({"operation": "upload", "objects": [pointer]}).encode()
    code, result = git_http.git_lfs_metadata(request)
    assert code == 200 and set(result["objects"][0]["actions"]) == {"upload", "verify"}
    state["write"] = False
    request.body = json.dumps({"operation": "download", "objects": [pointer]}).encode()
    state["active"] = False
    assert git_http.git_lfs_metadata(request) == (403, None)
    request.headers["X-Original-URI"] = f"{target.path}/git-upload-pack"
    assert git_http.authenticate_git_http(request) == (403, None)
    request.headers["X-Original-URI"] = f"{target.path}/info/lfs/objects/batch"
    state["active"] = True
    state["revoke_on_batch"] = True
    assert git_http.git_lfs_metadata(request) == (403, None)
    state["revoke_on_batch"] = False
    state["revoked"] = False
    expired = issue_token(CAPABILITY, target, now - 121)
    request.headers["Authorization"] = "Basic " + base64.b64encode(f"tenon-ws:{expired}".encode()).decode()
    assert git_http.git_lfs_metadata(request)[0] == 401
    request.headers["Authorization"] = f"Basic {encoded}"
    assert git_http.git_lfs_metadata(request)[0] == 200


def test_https_ipv6_origin_is_canonical_and_bound():
    """验证 IPv6 源的方括号规范形式被正确规范化，且令牌与源地址严格绑定。"""
    target = clone_target("https://[2001:db8::1]:8443/team/repo.git")
    assert target.authority == "[2001:db8::1]:8443"
    token = issue_token(CAPABILITY, target, NOW)
    verify_token(token, CAPABILITY, target, NOW)
    with pytest.raises(ValueError):
        verify_token(token, CAPABILITY, clone_target("https://[2001:db8::2]:8443/team/repo.git"), NOW)
