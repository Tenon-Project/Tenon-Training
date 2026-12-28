"""可信 SCM 代理的项目级平台 Git 令牌鉴权入口。

用户以 ``tenon-git:<token>`` 的 Basic 凭据直连平台 Git 代理；本模块把
令牌解析、仓库归属、成员权限与原生平台访问逐层校验后才放行，防止用
平台令牌跨项目访问或绕过原生仓库 ACL。
"""
from __future__ import annotations

import base64
import binascii
import re
from urllib.parse import urlsplit

from src.plugin_sdk.data import RecordKey
from ..repositories.project_access import ProjectAccessRepository
from . import git_credentials, code_delivery

USERNAME="tenon-git"
_SEGMENT=re.compile(r"[A-Za-z0-9][A-Za-z0-9._~-]{0,250}\Z")


def password(authorization):
    """从 Authorization 头解析平台 Git 令牌的明文 secret。

    Args:
        authorization: HTTP ``Authorization`` 头的原始值。

    Returns:
        冒号分隔凭据中的明文令牌。

    Raises:
        PermissionError: 头格式、长度或用户名不符合约定。
    """
    if not isinstance(authorization,str) or len(authorization)>1024:
        raise PermissionError("Git token credential is invalid")
    parts=authorization.split(None,1)
    if len(parts)!=2 or parts[0].lower()!="basic":
        raise PermissionError("Git token credential is invalid")
    try:
        decoded=base64.b64decode(parts[1],validate=True).decode("utf-8")
    except (ValueError,UnicodeError,binascii.Error):
        raise PermissionError("Git token credential is invalid") from None
    username,colon,secret=decoded.partition(":")
    if username!=USERNAME or not colon or not secret:
        raise PermissionError("Git token credential is invalid")
    return secret


def clone_target(value):
    """把 Git 仓库 URL 归一为 ``(authority, path)`` 绑定标识。

    仅接受无凭据、无查询、无片段的规范 HTTPS 地址；authority 含显式
    端口，路径必须以 ``.git`` 结尾且各段为受限字符。

    Args:
        value: Git 仓库 URL。

    Returns:
        ``(netloc, path)`` 二元组。

    Raises:
        ValueError: URL 结构或片段非法。
    """
    parsed=urlsplit(value)
    if (parsed.scheme!="https" or not parsed.hostname or parsed.username is not None
            or parsed.password is not None or parsed.query or parsed.fragment
            or parsed.netloc.lower()!=parsed.netloc):
        raise ValueError("Git repository identity is invalid")
    # 显式 authority（含外部端口）也是绑定的一部分。
    if parsed.port==0 or ".." in parsed.hostname or any(c.isspace() for c in parsed.netloc):
        raise ValueError("Git repository authority is invalid")
    path=parsed.path
    if not path.startswith("/") or not path.endswith(".git") or len(path)>1000:
        raise ValueError("Git repository path differs")
    pieces=path[1:].split("/")
    if len(pieces)<2 or any(not _SEGMENT.fullmatch(part) or part in {".",".."} for part in pieces):
        raise ValueError("Git repository path is invalid")
    return parsed.netloc,path


def operation(authority,uri,method):
    """把代理收到的 Git 请求映射为 ``(target, read/write)`` 操作。

    仅识别 upload-pack / receive-pack 两类端点；其余（含 LFS 控制元数据）
    一律拒绝，不隐含授予写权限。

    Args:
        authority: 代理 authority（host[:port]）。
        uri: 请求路径与查询串。
        method: HTTP 方法。

    Returns:
        ``(clone 目标, "read"/"write")`` 二元组。

    Raises:
        ValueError: URI 非法或操作不受支持。
    """
    if (not isinstance(uri,str) or len(uri)>2048 or any(c.isspace() for c in uri) or "#" in uri):
        raise ValueError("Git operation is invalid")
    path,_,query=uri.partition("?")
    base,marker,endpoint=path.rpartition(".git/")
    if not marker:
        raise ValueError("Git operation is invalid")
    target=clone_target(f"https://{authority}{base}.git")
    if method in {"GET","HEAD"} and endpoint=="info/refs":
        if query=="service=git-upload-pack":return target,"read"
        if query=="service=git-receive-pack":return target,"write"
    if method=="POST" and not query:
        if endpoint=="git-upload-pack":return target,"read"
        if endpoint=="git-receive-pack":return target,"write"
    # LFS 控制元数据另行处理；绝不据此隐含授予写权限。
    raise ValueError("Unsupported Git token operation")


def authorize(secret,*,authority,uri,method):
    """校验平台 Git 令牌对一次代理请求的完整访问权。

    依次验证令牌有效性、操作映射、scope、项目成员身份、仓库唯一归属
    与原生平台 ACL；外部 ACL 调用可能较慢，返回前复核令牌与成员状态。

    Args:
        secret: 明文平台 Git 令牌。
        authority: 代理 authority（host[:port]）。
        uri: 请求路径与查询串。
        method: HTTP 方法。

    Returns:
        令牌绑定的用户 ID。

    Raises:
        PermissionError: 令牌、scope、成员、仓库归属或原生 ACL 校验失败。
    """
    claims=git_credentials.verify_token(secret)
    if claims is None:
        raise PermissionError("Git token is invalid or expired")
    target,required=operation(authority,uri,method)
    user=claims["user_id"];project=claims["project_id"]
    if type(user) is not int or user<=0 or claims["scope"] not in {"read","write"} or required=="write" and claims["scope"]!="write":
        raise PermissionError("Git token scope differs")
    data=code_delivery._data()
    project_row=data.repository("Project").get(key=RecordKey(project),select=("archived",))
    access=ProjectAccessRepository(data)
    if (project_row is None or project_row.fields["archived"] is not False or not access.is_member(project,user_id=user)
            or required=="write" and not access.can_edit_code(project,user_id=user)):
        raise PermissionError("Git token project membership differs")
    from .. import _get_plugin
    plugin = _get_plugin()
    matches = []
    for row in code_delivery._repository().repositories(project):
        if row.project_id != project or row.status != "active" or not row.external_id:
            continue
        if row.web_url:
            try:
                if clone_target(row.web_url.removesuffix(".git") + ".git") != target:
                    continue
            except ValueError:
                continue
        result = plugin.host_call_scm_provider("training.repository.get", {
            "actor": {"user_id": user}, "project_id": project, "code_repository_id": row.external_id,
        })
        if (type(result) is not dict or result.get("owner_plugin_id") != "training-workspace"
                or result.get("project_id") != project or result.get("code_repository_id") != row.external_id
                or result.get("state") != "active" or result.get("ssh_clone_url") != row.url):
            raise PermissionError("Native repository binding differs")
        if clone_target(result.get("https_clone_url", "").removesuffix(".git") + ".git") == target:
            matches.append(row)
    if len(matches) != 1:
        raise PermissionError("Git repository is unavailable")
    native = plugin.host_call_scm_provider("training.repository.git_access", {
        "actor": {"user_id": user}, "project_id": project, "repository_id": matches[0].external_id,
        "operation": required,
    })
    if native!={"authorized":True}:
        raise PermissionError("Native repository access denied")
    # 外部 ACL 调用可能较慢，返回前复核令牌与成员状态。
    current_project = data.repository("Project").get(key=RecordKey(project), select=("archived",))
    if (current_project is None or current_project.fields["archived"] is not False or git_credentials.verify_token(secret)!=claims or not access.is_member(project,user_id=user)
            or required=="write" and not access.can_edit_code(project,user_id=user)):
        raise PermissionError("Git token or membership changed")
    return user
