"""数据集 Git 推送控制面的安全与边界测试。"""
from __future__ import annotations

import json
import secrets

import pytest
from django.test import Client

from src.apps.permission_manager.models import (
    GroupPermissionNode,
    PermissionCode,
    PermissionGroup,
    UserGroupMembership,
)
from src.apps.user_manager.models import User
from src.util.jwtUtils import generate_access_token

import training_core_test_factories as F

from .test_code_delivery_http import _grant_permissions


@pytest.fixture(autouse=True)
def declared_project_plugin(monkeypatch):
    """把数据集服务绑定到真实插件数据网关，避免测试伪造 ORM 访问。"""
    plugin = F.bind_declared_worker_plugin(monkeypatch)
    from backend.services import dataset as dataset_service

    monkeypatch.setattr(dataset_service, "_data", lambda: plugin.ctx.data)
    return plugin


def _bootstrap_super_admin(username: str):
    """创建带 all 权限的超级管理员与 JWT。"""
    role, _ = PermissionGroup.objects.get_or_create(
        key="super_admin",
        defaults={"name": "super_admin", "builtin": True, "disable": False},
    )
    if role.disable:
        role.disable = False
        role.save(update_fields=["disable"])
    all_perm, _ = PermissionCode.objects.get_or_create(
        code="all",
        defaults={"module_id": "core", "risk_level": "critical"},
    )
    GroupPermissionNode.objects.get_or_create(
        group=role,
        node=all_perm.code,
        defaults={"value": True},
    )
    user, _ = User.objects.get_or_create(
        userName=username,
        defaults={"password": "x", "passwordSalt": secrets.token_hex(16)},
    )
    UserGroupMembership.objects.get_or_create(user_id=user.id, group=role)
    return user, generate_access_token(user.id, user.userName)


def _post(client: Client, path: str, payload: dict, token: str):
    """带 JWT 的 JSON POST。"""
    return client.post(
        path,
        data=json.dumps(payload),
        content_type="application/json",
        HTTP_AUTHORIZATION=f"Bearer {token}",
    )


def _dataset(owner, project, name: str = "git-dataset") -> str:
    """通过服务创建数据集并返回 dataset_id。"""
    from backend.dtos import ActorContext
    from backend.services import dataset as service

    version = service.create_dataset(
        ActorContext(owner.id, owner.userName, True),
        project_id=str(project.id),
        name=name,
        version="v1",
        content_hash="c" * 64,
    )
    return version.dataset_id


@pytest.mark.django_db(transaction=True)
def test_git_prepare_returns_no_s3_fields_and_rejects_bad_versions(monkeypatch):
    """prepare 只返回短期推送凭据，且版本冲突/路径字符在签发前拒绝。"""
    from backend.dtos import ActorContext
    from backend.exceptions import Conflict, ValidationError
    from backend.services import dataset as service

    owner, _token = _bootstrap_super_admin("git-prepare-admin")
    project = F.make_project(owner_user_id=owner.id, pool_total="100")
    v1 = service.create_dataset(
        ActorContext(owner.id, owner.userName, True),
        project_id=str(project.id),
        name="git-prepare",
        version="v1",
        content_hash="a" * 64,
    )

    class FakePlugin:
        """记录签发调用参数并返回固定推送凭据的桩插件。"""

        def __init__(self):
            """初始化签发调用的记录容器。"""
            self.calls = []

        def host_git_push_issue(self, **kwargs):
            """记录一次签发请求的参数并返回短期推送凭据。"""
            self.calls.append(dict(kwargs))
            return {
                "path": f"/git/datasets/{v1.dataset_id}/v2.git",
                "token": "short-lived-token",
                "grant_id": "grant-1",
                "expires_at": 1760000000,
                "expires_in_seconds": 900,
                "max_bytes": 1024 * 1024,
            }

    import backend as training_backend

    plugin = FakePlugin()
    monkeypatch.setattr(training_backend, "_get_plugin", lambda: F.bind_sdk_context(plugin))
    actor = ActorContext(owner.id, owner.userName, True)
    data = service.prepare_upload(
        actor,
        project_id=str(project.id),
        dataset_id=v1.dataset_id,
        version="v2",
        upload_type="git",
        public_origin="https://panel.example.com",
    )
    assert data == {
        "upload_type": "git",
        "upload_mode": "git_push",
        "credential_type": "git_push_token",
        "git_push_url": f"https://panel.example.com/git/datasets/{v1.dataset_id}/v2.git",
        "token": "short-lived-token",
        "expires_at": 1760000000,
        "branch": "main",
        "max_bytes": 1024 * 1024,
    }
    for forbidden in (
        "s3", "endpoint", "bucket", "access_key", "secret_key",
        "session_token", "s3_uri", "storage_object_key", "object_key",
        "manifest_object_key", "prefix", "storage_prefix",
    ):
        assert forbidden not in data
    call = plugin.calls[0]
    assert call["object_key"] == f"datasets/{project.id}/{v1.dataset_id}/v2/v2.bundle"
    assert call["scope"] == {
        "project_id": str(project.id),
        "dataset_id": str(v1.dataset_id),
        "version": "v2",
    }

    with pytest.raises(Conflict, match="已存在"):
        service.prepare_upload(
            actor, project_id=str(project.id), dataset_id=v1.dataset_id,
            version="v1", upload_type="git",
        )
    with pytest.raises(ValidationError, match="版本号"):
        service.prepare_upload(
            actor, project_id=str(project.id), dataset_id=v1.dataset_id,
            version="../escape", upload_type="git",
        )


@pytest.mark.django_db(transaction=True)
def test_git_status_and_commit_use_receipt_and_enforce_project_scope(monkeypatch):
    """确认落库只信任回执；跨项目成员不能查询/确认。"""
    from backend.dtos import ActorContext
    from backend.models import ProjectRole
    from backend.services import dataset as service

    owner, admin_token = _bootstrap_super_admin("git-receipt-admin")
    project = F.make_project(owner_user_id=owner.id, pool_total="100")
    foreign = F.make_project(owner_user_id=owner.id, pool_total="100")
    v1 = service.create_dataset(
        ActorContext(owner.id, owner.userName, True),
        project_id=str(project.id),
        name="git-receipt",
        version="v1",
        content_hash="b" * 64,
    )
    object_key = f"datasets/{project.id}/{v1.dataset_id}/v2/v2.bundle"
    commit = "d" * 40
    sha256 = "e" * 64

    class FakePlugin:
        """返回已上传回执并桩化对象元信息与审计写入的插件。"""

        def host_git_push_status(self, **kwargs):
            """返回 uploaded 状态及携带对象 key 与摘要的推送回执。"""
            return {
                "state": "uploaded",
                "expires_at": 1760000000,
                "received_bytes": 0,
                "receipt": {
                    "relative_object_key": object_key,
                    "ref": "refs/heads/main",
                    "commit": commit,
                    "size_bytes": 64,
                    "bundle_sha256": sha256,
                    "uploaded_at": 1760000000,
                },
            }

        def host_storage_head(self, key):
            """断言只查询回执声明的对象 key，并返回固定大小元信息。"""
            assert key == object_key
            return type("Meta", (), {"size_bytes": 64})()

        def write_audit(self, *args, **kwargs):
            """吞掉审计写入，避免测试依赖真实审计链路。"""
            return None

    import backend as training_backend

    monkeypatch.setattr(training_backend, "_get_plugin", lambda: F.bind_sdk_context(FakePlugin()))
    actor = ActorContext(owner.id, owner.userName, True)
    status_data = service.git_push_status(
        actor,
        project_id=str(project.id),
        dataset_id=v1.dataset_id,
        version="v2",
    )
    assert status_data["state"] == "uploaded"
    assert status_data["sha256"] == sha256
    assert "relative_object_key" not in status_data
    assert "object_key" not in status_data

    version = service.commit_upload(
        actor,
        project_id=str(project.id),
        dataset_id=v1.dataset_id,
        version="v2",
        upload_type="git",
    )
    assert version.content_hash == sha256
    assert version.manifest_object_key == object_key
    assert version.source_uri == f"git-bundle://{commit}/refs/heads/main"
    assert version.total_size_bytes == 64

    member = User.objects.create(
        userName="git-receipt-member", password="x", passwordSalt=secrets.token_hex(16),
    )
    _grant_permissions(member, ("plugin.training-core.dataset.write",))
    F.get_model("ProjectMember").objects.create(project_id=project.id, user_id=member.id, role=ProjectRole.DEVELOPER)
    member_token = generate_access_token(member.id, member.userName)
    foreign_version = service.create_dataset(
        ActorContext(owner.id, owner.userName, True),
        project_id=str(foreign.id),
        name="git-receipt-foreign",
        version="v1",
        content_hash="f" * 64,
    )
    client = Client()
    cross = client.get(
        f"/api/plugins/training-core/projects/{foreign.id}/datasets/{foreign_version.dataset_id}/versions/git-push-status?version=v1",
        HTTP_AUTHORIZATION=f"Bearer {member_token}",
    )
    assert cross.status_code in (403, 404), cross.content
    from backend.exceptions import IDORError, NotFound

    with pytest.raises((IDORError, NotFound)):
        service.commit_upload(
            ActorContext(member.id, member.userName, False),
            project_id=str(foreign.id),
            dataset_id=v1.dataset_id,
            version="v2",
            upload_type="git",
        )

    denied = User.objects.create(
        userName="git-receipt-denied", password="x", passwordSalt=secrets.token_hex(16),
    )
    denied_token = generate_access_token(denied.id, denied.userName)
    assert client.get(
        f"/api/plugins/training-core/projects/{project.id}/datasets/{v1.dataset_id}/versions/git-push-status?version=v2",
        HTTP_AUTHORIZATION=f"Bearer {denied_token}",
    ).status_code == 403


@pytest.mark.django_db(transaction=True)
def test_git_commit_rejects_missing_or_mismatched_receipt(monkeypatch):
    """无回执、对象 key 不匹配、对象大小不一致都不能落版本。"""
    from backend.dtos import ActorContext
    from backend.services import dataset as service

    from backend.exceptions import Conflict

    owner, _token = _bootstrap_super_admin("git-receipt-guard-admin")
    project = F.make_project(owner_user_id=owner.id, pool_total="100")
    v1 = service.create_dataset(
        ActorContext(owner.id, owner.userName, True),
        project_id=str(project.id),
        name="git-receipt-guard",
        version="v1",
        content_hash="9" * 64,
    )
    expected_key = f"datasets/{project.id}/{v1.dataset_id}/v2/v2.bundle"
    actor = ActorContext(owner.id, owner.userName, True)

    class MissingPlugin:
        """返回空回执的桩插件，用于模拟尚未收到推送。"""

        def host_git_push_status(self, **kwargs):
            """返回 state=none 且回执为空的状态。"""
            return {"state": "none", "expires_at": 0, "received_bytes": 0, "receipt": None}

    import backend as training_backend

    monkeypatch.setattr(training_backend, "_get_plugin", lambda: F.bind_sdk_context(MissingPlugin()))
    with pytest.raises(Conflict, match="尚未收到"):
        service.commit_upload(
            actor,
            project_id=str(project.id),
            dataset_id=v1.dataset_id,
            version="v2",
            upload_type="git",
        )

    class MismatchPlugin(MissingPlugin):
        """回执对象 key 指向别的版本路径的桩插件。"""

        def host_git_push_status(self, **kwargs):
            """返回指向其他 bundle 路径的回执，制造 key 不匹配。"""
            return {
                "state": "uploaded",
                "expires_at": 0,
                "received_bytes": 0,
                "receipt": {
                    "relative_object_key": f"datasets/{project.id}/{v1.dataset_id}/v3/other.bundle",
                    "ref": "refs/heads/main",
                    "commit": "a" * 40,
                    "size_bytes": 10,
                    "bundle_sha256": "b" * 64,
                    "uploaded_at": 1,
                },
            }

    monkeypatch.setattr(training_backend, "_get_plugin", lambda: F.bind_sdk_context(MismatchPlugin()))
    with pytest.raises(Conflict, match="不匹配"):
        service.commit_upload(
            actor,
            project_id=str(project.id),
            dataset_id=v1.dataset_id,
            version="v3",
            upload_type="git",
        )

    class SizeMismatchPlugin(MismatchPlugin):
        """对象 key 正确但大小与回执不一致的桩插件。"""

        def host_git_push_status(self, **kwargs):
            """把回执对象 key 改回预期值，仅保留大小不一致。"""
            payload = super().host_git_push_status(**kwargs)
            payload["receipt"]["relative_object_key"] = expected_key
            payload["receipt"]["size_bytes"] = 10
            return payload

        def host_storage_head(self, key):
            """返回与回执大小不符的对象元信息。"""
            return type("Meta", (), {"size_bytes": 11})()

    monkeypatch.setattr(training_backend, "_get_plugin", lambda: F.bind_sdk_context(SizeMismatchPlugin()))
    with pytest.raises(Conflict, match="大小"):
        service.commit_upload(
            actor,
            project_id=str(project.id),
            dataset_id=v1.dataset_id,
            version="v2",
            upload_type="git",
        )
