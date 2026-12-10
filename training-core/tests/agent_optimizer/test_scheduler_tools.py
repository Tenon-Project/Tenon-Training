"""调度器域 Agent 工具（队列 / GPU 资源池 / 库存 / 管理写）的契约测试。"""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest


def test_scheduler_job_transition_accepts_internal_actor_and_rejects_claimed_identity(monkeypatch):
    from backend.exceptions import CrossPluginAuthzError
    from backend.scheduler.services.plugin_apis_v3 import _scheduler_service_actor
    from backend.services import job_query
    from training_core_test_factories import sdk_call_context

    update = MagicMock(return_value={"state": "queued"})
    monkeypatch.setattr(job_query, "update_state", update)
    claimed = {"user_id": 5, "service_caller_plugin_id": "training-scheduler"}
    with sdk_call_context(caller_plugin_id="unrelated-plugin", actor_user_id=5):
        with pytest.raises(CrossPluginAuthzError):
            job_query.api_job_update_state("queue-job", "queued", actor_context=claimed)
    with sdk_call_context(caller_plugin_id="guard", capability="plugin.guard", actor_user_id=5):
        with pytest.raises(CrossPluginAuthzError):
            job_query.api_job_update_state("queue-job", "queued", actor_context=claimed)
        update.assert_not_called()
        result = job_query.api_job_update_state(
            "queue-job", "queued", actor_context=_scheduler_service_actor({"user_id": 5}),
        )
    assert result == {"state": "queued"}
    update.assert_called_once()
    assert update.call_args.kwargs["caller_plugin_id"] == "training-scheduler"


def test_public_queue_write_api_checks_the_host_user_and_permission(monkeypatch):
    from backend.scheduler import hooks
    from backend.scheduler.services import plugin_apis_v3
    from src.plugin_sdk.errors import PluginPermissionError
    from training_core_test_factories import sdk_call_context

    requeue = MagicMock()
    plugin = _scheduler_admin(granted=False)
    monkeypatch.setattr(hooks, "_require_plugin", lambda: plugin)
    monkeypatch.setattr(plugin_apis_v3, "api_queue_requeue", requeue)
    handler = hooks._plugin_api_4_scheduler_queue_requeue

    with sdk_call_context(caller_plugin_id="unrelated-plugin", actor_user_id=5):
        with pytest.raises(PluginPermissionError, match="身份不匹配"):
            handler({"user_id": 7}, job_id="queue-job")
        with pytest.raises(PluginPermissionError, match="缺少队列管理权限"):
            handler({"user_id": 5, "is_superuser": True}, job_id="queue-job")
        requeue.assert_not_called()
        plugin.host_check_user_permission.return_value = True
        handler({"user_id": 5}, job_id="queue-job")
    requeue.assert_called_once_with(
        {"user_id": 5, "permissions": ("training.scheduler.admin",)},
        job_id="queue-job",
    )


def _scheduler_admin(*, granted: bool = True) -> MagicMock:
    plugin = MagicMock()
    plugin.host_check_user_permission.return_value = granted
    return plugin


def _plugin_api(monkeypatch) -> MagicMock:
    """替换调度器服务入口，返回可配置 mock 模块命名空间。"""
    from backend.scheduler.services import plugin_apis_v3

    stub = MagicMock()
    for name in (
        'api_queue_detailed_snapshot',
        'api_resource_pool_list',
        'api_gpu_inventory',
        'api_queue_requeue',
        'api_queue_cancel',
        'api_queue_adjust_priority',
    ):
        monkeypatch.setattr(plugin_apis_v3, name, getattr(stub, name))
    return stub


class TestSchedulerReadTools:
    def test_list_queue_projects_read_actor(self, monkeypatch):
        from backend.agent_optimizer.adapters.scheduler import execute_scheduler_read

        stub = _plugin_api(monkeypatch)
        stub.api_queue_detailed_snapshot.return_value = {'items': [{'job_id': 'j1'}]}

        result = execute_scheduler_read(
            'training.list_queue',
            {},
            {'user_id': 7, 'username': 'alice', 'is_superuser': False},
        )

        assert result == {'success': True, 'queue': {'items': [{'job_id': 'j1'}]}}
        actor = stub.api_queue_detailed_snapshot.call_args[0][0]
        assert actor['user_id'] == 7
        assert actor['is_superuser'] is False
        assert actor['permissions'] == ('training.scheduler.read',)

    def test_list_gpu_pools_passes_read_permission(self, monkeypatch):
        from backend.agent_optimizer.adapters.scheduler import execute_scheduler_read

        stub = _plugin_api(monkeypatch)
        stub.api_resource_pool_list.return_value = [{'slug': 'main'}]

        result = execute_scheduler_read('training.list_gpu_pools', {}, {'user_id': 3})

        assert result == {'success': True, 'gpu_pools': [{'slug': 'main'}]}
        actor = stub.api_resource_pool_list.call_args[0][0]
        assert actor['permissions'] == ('training.scheduler.read',)

    def test_gpu_inventory_serializes_dataclass(self, monkeypatch):
        from dataclasses import dataclass

        from backend.agent_optimizer.adapters.scheduler import execute_scheduler_read

        @dataclass(frozen=True)
        class _Summary:
            node_count: int
            gpu_total: int

        stub = _plugin_api(monkeypatch)
        stub.api_gpu_inventory.return_value = _Summary(node_count=1, gpu_total=2)

        result = execute_scheduler_read('training.get_gpu_inventory', {}, {'user_id': 3})

        assert result == {
            'success': True,
            'gpu_inventory': {'node_count': 1, 'gpu_total': 2},
        }

    def test_invalid_actor_fails_closed(self, monkeypatch):
        from backend.agent_optimizer.adapters.scheduler import execute_scheduler_read

        _plugin_api(monkeypatch)
        result = execute_scheduler_read('training.list_queue', {}, {'username': 'no-id'})

        assert result['success'] is False
        assert result['error'] == 'scheduler_error'

    def test_unknown_read_operation_rejected(self, monkeypatch):
        from backend.agent_optimizer.adapters.scheduler import execute_scheduler_read

        _plugin_api(monkeypatch)
        result = execute_scheduler_read('training.bogus', {}, {'user_id': 1})

        assert result['success'] is False
        assert 'unknown scheduler read operation' in result['error']


class TestSchedulerWriteApproval:
    def _plugin(self) -> MagicMock:
        return _scheduler_admin()

    def test_non_admin_never_requests_approval(self, monkeypatch):
        from backend.agent_optimizer.adapters import training_write

        request = MagicMock()
        monkeypatch.setattr('src.plugin_sdk.services.business_approval.request', request)
        plugin = _scheduler_admin(granted=False)
        result = training_write.execute_write_operation(
            'training.requeue_job', {'job_id': 'job-1'},
            {'user_id': 5, 'is_superuser': True}, plugin,
        )
        assert result['error'] == 'scheduler_admin_required'
        request.assert_not_called()

    def test_requeue_requests_approval_with_kind(self, monkeypatch):
        from backend.agent_optimizer.adapters import training_write
        from src.plugin_sdk.services.business_approval import BusinessApprovalDecision

        captured: list[object] = []

        def fake_request(request):
            captured.append(request)
            return BusinessApprovalDecision(
                approval_id='a1',
                status='pending',
                reason='',
            )

        monkeypatch.setattr(
            'src.plugin_sdk.services.business_approval.request',
            fake_request,
        )

        result = training_write.execute_write_operation(
            'training.requeue_job',
            {'job_id': 'job-1'},
            {'user_id': 5, 'project_id': 'proj-1'},
            self._plugin(),
        )

        assert captured and captured[0].kind == 'requeue_job'
        assert captured[0].resource_id == 'job-1'
        # pending_approval 是中间状态：success=False 便于 agent 区分「已完成」与「待审批」
        assert result['success'] is False
        assert result['status'] == 'pending_approval'
        assert result['approval_id'] == 'a1'
        assert result['decision'] == 'pending'

    def test_adjust_priority_validation_rejects_out_of_range(self, monkeypatch):
        from backend.agent_optimizer.adapters import training_write

        called: list[object] = []
        monkeypatch.setattr(
            'src.plugin_sdk.services.business_approval.request',
            lambda request: called.append(request),
        )

        result = training_write.execute_write_operation(
            'training.adjust_job_priority',
            {'job_id': 'job-1', 'priority': 5000},
            {'user_id': 5},
            self._plugin(),
        )

        assert result['success'] is False
        assert result['error'] == 'invalid_argument'
        assert called == []

    def test_missing_job_id_rejected_before_approval(self, monkeypatch):
        from backend.agent_optimizer.adapters import training_write

        called: list[object] = []
        monkeypatch.setattr(
            'src.plugin_sdk.services.business_approval.request',
            lambda request: called.append(request),
        )

        result = training_write.execute_write_operation(
            'training.cancel_job',
            {},
            {'user_id': 5},
            self._plugin(),
        )

        assert result['success'] is False
        assert result['error'] == 'missing_job_id'
        assert called == []


class TestApprovedSchedulerReplay:
    def test_revoked_permission_blocks_approved_replay(self, monkeypatch):
        from backend.agent_optimizer.adapters import training_write

        stub = _plugin_api(monkeypatch)
        plugin = _scheduler_admin(granted=False)
        result = training_write.execute_approved_operation(
            plugin, 'training.requeue_job', {'job_id': 'job-1'},
            {'user_id': 5, 'is_superuser': True},
        )
        assert result['error'] == 'scheduler_admin_required'
        plugin.host_check_user_permission.assert_called_once_with(
            5, 'plugin.training-core.training.scheduler.admin',
        )
        stub.api_queue_requeue.assert_not_called()

    def test_requeue_replays_with_admin_actor(self, monkeypatch):
        from backend.agent_optimizer.adapters import training_write

        stub = _plugin_api(monkeypatch)
        stub.api_queue_requeue.return_value = {'already_done': False}

        result = training_write.execute_approved_operation(
            _scheduler_admin(),
            'training.requeue_job',
            {'job_id': 'job-1'},
            {'user_id': 5, 'is_superuser': False},
        )

        assert result['success'] is True
        assert result['result'] == {'already_done': False}
        actor = stub.api_queue_requeue.call_args[0][0]
        assert actor['permissions'] == ('training.scheduler.admin',)
        assert actor['user_id'] == 5

    def test_adjust_priority_replays_with_priority(self, monkeypatch):
        from backend.agent_optimizer.adapters import training_write

        stub = _plugin_api(monkeypatch)
        stub.api_queue_adjust_priority.return_value = {'priority': 10}

        result = training_write.execute_approved_operation(
            _scheduler_admin(),
            'training.adjust_job_priority',
            {'job_id': 'job-1', 'priority': 10},
            {'user_id': 5},
        )

        assert result['success'] is True
        assert stub.api_queue_adjust_priority.call_args.kwargs == {
            'job_id': 'job-1',
            'priority': 10,
        }

    def test_invalid_priority_never_calls_scheduler(self, monkeypatch):
        from backend.agent_optimizer.adapters import training_write

        stub = _plugin_api(monkeypatch)

        result = training_write.execute_approved_operation(
            _scheduler_admin(),
            'training.adjust_job_priority',
            {'job_id': 'job-1', 'priority': True},
            {'user_id': 5},
        )

        assert result['success'] is False
        assert result['error'] == 'invalid_priority'
        stub.api_queue_adjust_priority.assert_not_called()


class TestInvokeOperationRouting:
    def test_scheduler_read_routed_to_adapter(self, monkeypatch):
        from backend.agent_optimizer import hooks

        called: list[tuple] = []
        monkeypatch.setattr(
            'backend.agent_optimizer.adapters.scheduler.execute_scheduler_read',
            lambda operation_id, args, actor_context: (
                called.append((operation_id, args, actor_context))
                or {'success': True, 'queue': {}}
            ),
        )

        result = hooks.invoke_operation({
            'operation_id': 'training.list_queue',
            'args': {},
            'actor_context': {'user_id': 1},
        })

        assert result == {'success': True, 'queue': {}}
        assert called and called[0][0] == 'training.list_queue'

    def test_scheduler_write_routed_to_write_adapter(self, monkeypatch):
        from backend.agent_optimizer import hooks

        called: list[tuple] = []
        monkeypatch.setattr(
            'backend.agent_optimizer.hooks.get_plugin',
            lambda plugin_id: MagicMock(),
        )
        monkeypatch.setattr(
            'backend.agent_optimizer.adapters.training_write.execute_write_operation',
            lambda operation_id, args, actor_context, plugin: (
                called.append((operation_id, args)) or {'success': True, 'pending': True}
            ),
        )

        result = hooks.invoke_operation({
            'operation_id': 'training.cancel_job',
            'args': {'job_id': 'job-1'},
            'actor_context': {'user_id': 1},
        })

        assert result == {'success': True, 'pending': True}
        assert called and called[0][0] == 'training.cancel_job'


class TestModuleSpecSchedulerTools:
    def test_scheduler_tools_declared_with_permissions(self):
        from backend.agent_optimizer.operations import build_module_spec

        operations = {op.operation_id: op for op in build_module_spec().operations}

        for operation_id in (
            'training.list_queue',
            'training.list_gpu_pools',
            'training.get_gpu_inventory',
        ):
            operation = operations[operation_id]
            assert operation.risk_level == 'read'
            assert operation.required_permission == 'plugin.training-core.training.scheduler.read'
            assert operation.requires_approval is False

        for operation_id in (
            'training.requeue_job',
            'training.cancel_job',
            'training.adjust_job_priority',
        ):
            operation = operations[operation_id]
            assert operation.risk_level == 'write'
            assert operation.required_permission == 'plugin.training-core.training.scheduler.admin'
            assert operation.requires_approval is True

    def test_adjust_priority_schema_bounds(self):
        from backend.agent_optimizer.operations import get_spec

        schema = get_spec('training.adjust_job_priority')['parameters_schema']
        assert schema['properties']['priority']['minimum'] == -1000
        assert schema['properties']['priority']['maximum'] == 1000
        assert schema['required'] == ['job_id', 'priority']
