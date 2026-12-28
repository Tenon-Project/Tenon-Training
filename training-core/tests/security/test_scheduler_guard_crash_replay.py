"""调度器守卫操作在 worker 崩溃后的提交结果保留与幂等重放。"""
from datetime import timedelta
from uuid import uuid4

import pytest
from django.db import OperationalError
from django.utils import timezone

from src.apps.audit.models import Audit
from src.apps.core.guard.models import GuardRequest
from src.apps.core.guard.registry import default_guard_registry
from src.apps.core.guard.services import dispatch
from src.apps.permission_manager.models import UserPermissionNode
from src.apps.permission_manager.services import PermissionSeedService
from src.apps.plugin.core.database import PluginModelRegistry
from src.apps.plugin.core.manager import plugin_manager
from src.apps.plugin.core import plugin_data
from src.apps.plugin.core.plugin_data import PluginDataGateway
from src.apps.user_manager.models import User
from src.plugin_sdk.errors import PluginUnavailableError
from training_core_test_factories import sdk_call_context


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize(("operation", "action", "queue_state", "job_state", "job_event"), [
    ("adjust_job_priority", "adjust_priority", "waiting", "queued", None),
    ("requeue_job", "requeue", "allocating", "allocating", "training.job.state_changed"),
    ("cancel_job", "cancel", "waiting", "queued", "training.job.settled"),
    ("cancel_job", "cancel", "dispatched", "running", "training.job.cancel_requested"),
])
def test_scheduler_guard_recovers_committed_result_after_worker_crash(
    operation, action, queue_state, job_state, job_event, monkeypatch,
):
    """验证守卫派发在提交后崩溃时结果不回滚，重派经 Outbox 回执幂等重放且不重复副作用。"""
    permission = "plugin.training-core.training.scheduler.admin"
    PermissionSeedService().sync_tables(apply_default_groups=False)
    requester = User.objects.create(userName="queue-requester", passwordSalt=uuid4().hex)
    grant = UserPermissionNode.objects.create(user=requester, node=permission)
    project_model = PluginModelRegistry.get("training-core", "Project")
    job_model = PluginModelRegistry.get("training-core", "TrainingJob")
    queue_model = PluginModelRegistry.get("training-core", "QueueEntry")
    event_model = PluginModelRegistry.get("training-core", "JobOutboxEvent")
    project = project_model.objects.create(
        id=uuid4(), name="Training", owner_user_id=requester.pk,
        budget_source_user_id=requester.pk, created_by_id=requester.pk, version=1,
    )
    job = job_model.objects.create(
        id=uuid4(), experiment_id=uuid4(), project_id=project.pk,
        env_preset_version_id=uuid4(), name="Training", submitted_by_user_id=requester.pk,
        state=job_state, version=1, priority=5, entrypoint="train.py",
        idempotency_key=uuid4().hex,
        runner_exec_handle="active-exec" if queue_state == "dispatched" else None,
        runner_kind="docker" if queue_state == "dispatched" else None,
    )
    queue = queue_model.objects.create(
        id=uuid4(), job_id=job.pk, priority=5, state=queue_state, version=1,
    )
    args = {"job_id": job.pk.hex.upper() if operation == "requeue_job" else str(job.pk)}
    if operation == "adjust_job_priority":
        args["priority"] = 30
    request = GuardRequest.objects.create(
        kind_id=f"plugin:training-core/{operation}",
        status="approved", requester_user_id=requester.pk, risk=3,
        payload_hash="a" * 64,
        payload={"context": {"args": args, "actor_context": {"user_id": requester.pk}}},
    )
    delivery = dispatch.enqueue_execute(
        guard_id=str(request.pk), kind_id=request.kind_id,
        payload_hash=request.payload_hash, revision=request.revision,
    )
    registry = default_guard_registry()
    handler_type = type(registry.handlers_for(registry.get_kind(request.kind_id)))
    execute = handler_type.execute
    commit_response_lost = operation == "adjust_job_priority"

    class WorkerCrash(BaseException):
        """模拟 worker 进程在提交之后立即崩溃的终止信号。"""

        pass

    def crash_after_commit(handler, context):
        """先真实执行处理器，成功后再抛崩溃模拟进程失联。"""
        result = execute(handler, context)
        assert result.ok, result.detail
        raise WorkerCrash

    finish_transaction = plugin_data.finish_plugin_data_transaction

    def lose_commit_response(plugin_id, identity, *, rollback):
        """提交成功后丢弃响应（连接中断），模拟 COMMIT 结果不可知。"""
        finish_transaction(plugin_id, identity, rollback=rollback)
        if not rollback:
            raise OperationalError("connection lost after COMMIT")

    with monkeypatch.context() as patch:
        if commit_response_lost:
            patch.setattr(plugin_data, "finish_plugin_data_transaction", lose_commit_response)
            assert dispatch.dispatch_due()["failed"] == 1
        else:
            patch.setattr(handler_type, "execute", crash_after_commit)
            with pytest.raises(WorkerCrash):
                dispatch.dispatch_due()

    request.refresh_from_db()
    delivery.refresh_from_db()
    assert request.status == "dispatched"
    assert not request.result
    assert delivery.status == ("pending" if commit_response_lost else "running")
    queue.refresh_from_db()
    job.refresh_from_db()
    assert queue.version == 2
    if operation == "adjust_job_priority":
        assert queue.priority == 30
    elif operation == "requeue_job":
        assert (queue.state, job.state) == ("waiting", "queued")
        queue_model.objects.filter(pk=queue.pk).update(state="allocating", version=queue.version + 1)
        job_model.objects.filter(pk=job.pk).update(state="allocating", version=job.version + 1)
        queue.refresh_from_db()
        job.refresh_from_db()
    elif queue_state == "waiting":
        assert (queue.state, job.state, job.actual_gpu_hours) == ("done", "cancelled", 0)
    else:
        assert (queue.state, job.runner_exec_handle) == ("dispatched", "active-exec")

    facts = event_model.objects.filter(aggregate_id=job.pk)
    receipt = facts.get(event_type=f"scheduler.queue.{action}")
    if job_event is not None:
        assert facts.filter(event_type=job_event).count() == 1
    event_ids = set(facts.values_list("pk", flat=True))
    queue_version, job_version = queue.version, job.version
    grant.delete()
    type(delivery).objects.filter(pk=delivery.pk).update(
        locked_until=timezone.now() - timedelta(seconds=1),
        next_attempt_at=timezone.now(),
    )

    expected_attempts = 2
    if operation == "requeue_job":
        call_data = PluginDataGateway.call

        def unavailable_receipt(gateway, repository, operation, request):
            """让回执存储的 list 查询暂时不可用，模拟重试窗口。"""
            if repository == "JobOutboxEvent" and operation == "list":
                raise PluginUnavailableError("回执存储暂时不可用")
            return call_data(gateway, repository, operation, request)

        with monkeypatch.context() as patch:
            patch.setattr(PluginDataGateway, "call", unavailable_receipt)
            assert dispatch.dispatch_due()["failed"] == 1
        request.refresh_from_db()
        delivery.refresh_from_db()
        assert request.status == "dispatched"
        assert delivery.status == "pending"
        type(delivery).objects.filter(pk=delivery.pk).update(next_attempt_at=timezone.now())
        expected_attempts += 1

    assert dispatch.dispatch_due()["succeeded"] == 1
    request.refresh_from_db()
    delivery.refresh_from_db()
    queue.refresh_from_db()
    job.refresh_from_db()
    assert request.status == "succeeded"
    assert request.result["result"]["result"] == receipt.payload_json["result"]
    assert delivery.status == "done"
    assert delivery.attempt == expected_attempts
    assert (queue.version, job.version) == (queue_version, job_version)
    assert set(facts.values_list("pk", flat=True)) == event_ids

    from backend.services.workers_live_v3 import outbox_publisher_service_v3

    plugin = plugin_manager.registry.get_plugin("training-core").sdk_service
    with sdk_call_context(caller_plugin_id="training-core", capability="plugin.worker"):
        publisher = outbox_publisher_service_v3(plugin)
        assert publisher.publish_event(str(receipt.pk))["published_count"] == 1
        assert publisher.publish_event(str(receipt.pk))["published_count"] == 0
    assert Audit.objects.filter(
        user_id=requester.pk, action=receipt.event_type, content__contains=str(job.pk),
    ).count() == 1
