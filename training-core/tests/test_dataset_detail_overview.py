"""数据集详情概览统计字段测试（P09 UI/UX 重构）。

覆盖：
1. service get_dataset_detail 的 latest_* 字段（多版本 / 默认分支 head 优先 / 无版本）
2. latest_file_count 精确计数（point 查询 total）
3. created_by_name 经宿主用户端口解析
4. IDOR：非项目成员读取数据集详情
5. HTTP：详情与版本列表行包含新字段、无权限拒绝（依赖 Redis，沙箱缺 Redis 时 503）
"""
from __future__ import annotations

import uuid

import pytest
from django.test import Client

import training_core_test_factories as F
from training_core_test_security import (
    bootstrap_plain_user,
    bootstrap_super_admin,
    grant_permissions,
    get_with_token,
)


@pytest.fixture(autouse=True)
def _declared_plugin(monkeypatch):
    """绑定已声明的 worker 插件。"""
    return F.bind_declared_worker_plugin(monkeypatch)


def _make_files(version, paths):
    """为指定版本批量创建 DatasetFile 行。"""
    DatasetFile = F.get_model('DatasetFile')
    for path in paths:
        DatasetFile.objects.create(
            id=uuid.uuid4(),
            version_id=version.id,
            path=path,
            blob_hash='f' * 64,
            size_bytes=10,
            mime_type='image/png' if path.endswith('.png') else 'text/plain',
            is_symlink=False,
            link_target='',
        )


def _require_http_auth_backend(resp):
    """沙箱环境无 Redis 时 JWT 认证中间件返回 503（AUTH_BACKEND_UNAVAILABLE）。

    HTTP 层断言依赖真实认证后端；该签名出现时按“环境阻断”跳过，
    不得视为通过（禁止制造虚假通过）。
    """
    if resp.status_code == 503 and b'AUTH_BACKEND_UNAVAILABLE' in resp.content:
        pytest.skip('环境阻断：沙箱无 Redis，JWT 认证后端不可用（HTTP 503）')


@pytest.mark.django_db(transaction=True)
def test_detail_latest_fields_follow_default_branch_head():
    """验证详情 latest_* 字段跟随最新版本（文件数/创建者/总大小）。"""
    F.make_user_pool(user_id=410, total=None)
    project = F.make_project(owner_user_id=410, pool_total='100')

    from backend.services import dataset as ds_svc

    v1 = ds_svc.create_dataset(
        F.actor(410), project_id=str(project.id), name='p09-ds',
        version='v1', content_hash='a' * 64, total_size_bytes=10,
    )
    v2 = ds_svc.create_dataset_version(
        F.actor(410), dataset_id=v1.dataset_id, version='v2',
        content_hash='b' * 64, total_size_bytes=20,
    )
    DatasetVersion = F.get_model('DatasetVersion')
    v1_row = DatasetVersion.objects.get(id=v1.id)
    v2_row = DatasetVersion.objects.get(id=v2.id)
    _make_files(v1_row, ['a.txt', 'b.txt'])
    _make_files(v2_row, ['a.png', 'b.png', 'c.png', 'd.png', 'e.png'])

    detail = ds_svc.get_dataset_detail(F.actor(410), v1.dataset_id)
    assert detail['latest_version_id'] == str(v2.id)
    assert detail['latest_version_number'] == 'v2'
    assert detail['latest_file_count'] == 5
    assert detail['latest_sample_count'] == 5
    assert detail['latest_created_at'] == v2_row.created_at.isoformat()
    # 测试 facade 的 host_get_user_summary 返回 username=user-{id}
    assert detail['latest_created_by_name'] == 'user-410'
    assert detail['total_size_bytes'] == 30


@pytest.mark.django_db(transaction=True)
def test_detail_latest_prefers_main_head_over_newest_created():
    """验证概览 latest 字段优先取 main 分支 head，而非 created_at 最新的版本。"""
    F.make_user_pool(user_id=411, total=None)
    project = F.make_project(owner_user_id=411, pool_total='100')

    from backend.services import dataset as ds_svc

    v1 = ds_svc.create_dataset(
        F.actor(411), project_id=str(project.id), name='p09-ds-head',
        version='v1', content_hash='c' * 64,
    )
    # 先建 main（head=v1），再从 main 分出 dev；v2 在 dev 上创建，
    # created_at 最新，但 main head 仍是 v1 → 概览应展示 main head(v1)。
    ds_svc.create_branch(
        F.actor(411), v1.dataset_id, 'main', parent_version_id=v1.id,
    )
    dev = ds_svc.create_branch(F.actor(411), v1.dataset_id, 'dev')
    v2 = ds_svc.create_dataset_version(
        F.actor(411), dataset_id=v1.dataset_id, version='v2',
        content_hash='d' * 64, branch_id=dev['id'],
    )
    assert v2.id != v1.id

    detail = ds_svc.get_dataset_detail(F.actor(411), v1.dataset_id)
    assert detail['latest_version_id'] == str(v1.id)
    assert detail['latest_version_number'] == 'v1'


@pytest.mark.django_db(transaction=True)
def test_create_first_branch_with_non_main_name_is_renamed_to_main():
    """回归：首个分支名非 main 时曾在数据事务内调用日志，被 SDK 守卫
    拒绝后误报『分支创建冲突』。修复后重命名日志在事务提交后记录。
    """
    F.make_user_pool(user_id=415, total=None)
    project = F.make_project(owner_user_id=415, pool_total='100')

    from backend.services import dataset as ds_svc

    v1 = ds_svc.create_dataset(
        F.actor(415), project_id=str(project.id), name='p09-ds-first-branch',
        version='v1', content_hash='f' * 64,
    )
    branch = ds_svc.create_branch(F.actor(415), v1.dataset_id, 'dev')
    assert branch['name'] == 'main'


@pytest.mark.django_db(transaction=True)
def test_detail_without_versions_returns_empty_latest_fields():
    """验证无版本数据集的 latest_* 字段返回空值而非报错。"""
    F.make_user_pool(user_id=412, total=None)
    project = F.make_project(owner_user_id=412, pool_total='100')

    Dataset = F.get_model('Dataset')
    empty = Dataset.objects.create(
        id=uuid.uuid4(), project_id=project.id, name='p09-ds-empty', archived=False,
    )

    from backend.services import dataset as ds_svc

    detail = ds_svc.get_dataset_detail(F.actor(412), str(empty.id))
    assert detail['latest_version_id'] == ''
    assert detail['latest_version_number'] == ''
    assert detail['latest_file_count'] == 0
    assert detail['latest_created_at'] is None
    assert detail['latest_created_by_name'] == ''


@pytest.mark.django_db(transaction=True)
def test_detail_denies_non_member():
    """验证非项目成员读取数据集详情被 IDORError 拒绝。"""
    F.make_user_pool(user_id=413, total=None)
    F.make_user_pool(user_id=414, total=None)
    project = F.make_project(owner_user_id=413, pool_total='100')

    from backend.exceptions import IDORError
    from backend.services import dataset as ds_svc

    v1 = ds_svc.create_dataset(
        F.actor(413), project_id=str(project.id), name='p09-ds-idor',
        version='v1', content_hash='e' * 64,
    )
    with pytest.raises(IDORError):
        ds_svc.get_dataset_detail(F.actor(414), v1.dataset_id)


@pytest.mark.django_db(transaction=True)
def test_user_display_name_resolution():
    """验证用户显示名解析：有效 id 返回 username，空值/0 返回空串。"""
    from backend.services import dataset as ds_svc

    assert ds_svc.user_display_name(7) == 'user-7'
    assert ds_svc.user_display_name(None) == ''
    assert ds_svc.user_display_name('') == ''
    assert ds_svc.user_display_name(0) == ''


@pytest.mark.django_db(transaction=True)
def test_user_display_names_uses_one_host_batch(monkeypatch):
    """版本列表中的创建者名称必须通过一次 users port 调用批量解析。"""
    import backend
    from backend.services import dataset as ds_svc

    calls = []

    def get_summaries(user_ids):
        """返回按 username/real_name 优先的显示名映射。"""
        calls.append(tuple(user_ids))
        return {
            7: {'username': 'creator-7'},
            8: {'real_name': 'creator-8'},
        }

    monkeypatch.setattr(backend, 'get_user_summaries', get_summaries)

    assert ds_svc.user_display_names((7, 8, 7, None, 0, 'bad')) == {
        7: 'creator-7',
        8: 'creator-8',
    }
    assert calls == [(7, 8)]


@pytest.mark.django_db(transaction=True)
def test_detail_http_exposes_latest_fields():
    """验证详情 HTTP 端点透出 latest_* 概览字段。"""
    user, token = bootstrap_super_admin(username='sb-p09-detail')
    F.make_user_pool(user_id=user.id, total=None)
    project = F.make_project(owner_user_id=user.id, pool_total='100')

    from backend.services import dataset as ds_svc

    v1 = ds_svc.create_dataset(
        F.actor(user.id), project_id=str(project.id), name='p09-http-ds',
        version='v1', content_hash='a1' * 32, total_size_bytes=5,
    )
    v2 = ds_svc.create_dataset_version(
        F.actor(user.id), dataset_id=v1.dataset_id, version='v2',
        content_hash='b1' * 32, total_size_bytes=5,
    )
    DatasetVersion = F.get_model('DatasetVersion')
    v2_row = DatasetVersion.objects.get(id=v2.id)
    _make_files(v2_row, ['x.png', 'y.png'])

    client = Client()
    resp = get_with_token(client, f"/api/plugins/training-core/datasets/{v1.dataset_id}", token=token)
    _require_http_auth_backend(resp)
    assert resp.status_code == 200, resp.content
    body = resp.json()['data']
    assert body['latest_version_id'] == str(v2.id)
    assert body['latest_version_number'] == 'v2'
    assert body['latest_file_count'] == 2
    assert body['latest_sample_count'] == 2
    assert body['latest_created_at'] == v2_row.created_at.isoformat()
    assert body['latest_created_by_name']


@pytest.mark.django_db(transaction=True)
def test_versions_http_rows_include_created_by_name():
    """验证版本列表 HTTP 行包含创建者名称与文件计数。"""
    user, token = bootstrap_super_admin(username='sb-p09-versions')
    F.make_user_pool(user_id=user.id, total=None)
    project = F.make_project(owner_user_id=user.id, pool_total='100')

    from backend.services import dataset as ds_svc

    v1 = ds_svc.create_dataset(
        F.actor(user.id), project_id=str(project.id), name='p09-http-versions',
        version='v1', content_hash='a2' * 32,
    )
    _make_files(F.get_model('DatasetVersion').objects.get(id=v1.id), ['sample.jsonl'])

    client = Client()
    resp = get_with_token(
        client,
        f"/api/plugins/training-core/projects/{project.id}/datasets/{v1.dataset_id}/versions",
        token=token,
    )
    _require_http_auth_backend(resp)
    assert resp.status_code == 200, resp.content
    rows = resp.json()['data']['list']
    assert len(rows) == 1
    assert rows[0]['created_by_id'] == user.id
    assert rows[0]['created_by_name'] == user.userName
    assert rows[0]['file_count'] == 1
    assert rows[0]['sample_count'] is None


@pytest.mark.django_db(transaction=True)
def test_detail_http_denies_non_member_even_with_plugin_permission():
    """验证持有插件权限但非项目成员的用户仍被 403 拒绝（对象级授权优先）。"""
    owner, _ = bootstrap_super_admin(username='sb-p09-detail-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')

    from backend.services import dataset as ds_svc

    v1 = ds_svc.create_dataset(
        F.actor(owner.id), project_id=str(project.id), name='p09-http-idor',
        version='v1', content_hash='a3' * 32,
    )

    outsider, outsider_token = bootstrap_plain_user('sb-p09-detail-outsider')
    grant_permissions(outsider, ('plugin.training-core.dataset.read',))

    client = Client()
    resp = get_with_token(client, f"/api/plugins/training-core/datasets/{v1.dataset_id}", token=outsider_token)
    _require_http_auth_backend(resp)
    assert resp.status_code == 403, resp.content
