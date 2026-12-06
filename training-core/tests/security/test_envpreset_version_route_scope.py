"""环境预设版本空页的路由项目归属回归。"""
from __future__ import annotations

import uuid
import pytest
from django.test import Client
import training_core_test_factories as F
from training_core_test_security import bootstrap_plain_user, bootstrap_super_admin, grant_permissions, get_with_token

pytestmark = [pytest.mark.security, pytest.mark.django_db(transaction=True)]

@pytest.fixture(autouse=True)
def declared_plugin(monkeypatch: pytest.MonkeyPatch, settings) -> None:
    """绑定插件声明的数据与权限端口。"""
    settings.CACHES = {'default': {'BACKEND': 'django.core.cache.backends.locmem.LocMemCache', 'LOCATION': 'env-preset-scope'}}
    from django.core.cache import cache
    cache.clear()
    F.bind_declared_worker_plugin(monkeypatch)

@pytest.mark.parametrize('empty', [True, False])
@pytest.mark.parametrize('page', [1, 999])
def test_wrong_project_rejected_for_empty_or_out_of_range_page(empty: bool, page: int) -> None:
    """管理员的空集合和越界页均不能跳过资源路由绑定。"""
    owner, token = bootstrap_super_admin(username=f'p07-route-{empty}-{page}')
    grant_permissions(owner, ('plugin.training-core.env.read',))
    F.make_user_pool(user_id=owner.id, total=None)
    first = F.make_project(owner_user_id=owner.id, pool_total='100')
    second = F.make_project(owner_user_id=owner.id, pool_total='100')
    EnvPreset = F.get_model('EnvPreset')
    from backend.services import envpreset as service
    from backend.exceptions import ValidationError
    if empty:
        preset_id = str(EnvPreset.objects.create(id=uuid.uuid4(), project_id=first.id, name='Empty').id)
    else:
        dto = service.create_env_preset(F.actor(owner.id), project_id=str(first.id), name='Docker', kind='docker', spec_json={'image': 'scope:1'}, idempotency_key=f'scope-{page}')
        preset_id = dto.preset_id
    with pytest.raises(ValidationError, match='不属于指定项目'):
        service.list_preset_versions(F.actor(owner.id), preset_id, project_id=str(second.id), page=page)
    response = get_with_token(Client(), f'/api/plugins/training-core/projects/{second.id}/env-presets/{preset_id}/versions?page={page}', token=token)
    assert response.status_code == 400, response.content
    assert response.json()['status'] == 0
    assert response.json()['code'] == 'training.validation_error'
    data = response.json().get('data')
    assert not isinstance(data, dict) or ('list' not in data and 'total' not in data)

def test_correct_empty_scope_and_three_role_permissions() -> None:
    """正确空页可读，普通成员可读，非成员和无权限用户被拒绝。"""
    owner, admin_token = bootstrap_super_admin(username='p07-route-owner')
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    EnvPreset = F.get_model('EnvPreset')
    ProjectMember = F.get_model('ProjectMember')
    preset = EnvPreset.objects.create(id=uuid.uuid4(), project_id=project.id, name='Empty')
    member, member_token = bootstrap_plain_user(username='p07-route-member')
    outsider, outsider_token = bootstrap_plain_user(username='p07-route-outsider')
    _, denied_token = bootstrap_plain_user(username='p07-route-denied')
    grant_permissions(member, ('plugin.training-core.env.read',))
    grant_permissions(outsider, ('plugin.training-core.env.read',))
    ProjectMember.objects.create(project_id=project.id, user_id=member.id, role='viewer')
    url = f'/api/plugins/training-core/projects/{project.id}/env-presets/{preset.id}/versions'
    for token in [admin_token, member_token]:
        response = get_with_token(Client(), url, token=token)
        assert response.status_code == 200
        assert response.json()['status'] == 1
        assert response.json()['data']['list'] == []
    for token in [outsider_token, denied_token]:
        response = get_with_token(Client(), url, token=token)
        assert response.status_code == 403
        assert response.json()['status'] == 0
