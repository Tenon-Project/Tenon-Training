from types import SimpleNamespace

import pytest

from src.plugin_sdk.events import PluginEvent


PROJECT = '123e4567-e89b-12d3-a456-426614174000'


def empty_context():
    """创建空插件上下文，声明测试所需的数据模型"""
    from src.plugin_sdk.testing import FakeHost
    host = FakeHost(plugin_id='training-workspace')
    for name, fields, filters in (
        ('Workspace', {'id': 'uuid', 'project_id': 'uuid', 'owner_user_id': 'int', 'state': 'str', 'deleted_at': 'datetime'}, {'project_id': ('eq',), 'owner_user_id': ('eq',)}),
        ('WorkspaceCodeAccessPolicy', {'id': 'uuid', 'workspace_id': 'uuid', 'project_id': 'uuid', 'owner_user_id': 'int', 'source_version': 'bigint', 'role': 'str', 'applied_version': 'bigint'}, {'project_id': ('eq',), 'owner_user_id': ('eq',)}),
        ('WorkspaceGitBinding', {'id': 'uuid', 'workspace_id': 'uuid', 'project_id': 'uuid', 'code_repository_id': 'uuid', 'deploy_key_state': 'str'}, {'project_id': ('eq',)}),
    ):
        host.declare_model(name, fields=fields, operations=('list',), readable_fields=tuple(fields), writable_fields=(), filters=filters, ordering=('id',))
    return host.context()


def task(**changes):
    """构建成员任务的测试数据"""
    return {'project_id': PROJECT, 'user_id': 42, 'actor_user_id': 7, **changes}


def event(**changes):
    """构建成员角色变更事件的测试数据"""
    return PluginEvent(
        name='training.project.member.role_changed', source_plugin='training-core', timestamp=1770000000,
        data={'project_id': PROJECT, 'user_id': 42, 'role': 'viewer', 'previous_role': 'developer', 'admin_user_id': 7, **changes},
    )


def test_member_event_dispatches_identity_only_and_uses_a_stable_delivery_key(monkeypatch):
    """验证成员事件仅分发身份且使用稳定投递键"""
    from backend.services import scm_membership as module
    queued = []
    monkeypatch.setattr(module, 'get_plugin', lambda _name: SimpleNamespace(host_enqueue_task=lambda *args, **kwargs: queued.append((args, kwargs))))
    module.handle_membership_event(event())
    module.handle_membership_event(event())
    assert queued[0] == queued[1]
    assert queued[0][0] == ('default', module.TASK_TYPE, task())
    assert 'desired_role' not in queued[0][0][2]


@pytest.mark.parametrize('source', ['', 'other-plugin', 'system'])
def test_member_event_rejects_untrusted_sources(source):
    """验证成员事件拒绝不可信源"""
    from backend.services.scm_membership import handle_membership_event
    with pytest.raises(PermissionError):
        handle_membership_event(PluginEvent(name=event().name, source_plugin=source, data=event().data))


@pytest.mark.parametrize('changes', [{'user_id': True}, {'admin_user_id': False}, {'role': 'superuser'}, {'previous_role': []}, {'unexpected': 'secret'}])
def test_member_event_rejects_malformed_payloads(changes):
    """验证成员事件拒绝畸形载荷"""
    from backend.services.scm_membership import handle_membership_event
    with pytest.raises(ValueError):
        handle_membership_event(event(**changes))


def test_member_worker_projects_the_current_role_not_the_historical_event_role():
    """验证成员 Worker 投影当前角色而非历史事件角色"""
    from backend.services.scm_membership import scm_membership_worker
    calls = []
    def api(plugin_id, method, value):
        calls.append(('read', plugin_id, method, value))
        return {'project_id': PROJECT, 'user_id': 42, 'desired_role': 'removed', 'membership_version': 9}
    def provider(operation, value):
        calls.append(('apply', operation, value))
        return {'project_id': PROJECT, 'user_id': 42, 'membership_version': 9, 'ignored': False}
    plugin = SimpleNamespace(call_plugin_api=api, host_call_scm_provider=provider, ctx=empty_context())
    assert scm_membership_worker(plugin, task()) == {'status': 'queued'}
    assert calls[0][2] == 'training.project.scm_membership'
    assert calls[1][1] == 'membership.change'
    assert calls[1][2]['desired_role'] == 'removed'
    assert calls[1][2]['actor_user_id'] == 7


@pytest.mark.parametrize('result', [
    {'project_id': PROJECT, 'user_id': 43, 'desired_role': 'read', 'membership_version': 9},
    {'project_id': PROJECT, 'user_id': 42, 'desired_role': 'admin', 'membership_version': False},
    {'project_id': PROJECT, 'user_id': 42, 'desired_role': 'superuser', 'membership_version': 9},
    {'project_id': PROJECT, 'user_id': 42, 'desired_role': 'read', 'membership_version': 9, 'token': 'secret'},
])
def test_member_worker_rejects_invalid_core_snapshot_before_scm(result):
    """验证成员 Worker 在 SCM 前拒绝无效核心快照"""
    from backend.services.scm_membership import scm_membership_worker
    plugin = SimpleNamespace(call_plugin_api=lambda *_args: result, host_call_scm_provider=lambda *_args: pytest.fail('invalid snapshot must not reach SCM'))
    with pytest.raises(ValueError):
        scm_membership_worker(plugin, task())


def test_project_sync_includes_removed_users_known_only_to_scm():
    """验证项目同步包含仅 SCM 已知的移除用户"""
    from backend.services.scm_membership import scm_project_membership_worker, TASK_TYPE
    queued = []
    plugin = SimpleNamespace(
        ctx=empty_context(),
        host_call_scm_provider=lambda *_args: {'project_id': PROJECT, 'members': [{'user_id': 41, 'membership_version': 8}, {'user_id': 42, 'membership_version': 8}]},
        call_plugin_api=lambda *_args: {'project_id': PROJECT, 'membership_version': 9, 'user_ids': [42, 43]},
        host_enqueue_task=lambda *args, **kwargs: queued.append((args, kwargs)),
    )
    assert scm_project_membership_worker(plugin, {'project_id': PROJECT, 'actor_user_id': 7}) == {'status': 'queued', 'count': 3}
    assert [row[0][2]['user_id'] for row in queued] == [41, 42, 43]
    assert all(row[0][1] == TASK_TYPE for row in queued)
    assert all(row[1]['coalesce_key'] == f'scm-project-member:{PROJECT}:{row[0][2]["user_id"]}:9' for row in queued)


def test_provider_internal_key_error_is_not_misreported_as_an_unbound_project():
    """验证提供方内部 KeyError 不被误报为未绑定项目"""
    from backend.services.scm_membership import scm_project_membership_worker
    def broken(*_args):
        raise KeyError('internal provider defect')
    with pytest.raises(KeyError):
        scm_project_membership_worker(SimpleNamespace(host_call_scm_provider=broken, ctx=empty_context(),
            call_plugin_api=lambda *_args: {'project_id': PROJECT, 'membership_version': 9, 'user_ids': []}),
            {'project_id': PROJECT, 'actor_user_id': 7})


def test_project_reconciliation_does_not_reenqueue_unchanged_versions():
    """验证项目调和不会重新入队未变更的版本"""
    from backend.services.scm_membership import scm_project_membership_worker
    plugin = SimpleNamespace(
        ctx=empty_context(),
        host_call_scm_provider=lambda *_args: {'project_id': PROJECT, 'members': [{'user_id': 42, 'membership_version': 9}]},
        call_plugin_api=lambda *_args: {'project_id': PROJECT, 'membership_version': 9, 'user_ids': [42]},
        host_enqueue_task=lambda *_args, **_kwargs: pytest.fail('unchanged membership must not be requeued'),
    )
    assert scm_project_membership_worker(plugin, {'project_id': PROJECT, 'actor_user_id': 7}) == {'status': 'queued', 'count': 0}


class TestUnboundErrorRecognition:
    """未绑定判定必须覆盖跨插件包装形态，且不得吞掉真实缺陷。"""

    @staticmethod
    def _worker(plugin, payload):
        from backend.services.scm_membership import scm_membership_worker
        return scm_membership_worker(plugin, payload)

    def test_cross_plugin_not_found_is_treated_as_unbound(self):
        """跨插件调用把 NotFound 压成 PluginExecutionError，靠 error_type 识别。"""
        from backend.services.scm_membership import _unbound

        class Wrapped(Exception):
            error_type = 'NotFound'

        assert _unbound(Wrapped('插件 training-core 执行错误: 项目未绑定托管代码仓库')) is True

    def test_bare_lookup_error_from_provider_is_unbound(self):
        """提供方裸 LookupError 视为未绑定"""
        from backend.services.scm_membership import _unbound

        assert _unbound(LookupError('unbound')) is True

    def test_key_error_from_provider_is_not_unbound(self):
        """provider 内部 KeyError 是真实缺陷，必须继续抛出。"""
        from backend.services.scm_membership import _unbound

        assert _unbound(KeyError('internal provider defect')) is False

    def test_unrelated_wrapped_error_is_not_unbound(self):
        """无关的包装错误不视为未绑定"""
        from backend.services.scm_membership import _unbound

        class Wrapped(Exception):
            error_type = 'ValidationError'

        assert _unbound(Wrapped('bad payload')) is False

    def test_worker_converges_on_wrapped_not_found(self):
        """端到端：包装后的 NotFound 让 Worker 返回 unbound 而不是抛错。"""
        class Wrapped(Exception):
            error_type = 'NotFound'

        def raising(*_args, **_kwargs):
            raise Wrapped('插件 training-core 执行错误: 项目未绑定托管代码仓库')

        plugin = SimpleNamespace(
            ctx=empty_context(),
            call_plugin_api=raising,
            host_call_scm_provider=lambda *_a, **_k: pytest.fail('must not call provider'),
            host_enqueue_task=lambda *_a, **_k: pytest.fail('must not enqueue'),
        )
        assert self._worker(plugin, {'project_id': PROJECT, 'user_id': 42, 'actor_user_id': 7}) == {'status': 'unbound'}

def test_project_reconcile_coalesces_across_time_buckets_but_versions_stay_distinct():
    """验证项目调和跨时间桶合并但版本保持独立"""
    from backend.services.scm_membership import enqueue_project_membership
    queued = []
    plugin = SimpleNamespace(host_enqueue_task=lambda *args, **kwargs: queued.append((args, kwargs)))
    for bucket in (10, 11):
        enqueue_project_membership(plugin, project_id=PROJECT, actor_user_id=7,
            key=f'scm-reconcile:{PROJECT}:{bucket}', coalesce_key=f'scm-reconcile:{PROJECT}')
    assert queued[0][1]['coalesce_key'] == queued[1][1]['coalesce_key']
    assert queued[0][1]['idempotency_key'] != queued[1][1]['idempotency_key']
    enqueue_project_membership(plugin, project_id=PROJECT, actor_user_id=7,
        key='member-event')
    assert 'coalesce_key' not in queued[-1][1]
