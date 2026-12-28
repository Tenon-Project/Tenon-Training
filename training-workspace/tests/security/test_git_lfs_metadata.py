"""LFS 请求/响应作用域、凭据续期与 SSH 回退契约。

覆盖：批量元数据解析后按操作判定读写作用域、畸形与超限元数据被拒、批次
重写只保留项目自身地址且剔除上游凭据与不可信链接、SSH LFS 认证严格限定
本地目标，以及元数据后端在鉴权前拒绝超限固定长度与分块请求体。
"""

import json

import pytest

from backend.services.git_lfs_metadata import parse_metadata, rewrite_batch
from backend.services.git_http_protocol import clone_target, git_operation, credential_fields
from workspace_git_ssh import GitSshRequest


REMOTE = "https://git.example.test:8443/project/team/repo.git"
TARGET = clone_target(REMOTE)
OID = "a" * 64
BODY = {"operation": "download", "objects": [{"oid": OID, "size": 42}], "transfers": ["basic", "ssh"]}


def test_read_batch_and_write_action_scope():
    """验证批量元数据的操作决定作用域，且各 LFS 路径与方法映射到正确的读写作用域。"""
    op, body = parse_metadata(json.dumps(BODY).encode())
    assert op == "download" and body["transfers"] == ["basic"]
    batch = TARGET.path + "/info/lfs/objects/batch"
    assert git_operation(TARGET.authority, batch, "POST", lfs_metadata_operation=op).scope == "git:read"
    assert git_operation(TARGET.authority, batch, "POST", lfs_metadata_operation="upload").scope == "git:write"
    assert git_operation(TARGET.authority, TARGET.path + f"/info/lfs/objects/{OID}", "GET").scope == "git:read"
    assert git_operation(TARGET.authority, TARGET.path + f"/info/lfs/objects/{OID}/42", "PUT").scope == "git:write"
    assert git_operation(TARGET.authority, TARGET.path + "/info/lfs/verify", "POST", lfs_metadata_operation="verify").scope == "git:write"


@pytest.mark.parametrize("body", [
    b'{"operation":"download","operation":"upload","objects":[]}',
    b'{"operation":"download","objects":[{"oid":"bad","size":1}]}',
    b'{"operation":"download","objects":[{"oid":"aaaa","size":-1}]}',
    b'{"operation":"download","objects":[],"custom":"url"}',
    b" " * (128 * 1024 + 1),
])
def test_invalid_lfs_metadata_denied(body):
    """验证重复操作字段、畸形 oid、负 size、未知字段与超限体积的元数据一律拒绝。"""
    with pytest.raises(ValueError):
        parse_metadata(body)


def test_rebuilt_actions_only_project_url_and_never_credentials():
    """验证批次重写只保留项目自身下载链接，剔除上游凭据头与不可信 href。"""
    _, body = parse_metadata(json.dumps(BODY).encode())
    result = {"objects": [{"oid": OID, "size": 42, "actions": ["download"],
                          "header": {"Authorization": "native-secret"},
                          "href": "https://untrusted.test/private?token=1"}]}
    value = rewrite_batch(result, body=body, target_url=REMOTE)
    assert value["objects"][0]["actions"] == {"download": {"href": REMOTE + f"/info/lfs/objects/{OID}"}}
    assert "native-secret" not in json.dumps(value) and "untrusted" not in json.dumps(value)
    result["objects"][0]["actions"] = ["upload"]
    with pytest.raises(ValueError):
        rewrite_batch(result, body=body, target_url=REMOTE)


def test_ssh_lfs_auth_is_strict_local_target_not_remote_command():
    """验证 SSH LFS 认证只接受本地目标形式，ProxyCommand、路径穿越与命令拼接均被拒。"""
    request = GitSshRequest.from_lfs_argv(["-p", "2222", "git@git.example.test", "git-lfs-authenticate /team/repo.git download"])
    assert request.operation == "read" and request.path == "/team/repo.git"
    for argv in [
        ["-o", "ProxyCommand=anything", "git@git.example.test", "git-lfs-authenticate /team/repo.git download"],
        ["git@git.example.test", "git-lfs-authenticate /team/../repo.git download"],
        ["git@git.example.test", "git-lfs-authenticate /team/repo.git upload; arbitrary"],
    ]:
        with pytest.raises(ValueError):
            GitSshRequest.from_lfs_argv(argv)
    assert GitSshRequest.from_lfs_argv(["git@git.example.test", "git-lfs-transfer /team/repo.git download"]) is None


def test_metadata_backend_rejects_large_fixed_or_chunked_body_before_authorization(monkeypatch):
    """验证超限的固定长度与分块请求体在进入鉴权前就被 413 拒绝，且不读取请求体。"""
    from backend.api import git_http
    monkeypatch.setattr(git_http, "empty_response", lambda *, status, headers=None: status)
    monkeypatch.setattr(git_http, "authenticate_git_http", lambda *args, **kwargs: pytest.fail("oversized metadata reached auth"))
    headers = {"Content-Type": "application/json", "X-Original-LFS-Content-Type": "application/vnd.git-lfs+json", "X-Original-Method": "POST",
               "X-Original-URI": TARGET.path + "/info/lfs/objects/batch", "Content-Length": str(128 * 1024 + 1)}
    class Request:
        """假请求对象：访问 body 即视为已读取超限请求体，用失败暴露该行为。"""

        @property
        def body(self):
            if "Content-Length" in self.headers:
                pytest.fail("oversized fixed body was read")
            return b" " * (128 * 1024 + 1)
    request = Request()
    request.headers = headers
    assert git_http.git_lfs_metadata(request) == 413
    headers.pop("Content-Length")
    assert git_http.git_lfs_metadata(request) == 413
