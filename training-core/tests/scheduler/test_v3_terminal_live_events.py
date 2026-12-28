"""调度器终态与实时执行事件的端到端语义校验。

覆盖 Runner 执行态变化事件与训练任务取消事件在调度侧的处理契约：字段白名单、
runner_kind 与发布方一致性、幂等重放、延迟重放、GPU 分配释放与预算结算，以及
Gang 成员事实去重与 rendezvous 端口/Secret 清理。
"""

from __future__ import annotations
from src.tests.plugin_modules import plugin_paths_for

from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from src.plugin_sdk.events import PluginEvent

from test_v3_completion_cancellation import _host, _seed_two_allocations


pytestmark = pytest.mark.unit


@pytest.mark.parametrize('kind', (None, 'docker', 'venv'))
def test_running_event_never_clears_persisted_runner_kind(kind):
    """running 事件不得清空已持久化的 runner_kind（含事件未携带该字段的情况）。"""
    from backend.scheduler.services.terminal_events_v3 import handle_runner_exec_state_changed_v3

    calls = []
    data = {'job_id': 'job-live', 'handle_id': 'handle-live', 'state': 'running'}
    if kind is not None:
        data['runner_kind'] = kind
    with _core_seam(calls):
        handle_runner_exec_state_changed_v3(_plugin(_host(), calls, []), data)
    assert calls[0][1] == 'training.job.update_state'
    assert calls[0][2]['runner_kind'] == kind


@pytest.mark.parametrize('kind', ('', 'shell', True, {}))
def test_invalid_runner_kind_is_rejected_before_core_write(kind):
    """非法 runner_kind 必须在写核心之前被拒绝，不产生任何核心调用。"""
    from backend.scheduler.services.terminal_events_v3 import handle_runner_exec_state_changed_v3

    calls = []
    with pytest.raises(ValueError, match='runner_kind'):
        handle_runner_exec_state_changed_v3(_plugin(_host(), calls, []), {
            'job_id': 'job-live', 'handle_id': 'handle-live', 'state': 'running', 'runner_kind': kind})
    assert calls == []


def test_runner_event_kind_must_match_trusted_publisher():
    """事件声明的 runner_kind 必须与来源插件身份一致，防伪造发布方。"""
    from backend.scheduler.services.terminal_events_v3 import handle_runner_exec_state_changed_v3

    calls = []
    with pytest.raises(ValueError, match='runner_kind'):
        handle_runner_exec_state_changed_v3(_plugin(_host(), calls, []), PluginEvent(
            name='runner.exec.state_changed', source_plugin='training-runner-docker',
            data={'job_id': 'job-live', 'handle_id': 'handle-live', 'state': 'running', 'runner_kind': 'venv'}))
    assert calls == []


def test_running_before_dispatch_commit_is_deferred_and_retried() -> None:
    """running 早于 dispatch commit 时必须延迟重放，不得让任务卡在 dispatching。"""
    from backend.scheduler.services.terminal_events_v3 import handle_runner_exec_state_changed_v3

    tasks: list[dict[str, object]] = []

    def call_plugin_api(plugin_id: str, api_name: str, **kwargs):
        """任何跨插件 API 调用都视为非法状态迁移并抛错。"""
        raise RuntimeError("非法状态迁移：allocating → running")

    def enqueue_task(queue, task_type, payload, **kwargs):
        """记录入队的队列、任务类型与载荷，返回假任务 id。"""
        tasks.append({"queue": queue, "task_type": task_type, "payload": payload, **kwargs})
        return "task-1"

    plugin = SimpleNamespace(
        ctx=_host().context(),
        call_plugin_api=call_plugin_api,
        publish_event=lambda name, payload: None,
        host_enqueue_task=enqueue_task,
    )
    with _core_seam(failure=RuntimeError("非法状态迁移：allocating → running")):
        result = handle_runner_exec_state_changed_v3(plugin, {
            "job_id": "job-live",
            "handle_id": "handle-live",
            "state": "running",
            "runner_kind": "venv",
            "started_at": 100,
            "actor_context": {"user_id": 2, "is_superuser": True},
        })
    assert result["deferred"] is True
    assert tasks[0]["task_type"] == "training_core.scheduler_apply_runner_running"
    assert tasks[0]["delay_seconds"] == 2
    assert tasks[0]["payload"]["job_id"] == "job-live"


def _plugin(host, calls, events):
    """构造记录核心调用与事件发布的假插件对象。

    Args:
        host: 提供插件上下文的沙箱宿主。
        calls: 收集 (插件 ID, API 名, 关键字参数) 的列表。
        events: 收集 (事件名, 载荷) 的列表。

    Returns:
        仅暴露调度侧所需端口的插件命名空间对象。
    """
    def call_plugin_api(plugin_id: str, api_name: str, **kwargs):
        """记录跨插件 API 调用参数并返回成功结果。"""
        calls.append((plugin_id, api_name, kwargs))
        return {"ok": True}

    return SimpleNamespace(
        ctx=host.context(),
        call_plugin_api=call_plugin_api,
        publish_event=lambda name, payload: events.append((name, payload)),
    )


@contextmanager
def _core_seam(calls=None, responses=None, failure=None, record_except=()):
    """把进程内 core 直调缝替换为按测试注入的假实现。

    合并后终端事件处理经 ``backend.scheduler.call_training_core`` 进程内直调
    core 服务；单元测试通过该缝注入固定结果与调用记录（语义等价于并入前的
    跨插件网关假实现）。
    """
    from backend import scheduler as scheduler_package

    previous = scheduler_package.call_training_core

    def call_training_core(api_name, payload=None, **kwargs):
        """按注入的失败与响应表桩化 training-core 调用。"""
        if failure is not None:
            raise failure
        if responses is not None and api_name in responses:
            if api_name not in record_except and calls is not None:
                calls.append(("training-core", api_name, dict(kwargs)))
            return responses[api_name]
        if calls is not None:
            calls.append(("training-core", api_name, dict(kwargs)))
        return {"ok": True}

    scheduler_package.call_training_core = call_training_core
    try:
        yield
    finally:
        scheduler_package.call_training_core = previous


def test_v3_terminal_live_event_settles_from_local_allocations_then_releases() -> None:
    """终态 completed 事件按本地 GPU 分配结算预算并释放全部分配。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.terminal_events_v3 import handle_runner_exec_state_changed_v3

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    repository.enqueue_queue_entry(job_id="job-live", priority=1)
    _seed_two_allocations(repository, "job-live")
    calls: list[tuple[str, str, dict[str, object]]] = []
    events: list[tuple[str, dict[str, object]]] = []

    with _core_seam(calls):
        result = handle_runner_exec_state_changed_v3(
            _plugin(host, calls, events),
            {
                "handle_id": "handle-live",
                "job_id": "job-live",
                "state": "completed",
                "started_at": 100,
                "finished_at": 3_700,
                "exit_code": 0,
                "ts": 3_700_000,
            },
        )

    assert result == {
        "job_id": "job-live",
        "state": "completed",
        "terminal": True,
        "released_allocations": 2,
        "already_done": False,
    }
    settle = [kwargs for _plugin_id, api, kwargs in calls if api == "training.budget.settle"]
    assert settle[0]["actual_gpu_hours"] == "2"
    assert settle[0]["idempotency_token"] == "settle:job-live:3700"
    assert all(item.state == "released" for item in repository.list_job_gpu_allocations("job-live"))
    assert repository.get_queue_entry_by_job("job-live").state == "done"
    assert events[0][0] == "training.scheduler.job.completed"


def test_v3_waiting_cancel_event_replays_the_same_idempotent_settlement_intent() -> None:
    """等待态取消事件重放时使用同一幂等令牌，结算意图不会重复。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.terminal_events_v3 import handle_training_job_cancelled_v3

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    repository.enqueue_queue_entry(job_id="job-cancel", priority=1)
    calls: list[tuple[str, str, dict[str, object]]] = []
    events: list[tuple[str, dict[str, object]]] = []
    plugin = _plugin(host, calls, events)
    payload = PluginEvent(
        name="training.job.cancel_requested",
        data={
            "job_id": "job-cancel",
            "project_id": "project-cancel",
            "state": "allocating",
            "cancelled_by_user_id": 7,
        },
    )

    with _core_seam(calls):
        first = handle_training_job_cancelled_v3(plugin, payload)
        replay = handle_training_job_cancelled_v3(plugin, payload)

    assert first == {"job_id": "job-cancel", "gang": False, "action": "settled"}
    assert replay == {"job_id": "job-cancel", "gang": False, "action": "settled"}
    settle = [kwargs for _plugin_id, api, kwargs in calls if api == "training.budget.settle"]
    assert len(settle) == 2
    assert {item["actual_gpu_hours"] for item in settle} == {"0"}
    assert {item["idempotency_token"] for item in settle} == {
        "cancel-before-dispatch:job-cancel",
    }
    assert events == []


def test_v3_cancel_event_rejects_non_cancelled_producer_state() -> None:
    """取消事件的生产方状态非 cancelled 时必须被拒绝。"""
    from backend.scheduler.services.terminal_events_v3 import handle_training_job_cancelled_v3

    plugin = _plugin(_host(), [], [])
    payload = PluginEvent(
        name="training.job.cancelled",
        data={"job_id": "job-cancel", "project_id": "project-cancel", "state": "running"},
    )

    with pytest.raises(ValueError, match="state 无效"):
        handle_training_job_cancelled_v3(plugin, payload)


def test_v3_terminal_cancel_replay_converges_when_queue_entry_is_absent() -> None:
    """队列条目已不存在时终态取消重放收敛为 already_absent，不触碰核心与事件。"""
    from backend.scheduler.services.terminal_events_v3 import handle_training_job_cancelled_v3

    host = _host()
    calls: list[tuple[str, str, dict[str, object]]] = []
    events: list[tuple[str, dict[str, object]]] = []

    result = handle_training_job_cancelled_v3(
        _plugin(host, calls, events),
        PluginEvent(
            name="training.job.cancelled",
            data={
                "job_id": "historical-job-without-queue",
                "project_id": "project-cancel",
                "state": "cancelled",
            },
        ),
    )

    assert result == {
        "job_id": "historical-job-without-queue",
        "gang": False,
        "action": "already_absent",
    }
    assert calls == []
    assert events == []


def test_v3_cancel_request_still_rejects_missing_queue_entry() -> None:
    """运行中任务的取消请求在队列条目缺失时必须报错，不静默丢弃。"""
    from backend.scheduler.services.terminal_events_v3 import handle_training_job_cancelled_v3

    with pytest.raises(LookupError, match="队列条目不存在"):
        handle_training_job_cancelled_v3(
            _plugin(_host(), [], []),
            PluginEvent(
                name="training.job.cancel_requested",
                data={
                    "job_id": "missing-active-job",
                    "project_id": "project-cancel",
                    "state": "running",
                },
            ),
        )


def test_v3_terminal_live_event_rejects_unknown_fields_before_data_access() -> None:
    """终态事件出现未知字段时在触达数据层之前被拒绝。"""
    from backend.scheduler.services.terminal_events_v3 import handle_runner_exec_state_changed_v3

    host = _host()
    host.gateway.calls.clear()
    with pytest.raises(ValueError, match="未知字段"):
        handle_runner_exec_state_changed_v3(
            _plugin(host, [], []),
            {"job_id": "job-live", "state": "completed", "unexpected": True},
        )
    assert not [name for name, _args, _kwargs in host.gateway.calls if name.startswith("data:")]


def test_v3_gang_running_events_are_deduplicated_by_persisted_member_facts() -> None:
    """Gang 成员的 running 事件按持久化成员事实去重，末位成员就绪后才推进整体状态。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.terminal_events_v3 import handle_runner_exec_state_changed_v3
    from test_v3_device_repository import _gang_member_fact_host
    from test_v3_queue_orphan_reconciliation import _repository, _device_snapshot
    from backend.scheduler.services.gang_dispatch_v3 import GangDispatchRequest, prepare_gang_dispatch
    from backend.scheduler.services.gang_live_v3 import gang_root_handle

    host = _gang_member_fact_host(_repository()[0])
    repository = SchedulerDataRepository(host.context().data)
    job_id = "00000000-0000-0000-0000-000000000101"
    entry = repository.enqueue_queue_entry(job_id=job_id, priority=1)
    for node, device in (('node-a', 'gpu-a'), ('node-b', 'gpu-b')):
        repository.save_gpu_device(_device_snapshot(node_uuid=node, accelerator_id=device))
    prepared = prepare_gang_dispatch(repository, request=GangDispatchRequest(entry_id=entry.id,
        job_id=job_id, expected_members=2, gpus_per_member=1, gpu_vendor='nvidia',
        min_gpu_memory_bytes=1, runner_kind='docker', rendezvous_master_port=29500,
        online_node_uuids=('node-a', 'node-b')), resolve_runner=lambda _kind: 'training-runner-docker')
    gang = prepared.preparation.gang
    plans = prepared.preparation.member_plans
    repository.mark_gang_dispatched(
        gang.id,
        rendezvous_master_addr="node-a",
    )
    calls: list[tuple[str, str, dict[str, object]]] = []
    plugin = _plugin(host, calls, [])
    core_responses = {
        'training.job.get': {
            'id': job_id,
            'runner_exec_handle': gang_root_handle(gang.id),
            'runner_kind': 'docker',
        },
    }

    with _core_seam(calls, responses=core_responses, record_except=('training.job.get',)):
        first_member = handle_runner_exec_state_changed_v3(plugin, {
            "handle_id": 'dispatch-' + plans[0].dispatch_id,
            'runner_kind': 'docker', 'node_uuid': plans[0].node_uuid,
            "job_id": job_id,
            "gang_id": gang.id,
            "state": "running",
            "started_at": 100,
        })
    with _core_seam(calls, responses=core_responses, record_except=('training.job.get',)):
        replay = handle_runner_exec_state_changed_v3(plugin, {
            "handle_id": 'dispatch-' + plans[0].dispatch_id,
            'runner_kind': 'docker', 'node_uuid': plans[0].node_uuid,
            "job_id": job_id,
            "gang_id": gang.id,
            "state": "running",
            "started_at": 100,
        })
    with _core_seam(calls, responses=core_responses, record_except=('training.job.get',)):
        second_member = handle_runner_exec_state_changed_v3(plugin, {
            "handle_id": 'dispatch-' + plans[1].dispatch_id,
            'runner_kind': 'docker', 'node_uuid': plans[1].node_uuid,
            "job_id": job_id,
            "gang_id": gang.id,
            "state": "running",
            "started_at": 100,
        })

    assert first_member["applied"] is True and first_member["state"] == "dispatched"
    assert replay["replayed"] is True
    assert second_member["applied"] is True and second_member["state"] == "ready"
    assert [api for _plugin_id, api, _kwargs in calls] == ["training.job.update_state"]
    assert calls[0][2]['runner_exec_handle'] == gang_root_handle(gang.id)
    before = repository.get_gang_set(gang.id)
    for state in ('running', 'completed', 'failed'):
        with pytest.raises(ValueError):
            handle_runner_exec_state_changed_v3(plugin, {'job_id': job_id, 'gang_id': gang.id,
                'handle_id': 'dispatch-old', 'state': state, 'runner_kind': 'docker', 'node_uuid': 'node-a'})
    after = repository.get_gang_set(gang.id)
    assert after == before
    assert all(item.state in {'reserved', 'active'} for item in repository.list_job_gpu_allocations(job_id))

    from unittest.mock import patch
    with _core_seam(calls, responses=core_responses, record_except=('training.job.get',)):
        with patch('backend.scheduler.services.terminal_events_v3._release_gang_rendezvous'):
            for index, state in ((0, 'failed'), (1, 'killed')):
                outcome = handle_runner_exec_state_changed_v3(plugin, {
                    'job_id': job_id, 'gang_id': gang.id, 'handle_id': 'dispatch-' + plans[index].dispatch_id,
                    'state': state, 'runner_kind': 'docker', 'node_uuid': plans[index].node_uuid,
                    'started_at': 100, 'finished_at': 105,
                })
            if index == 0:
                assert all(item.state in {'reserved', 'active'} for item in repository.list_job_gpu_allocations(job_id))
        assert outcome['state'] == 'failed'
        assert all(item.state == 'released' for item in repository.list_job_gpu_allocations(job_id))


def test_v3_gang_cancel_replays_port_and_secret_cleanup_after_state_commit(monkeypatch) -> None:
    """Gang 取消在状态提交后重放端口租约与 Secret 清理，注入失败后重放仍收敛。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.terminal_events_v3 import handle_training_job_cancelled_v3
    from test_v3_device_repository import _gang_cleanup_host, _rendezvous_port_lease_host
    import backend.scheduler.services.rendezvous_secret_binding_v3 as secret_binding

    host = _rendezvous_port_lease_host(_gang_cleanup_host())
    repository = SchedulerDataRepository(host.context().data)
    job_id = "00000000-0000-0000-0000-000000000301"
    entry = repository.enqueue_queue_entry(job_id=job_id, priority=10)
    now = datetime.fromtimestamp(host.gateway.fixed_time, tz=timezone.utc)
    claim = repository.claim_gang_rendezvous_port(
        owner_job_id=job_id,
        now=now,
        expires_at=now + timedelta(hours=2),
    )
    prepared = repository.prepare_gang_dispatch(
        entry_id=entry.id,
        expected_members=2,
        rendezvous_master_port=claim.lease.port,
    )
    repository.bind_gang_rendezvous_port(
        lease_id=claim.lease.lease_id,
        generation=claim.lease.generation,
        gang_id=prepared.gang.id,
        now=now,
    )
    secret_releases: list[str] = []

    def release_secret(_plugin, _repository, *, gang_id, released_at):
        """记录密钥释放调用，并在首次调用时注入删除失败。"""
        secret_releases.append(gang_id)
        if len(secret_releases) == 1:
            raise RuntimeError("injected Host Secret deletion failure")
        return None

    monkeypatch.setattr(
        secret_binding,
        "release_persisted_gang_rendezvous_secret",
        release_secret,
    )
    plugin = _plugin(host, [], [])
    payload = {
        "job_id": job_id,
        "state": "cancelled",
        "cancelled_by_user_id": 7,
    }

    with pytest.raises(RuntimeError, match="Host Secret deletion failure"):
        handle_training_job_cancelled_v3(plugin, payload)
    replay = handle_training_job_cancelled_v3(plugin, payload)

    row = host.gateway.declared_v3_models["GangRendezvousPortLease"].rows[0]
    assert row["state"] == "released"
    assert row["active_owner_job_id"] is None
    assert replay["rendezvous_release_required"] is False
    assert secret_releases == [prepared.gang.id, prepared.gang.id]


def test_terminal_event_accepts_runner_log_tails():
    """runner 终态事件携带 stdout_tail/stderr_tail 时必须被接受。

    两个 runner（docker / venv）在 completed/failed 时都会附上日志尾部用于
    失败归因。调度侧不消费这两个字段，但白名单缺了它们会让整条终态事件被判
    非法——任务状态停在派发态、永远不结算。
    """
    from backend.scheduler.services.terminal_events_v3 import handle_runner_exec_state_changed_v3

    calls = []
    with _core_seam(calls):
        result = handle_runner_exec_state_changed_v3(_plugin(_host(), calls, []), {
            'job_id': 'job-live',
            'handle_id': 'handle-live',
            'state': 'running',
            'runner_kind': 'docker',
            'stdout_tail': '[yolo-e2e] dataset zip unpacked',
            'stderr_tail': 'python: can not open file',
        })

    assert result['job_id'] == 'job-live'
    assert calls[0][1] == 'training.job.update_state'


def test_terminal_event_accepts_incomplete_log_marker_and_still_settles() -> None:
    """Runner 等待日志落盘超过宽限后发出的终态事件必须照常结算并释放分配。"""
    from backend.scheduler.repositories import SchedulerDataRepository
    from backend.scheduler.services.terminal_events_v3 import handle_runner_exec_state_changed_v3

    host = _host()
    repository = SchedulerDataRepository(host.context().data)
    repository.enqueue_queue_entry(job_id="job-live", priority=1)
    _seed_two_allocations(repository, "job-live")
    calls: list[tuple[str, str, dict[str, object]]] = []

    with _core_seam(calls):
        result = handle_runner_exec_state_changed_v3(
            _plugin(host, calls, []),
            {
                "handle_id": "handle-live",
                "job_id": "job-live",
                "state": "completed",
                "started_at": 100,
                "finished_at": 3_700,
                "exit_code": 0,
                "ts": 3_700_000,
                "logs_incomplete": True,
            },
        )

    assert result["terminal"] is True and result["released_allocations"] == 2
    assert all(item.state == "released" for item in repository.list_job_gpu_allocations("job-live"))


@pytest.mark.parametrize(
    ('event', 'value'),
    [
        ({'job_id': 'job-live', 'state': 'completed'}, None),
        ({'job_id': 'job-live', 'state': 'completed'}, 0),
        ({'job_id': 'job-live', 'state': 'completed'}, 1),
        ({'job_id': 'job-live', 'state': 'completed'}, 'true'),
        ({'job_id': 'job-live', 'state': 'completed'}, 'false'),
        ({'job_id': 'job-live', 'state': 'completed'}, []),
        ({'job_id': 'job-live', 'state': 'completed'}, {}),
        ({'job_id': 'job-live', 'gang_id': 'gang-live', 'member_id': 'member-live',
          'state': 'completed'}, 'yes'),
    ],
)
def test_terminal_event_rejects_non_boolean_logs_incomplete_before_data_access(event, value) -> None:
    """日志完整性标记只接受布尔值；非法类型须在触达数据层之前被拒绝。"""
    from backend.scheduler.services.terminal_events_v3 import handle_runner_exec_state_changed_v3

    host = _host()
    host.gateway.calls.clear()
    with pytest.raises(ValueError, match='logs_incomplete'):
        handle_runner_exec_state_changed_v3(
            _plugin(host, [], []), {**event, 'logs_incomplete': value})
    assert not [name for name, _args, _kwargs in host.gateway.calls if name.startswith('data:')]


def test_runner_state_whitelist_covers_every_field_the_runners_publish() -> None:
    """Runner 状态事件白名单必须覆盖两个 Runner 实际发出的全部字段。

    调度侧对 ``runner.exec.state_changed`` 做未知字段拒绝，而两个 Runner 各自
    在 ``_emit_state_changed`` 里拼装载荷。白名单落后于生产方会让终态事件整条
    被判非法——任务停在派发态、永远不结算，两侧各自的单测却都通过。这里直接
    对照 Runner 源码里的载荷构造，而不是手抄一份字段清单。
    """
    import re
    from pathlib import Path

    from backend.scheduler.services.terminal_events_v3 import _RUNNER_FIELDS

    plugins_root = plugin_paths_for(__file__).root.parent
    produced: set[str] = set()
    for runner in ('training-runner-docker', 'training-runner-venv'):
        source = plugins_root / runner / 'backend' / 'services' / 'monitor.py'
        text = source.read_text(encoding='utf-8')
        match = re.search(
            r'^def _emit_state_changed\((?P<body>.*?)(?=^def |\Z)', text, re.S | re.M,
        )
        assert match, f'{runner} 的 _emit_state_changed 未找到'
        body = match.group('body')
        produced |= set(re.findall(r'^\s+"([a-z_]+)":', body, re.M))
        produced |= set(re.findall(r'payload\["([a-z_]+)"\]', body))
    # Docker Runner 在发布前为 gang 成员补充归属字段。
    docker_handlers = (
        plugins_root / 'training-runner-docker' / 'backend' / 'event_handlers.py'
    ).read_text(encoding='utf-8')
    produced |= set(re.findall(r'data = \{\*\*data, "([a-z_]+)":', docker_handlers))

    missing = sorted(produced - _RUNNER_FIELDS)
    assert not missing, f'调度侧白名单缺少 Runner 发出的字段: {missing}'


def test_cancellation_adapter_accepts_every_field_the_producer_sends() -> None:
    """training-core 的取消载荷必须整体被接受。

    取消事件由 ``cancellation.py`` 构造 outbox 载荷，调度侧用 ``_CANCEL_FIELDS``
    校验。白名单落后于生产方会让整条取消事件被判非法——用户点了取消但任务
    仍在跑，而两侧各自的单测都通过。这里直接对照生产方源码里的字段集合。
    """
    import re
    from pathlib import Path

    from backend.scheduler.services.terminal_events_v3 import _CANCEL_FIELDS

    source = (
        plugin_paths_for(__file__).root
        / 'backend' / 'repositories' / 'cancellation.py'
    )
    text = source.read_text(encoding='utf-8')
    blocks = re.findall(
        r'payload\s*=\s*\{(?P<body>.*?)\n            \}',
        text,
        re.S,
    )
    assert blocks, 'cancellation.py 的 payload 构造块未找到'
    produced: set[str] = set()
    for body in blocks:
        produced |= set(re.findall(r'^\s+"([a-z_]+)":', body, re.M))

    missing = sorted(produced - _CANCEL_FIELDS)
    assert not missing, f'调度侧白名单缺少生产方字段: {missing}'
