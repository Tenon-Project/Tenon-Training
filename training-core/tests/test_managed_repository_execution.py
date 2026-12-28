from types import SimpleNamespace

import pytest

from src.plugin_sdk.errors import PluginPermissionError, PluginQuotaError, PluginUnavailableError
from src.plugin_sdk.system.users import UserAccountStatusResponse, UserPermissionCheckResponse
from unittest.mock import patch

from test_managed_repository_requests import environment, request, remote


class Plugin:
    plugin_id = 'training-core'

    def __init__(self, host, repository):
        self.ctx = SimpleNamespace(data=host.context().data, users=SimpleNamespace(
            get_account_status=lambda *, user_id: UserAccountStatusResponse(user_id=user_id, is_active=True),
            check_permission=lambda **_: UserPermissionCheckResponse(allowed=True)))
        self.repository = repository
        self.delegations = []
        self.calls = []
        self.tasks = []
        self.ready = False
        self.error = None
        self.queue_error = False

    def host_issue_invocation_delegation(self, **kwargs):
        self.delegations.append(kwargs)
        return SimpleNamespace(reference='opaque-core-self-delegation')

    def call_plugin_api_delegated(self, target, api, reference, purpose, payload):
        from backend.services import managed_native_repository as native
        scope = self.delegations[-1]
        assert target == 'training-core' and api == 'training.code_repository.native_operation'
        assert scope['purpose'] == purpose and scope['api_name'] == api and scope['target_plugin_id'] == target
        assert reference == 'opaque-core-self-delegation'
        actor, projects = scope['final_user_id'], scope['project_ids']
        with patch.object(native, '_require_plugin', lambda: self), patch.object(native, 'get_caller_plugin_id', lambda: 'training-core'), patch.object(native, 'get_actor_user_id', lambda default=None: actor), patch.object(native, 'get_invocation_delegation_id', lambda: 'delegated'), patch.object(native, 'get_invocation_project_ids', lambda: projects), patch('backend.services.managed_repository_access.get_actor_user_id', lambda default=None: actor), patch('backend.services.managed_repository_access.get_invocation_project_ids', lambda: projects):
            return native.native_operation(payload)

    def host_call_scm_provider(self, operation, payload):
        self.calls.append((operation, payload))
        if self.error is not None:
            raise self.error
        project_id = payload['project_id']
        if operation == 'training.repository.create':
            return {'project_id': project_id, 'code_repository_id': payload['code_repository_id'],
                'owner_plugin_id': 'training-workspace', 'state': 'active', 'webhook_ready': True,
                'default_branch': 'main', 'ssh_clone_url': 'ssh://git@git.example.test/team/classifier.git',
                'https_clone_url': 'https://git.example.test/team/classifier.git'}
        if operation == 'training.membership.directory':
            return {'project_id': project_id, 'members': [{'user_id': 7, 'membership_version': 1}]}
        if operation == 'training.membership.progress':
            members = [{'user_id': 7, 'version': 1, 'synced_version': int(self.ready),
                'role': 'admin', 'state': 'synced' if self.ready else 'pending'}]
            return {'project_id': project_id, 'page': 1, 'total': 1, 'members': members}
        raise AssertionError(operation)

    def host_enqueue_task(self, *args, **kwargs):
        if self.queue_error:
            raise PluginUnavailableError()
        self.tasks.append((args, kwargs))


def test_worker_notifies_committed_terminal_code_states_without_waiting_for_outbox():
    from backend.services.managed_repositories import worker

    host, repository, project_id = environment()
    record, _ = repository.request(request(project_id))
    plugin = Plugin(host, repository)
    payload = {'operation_id': record.id, 'generation': 1}
    states = []

    def on_update(pid, *, kind):
        assert pid == project_id and kind == 'code'
        states.append(repository.get(record.id).state)
        assert any(row['event_type'] == 'training.code_repository.ready'
                   for row in host.gateway.declared_v3_models['JobOutboxEvent'].rows)
        assert host.gateway.declared_v3_models['CodeRepository'].rows[0]['status'] == 'active'

    with patch('backend.services.view_realtime_stream.publish_project_update', side_effect=on_update) as publish:
        worker(plugin, payload)
        assert not publish.called
        plugin.ready = True
        assert worker(plugin, payload)['state'] == 'completed'
        assert worker(plugin, payload)['state'] == 'skipped'
    assert states == ['completed']


def test_failed_transition_is_committed_even_when_code_notification_fails():
    from backend.services.managed_repositories import worker

    host, repository, project_id = environment()
    record, _ = repository.request(request(project_id))
    plugin = Plugin(host, repository)
    plugin.error = PluginUnavailableError()

    def notify(pid, *, kind):
        assert pid == project_id and kind == 'code'
        assert repository.get(record.id).state == 'failed'
        assert any(row['event_type'] == 'training.code_repository.failed'
                   for row in host.gateway.declared_v3_models['JobOutboxEvent'].rows)
        raise RuntimeError('SSE unavailable')

    with patch('backend.services.view_realtime_stream.publish_project_update', side_effect=notify) as publish:
        result = worker(plugin, {'operation_id': record.id, 'generation': 1})
    assert result['state'] == 'failed'
    publish.assert_called_once_with(project_id, kind='code')


def test_worker_creates_pending_metadata_then_waits_for_real_permission_progress():
    from backend.services.managed_repositories import worker

    host, repository, project_id = environment()
    record, _ = repository.request(request(project_id))
    plugin = Plugin(host, repository)
    payload = {'operation_id': record.id, 'generation': 1}
    first = worker(plugin, payload)
    assert first['state'] == 'syncing'
    assert host.gateway.declared_v3_models['CodeRepository'].rows[0]['status'] == 'provisioning'
    second = worker(plugin, payload)
    assert second['state'] == 'syncing'
    assert host.gateway.declared_v3_models['CodeRepository'].rows[0]['status'] == 'provisioning'
    plugin.ready = True
    completed = worker(plugin, payload)
    assert completed['state'] == 'completed'
    assert host.gateway.declared_v3_models['CodeRepository'].rows[0]['status'] == 'active'
    assert host.gateway.declared_v3_models['CodeRepository'].rows[0]['web_url'] == 'https://git.example.test/team/classifier.git'
    assert [item[0] for item in plugin.calls] == ['training.repository.create', 'training.membership.directory', 'training.membership.progress', 'training.membership.directory', 'training.membership.progress']
    assert plugin.calls[0][1]['actor'] == {'user_id': 7}
    assert all(item['target_plugin_id'] == 'training-core' and item['final_user_id'] == 7 and item['project_ids'] == (project_id,) for item in plugin.delegations)
    assert all(item[1]['project_id'] == project_id for item in plugin.calls)
    assert any(task[0][1] == 'training_core.native_scm_member_sync' for task in plugin.tasks)
    assert 'opaque-unit-test-reference' not in repr(completed)


@pytest.mark.parametrize('error,expected', [
    (PluginPermissionError(code='training.idor'), 'permission_denied'),
    (PluginQuotaError(), 'storage_limit'),
    # 代码平台短暂不可用：唯一允许自动复活的失败原因。
    (PluginUnavailableError(), 'provider_unavailable'),
    # 资源查找失败是程序/数据缺陷，不能冒充平台不可用（否则自动复活掩盖故障）。
    (KeyError('missing binding'), 'provisioning_failed'),
])
def test_worker_records_safe_error_codes_without_remote_or_token_leak(error, expected):
    from backend.services.managed_repositories import worker

    host, repository, project_id = environment()
    record, _ = repository.request(request(project_id))
    plugin = Plugin(host, repository)
    plugin.error = error
    result = worker(plugin, {'operation_id': record.id, 'generation': 1})
    assert result['state'] == 'failed' and result['error_code'] == expected
    assert not host.gateway.declared_v3_models['CodeRepository'].rows
    assert 'remote_json' not in result and 'reference' not in result


def test_transient_failure_is_recorded_then_rearmed_by_reconciliation():
    """平台不可用落 provider_unavailable，并由 reconciler 复活。

    改前这里断言的是 requeue（state=queued）：那样既不会写 provider_unavailable，
    又绕过了 rearm 的代次上限与冷却，等于把失败变成每轮重投的热循环。
    """
    from datetime import datetime, timedelta, timezone
    from backend.services.managed_repositories import worker, reconcile

    host, repository, project_id = environment()
    record, _ = repository.request(request(project_id))
    plugin = Plugin(host, repository)
    plugin.error = PluginUnavailableError()
    result = worker(plugin, {'operation_id': record.id, 'generation': 1})
    assert result['state'] == 'failed' and result['error_code'] == 'provider_unavailable'
    assert repository.get(record.id).state == 'failed'
    host.gateway.declared_v3_models['ManagedCodeRepositoryOperation'].rows[0]['updated_at'] = datetime.now(timezone.utc) - timedelta(minutes=10)
    plugin.error = None
    assert reconcile(plugin, {}) == {'scheduled': 1, 'revived': 1}
    # 复活一次代次 +1：旧 Worker 的迟到回执据此失效。
    assert plugin.tasks[0][0][2] == {'operation_id': record.id, 'generation': 2}


def test_queue_failure_keeps_operation_recoverable_for_reconciliation():
    """Worker 任务投递失败时操作仍是可推进状态，由 reconciler 重新投递。"""
    from datetime import datetime, timedelta, timezone
    from backend.services.managed_repositories import worker, reconcile

    host, repository, project_id = environment()
    record, _ = repository.request(request(project_id))
    plugin = Plugin(host, repository)
    plugin.queue_error = True
    result = worker(plugin, {'operation_id': record.id, 'generation': 1})
    # provision 已成功但续跑任务投递失败：操作停留在中间态而非终结态。
    assert result['state'] in {'queued', 'syncing'}
    assert repository.get(record.id).state in {'queued', 'syncing', 'running'}
    host.gateway.declared_v3_models['ManagedCodeRepositoryOperation'].rows[0]['updated_at'] = datetime.now(timezone.utc) - timedelta(minutes=10)
    plugin.queue_error = False
    assert reconcile(plugin, {})['scheduled'] == 1
    assert plugin.tasks[0][0][2] == {'operation_id': record.id, 'generation': 1}


def test_attempt_limit_does_not_retire_a_current_claim_but_retires_stale_provisioning():
    """等待当前领取的执行结束，过期后同步终止操作和仓库准备状态。"""
    from datetime import datetime, timedelta, timezone

    from test_managed_repository_requests import remote

    host, repository, project_id = environment()
    operation, _ = repository.request(request(project_id))
    now = datetime.now(timezone.utc)
    claim = repository.claim(operation.id, generation=1, now=now)
    repository.record_remote(claim, remote(claim))
    stored = host.gateway.declared_v3_models['ManagedCodeRepositoryOperation'].rows[0]
    stored.update(attempts=100, updated_at=now)

    assert repository.claim(operation.id, generation=1, now=now) is None
    assert repository.get(operation.id).state == 'syncing'
    assert repository.claim(operation.id, generation=1, now=now + timedelta(minutes=6)) is None
    assert repository.get(operation.id).error_code == 'retry_exhausted'
    assert host.gateway.declared_v3_models['CodeRepository'].rows[0]['status'] == 'provisioning_failed'


def test_exhausted_generations_do_not_starve_eligible_operations():
    """查询批次排除重试次数已满的条目。"""
    from datetime import datetime, timedelta, timezone

    host, repository, project_id = environment()
    exhausted = 20
    now = datetime.now(timezone.utc)
    for index in range(exhausted + 1):
        record, _ = repository.request(request(project_id, name=f'code-{index}', key=f'code-{index}'))
        claimed = repository.claim(record.id, generation=1, now=now)
        repository.fail(claimed, code='provider_unavailable')
        row = host.gateway.declared_v3_models['ManagedCodeRepositoryOperation'].rows[-1]
        row.update(generation=5 if index < exhausted else 1, updated_at=now - timedelta(minutes=10, seconds=exhausted-index))

    assert [candidate.id for candidate in repository.rearm_candidates(now=now)] == [record.id]


@pytest.mark.parametrize('payload', [None, [], {'operation_id': 'bad', 'generation': 1},
    {'operation_id': '11111111-1111-4111-8111-111111111111', 'generation': 1, 'actor_user_id': 1}])
def test_worker_rejects_expanded_or_untyped_payload(payload):
    from backend.exceptions import ValidationError
    from backend.services.managed_repositories import worker

    with pytest.raises(ValidationError):
        worker(None, payload)


def test_recorded_remote_survives_failure_and_rearm_can_complete():
    """record_remote 之后失败，rearm 复活必须仍能把仓库推成 active。

    回归 P0：`fail()` 曾把遗留 provisioning 行写成 `archived`，而
    `_has_settled_repository()` 把 `archived` 当结论态、`complete()` 只接受
    `provisioning` —— 一次平台抖动就让该项目的自动开通永久失效。
    """
    from datetime import datetime, timedelta, timezone
    from backend.services.managed_repositories import worker, reconcile

    host, repository, project_id = environment()
    record, _ = repository.request(request(project_id))
    plugin = Plugin(host, repository)
    payload = {'operation_id': record.id, 'generation': 1}
    # 第一轮：provision 成功并写入远端（CodeRepository 行落 provisioning）。
    first = worker(plugin, payload)
    assert first['state'] == 'syncing'
    assert host.gateway.declared_v3_models['CodeRepository'].rows[0]['status'] == 'provisioning'
    # 第二轮：同步阶段遇到平台不可用 → 失败，遗留行必须仍是可激活态。
    plugin.error = PluginUnavailableError()
    result = worker(plugin, payload)
    assert result['state'] == 'failed' and result['error_code'] == 'provider_unavailable'
    repository_rows = host.gateway.declared_v3_models['CodeRepository'].rows
    assert len(repository_rows) == 1
    assert repository_rows[0]['status'] == 'provisioning_failed'

    # 冷却期过后 reconciler 复活该操作。
    host.gateway.declared_v3_models['ManagedCodeRepositoryOperation'].rows[0]['updated_at'] = (
        datetime.now(timezone.utc) - timedelta(minutes=10)
    )
    plugin.error = None
    plugin.ready = True
    assert reconcile(plugin, {}) == {'scheduled': 1, 'revived': 1}
    plugin.tasks.clear()

    # 第三轮：同一远端回执可以被 complete() 接受并激活为 active。
    second = worker(plugin, {'operation_id': record.id, 'generation': 2})
    assert second['state'] == 'completed'
    assert host.gateway.declared_v3_models['CodeRepository'].rows[0]['status'] == 'active'


def _fail_with_provider_unavailable(host, repository, project_id, plugin):
    """造一条冷却期已过、可被 rearm 选中的 provider_unavailable 失败行。"""
    from datetime import datetime, timedelta, timezone

    from backend.services.managed_repositories import worker

    record, _ = repository.request(request(project_id))
    plugin.error = PluginUnavailableError()
    result = worker(plugin, {'operation_id': record.id, 'generation': 1})
    assert result['state'] == 'failed' and result['error_code'] == 'provider_unavailable'
    host.gateway.declared_v3_models['ManagedCodeRepositoryOperation'].rows[0]['updated_at'] = (
        datetime.now(timezone.utc) - timedelta(minutes=10)
    )
    plugin.error = None
    return record


def test_reconcile_retires_orphaned_operation_when_project_deleted():
    """项目被删除后，reconcile 必须把孤儿失败行收敛为终态而非崩进死信。

    回归 E29：rearm 只捕 Conflict，`retry()` 对项目缺失抛 NotFound 会向上传播——
    整轮周期 reconcile 每分钟崩溃进死信，连败打开熔断后连合法仓库的核对
    也全部停摆。收敛后该行错误码不再是 provider_unavailable，下一轮不再
    被重选，同一孤儿行不得重复收敛。
    """
    from src.plugin_sdk.data import RecordKey

    from backend.services.managed_repositories import reconcile

    host, repository, project_id = environment()
    plugin = Plugin(host, repository)
    record = _fail_with_provider_unavailable(host, repository, project_id, plugin)
    project_row = host.context().data.repository('Project').get(key=RecordKey(project_id))
    host.context().data.repository('Project').delete(RecordKey(project_id), expected_version=project_row.version)

    assert reconcile(plugin, {}) == {'scheduled': 0, 'revived': 0}
    retired = repository.get(record.id)
    assert retired.state == 'failed' and retired.error_code == 'project_unavailable'
    assert any(row['event_type'] == 'training.code_repository.failed'
        for row in host.gateway.declared_v3_models['JobOutboxEvent'].rows)

    # 第二轮：不再被重选、不再重复收敛，也不产生任何新任务。
    plugin.tasks.clear()
    assert reconcile(plugin, {}) == {'scheduled': 0, 'revived': 0}
    assert not plugin.tasks
    assert repository.get(record.id).error_code == 'project_unavailable'


def test_reconcile_retires_orphaned_operation_when_project_archived():
    """已归档项目同样不可复活：收敛到终态，而不是让该行永远占据 rearm 候选页。"""
    from backend.services.managed_repositories import reconcile

    host, repository, project_id = environment()
    plugin = Plugin(host, repository)
    record = _fail_with_provider_unavailable(host, repository, project_id, plugin)
    host.gateway.declared_v3_models['Project'].rows[0]['archived'] = True

    assert reconcile(plugin, {}) == {'scheduled': 0, 'revived': 0}
    retired = repository.get(record.id)
    assert retired.state == 'failed' and retired.error_code == 'project_unavailable'


def test_reconcile_rearm_of_live_project_is_not_retired():
    """项目仍存活：正常 rearm 复活，不得被 retire 路径误收敛。"""
    from backend.services.managed_repositories import reconcile

    host, repository, project_id = environment()
    plugin = Plugin(host, repository)
    record = _fail_with_provider_unavailable(host, repository, project_id, plugin)

    assert reconcile(plugin, {}) == {'scheduled': 1, 'revived': 1}
    revived = repository.get(record.id)
    assert revived.state == 'queued' and revived.error_code == '' and revived.generation == 2
    assert plugin.tasks[0][0][2] == {'operation_id': record.id, 'generation': 2}
