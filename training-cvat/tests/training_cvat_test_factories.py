"""training-cvat 测试的通用工厂与插件服务替身。"""

from __future__ import annotations

from collections.abc import Mapping
from types import SimpleNamespace


def actor(user_id: int, *, is_superuser: bool = False):
    """构造指定用户身份的操作者上下文。"""
    from backend.dtos import ActorContext

    return ActorContext(user_id=user_id, username=f'user{user_id}', is_superuser=is_superuser)


class FakePluginService:
    """记录插件 API、Secret、认证 HTTP 与审计调用的服务替身。"""

    def __init__(self, *, member_user_ids=(1,)):
        """初始化成员集合与各类调用记录容器。"""
        self.member_user_ids = set(member_user_ids)
        self.secrets = {}
        self.deleted_secrets = []
        self.api_calls = []
        self.authenticated_requests = []
        self.audits = []

    def call_plugin_api(self, target_plugin_id, api_name, actor, project_id):
        """校验项目成员身份后返回固定的项目信息。"""
        self.api_calls.append((target_plugin_id, api_name, actor, str(project_id)))
        actor_payload = actor if isinstance(actor, Mapping) else {}
        user_id = int(actor_payload.get('user_id', 0) or 0)
        if user_id not in self.member_user_ids and not bool(actor_payload.get('is_superuser', False)):
            raise PermissionError('not a project member')
        return {'id': str(project_id), 'name': 'Training project'}

    def host_store_secret(self, namespace, key, value, **kwargs):
        """保存 Secret 值并返回引用地址。"""
        self.secrets[(namespace, key)] = value
        return {
            'secret_ref': f'plugin-secret://training-cvat/{namespace}/{key}',
            **kwargs,
        }

    def host_delete_secret(self, namespace, key):
        """删除已存 Secret 并返回是否命中。"""
        self.deleted_secrets.append((namespace, key))
        return self.secrets.pop((namespace, key), None) is not None

    def host_authenticated_http_request(self, **kwargs):
        """记录请求后因测试未配置响应而直接报错。"""
        self.authenticated_requests.append(kwargs)
        raise AssertionError('测试未配置认证 HTTP 响应')

    def write_audit(self, user, action, module='', content=''):
        """记录一条审计条目并返回成功。"""
        self.audits.append((user, action, module, content))
        return True


def connection_command(**overrides):
    """构造默认字段的连接命令，可按需覆盖个别字段。"""
    values = {
        'name': 'Primary CVAT',
        'base_url': 'http://cvat.internal:8080',
        'token': 'top-secret-token',
        'organization_slug': 'vision-team',
        'enabled': True,
    }
    values.update(overrides)
    return SimpleNamespace(**values)
