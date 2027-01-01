"""CPU 训练任务提交链回归测试。

CPU 任务（``gpu_request.kind='cpu'``）不申请 GPU 设备：
- 序列化层按 kind 联动校验（count=1 / vendor='cpu' / 零显存 / 无 MIG）；
- 预算口径 ``effective_gpu_count`` 恒为 0，估计与预留 GPU·h 为 0；
- 提交事务放行 estimated=0（CPU 任务），GPU 任务仍强制 estimated>0；
- 派发绑定允许空 allocation tuple（零 GPU 分配形态）。
"""
from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal

import pytest

pytestmark = pytest.mark.unit


def test_parse_gpu_request_accepts_cpu_request() -> None:
    from backend.serializers import parse_gpu_request

    assert parse_gpu_request({
        'count': 1,
        'kind': 'cpu',
        'vendor': 'cpu',
        'min_memory_gb': 0,
    }) == {
        'count': 1,
        'kind': 'cpu',
        'mig_profile': '',
        'vendor': 'cpu',
        'min_memory_gb': 0,
    }


def test_parse_gpu_request_defaults_kind_to_gpu() -> None:
    from backend.serializers import parse_gpu_request

    parsed = parse_gpu_request({'count': 2, 'vendor': 'nvidia', 'min_memory_gb': 24})
    assert parsed['kind'] == 'gpu'


@pytest.mark.parametrize(
    'payload',
    (
        {'count': 2, 'kind': 'cpu', 'vendor': 'cpu', 'min_memory_gb': 0},
        {'count': 1, 'kind': 'cpu', 'vendor': 'nvidia', 'min_memory_gb': 0},
        {'count': 1, 'kind': 'cpu', 'vendor': 'cpu', 'min_memory_gb': 24},
        {'count': 1, 'kind': 'cpu', 'vendor': 'cpu', 'min_memory_gb': 0, 'mig_profile': '1g.10gb'},
        {'count': 1, 'kind': 'npu', 'vendor': 'cpu', 'min_memory_gb': 0},
    ),
)
def test_parse_gpu_request_rejects_invalid_cpu_or_unknown_kind(payload: dict) -> None:
    from backend.exceptions import ValidationError
    from backend.serializers import parse_gpu_request

    with pytest.raises(ValidationError):
        parse_gpu_request(payload)


def test_effective_gpu_count_is_zero_for_cpu_tasks() -> None:
    from backend.services._common import effective_gpu_count

    assert effective_gpu_count({'count': 1, 'kind': 'cpu', 'vendor': 'cpu'}) == 0
    # 多节点约束下 CPU 任务依然不占 GPU。
    assert effective_gpu_count(
        {'count': 1, 'kind': 'cpu', 'vendor': 'cpu'},
        {'node_uuids': ('node-a', 'node-b')},
    ) == 0


def test_effective_gpu_count_unchanged_for_gpu_tasks() -> None:
    from backend.services._common import effective_gpu_count

    assert effective_gpu_count({'count': 2, 'kind': 'gpu', 'vendor': 'nvidia'}) == 2
    assert effective_gpu_count(
        {'count': 2, 'kind': 'gpu', 'vendor': 'nvidia'},
        {'node_uuids': ('node-a', 'node-b')},
    ) == 4
    assert effective_gpu_count({'count': 2, 'vendor': 'nvidia'}) == 2


def _spec(gpu_request: dict):
    """构造最小合法 JobSpec 用于 _validate_spec 校验。"""
    from backend.dtos import ActorContext
    from backend.models import SubmittedVia
    from backend.services.submission_contracts import JobSpec

    return JobSpec(
        project_id='project-a',
        experiment_id='exp-a',
        env_preset_version_id='env-v1',
        dataset_version_ids=(),
        entrypoint='python train.py',
        args=(),
        env_vars={},
        secret_refs=(),
        working_dir='.',
        gpu_request=gpu_request,
        node_constraint={},
        priority=10,
        timeout_seconds=0,
        max_runtime_seconds=300,
        repro_bundle_input={},
        idempotency_key='submit-cpu-1',
        submitted_via=SubmittedVia.HUMAN,
        agent_session_id=None,
    )


def _actor():
    from backend.dtos import ActorContext

    return ActorContext(user_id=7, username='tester')


def test_validate_spec_accepts_cpu_request() -> None:
    from backend.services.submission_v3 import _validate_spec

    _validate_spec(_actor(), _spec({'count': 1, 'kind': 'cpu', 'vendor': 'cpu', 'min_memory_gb': 0}))


def test_validate_spec_rejects_multi_slot_cpu_request() -> None:
    from backend.exceptions import ValidationError
    from backend.services.submission_v3 import _validate_spec

    with pytest.raises(ValidationError, match='CPU'):
        _validate_spec(_actor(), _spec({'count': 2, 'kind': 'cpu', 'vendor': 'cpu', 'min_memory_gb': 0}))


def test_validate_spec_still_requires_positive_gpu_count() -> None:
    """GPU 数量为 0 必须被拒绝。

    断言限定在「哪个字段 + 是否被拒」，不断言具体措辞——错误文案属于展示层，
    措辞调整不应让契约测试失败。
    """
    from backend.exceptions import ValidationError
    from backend.services.submission_v3 import _validate_spec

    with pytest.raises(ValidationError) as raised:
        _validate_spec(_actor(), _spec({'count': 0, 'kind': 'gpu', 'vendor': 'nvidia'}))

    assert 'gpu_request.count' in str(raised.value)


def test_dispatch_binding_accepts_empty_allocation_ids() -> None:
    """CPU 派发零 GPU 分配：绑定与投影必须接受空 allocation tuple。"""
    from backend.repositories.training_job_states import (
        SchedulerDispatchBinding,
        rebuild_scheduler_dispatch_binding,
    )

    binding = SchedulerDispatchBinding(
        'project-a',
        'job-a',
        'node-a',
        3,
        'f' * 64,
        'venv',
        'training-runner-venv',
        'dispatch-' + 'f' * 64,
        (),
        datetime(2026, 11, 17, 12, 0, 0, tzinfo=timezone.utc),
    )
    assert binding.allocation_ids == ()
    rebuilt = rebuild_scheduler_dispatch_binding(binding)
    assert rebuilt == binding


def test_dispatch_binding_still_rejects_duplicate_allocations() -> None:
    from backend.repositories.training_job_states import SchedulerDispatchBinding

    with pytest.raises((TypeError, ValueError)):
        SchedulerDispatchBinding(
            'project-a',
            'job-a',
            'node-a',
            3,
            'f' * 64,
            'venv',
            'training-runner-venv',
            'dispatch-' + 'f' * 64,
            ('alloc-1', 'alloc-1'),
            datetime(2026, 11, 17, 12, 0, 0, tzinfo=timezone.utc),
        )


@pytest.mark.parametrize(('project_total', 'user_total', 'over_committed'), [
    ('100', '100', False), ('0', '0', False), ('0', '0', True),
])
def test_submission_uow_accepts_zero_estimated_cpu_submission(project_total, user_total, over_committed) -> None:
    """CPU 任务 estimated=0 可入库且不产生任何 GPU·h 预留更新。"""
    from backend.repositories.submission import SubmissionUnitOfWork, SubmissionWrite
    from test_v3_submission_uow import _facts, _host, _experiment_id

    host = _host()
    # 测试桩默认未声明 gpu_request_json；真实 manifest 里该列存在（见
    # model_definitions.py TrainingJob）。按真实声明补齐后重声明。
    training_job_model = host.gateway.declared_v3_models['TrainingJob']
    host.declare_model(
        'TrainingJob',
        fields={**training_job_model.fields, 'gpu_request_json': 'json'},
        operations=tuple(sorted(training_job_model.operations)),
        readable_fields=tuple(sorted(training_job_model.readable_fields | {'gpu_request_json'})),
        writable_fields=tuple(sorted(training_job_model.writable_fields | {'gpu_request_json'})),
        filters={'idempotency_key': ('eq',)},
        version_field='version',
        idempotency_field='idempotency_key',
        auto_now_add_fields=('submitted_at',),
    )
    project_id, _pool_id = _facts(host, project_total=project_total, user_total=user_total)
    host.gateway.declared_v3_models['Project'].rows[0]['over_committed'] = over_committed
    uow = SubmissionUnitOfWork(host.context().data)

    write = SubmissionWrite(
        project_id=project_id,
        submitted_by_user_id=7,
        estimated_gpu_hours=Decimal('0'),
        runner_kind='docker',
        node_constraint={'cpu_model': 'x86'},
        job_values={
            'project_id': project_id,
            'experiment_id': _experiment_id(project_id),
            'submitted_by_user_id': 7,
            'state': 'queued',
            'estimated_gpu_hours': Decimal('0'),
            'reserved_gpu_hours': Decimal('0'),
            'gpu_request_json': {'count': 1, 'kind': 'cpu', 'vendor': 'cpu', 'min_memory_gb': 0},
            'repro_bundle_json': {'seed': 1},
        },
        outbox_payload={'project_id': project_id, 'estimated_gpu_hours': '0'},
        idempotency_key='submit-cpu-1',
    )
    result = uow.submit(write)

    assert result.replayed is False
    assert uow.submit(write).replayed is True
    from dataclasses import replace
    from backend.exceptions import ValidationError
    with pytest.raises(ValidationError):
        uow.submit(replace(write, node_constraint={'cpu_model': 'x86', 'cpu_cores': 9}, idempotency_key='cpu-over-limit'))
    with pytest.raises(ValueError):
        uow.submit(replace(write, estimated_gpu_hours=Decimal('1'), idempotency_key='cpu-nonzero'))
    project = host.gateway.declared_v3_models['Project'].rows[0]
    pool = host.gateway.declared_v3_models['UserResourcePool'].rows[0]
    # CPU 任务不做 +0 预留：项目池与用户池预留值维持创建时的 2。
    assert Decimal(str(project['pool_reserved_gpu_hours'])) == Decimal('2')
    assert project['over_committed'] is over_committed
    assert Decimal(str(pool['reserved_this_cycle'])) == Decimal('2')
    job = host.gateway.declared_v3_models['TrainingJob'].rows[0]
    assert Decimal(str(job['estimated_gpu_hours'])) == Decimal('0')


def test_submission_uow_still_rejects_zero_estimated_gpu_submission() -> None:
    """GPU 任务 estimated=0 仍然拒绝（回归保护）。"""
    from backend.repositories.submission import SubmissionUnitOfWork, SubmissionWrite
    from test_v3_submission_uow import _facts, _host, _experiment_id

    host = _host()
    # 测试桩默认未声明 gpu_request_json；真实 manifest 里该列存在（见
    # model_definitions.py TrainingJob）。按真实声明补齐后重声明。
    training_job_model = host.gateway.declared_v3_models['TrainingJob']
    host.declare_model(
        'TrainingJob',
        fields={**training_job_model.fields, 'gpu_request_json': 'json'},
        operations=tuple(sorted(training_job_model.operations)),
        readable_fields=tuple(sorted(training_job_model.readable_fields | {'gpu_request_json'})),
        writable_fields=tuple(sorted(training_job_model.writable_fields | {'gpu_request_json'})),
        filters={'idempotency_key': ('eq',)},
        version_field='version',
        idempotency_field='idempotency_key',
        auto_now_add_fields=('submitted_at',),
    )
    project_id, _pool_id = _facts(host)
    uow = SubmissionUnitOfWork(host.context().data)

    write = SubmissionWrite(
        project_id=project_id,
        submitted_by_user_id=7,
        estimated_gpu_hours=Decimal('0'),
        runner_kind='docker',
        node_constraint={'cpu_model': 'x86'},
        job_values={
            'project_id': project_id,
            'experiment_id': _experiment_id(project_id),
            'submitted_by_user_id': 7,
            'state': 'queued',
            'estimated_gpu_hours': Decimal('0'),
            'reserved_gpu_hours': Decimal('0'),
            'gpu_request_json': {'count': 1, 'kind': 'gpu', 'vendor': 'nvidia', 'min_memory_gb': 0},
            'repro_bundle_json': {'seed': 1},
        },
        outbox_payload={'project_id': project_id, 'estimated_gpu_hours': '0'},
        idempotency_key='submit-gpu-zero-1',
    )
    with pytest.raises(ValueError, match='提交额度'):
        uow.submit(write)
