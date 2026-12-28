"""Model Registry 乐观并发控制的真实 HTTP 安全回归。"""
from __future__ import annotations

import importlib
import uuid

import pytest
from django.test import Client

import training_core_test_factories as F
from training_core_test_security import bootstrap_plain_user, get_with_token, grant_permissions, post_json

@pytest.fixture(autouse=True)
def _bind_model_registry_declared_data(monkeypatch: pytest.MonkeyPatch):
    """把模型注册服务绑定到声明数据 worker 插件并接入审批客户端。

    Returns:
        已绑定的 worker 插件实例。
    """
    plugin = F.bind_declared_worker_plugin(monkeypatch)
    from training_core_approval_fixtures import bind_review_client
    bind_review_client(plugin.ctx)
    canonical = importlib.import_module(
        'plugins.training-core.backend.services.model_registry',
    )
    from backend.services import model_registry as compatibility

    monkeypatch.setattr(canonical, '_get_plugin', lambda: plugin)
    monkeypatch.setattr(compatibility, '_get_plugin', lambda: plugin)
    return plugin


@pytest.mark.django_db(transaction=True)
def test_model_update_http_requires_current_revision() -> None:
    """公开更新接口必须拒绝缺失或陈旧的 expected_updated_at。"""
    user, token = bootstrap_plain_user(username='model-registry-optimistic')
    grant_permissions(user, ('plugin.training-core.model.write',))
    project = F.make_project(owner_user_id=user.id, pool_total='100')
    from backend.services import model_registry

    created = model_registry.create_registered_model(
        F.actor(user.id),
        str(project.id),
        name='optimistic-model',
    )
    path = f'/api/plugins/training-core/models/{created["id"]}/update'

    missing = post_json(Client(), path, {'description': 'missing'}, token=token)
    assert missing.status_code == 400, missing.content

    updated = post_json(
        Client(),
        path,
        {
            'description': 'updated',
            'expected_updated_at': created['updated_at'],
        },
        token=token,
    )
    assert updated.status_code == 200, updated.content
    assert updated.json()['data']['description'] == 'updated'

    stale = post_json(
        Client(),
        path,
        {
            'description': 'stale',
            'expected_updated_at': created['updated_at'],
        },
        token=token,
    )
    assert stale.status_code == 409, stale.content


@pytest.mark.django_db(transaction=True)
def test_model_registry_child_routes_resolve_project_scope() -> None:
    """按资源 ID 暴露的子路由必须反查项目并完成真实 HTTP 调用。"""
    user, token = bootstrap_plain_user(username='model-registry-child-routes')
    grant_permissions(
        user,
        (
            'plugin.training-core.model.read',
            'plugin.training-core.model.write',
        ),
    )
    project = F.make_project(owner_user_id=user.id, pool_total='100')
    from backend.services import model_registry

    model = model_registry.create_registered_model(
        F.actor(user.id),
        str(project.id),
        name='route-model',
    )
    for invalid in ({'alias': 'candidate'}, {'alias': 'candidate', 'version_id': 'not-a-uuid'}):
        response = post_json(Client(), f'/api/plugins/training-core/models/{model["id"]}/aliases/set', invalid, token=token)
        assert response.status_code == 400, response.content
    version = model_registry.create_model_version(
        F.actor(user.id),
        str(project.id),
        model['id'],
    )
    model_registry.set_alias(
        F.actor(user.id),
        str(project.id),
        model['id'],
        alias='candidate',
        version_id=version['id'],
    )
    model_registry.set_signature(
        F.actor(user.id),
        str(project.id),
        version['id'],
        inputs=[{'name': 'image', 'dtype': 'float32', 'shape': [1, 3, 224, 224]}],
    )
    model_registry.set_model_card(
        F.actor(user.id),
        str(project.id),
        version['id'],
        body_md='# Route model',
    )
    ModelPromotionRequest = F.get_model('ModelPromotionRequest')
    promotion = ModelPromotionRequest.objects.create(
        id=uuid.uuid4(),
        version_id=version['id'],
        registered_model_id=model['id'],
        project_id=project.id,
        from_stage='staging',
        to_stage='prod',
        state='pending',
        requested_by_user_id=user.id,
        idempotency_key='route-promotion',
    )

    paths = (
        f'/api/plugins/training-core/models/{model["id"]}',
        f'/api/plugins/training-core/models/{model["id"]}/versions',
        f'/api/plugins/training-core/model-versions/{version["id"]}',
        f'/api/plugins/training-core/models/{model["id"]}/aliases',
        f'/api/plugins/training-core/model-versions/{version["id"]}/signature',
        f'/api/plugins/training-core/model-versions/{version["id"]}/card',
        f'/api/plugins/training-core/promotion-requests/{promotion.id}',
    )
    for path in paths:
        response = get_with_token(Client(), path, token=token)
        assert response.status_code == 200, f'{path}: {response.content!r}'



@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('action', ['approve', 'reject'])
def test_model_promotion_review_uses_actual_http_reviewer(action: str, monkeypatch) -> None:
    """真实 HTTP 请求必须由独立审批人完成，拒绝请求者借用他人身份。"""
    monkeypatch.setattr('src.apps.core.guard.services.policy.get_preset', lambda: 'standard')
    monkeypatch.setattr('src.apps.core.guard.services.routing.get_preset', lambda: 'standard')
    from src.apps.core.guard.models import GuardRequest, GuardVote

    suffix = uuid.uuid4().hex[:8]
    requester, requester_token = bootstrap_plain_user(username='model-owner-' + suffix)
    reviewer, reviewer_token = bootstrap_plain_user(username='model-reviewer-' + suffix)
    grant_permissions(requester, ('plugin.training-core.model.read', 'plugin.training-core.model.write',
        'plugin.training-core.model.admin', 'approval.review'))
    grant_permissions(reviewer, ('plugin.training-core.model.read', 'plugin.training-core.model.admin', 'approval.review'))
    project = F.make_project(owner_user_id=requester.id, pool_total='100')
    F.get_model('ProjectMember').objects.get_or_create(project_id=project.id, user_id=reviewer.id, defaults={'role': 'admin'})
    from backend.services import model_registry
    model = model_registry.create_registered_model(F.actor(requester.id), str(project.id), name='review-model')
    version = model_registry.create_model_version(F.actor(requester.id), str(project.id), model['id'])

    def detail() -> dict[str, object]:
        """从真实 API 读取模型版本及其最新并发令牌。"""
        response = get_with_token(Client(), f"/api/plugins/training-core/model-versions/{version['id']}", token=requester_token)
        assert response.status_code == 200, response.content
        return response.json()['data']

    key = 'http-promotion-' + uuid.uuid4().hex
    submitted = {}
    for stage in ('dev', 'staging', 'prod'):
        response = post_json(Client(), f"/api/plugins/training-core/model-versions/{version['id']}/transition-stage",
            {'to_stage': stage, 'approval_token': key if stage == 'prod' else '',
             'expected_updated_at': detail()['updated_at']}, token=requester_token)
        assert response.status_code == 200, response.content
        submitted = response.json()['data']
    assert submitted['state'] == 'pending'
    host = GuardRequest.objects.get(id=submitted['approval_id'])
    assert host.payload['owner_plugin_id'] == 'training-core'
    assert host.payload['context']['project_id'] == str(project.id)
    assert host.payload['context']['version_id'] == version['id']
    path = f"/api/plugins/training-core/promotion-requests/{submitted['id']}/{action}"
    body = {'expected_updated_at': submitted['updated_at']}
    if action == 'reject':
        body['reason'] = '质量不达标'
    denied = post_json(Client(), path, body, token=requester_token)
    assert denied.status_code == 403, denied.content
    host.refresh_from_db()
    assert host.status == 'pending' and detail()['stage'] == 'staging'
    result = post_json(Client(), path, body, token=reviewer_token)
    assert result.status_code == 200, result.content
    state = 'approved' if action == 'approve' else 'rejected'
    assert result.json()['data']['state'] == state
    assert result.json()['data']['approved_by_user_id'] == reviewer.id
    host.refresh_from_db()
    assert host.status == state
    assert GuardVote.objects.filter(
        stage__request=host,
        user_id=reviewer.id,
        decision='approve' if action == 'approve' else 'reject',
    ).exists()
    assert detail()['stage'] == ('prod' if action == 'approve' else 'staging')
