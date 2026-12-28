"""代码文件在线编辑提交：临时凭据生命周期、CAS 冲突与自动提交信息生成。"""
import base64
import json
from types import SimpleNamespace

import pytest

from backend.dtos import ActorContext
from backend.exceptions import Conflict, Forbidden, ValidationError
from backend.services import code_file_edit as edit
from src.plugin_sdk.errors import PluginConflictError


PROJECT = "123e4567-e89b-12d3-a456-426614174000"
REPOSITORY = "aaaaaaaa-aaaa-aaaa-aaaa-aaaaaaaaaaaa"
COMMIT = "a" * 40


def fixture(monkeypatch, *, permission=True, roles=(True, True), service=edit):
    """构建编辑提交的完整测试夹具：授权桩、SCM Provider 桩与插件上下文。"""
    actor = ActorContext(user_id=42)
    calls = []
    role = iter(roles)
    monkeypatch.setattr(service, "authorize", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(service, "get_actor_user_id", lambda default=None: 42)
    monkeypatch.setattr(
        service,
        "ProjectAccessRepository",
        lambda data: SimpleNamespace(can_edit_code=lambda *args, **kwargs: next(role)),
    )
    monkeypatch.setattr(
        service.code_refs,
        "_repository_row",
        lambda project, repo: SimpleNamespace(
            project_id=project,
            external_id=repo,
            url="ssh://git@gitea.test:2222/project/demo.git",
        ),
    )

    def provider(operation, payload):
        """SCM Provider 桩：签发/吊销编辑器 SSH 凭据并记录调用。"""
        calls.append((operation, payload))
        if operation == "credential.editor_ssh.issue":
            return {
                "key_id": 1,
                "title": "editor-key",
                "expires_at": payload["expires_at"],
                "ssh_known_hosts": "pinned-key",
                "ssh_clone_url": "ssh://git@gitea.test:2222/project/demo.git",
                "author": "sm-u-42",
                "email": "user@example.test",
            }
        assert operation == "credential.editor_ssh.revoke"
        return {"revoked": True}

    from src.plugin_sdk.testing import FakeHost
    from backend.model_definitions import DATABASE_MODELS_BY_NAME
    host = FakeHost(plugin_id="training-core")
    model = DATABASE_MODELS_BY_NAME["ProjectDeletionIntent"]
    access = model["access"]
    host.declare_model(
        "ProjectDeletionIntent", fields={key: value["type"] for key, value in model["fields"].items()},
        operations=tuple(access["operations"]), readable_fields=tuple(access["readable_fields"]),
        writable_fields=tuple(access["writable_fields"]),
        filters={key: tuple(value) for key, value in access["filters"].items()},
        ordering=tuple(access["ordering"]), version_field=access["concurrency"]["version_field"],
        idempotency_field=access["concurrency"]["idempotency_field"],
    )
    plugin = SimpleNamespace(
        ctx=SimpleNamespace(
            data=host.context().data,
            users=SimpleNamespace(
                check_permission=lambda **_: SimpleNamespace(allowed=permission)
            ),
        ),
        host_call_scm_provider=provider,
        host_store_secret=lambda *_args, **kwargs: calls.append(
            ("store", kwargs["metadata"])
        ),
        host_delete_secret=lambda *_args: calls.append(("delete", {})),
        host_commit_git_file=lambda **kwargs: (
            calls.append(("commit", kwargs)) or "b" * 40
        ),
        write_audit=lambda *_args: calls.append(("audit", {})),
    )
    monkeypatch.setattr(service, "_get_plugin", lambda: plugin)
    payload = {
        "project_id": PROJECT,
        "branch": "main",
        "path": "train.py",
        "base_commit": COMMIT,
        "content": 'print("new")\n',
        "message": "Edit train.py",
    }
    return actor, plugin, payload, calls


def test_commit_uses_actor_bound_temporary_key_and_exact_parent(monkeypatch):
    """验证提交使用与操作者绑定的临时密钥，并按精确父提交执行完整凭据生命周期。"""
    actor, plugin, payload, calls = fixture(monkeypatch)
    result = edit.commit_file(actor, repository_id=REPOSITORY, payload=payload)
    assert result == {"commit": "b" * 40, "branch": "main", "path": "train.py"}
    assert [operation for operation, _ in calls] == [
        "credential.editor_ssh.issue",
        "store",
        "commit",
        "audit",
        "delete",
        "credential.editor_ssh.revoke",
    ]
    assert calls[0][1]["actor"] == {"user_id": 42}
    assert calls[1][1]["base_commit"] == COMMIT and calls[1][1]["actor_user_id"] == 42
    assert (
        calls[2][1]["base_commit"] == COMMIT
        and calls[2][1]["content"] == payload["content"]
    )


@pytest.mark.parametrize("permission,roles", [(False, (True,)), (True, (False,))])
def test_read_only_does_not_issue_key(monkeypatch, permission, roles):
    """验证无编辑权限（系统权限或项目角色缺失）时不签发任何凭据。"""
    actor, _, payload, calls = fixture(monkeypatch, permission=permission, roles=roles)
    with pytest.raises(Forbidden):
        edit.commit_file(actor, repository_id=REPOSITORY, payload=payload)
    assert not calls


def test_revocation_between_issue_and_commit_never_pushes(monkeypatch):
    """验证签发与提交之间权限被回收时中止推送并吊销密钥。"""
    actor, _, payload, calls = fixture(monkeypatch, roles=(True, False))
    with pytest.raises(Forbidden):
        edit.commit_file(actor, repository_id=REPOSITORY, payload=payload)
    assert [operation for operation, _ in calls] == [
        "credential.editor_ssh.issue",
        "store",
        "delete",
        "credential.editor_ssh.revoke",
    ]


def test_conflict_still_revokes_short_key(monkeypatch):
    """验证提交冲突时仍吊销临时密钥，不泄漏长期凭据。"""
    actor, plugin, payload, calls = fixture(monkeypatch)

    def conflict(**kwargs):
        """注入提交冲突。"""
        raise PluginConflictError()

    plugin.host_commit_git_file = conflict
    with pytest.raises(Conflict):
        edit.commit_file(actor, repository_id=REPOSITORY, payload=payload)
    assert calls[-1][0] == "credential.editor_ssh.revoke"


@pytest.mark.parametrize("path", ["../bad", ".git/config", "bad\x00name"])
def test_path_rejected_before_credentials(monkeypatch, path):
    """验证非法路径在签发凭据之前就被拒绝。"""
    actor, _, payload, calls = fixture(monkeypatch)
    payload["path"] = path
    with pytest.raises(ValidationError):
        edit.commit_file(actor, repository_id=REPOSITORY, payload=payload)
    assert not calls


def auto_fixture(monkeypatch, *, roles=(True, True, True), result=None, current=COMMIT, service=edit):
    """构建自动提交信息场景夹具：head/read/llm 全链路桩。"""
    actor, plugin, payload, calls = fixture(monkeypatch, roles=roles, service=service)
    payload["message"] = ""
    original = b'print("old")\n'
    def list_commits(actor_arg, **kwargs):
        """桩：返回当前分支 head 提交。"""
        assert actor_arg.user_id == actor.user_id and actor_arg.username == actor.username
        assert kwargs == {"project_id": PROJECT, "repository_id": REPOSITORY,
                          "ref": "refs/heads/main", "limit": 1}
        calls.append(("head", kwargs))
        return {"list": [{"sha": current}]}
    def read_file(actor_arg, **kwargs):
        """桩：返回原文件内容（base64）。"""
        assert actor_arg.user_id == actor.user_id and actor_arg.username == actor.username
        assert kwargs == {"project_id": PROJECT, "repository_id": REPOSITORY,
                          "commit": COMMIT, "path": payload["path"]}
        calls.append(("read", kwargs))
        return {"commit": COMMIT, "path": payload["path"], "editable": True,
                "mode": "100644", "encoding": "base64", "size_bytes": len(original),
                "content": base64.b64encode(original).decode()}
    def llm(**kwargs):
        """桩：LLM 提交信息生成，可注入异常或自定义结果。"""
        calls.append(("llm", kwargs))
        if isinstance(result, Exception):
            raise result
        return result if result is not None else SimpleNamespace(ok=True, text="Update output text")
    monkeypatch.setattr(service.code_refs, "list_commits", list_commits)
    monkeypatch.setattr(service.code_refs, "read_file", read_file)
    plugin.ctx.llm = SimpleNamespace(text=llm)
    return actor, plugin, payload, calls


def test_automatic_message_real_diff_and_original_cas(monkeypatch):
    """验证自动提交信息基于真实 diff 生成，且以原 base_commit 做 CAS。"""
    actor, _, payload, calls = auto_fixture(monkeypatch)
    result = edit.commit_file(actor, repository_id=REPOSITORY, payload=payload)
    assert result["commit"] == "b" * 40
    assert [name for name, _ in calls[:4]] == ["head", "read", "llm", "credential.editor_ssh.issue"]
    model = calls[2][1]
    diff = json.loads(model["prompt"])["diff"]
    assert '-print("old")' in diff and '+print("new")' in diff
    assert "untrusted data" in model["instructions"]
    assert model["timeout_seconds"] == 4
    commit = next(value for name, value in calls if name == "commit")
    assert commit["message"] == "Update output text" and commit["base_commit"] == COMMIT


def test_manual_message_never_reads_model_or_diff(monkeypatch):
    """验证手动提供提交信息时不读取模型也不构造 diff。"""
    actor, _, payload, calls = auto_fixture(monkeypatch)
    payload["message"] = "My exact title"
    edit.commit_file(actor, repository_id=REPOSITORY, payload=payload)
    assert not any(name in {"head", "read", "llm"} for name, _ in calls)
    assert next(value["message"] for name, value in calls if name == "commit") == payload["message"]


@pytest.mark.parametrize("result", [
    TimeoutError(), SimpleNamespace(ok=False, text=""),
    SimpleNamespace(ok=True, text=""), SimpleNamespace(ok=True, text="title\nbody"),
])
def test_model_failure_falls_back_to_default_message(monkeypatch, result):
    """验证模型超时/失败/空输出时回落默认提交信息。"""
    actor, _, payload, calls = auto_fixture(monkeypatch, result=result)
    edit.commit_file(actor, repository_id=REPOSITORY, payload=payload)
    assert sum(name == "llm" for name, _ in calls) == 1
    assert next(value["message"] for name, value in calls if name == "commit") == "Update train.py"


def test_stale_branch_rejected_before_read_or_model(monkeypatch):
    """验证分支 head 过期时在读取文件与调用模型之前即拒绝。"""
    actor, _, payload, calls = auto_fixture(monkeypatch, current="b" * 40)
    with pytest.raises(Conflict):
        edit.commit_file(actor, repository_id=REPOSITORY, payload=payload)
    assert [name for name, _ in calls] == ["head"]


def test_access_revoked_during_model_never_issues_key(monkeypatch):
    """验证模型调用期间权限被回收时不签发凭据。"""
    actor, _, payload, calls = auto_fixture(monkeypatch, roles=(True, False))
    with pytest.raises(Forbidden):
        edit.commit_file(actor, repository_id=REPOSITORY, payload=payload)
    assert [name for name, _ in calls] == ["head", "read", "llm"]


def test_native_cas_still_rejects_change_during_model(monkeypatch):
    """验证模型期间远端变化由原生 CAS 拒绝并吊销密钥。"""
    actor, plugin, payload, calls = auto_fixture(monkeypatch)
    plugin.host_commit_git_file = lambda **kwargs: (_ for _ in ()).throw(PluginConflictError())
    with pytest.raises(Conflict):
        edit.commit_file(actor, repository_id=REPOSITORY, payload=payload)
    assert calls[-1][0] == "credential.editor_ssh.revoke"


def test_huge_or_sensitive_diff_uses_default_without_model(monkeypatch):
    """验证超大 diff 不调用模型，直接用默认提交信息。"""
    actor, _, payload, calls = auto_fixture(monkeypatch)
    payload["content"] = "a" * 10000
    edit.commit_file(actor, repository_id=REPOSITORY, payload=payload)
    assert not any(name == "llm" for name, _ in calls)
    assert next(value["message"] for name, value in calls if name == "commit") == "Update train.py"


def test_sensitive_path_uses_default_without_model(monkeypatch):
    """验证敏感路径（如 .env）不调用模型，防止内容进入 LLM。"""
    actor, _, payload, calls = auto_fixture(monkeypatch)
    payload["path"] = "config/.env"
    payload["content"] = "SECRET=example-value"
    edit.commit_file(actor, repository_id=REPOSITORY, payload=payload)
    assert not any(name == "llm" for name, _ in calls)
    assert next(value["message"] for name, value in calls if name == "commit") == "Update .env"


def test_no_final_newline_produces_readable_diff():
    """验证无结尾换行的文件 diff 仍可读并标注 No newline。"""
    diff = edit._bounded_diff("train.py", "old", "new")
    assert "-old\n" in diff and "+new\n" in diff and "No newline at end of file" in diff


def test_http_commit_endpoint_accepts_empty_title_and_rejects_client_diff(monkeypatch):
    """验证 HTTP 提交端点接受空标题（走自动信息）并拒绝客户端伪造 diff。"""
    from backend.api.code_refs import commit_repository_file
    from backend.services import code_file_edit as route_service

    actor, _, payload, calls = auto_fixture(monkeypatch, service=route_service)
    request = SimpleNamespace(
        data=payload,
        jwt_payload=SimpleNamespace(user_id=actor.user_id, username=actor.username, is_superuser=False),
    )
    rejected = commit_repository_file(
        SimpleNamespace(data={**payload, "diff": "forge content"},
                        jwt_payload=request.jwt_payload),
        REPOSITORY,
    )
    assert rejected.status_code == 400 and not calls
    response = commit_repository_file(request, REPOSITORY)
    assert response.status_code == 200
    assert json.loads(response.content)["data"]["commit"] == "b" * 40
    assert sum(name == "llm" for name, _ in calls) == 1


def test_auto_message_cross_project_denied_before_diff(monkeypatch):
    """验证自动信息路径在构造 diff 前即被跨项目 IDOR 拒绝。"""
    real_row = edit.code_refs._repository_row
    actor, _, payload, calls = auto_fixture(monkeypatch)
    monkeypatch.setattr(edit.code_refs, "_repository_row", real_row)
    monkeypatch.setattr(
        edit.code_refs.delivery, "_repository",
        lambda: SimpleNamespace(repository=lambda _repo: SimpleNamespace(
            project_id="bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb",
            status="active", external_id=REPOSITORY,
        )),
    )
    with pytest.raises(edit.code_refs.IDORError):
        edit.commit_file(actor, repository_id=REPOSITORY, payload=payload)
    assert not calls


def test_http_commit_endpoint_allows_an_empty_file(monkeypatch):
    """验证 HTTP 端点允许提交空文件（清空内容）并正确生成 diff。"""
    from backend.api.code_refs import commit_repository_file
    from backend.services import code_file_edit as route_service

    actor, _, payload, calls = auto_fixture(monkeypatch, service=route_service)
    payload["content"] = ""
    response = commit_repository_file(
        SimpleNamespace(data=payload, jwt_payload=SimpleNamespace(
            user_id=actor.user_id, username=actor.username, is_superuser=False,
        )),
        REPOSITORY,
    )
    assert response.status_code == 200
    assert next(value["content"] for name, value in calls if name == "commit") == ""
    assert '-print("old")' in json.loads(next(value["prompt"] for name, value in calls if name == "llm"))["diff"]


def test_project_deletion_fence_blocks_file_commit_before_provider(monkeypatch):
    """验证项目删除意图围栏在调用 SCM Provider 之前阻断文件提交。"""
    from src.plugin_sdk.data import CreateRecord
    from uuid import uuid4

    actor, plugin, payload, calls = fixture(monkeypatch)
    plugin.ctx.data.repository("ProjectDeletionIntent").create(CreateRecord({
        "approval_id": str(uuid4()), "project_id": PROJECT, "actor_user_id": actor.user_id,
        "state": "pending", "reason": "", "scope_json": {"workspaces": [], "repositories": []},
    }), idempotency_key="project-delete-fence")
    from backend.services.project_deletion_saga import Conflict as DeletionConflict
    with pytest.raises(DeletionConflict, match="正在回收"):
        edit.commit_file(actor, repository_id=REPOSITORY, payload=payload)
    assert calls == []


def test_git_timeout_returns_uncertain_receipt_and_revokes_key(monkeypatch):
    """验证 Git 提交超时返回 result_uncertain 回执并吊销密钥。"""
    from src.plugin_sdk.errors import PluginUnavailableError
    actor, plugin, payload, calls = fixture(monkeypatch)
    def timeout(**kwargs):
        """注入上游不可用（deadline）。"""
        raise PluginUnavailableError("deadline")
    plugin.host_commit_git_file = timeout
    with pytest.raises(edit.UpstreamUnavailable) as exc:
        edit.commit_file(actor, repository_id=REPOSITORY, payload=payload)
    assert exc.value.http_status == 503 and exc.value.code == "training.code_edit.result_uncertain"
    assert calls[-1][0] == "credential.editor_ssh.revoke"
