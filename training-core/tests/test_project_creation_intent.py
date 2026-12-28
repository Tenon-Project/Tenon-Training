"""项目创建幂等意图的持久化与冲突边界测试。"""
from __future__ import annotations

from decimal import Decimal

import pytest

import training_core_test_factories as F


@pytest.fixture(autouse=True)
def _bind_project_declared_data(monkeypatch: pytest.MonkeyPatch):
    return F.bind_declared_worker_plugin(monkeypatch)


@pytest.mark.django_db(transaction=True)
def test_repeated_create_with_same_key_and_payload_returns_original_project():
    """相同幂等键与相同载荷重放时返回原项目且不重复写入。"""
    from backend.services.project import create_project

    F.make_user_pool(user_id=410, total=None)
    first = create_project(
        F.actor(410, is_superuser=True),
        name='intent-replay-project',
        pool_total_gpu_hours=Decimal('5'),
        idempotency_key='project-intent-replay-1',
    )
    second = create_project(
        F.actor(410, is_superuser=True),
        name='intent-replay-project',
        pool_total_gpu_hours=Decimal('5'),
        idempotency_key='project-intent-replay-1',
    )

    assert str(second.id) == str(first.id)

    Project = F.get_model('Project')
    Intent = F.get_model('ProjectCreationIntent')
    ProjectMember = F.get_model('ProjectMember')
    assert Project.objects.filter(idempotency_key='project-intent-replay-1').count() == 1
    assert Intent.objects.filter(idempotency_key='project-intent-replay-1').count() == 1
    assert ProjectMember.objects.filter(project_id=first.id).count() == 1

    intent = Intent.objects.get(idempotency_key='project-intent-replay-1')
    assert intent.actor_user_id == 410
    assert str(intent.project_id) == str(first.id)
    assert len(intent.fingerprint) == 64


@pytest.mark.django_db(transaction=True)
def test_same_key_with_different_payload_is_rejected_as_conflict():
    """同一幂等键但载荷不同必须拒绝，且不产生第二个项目。"""
    from backend.exceptions import Conflict
    from backend.services.project import create_project

    F.make_user_pool(user_id=411, total=None)
    create_project(
        F.actor(411, is_superuser=True),
        name='intent-original-name',
        pool_total_gpu_hours=Decimal('5'),
        idempotency_key='project-intent-conflict-1',
    )

    with pytest.raises(Conflict):
        create_project(
            F.actor(411, is_superuser=True),
            name='intent-changed-name',
            pool_total_gpu_hours=Decimal('5'),
            idempotency_key='project-intent-conflict-1',
        )

    Project = F.get_model('Project')
    assert Project.objects.filter(idempotency_key='project-intent-conflict-1').count() == 1
    row = Project.objects.get(idempotency_key='project-intent-conflict-1')
    assert row.name == 'intent-original-name'


@pytest.mark.django_db(transaction=True)
def test_same_key_by_different_actor_is_rejected_as_conflict():
    """幂等键被其他用户占用时必须拒绝，不能跨用户复用意图。"""
    from backend.exceptions import Conflict
    from backend.services.project import create_project

    F.make_user_pool(user_id=412, total=None)
    create_project(
        F.actor(412),
        name='intent-owner-project',
        pool_total_gpu_hours=Decimal('0'),
        idempotency_key='project-intent-cross-actor',
    )

    with pytest.raises(Conflict):
        create_project(
            F.actor(413),
            name='intent-owner-project',
            pool_total_gpu_hours=Decimal('0'),
            idempotency_key='project-intent-cross-actor',
        )

    Project = F.get_model('Project')
    assert Project.objects.filter(idempotency_key='project-intent-cross-actor').count() == 1
    assert Project.objects.get(idempotency_key='project-intent-cross-actor').created_by_id == 412


@pytest.mark.django_db(transaction=True)
def test_project_without_intent_row_is_not_replayable():
    """存在同键项目但缺少原始意图时不得静默重放。"""
    from backend.exceptions import Conflict
    from backend.services.project import create_project

    Project = F.get_model('Project')
    Project.objects.create(
        id=__import__('uuid').uuid4(),
        name='legacy-project',
        slug='legacy',
        owner_user_id=414,
        budget_source_user_id=414,
        pool_total_gpu_hours=Decimal('0'),
        pool_used_gpu_hours=Decimal('0'),
        pool_reserved_gpu_hours=Decimal('0'),
        archived=False,
        over_committed=False,
        created_by_id=414,
        idempotency_key='project-intent-missing',
    )

    with pytest.raises(Conflict):
        create_project(
            F.actor(414),
            name='legacy-project',
            pool_total_gpu_hours=Decimal('0'),
            idempotency_key='project-intent-missing',
        )


@pytest.mark.django_db(transaction=True)
def test_quota_rejection_leaves_no_intent_or_project():
    """配额拒绝时项目与意图都不得残留。"""
    from backend.exceptions import Forbidden
    from backend.services.project import create_project

    F.make_user_pool(user_id=415, total='1')

    with pytest.raises(Forbidden):
        create_project(
            F.actor(415),
            name='intent-over-quota',
            pool_total_gpu_hours=Decimal('10'),
            idempotency_key='project-intent-over-quota',
        )

    Project = F.get_model('Project')
    Intent = F.get_model('ProjectCreationIntent')
    assert not Project.objects.filter(idempotency_key='project-intent-over-quota').exists()
    assert not Intent.objects.filter(idempotency_key='project-intent-over-quota').exists()


@pytest.mark.django_db(transaction=True)
def test_fingerprint_ignores_decimal_text_representation():
    """等价 Decimal 写法的载荷指纹一致，可安全重放。"""
    from backend.services.project import create_project

    F.make_user_pool(user_id=416, total=None)
    first = create_project(
        F.actor(416, is_superuser=True),
        name='intent-decimal-project',
        pool_total_gpu_hours=Decimal('5'),
        idempotency_key='project-intent-decimal',
    )
    replay = create_project(
        F.actor(416, is_superuser=True),
        name='intent-decimal-project',
        pool_total_gpu_hours=Decimal('5.000'),
        idempotency_key='project-intent-decimal',
    )

    assert str(replay.id) == str(first.id)


@pytest.mark.django_db(transaction=True)
def test_concurrent_same_key_creation_yields_exactly_one_project():
    """并发同键创建必须收敛为一个项目、一个意图、一个成员与一个事件。

    用真实线程同时发起创建：两个执行者可能都读到"意图不存在"，随后其中一个
    先写入、另一个在唯一约束上失败。业务层应把它视为同一意图的重复提交
    （返回既有项目）或显式冲突，但绝不能产生第二套资源。

    每个线程必须各自关闭数据库连接：Django 的 SQLite 连接是线程私有的，
    复用主线程连接会让并发退化成串行并掩盖真实竞争。
    """
    import threading

    from django.db import connections

    from backend.exceptions import Conflict
    from backend.services.project import create_project

    F.make_user_pool(user_id=417, total=None)
    actor = F.actor(417, is_superuser=True)
    outcomes: list[object] = []
    barrier = threading.Barrier(2, timeout=10)

    def attempt() -> None:
        try:
            barrier.wait()
            outcomes.append(create_project(
                actor,
                name='intent-concurrent-project',
                pool_total_gpu_hours=Decimal('5'),
                idempotency_key='project-intent-concurrent',
            ))
        except Conflict as exc:
            outcomes.append(exc)
        except Exception as exc:  # noqa: BLE001 - 记录真实并发异常供断言使用
            outcomes.append(exc)
        finally:
            connections.close_all()

    threads = [threading.Thread(target=attempt) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert all(not thread.is_alive() for thread in threads), '并发创建线程未退出'

    conflicts = [item for item in outcomes if isinstance(item, Conflict)]
    created = [item for item in outcomes if not isinstance(item, Exception)]
    assert len(created) + len(conflicts) == 2, f'出现非预期异常: {outcomes}'
    assert created, '并发创建必须至少有一方成功'

    # 无论哪一方胜出，最终资源都只能有一份。
    Project = F.get_model('Project')
    Intent = F.get_model('ProjectCreationIntent')
    ProjectMember = F.get_model('ProjectMember')
    JobOutboxEvent = F.get_model('JobOutboxEvent')
    project_ids = set(
        Project.objects.filter(idempotency_key='project-intent-concurrent')
        .values_list('id', flat=True)
    )
    assert len(project_ids) == 1
    assert Intent.objects.filter(idempotency_key='project-intent-concurrent').count() == 1
    only_project_id = next(iter(project_ids))
    assert ProjectMember.objects.filter(project_id=only_project_id).count() == 1
    assert JobOutboxEvent.objects.filter(
        event_type='training.project.created', aggregate_id=only_project_id,
    ).count() == 1
