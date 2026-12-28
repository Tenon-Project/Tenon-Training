"""项目创建意图的更新后重放、删除后拒绝和事务回滚。"""
from __future__ import annotations

from decimal import Decimal
from decimal import localcontext
import hashlib
import json

import pytest
from django.db import OperationalError
from django.db.models import Model
from src.plugin_sdk.errors import PluginUnavailableError

import training_core_test_factories as F


@pytest.fixture(autouse=True)
def declared_project_data(monkeypatch: pytest.MonkeyPatch) -> None:
    """将服务绑定到真实的插件SDK数据网关。"""
    F.bind_declared_worker_plugin(monkeypatch)


@pytest.mark.django_db(transaction=True)
def test_signed_and_scaled_zero_replay_is_the_same_creation_intent():
    from backend.services.project import create_project

    F.make_user_pool(user_id=489, total=None)
    first = create_project(F.actor(489), name='zero-project', pool_total_gpu_hours=Decimal('-0'),
        agent_auto_approve_threshold_gpu_hours=Decimal('-0'), idempotency_key='zero-intent')
    for amount in (Decimal('0.000000'), Decimal('-0.000000')):
        replay = create_project(F.actor(489), name='zero-project', pool_total_gpu_hours=amount,
            agent_auto_approve_threshold_gpu_hours=Decimal('0'), idempotency_key='zero-intent')
        assert str(replay.id) == str(first.id)
    assert F.get_model('ProjectCreationIntent').objects.count() == 1
    assert F.get_model('ProjectMember').objects.filter(project_id=first.id).count() == 1
    assert F.get_model('JobOutboxEvent').objects.filter(event_type='training.project.created').count() == 1


@pytest.mark.parametrize('pool_sign,threshold_sign', [('-', '-'), ('-', ''), ('', '-'), ('', '')])
@pytest.mark.django_db(transaction=True)
def test_old_signed_zero_fingerprint_remains_replayable_without_rewriting_it(monkeypatch, pool_sign, threshold_sign):
    from backend.repositories.project_management import ProjectManagementRepository
    from backend.services.project import create_project

    observed = {}
    original = ProjectManagementRepository.create_project
    def capture(self, **kwargs):
        observed.update(kwargs['values'])
        return original(self, **kwargs)
    monkeypatch.setattr(ProjectManagementRepository, 'create_project', capture)
    F.make_user_pool(user_id=490, total=None)
    first = create_project(F.actor(490), name='old-zero-project', pool_total_gpu_hours=Decimal(pool_sign + '0'),
        agent_auto_approve_threshold_gpu_hours=Decimal(threshold_sign + '0'), idempotency_key='old-zero-intent')
    old_values = {key: str(value.normalize()) if isinstance(value, Decimal) else value for key, value in observed.items()}
    legacy_hash = hashlib.sha256(json.dumps(old_values, sort_keys=True, separators=(',', ':'),
        ensure_ascii=False, allow_nan=False).encode()).hexdigest()
    Intent = F.get_model('ProjectCreationIntent')
    Intent.objects.filter(idempotency_key='old-zero-intent').update(fingerprint=legacy_hash)
    replay = create_project(F.actor(490), name='old-zero-project', pool_total_gpu_hours=Decimal('0.000000'),
        agent_auto_approve_threshold_gpu_hours=Decimal('0.000000'), idempotency_key='old-zero-intent')
    assert str(replay.id) == str(first.id)
    assert Intent.objects.get(idempotency_key='old-zero-intent').fingerprint == legacy_hash


def test_creation_fingerprint_preserves_exact_amount_under_a_different_decimal_context():
    from backend.repositories.project_management import _creation_fingerprint

    values = {'pool_total_gpu_hours': Decimal('123456789012.123456')}
    normal = _creation_fingerprint(values)
    with localcontext() as context:
        context.prec = 6
        assert _creation_fingerprint(values) == normal
    assert _creation_fingerprint({'pool_total_gpu_hours': Decimal('50.000')}) == _creation_fingerprint(
        {'pool_total_gpu_hours': Decimal('5E+1')})


@pytest.mark.django_db(transaction=True)
def test_original_creation_replay_after_metadata_update_preserves_current_state() -> None:
    """不可变指纹允许原意图重放，且不会回滚后续合法修改。"""
    from backend.services.project import create_project, update_project_meta

    F.make_user_pool(user_id=481, total=None)
    actor = F.actor(481, is_superuser=True)
    first = create_project(actor, name='original', description='initial',
        pool_total_gpu_hours=Decimal('5'), idempotency_key='intent-update-replay')
    update_project_meta(actor, str(first.id), name='updated', description='current')
    replay = create_project(actor, name='original', description='initial',
        pool_total_gpu_hours=Decimal('5.000'), idempotency_key='intent-update-replay')
    assert str(replay.id) == str(first.id)
    assert replay.name == 'updated' and replay.description == 'current'
    assert F.get_model('ProjectCreationIntent').objects.filter(idempotency_key='intent-update-replay').count() == 1
    assert F.get_model('ProjectMember').objects.filter(project_id=first.id).count() == 1
    assert F.get_model('JobOutboxEvent').objects.filter(event_type='training.project.created').count() == 1


@pytest.mark.django_db(transaction=True)
def test_removed_project_cannot_be_recreated_by_old_creation_intent() -> None:
    """保留的创建意图不能用于重新创建已不存在的项目。"""
    from backend.exceptions import Conflict
    from backend.services.project import create_project

    F.make_user_pool(user_id=482, total=None)
    actor = F.actor(482)
    first = create_project(actor, name='deleted', pool_total_gpu_hours=Decimal('0'),
        idempotency_key='intent-deleted-replay')
    F.get_model('Project').objects.filter(pk=first.id).delete()
    with pytest.raises(Conflict):
        create_project(actor, name='deleted', pool_total_gpu_hours=Decimal('0'),
            idempotency_key='intent-deleted-replay')
    assert not F.get_model('Project').objects.filter(pk=first.id).exists()
    assert F.get_model('ProjectCreationIntent').objects.filter(idempotency_key='intent-deleted-replay').count() == 1


@pytest.mark.django_db(transaction=True)
@pytest.mark.parametrize('failure_model', ('ProjectCreationIntent', 'ProjectMember', 'JobOutboxEvent'))
def test_partial_creation_failure_rolls_back_all_new_facts(failure_model: str, monkeypatch: pytest.MonkeyPatch) -> None:
    """真实写入后的存储异常必须回滚项目、意图、成员及事件。"""
    from backend.services.project import create_project

    F.make_user_pool(user_id=483, total=None)
    names = ('Project', 'ProjectCreationIntent', 'ProjectMember', 'JobOutboxEvent')
    before = {name: F.get_model(name).objects.count() for name in names}
    model = F.get_model(failure_model)
    original_save = model.save

    def fail_after_write(row: Model, *args: object, **kwargs: object) -> None:
        """在目标事实已写入事务后注入数据库故障。"""
        original_save(row, *args, **kwargs)
        raise OperationalError('injected storage failure')

    monkeypatch.setattr(model, 'save', fail_after_write)
    with pytest.raises(PluginUnavailableError):
        create_project(F.actor(483), name='rollback', pool_total_gpu_hours=Decimal('0'),
            idempotency_key='intent-rollback-' + failure_model)
    assert {name: F.get_model(name).objects.count() for name in names} == before
    pool = F.get_model('UserResourcePool').objects.get(user_id=483)
    assert pool.used_this_cycle == pool.reserved_this_cycle == Decimal('0')
