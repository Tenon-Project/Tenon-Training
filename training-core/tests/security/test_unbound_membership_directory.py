"""成员同步对「项目未绑定托管仓库」的处理。

仓库由系统随项目自动开通；开通失败（或项目还没走完开通）时项目会长期没有
仓库。成员同步必须把这种情况当作「无成员可同步」幂等返回，不能抛错——
否则 Workspace 的同步 Worker 会进入死信循环，每个 reconcile 周期刷一次
ERROR traceback。
"""
from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest

from src.plugin_sdk.data import CreateRecord
from src.plugin_sdk.testing import FakeHost

from backend.model_definitions import DATABASE_MODELS_BY_NAME


OWNER_ID = 7
_MODELS = ('Project', 'ProjectMember', 'CodeRepository', 'JobOutboxEvent')


@pytest.fixture()
def source(monkeypatch):
    """夹具：按模型声明构建 FakeHost 并绑定 training-workspace 调用方身份。"""
    from backend.services import _auth, scm_membership

    host = FakeHost(plugin_id='training-core')
    for name in _MODELS:
        model = DATABASE_MODELS_BY_NAME[name]
        access = model['access']
        host.declare_model(
            name,
            fields={key: value['type'] for key, value in model['fields'].items()},
            operations=tuple(access['operations']),
            readable_fields=tuple(access['readable_fields']),
            writable_fields=tuple(access['writable_fields']),
            filters={key: tuple(value) for key, value in access['filters'].items()},
            ordering=tuple(access['ordering']),
            version_field=access['concurrency']['version_field'],
            idempotency_field=access['concurrency']['idempotency_field'],
            defaults={
                key: {} if value['default'] == '{}' else value['default']
                for key, value in model['fields'].items() if 'default' in value
            },
            auto_now_fields=tuple(key for key, value in model['fields'].items() if value.get('auto_now')),
            auto_now_add_fields=tuple(
                key for key, value in model['fields'].items() if value.get('auto_now_add')
            ),
        )
    data = host.context().data
    monkeypatch.setattr(
        scm_membership, '_get_plugin', lambda: SimpleNamespace(ctx=SimpleNamespace(data=data)),
    )
    monkeypatch.setattr(_auth, '_current_caller_plugin_id', lambda: 'training-workspace')
    return scm_membership, data


def _project(data, *, slug: str = 'demo'):
    """在指定数据客户端上创建一个成员版本为 3 的演示项目。"""
    return data.repository('Project').create(CreateRecord({
        'name': 'Demo', 'slug': slug, 'owner_user_id': OWNER_ID,
        'budget_source_user_id': OWNER_ID, 'created_by_id': OWNER_ID,
        'membership_version': 3,
    }), idempotency_key=f'project-{slug}')


def test_unbound_project_returns_empty_directory_instead_of_raising(source):
    """未绑定托管仓库的项目返回空成员目录，并保留真实成员版本。"""
    module, data = source
    project = _project(data)
    data.repository('ProjectMember').create(CreateRecord({
        'project_id': project.key.id, 'user_id': OWNER_ID, 'role': 'owner',
    }), idempotency_key='member-owner')
    result = module.scm_membership_user_ids({'project_id': project.key.id})
    assert result == {
        'project_id': project.key.id,
        'membership_version': 3,
        'user_ids': [],
    }


def test_unbound_response_is_idempotent(source):
    """重复调用必须返回同一结果，不能因首次调用改变状态。"""
    module, data = source
    project = _project(data)
    first = module.scm_membership_user_ids({'project_id': project.key.id})
    second = module.scm_membership_user_ids({'project_id': project.key.id})
    assert first == second


def test_bound_project_returns_members(source):
    """已绑定托管仓库时正常返回成员目录（原行为不回退）。"""
    module, data = source
    project = _project(data)
    data.repository('ProjectMember').create(CreateRecord({
        'project_id': project.key.id, 'user_id': OWNER_ID, 'role': 'owner',
    }), idempotency_key='member-owner')
    data.repository('CodeRepository').create(CreateRecord({
        'external_id': str(uuid4()), 'project_id': project.key.id,
        'url': 'ssh://git@git.example.test/team/demo.git',
        'default_branch': 'main', 'credential_ref': '', 'webhook_secret_ref': '',
        'status': 'active', 'created_by_id': OWNER_ID,
    }), idempotency_key='repository')
    result = module.scm_membership_user_ids({'project_id': project.key.id})
    assert result['user_ids'] == [OWNER_ID]
    assert result['membership_version'] == 3


def test_unknown_project_still_raises_not_found(source):
    """未知项目仍要报错：静默返回空目录会掩盖调用方的 IDOR/错项目。"""
    from backend.exceptions import NotFound

    module, data = source
    with pytest.raises(NotFound):
        module.scm_membership_user_ids({'project_id': str(uuid4())})


def test_unbound_project_snapshot_still_rejects(source):
    """单用户快照对未绑定项目必须拒绝（安全契约，不允许误赋权）。

    收敛由 Workspace 的 Worker 把该拒绝识别为 unbound 完成，不能在这里
    降级成撤权返回——那会让未托管项目看起来「已处理」。
    """
    from backend.exceptions import NotFound

    module, data = source
    project = _project(data)
    with pytest.raises(NotFound):
        module.scm_membership_snapshot({'project_id': project.key.id, 'user_id': OWNER_ID})


def test_bound_project_snapshot_returns_admin_for_owner(source):
    """已绑定项目的负责人仍是 admin（原语义不回退）。"""
    module, data = source
    project = _project(data)
    data.repository('CodeRepository').create(CreateRecord({
        'external_id': str(uuid4()), 'project_id': project.key.id,
        'url': 'ssh://git@git.example.test/team/demo.git',
        'default_branch': 'main', 'credential_ref': '', 'webhook_secret_ref': '',
        'status': 'active', 'created_by_id': OWNER_ID,
    }), idempotency_key='repository')
    result = module.scm_membership_snapshot({'project_id': project.key.id, 'user_id': OWNER_ID})
    assert result['desired_role'] == 'admin'
    assert result['membership_version'] == 3
