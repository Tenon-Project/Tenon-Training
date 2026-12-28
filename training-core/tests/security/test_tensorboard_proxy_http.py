"""TensorBoard 本地服务代理的真实 HTTP 安全回归。"""
from __future__ import annotations

import importlib
from types import SimpleNamespace
from urllib.parse import urlsplit

import pytest
from django.test import Client

import training_core_test_factories as F
from training_core_test_security import bootstrap_plain_user, get_with_token, grant_permissions, post_json


def _runtime_service():
    """返回真实插件路由读取实例的 backend 模块。"""
    return importlib.import_module('plugins.training-core.backend')


class _ProxyPlugin(F.DeclaredWorkerPlugin):
    """真实 HTTP 路由使用的宿主端口替身。"""

    def __init__(self) -> None:
        super().__init__()
        self.running = True
        self.proxied: list[dict[str, object]] = []

    def host_enqueue_task(
        self,
        _queue: str,
        _task_type: str,
        _payload: dict[str, object],
        idempotency_key: str | None = None,
    ) -> str:
        """模拟会话准备任务入队。"""
        return str(idempotency_key or 'task')

    def host_get_local_service_status(self, service_id: str) -> object:
        """返回运行中的 TensorBoard 服务。"""
        return SimpleNamespace(service_id=service_id, port=34567, pid=4321, running=self.running)

    def host_proxy_local_service(self, service_id: str, **kwargs: object) -> object:
        """返回固定 TensorBoard HTML。"""
        self.proxied.append({'service_id': service_id, **kwargs})
        return SimpleNamespace(
            status_code=200,
            headers=(('Content-Type', 'text/html; charset=utf-8'),),
            content=b'<html>tensorboard-proxy-ok</html>',
        )

    def host_stop_local_service(self, _service_id: str) -> bool:
        """停止本地服务并把状态置为未运行。"""
        self.running = False
        return True

    def host_get_user_account_status(self, user_id: int) -> dict[str, object]:
        """返回激活状态的替身用户账户信息。"""
        return {'user_id': user_id, 'is_active': True, 'email': ''}


@pytest.mark.django_db(transaction=True)
def test_tensorboard_proxy_uses_short_lived_ticket_and_scoped_cookie(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """iframe 代理只接受短期票据，后续资源请求使用路径限定 HttpOnly Cookie。"""
    owner, owner_token = bootstrap_plain_user(username='tb-proxy-owner')
    grant_permissions(owner, (
        'plugin.training-core.tensorboard.read',
        'plugin.training-core.tensorboard.admin',
    ))
    F.make_user_pool(user_id=owner.id, total=None)
    project = F.make_project(owner_user_id=owner.id, pool_total='100')
    experiment = F.make_experiment(project_id=project.id, created_by_id=owner.id)
    env_version = F.make_env_preset_version(project_id=project.id, created_by_id=owner.id)
    service = _runtime_service()
    plugin = F.bind_declared_data_context(F.bind_sdk_context(_ProxyPlugin()))
    monkeypatch.setattr(service, '_get_plugin', lambda: plugin)
    api_module = importlib.import_module(
        'plugins.training-core.backend.api.tensorboard_session'
    )
    monkeypatch.setattr(api_module, '_require_plugin', lambda: plugin)
    from backend.services.submission import SubmissionService

    submitted = SubmissionService.submit(
        F.actor(owner.id),
        F.make_job_spec(
            project_id=project.id,
            experiment_id=experiment.id,
            env_version_id=env_version.id,
        ),
    )
    job_id = str(submitted.job_id)

    create_response = post_json(
        Client(),
        f'/api/plugins/training-core/projects/{project.id}/tensorboard-sessions/create',
        {
            'job_id': job_id,
            'logdir_object_prefix': f'tb-events/{job_id}/',
            'expires_seconds': 3600,
        },
        token=owner_token,
    )
    assert create_response.status_code == 200, create_response.content
    session = create_response.json()['data']
    F.get_model('TensorBoardSession').objects.filter(id=session['id']).update(status='active')

    ticket_response = post_json(
        Client(),
        f'/api/plugins/training-core/tensorboard-sessions/{session["id"]}/proxy-ticket',
        {},
        token=owner_token,
    )
    assert ticket_response.status_code == 200, ticket_response.content
    ticket = ticket_response.json()['data']
    parsed_ticket_url = urlsplit(ticket['proxy_url'])

    iframe_client = Client()
    first = iframe_client.get(ticket['proxy_url'])
    assert first.status_code == 200, first.content
    assert first.content == b'<html>tensorboard-proxy-ok</html>'
    assert ticket['cookie_name'] in first.cookies
    assert first.cookies[ticket['cookie_name']]['httponly'] is True
    assert first.cookies[ticket['cookie_name']]['path'].endswith(f'/{session["id"]}/proxy/')

    second = iframe_client.get(f'{parsed_ticket_url.path}data/environment')
    assert second.status_code == 200, second.content
    assert plugin.proxied[-1]['path'].endswith('/proxy/data/environment')
    assert ticket['cookie_name'] in second.cookies
    assert second.cookies[ticket['cookie_name']]['max-age'] == 30 * 60

    posted = iframe_client.post(
        f'{parsed_ticket_url.path}data/plugin/hparams/session_groups',
        data=b'{"experiment_name":"demo"}',
        content_type='application/json',
    )
    assert posted.status_code == 200, posted.content
    assert plugin.proxied[-1]['body'] == b'{"experiment_name":"demo"}'
    assert ('Content-Type', 'application/json') in plugin.proxied[-1]['headers']

    rejected = Client().get(f'{parsed_ticket_url.path}?proxy_token=tbp_invalid')
    assert rejected.status_code == 403, rejected.content

    outsider, outsider_token = bootstrap_plain_user(username='tb-proxy-outsider')
    grant_permissions(outsider, ('plugin.training-core.tensorboard.read',))
    denied = get_with_token(
        Client(),
        f'/api/plugins/training-core/tensorboard-sessions/{session["id"]}/proxy-info',
        token=outsider_token,
    )
    assert denied.status_code == 403, denied.content
