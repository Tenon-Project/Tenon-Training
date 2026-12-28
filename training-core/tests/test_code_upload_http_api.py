"""代码包 Web 上传 HTTP API 测试。

覆盖 ``projects/<uuid>/code-uploads/prepare`` 与 ``complete`` 两条路由：
正向（项目成员可签发直传地址并完成固化）与反向（非成员/未知字段/非法参数拒绝）。
"""

from __future__ import annotations

import hashlib

import pytest

import training_core_test_factories as F


class _StoragePlugin:
    """代码包上传所需的最小对象存储桩。"""

    def __init__(self) -> None:
        self.objects: dict[str, dict[str, object]] = {}

    def host_storage_presigned_put(self, object_key: str, **kwargs: object) -> dict[str, object]:
        """返回指向测试 S3 的预签名 PUT 直传地址。"""
        return {'url': f'https://s3.test/{object_key}', 'method': 'PUT'}

    def host_storage_delete(self, object_key: str) -> None:
        """从内存对象表中删除指定 key。"""
        self.objects.pop(object_key, None)


def _api():
    """返回代码分发 API 模块。"""
    from backend.api import code_delivery

    return code_delivery


class _Request:
    """模拟插件 SDK HttpRequest 的最小请求桩。"""

    def __init__(self, body: dict[str, object] | None = None) -> None:
        self.data = body if body is not None else {}
        self.GET: dict[str, list[str]] = {}


def _bind_actor(monkeypatch: pytest.MonkeyPatch, user_id: int) -> None:
    """把 require_actor 桩为指定 user_id 的操作者。"""
    from backend.api import _helpers as H

    monkeypatch.setattr(H, 'require_actor', lambda request: F.actor(user_id))


@pytest.mark.django_db(transaction=True)
def test_prepare_code_upload_route_issues_direct_put_for_member(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证项目成员可签发代码包直传地址并得到约定字段。"""
    project = F.make_project(owner_user_id=84010, pool_total='100')
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    from backend.services import code_delivery as service

    monkeypatch.setattr(service, '_get_plugin', lambda: plugin)
    _bind_actor(monkeypatch, 84010)

    response = _api().prepare_code_upload(
        _Request({
            'source_filename': 'train-code.tar.gz',
            'size_bytes': 2048,
        }),
        project_id=str(project.id),
    )

    import json as _json

    payload = _json.loads(response.content)['data']
    assert payload['presigned_put_url'].startswith('https://s3.test/')
    assert payload['project_id'] == str(project.id)
    assert payload['source_filename'] == 'train-code.tar.gz'


@pytest.mark.django_db(transaction=True)
def test_prepare_code_upload_route_rejects_unknown_fields(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 prepare 路由拒绝未知请求字段。"""
    project = F.make_project(owner_user_id=84011, pool_total='100')
    F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    _bind_actor(monkeypatch, 84011)

    response = _api().prepare_code_upload(
        _Request({
            'source_filename': 'train-code.tar.gz',
            'size_bytes': 10,
            'evil_field': 1,
        }),
        project_id=str(project.id),
    )

    status = getattr(response, 'status_code', None)
    assert status is not None and status >= 400


@pytest.mark.django_db(transaction=True)
def test_prepare_code_upload_route_rejects_nonmember(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证非项目成员签发直传地址被拒绝。"""
    project = F.make_project(owner_user_id=84012, pool_total='100')
    F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    _bind_actor(monkeypatch, 84999)

    response = _api().prepare_code_upload(
        _Request({'source_filename': 'a.tar.gz', 'size_bytes': 10}),
        project_id=str(project.id),
    )

    status = getattr(response, 'status_code', None)
    assert status is not None and status >= 400


@pytest.mark.django_db(transaction=True)
def test_complete_code_upload_route_rejects_wrong_project(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """验证 complete 路由用错项目 id 完成上传时被拒绝。"""
    project = F.make_project(owner_user_id=84013, pool_total='100')
    other = F.make_project(owner_user_id=84013, pool_total='100')
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    from backend.services import code_delivery as service

    monkeypatch.setattr(service, '_get_plugin', lambda: plugin)
    _bind_actor(monkeypatch, 84013)

    prepared = service.api_prepare_upload_package(
        F.actor(84013),
        project_id=str(project.id),
        source_filename='train-code.tar.gz',
        size_bytes=2048,
        content_hash=hashlib.sha256(b'code').hexdigest(),
    )

    response = _api().complete_code_upload(
        _Request(),
        project_id=str(other.id),
        upload_id=prepared['id'],
    )

    status = getattr(response, 'status_code', None)
    assert status is not None and status >= 400


def test_list_code_snapshots_route_projects_safe_fields(monkeypatch):
    """验证快照列表路由只透出安全字段，object_key 与内部错误信息被裁剪。"""
    from types import SimpleNamespace
    from backend.services import code_delivery as service
    from backend.api import _helpers as H
    from uuid import uuid4
    import json

    project_id = str(uuid4())
    actor = SimpleNamespace(user_id=7)
    monkeypatch.setattr(H, 'require_actor', lambda request: actor)
    fields = {
        'id': str(uuid4()), 'source_kind': 'upload', 'commit_sha': '',
        'commit_subject': '', 'content_hash': 'a' * 64, 'branch': '',
        'archive_format': 'tar.gz', 'size_bytes': 1024, 'status': 'ready',
        'created_at': None,
    }
    def scoped(actual_actor, *, project_id):
        """返回携带内部字段的快照行，验证路由层裁剪。"""
        assert actual_actor is actor
        return [{**fields, 'object_key': 'private-storage/key', 'error_message': 'private error'}]
    monkeypatch.setattr(service, 'list_snapshots', scoped)
    response = _api().list_code_snapshots(_Request(), project_id=project_id)
    assert response.status_code == 200
    assert json.loads(response.content)['data']['list'] == [fields]


@pytest.mark.django_db(transaction=True)
def test_list_code_snapshots_route_rejects_nonmember(monkeypatch):
    """验证非项目成员列快照被拒绝。"""
    project = F.make_project(owner_user_id=84055, pool_total='100')
    F.bind_declared_data_context(F.bind_sdk_context(_StoragePlugin()))
    _bind_actor(monkeypatch, 84999)
    response = _api().list_code_snapshots(_Request(), project_id=str(project.id))
    assert response.status_code >= 400
