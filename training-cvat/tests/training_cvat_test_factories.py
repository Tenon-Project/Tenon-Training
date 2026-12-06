from __future__ import annotations

from collections.abc import Mapping
from types import SimpleNamespace


def actor(user_id: int, *, is_superuser: bool = False):
    from backend.dtos import ActorContext

    return ActorContext(user_id=user_id, username=f'user{user_id}', is_superuser=is_superuser)


class FakePluginService:
    def __init__(self, *, member_user_ids=(1,)):
        self.member_user_ids = set(member_user_ids)
        self.secrets = {}
        self.deleted_secrets = []
        self.api_calls = []
        self.authenticated_requests = []
        self.audits = []

    def call_plugin_api(self, target_plugin_id, api_name, actor, project_id):
        self.api_calls.append((target_plugin_id, api_name, actor, str(project_id)))
        actor_payload = actor if isinstance(actor, Mapping) else {}
        user_id = int(actor_payload.get('user_id', 0) or 0)
        if user_id not in self.member_user_ids and not bool(actor_payload.get('is_superuser', False)):
            raise PermissionError('not a project member')
        return {'id': str(project_id), 'name': 'Training project'}

    def host_store_secret(self, namespace, key, value, **kwargs):
        self.secrets[(namespace, key)] = value
        return {
            'secret_ref': f'plugin-secret://training-cvat/{namespace}/{key}',
            **kwargs,
        }

    def host_delete_secret(self, namespace, key):
        self.deleted_secrets.append((namespace, key))
        return self.secrets.pop((namespace, key), None) is not None

    def host_authenticated_http_request(self, **kwargs):
        self.authenticated_requests.append(kwargs)
        raise AssertionError('测试未配置认证 HTTP 响应')

    def write_audit(self, user, action, module='', content=''):
        self.audits.append((user, action, module, content))
        return True


def connection_command(**overrides):
    values = {
        'name': 'Primary CVAT',
        'base_url': 'http://cvat.internal:8080',
        'token': 'top-secret-token',
        'organization_slug': 'vision-team',
        'enabled': True,
    }
    values.update(overrides)
    return SimpleNamespace(**values)
