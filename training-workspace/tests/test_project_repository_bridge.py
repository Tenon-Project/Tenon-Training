from copy import deepcopy
from uuid import uuid4

import pytest

from src.plugin_sdk.errors import PluginPermissionError, PluginValidationError


def specification(*, has_remote=False):
    return {'operation_id': str(uuid4()), 'generation': 1, 'claim_version': 2, 'project_id': str(uuid4()),
        'repository_id': str(uuid4()), 'repository_name': 'classifier', 'description': 'Image classification',
        'project_display_name': 'Vision', 'default_branch': 'main', 'actor_user_id': 7,
        'membership_version': 3, 'members': [{'user_id': 7, 'role': 'admin'}, {'user_id': 8, 'role': 'read'}], 'has_remote': has_remote}


class Plugin:
    def __init__(self, spec):
        self.spec = spec
        self.calls = []
        self.tasks = []
        self.members = []

    def call_plugin_api(self, target, api, payload):
        assert target == 'training-core' and api == 'training.code_repository.provisioning_spec'
        assert payload == {key: self.spec[key] for key in ('operation_id', 'generation', 'claim_version')}
        return deepcopy(self.spec)

    def host_call_scm_provider(self, operation, payload):
        self.calls.append((operation, payload))
        if operation == 'repository.create':
            return {'owner_plugin_id': 'training-workspace', 'project_id': self.spec['project_id'],
                'code_repository_id': self.spec['repository_id'], 'organization_name': 'vision', 'repository_name': 'classifier',
                'default_branch': 'main', 'https_clone_url': 'https://git.example.test/vision/classifier.git',
                'ssh_clone_url': 'ssh://git@git.example.test:443/vision/classifier.git', 'state': 'active',
                'last_commit': '', 'webhook_ready': True}
        if operation == 'repository.capabilities':
            return {'project_id': self.spec['project_id'], 'available': True}
        assert operation == 'membership.progress'
        offset = (payload['page'] - 1) * 200
        return {'project_id': self.spec['project_id'], 'page': payload['page'], 'total': len(self.members),
            'members': deepcopy(self.members[offset:offset + 200])}

    def host_enqueue_task(self, *args, **kwargs):
        self.tasks.append((args, kwargs))


def environment(monkeypatch, *, has_remote=False):
    from backend.services import project_repository_bridge as service

    spec = specification(has_remote=has_remote)
    plugin = Plugin(spec)
    monkeypatch.setattr(service, 'get_caller_plugin_id', lambda: 'training-core')
    monkeypatch.setattr(service, 'get_actor_user_id', lambda default=None: 7)
    monkeypatch.setattr(service, 'get_invocation_project_ids', lambda: (spec['project_id'],))
    monkeypatch.setattr(service, 'get_plugin', lambda _id: plugin)
    payload = {key: spec[key] for key in ('operation_id', 'generation', 'claim_version')}
    return service, plugin, payload


def test_provision_only_calls_scm_and_never_creates_session_or_runtime(monkeypatch):
    service, plugin, payload = environment(monkeypatch)
    result = service.public_call('provision', payload)
    assert set(result) == {'project_id', 'repository_id', 'url', 'web_url', 'default_branch'}
    assert result['repository_id'] == plugin.spec['repository_id']
    assert result['web_url'] == 'https://git.example.test/vision/classifier'
    assert [item[0] for item in plugin.calls] == ['repository.create']
    assert plugin.calls[0][1]['actor'] == {'user_id': 7}
    assert not plugin.tasks


def test_sync_waits_for_applied_version_and_current_role_not_desired_version_alone(monkeypatch):
    service, plugin, payload = environment(monkeypatch, has_remote=True)
    plugin.members = [
        {'user_id': 7, 'version': 3, 'synced_version': 3, 'role': 'admin', 'state': 'synced'},
        {'user_id': 8, 'version': 3, 'synced_version': 0, 'role': 'read', 'state': 'pending'},
    ]
    assert service.public_call('synchronize', payload)['ready'] is False
    plugin.members[1].update(synced_version=3, state='synced', role='write')
    assert service.public_call('synchronize', payload)['ready'] is False
    plugin.members[1]['role'] = 'read'
    assert service.public_call('synchronize', payload)['ready'] is True
    assert plugin.tasks


def test_removed_native_member_must_also_finish_revocation(monkeypatch):
    service, plugin, payload = environment(monkeypatch, has_remote=True)
    plugin.members = [{'user_id': row['user_id'], 'version': 3, 'synced_version': 3, 'role': row['role'], 'state': 'synced'} for row in plugin.spec['members']]
    plugin.members.append({'user_id': 9, 'version': 3, 'synced_version': 2, 'role': 'removed', 'state': 'pending'})
    assert not service.public_call('synchronize', payload)['ready']
    plugin.members[-1].update(synced_version=3, state='synced')
    assert service.public_call('synchronize', payload)['ready']


@pytest.mark.parametrize('changed', ['caller', 'actor', 'project_scope'])
def test_bridge_rejects_untrusted_or_cross_scope_identity_before_scm(monkeypatch, changed):
    service, plugin, payload = environment(monkeypatch)
    if changed == 'caller':
        monkeypatch.setattr(service, 'get_caller_plugin_id', lambda: 'other-plugin')
    elif changed == 'actor':
        monkeypatch.setattr(service, 'get_actor_user_id', lambda default=None: 8)
    else:
        monkeypatch.setattr(service, 'get_invocation_project_ids', lambda: (str(uuid4()),))
    with pytest.raises(PluginPermissionError):
        service.public_call('provision', payload)
    assert not plugin.calls


@pytest.mark.parametrize('extra', ['actor_user_id', 'project_id', 'is_superuser', 'repository_name'])
def test_bridge_cannot_accept_replacement_identity_or_intent_fields(monkeypatch, extra):
    service, plugin, payload = environment(monkeypatch)
    with pytest.raises(PluginValidationError):
        service.public_call('provision', {**payload, extra: 'replacement'})
    assert not plugin.calls


class TestProvisionCloneUrlPortableWiring:
    """SCM 建库返回的 clone URL 校验透传 allow_portable_e2e_http 开关。

    provisioning 与 editor 已接入开关（详见 test_external_url_portable_e2e.py），
    bridge 是 SCM provider 创建仓库后的第三处 Git clone URL 校验点；不接入
    则 portable 验收栈（Gitea 高端口临时域名）在此 fail-closed 拒绝。
    """

    PORTABLE_HTTPS = 'http://workspace-0123456789ab.localhost:55312/vision/classifier.git'
    PORTABLE_SSH = 'ssh://git@workspace-0123456789ab.localhost:2222/vision/classifier.git'

    @classmethod
    def _clone_urls_patch(cls, plugin, https_url, ssh_url):
        original = plugin.host_call_scm_provider

        def patched(operation, payload):  # type: ignore[no-untyped-def]
            result = original(operation, payload)
            if operation == 'repository.create':
                # 克隆原结果只替换两个 URL 键：_REMOTE_FIELDS 校验要求完整键集。
                result = dict(result)
                result['https_clone_url'] = https_url
                result['ssh_clone_url'] = ssh_url
            return result

        plugin.host_call_scm_provider = patched

    def test_off_rejects_high_port_clone_url_from_scm(self, monkeypatch):
        service, plugin, payload = environment(monkeypatch)
        self._clone_urls_patch(plugin, self.PORTABLE_HTTPS, self.PORTABLE_SSH)
        monkeypatch.setattr(service, 'is_portable_e2e_git_http_enabled', lambda plugin: False)
        with pytest.raises(PluginValidationError):
            service.public_call('provision', payload)

    def test_on_accepts_exact_temporary_high_port_clone_url(self, monkeypatch):
        service, plugin, payload = environment(monkeypatch)
        self._clone_urls_patch(plugin, self.PORTABLE_HTTPS, self.PORTABLE_SSH)
        monkeypatch.setattr(service, 'is_portable_e2e_git_http_enabled', lambda plugin: True)
        result = service.public_call('provision', payload)
        assert result['url'] == self.PORTABLE_SSH
        assert result['web_url'] == 'http://workspace-0123456789ab.localhost:55312/vision/classifier'

    def test_on_still_rejects_lookalike_clone_url(self, monkeypatch):
        service, plugin, payload = environment(monkeypatch)
        self._clone_urls_patch(
            plugin,
            'http://workspace-0123456789ab.localhost.evil.com:55312/vision/classifier.git',
            self.PORTABLE_SSH,
        )
        monkeypatch.setattr(service, 'is_portable_e2e_git_http_enabled', lambda plugin: True)
        with pytest.raises(PluginValidationError):
            service.public_call('provision', payload)
