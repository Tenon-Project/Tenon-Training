"""IDOR tests for scheduler plugin APIs.

queue.snapshot must filter out jobs the actor cannot see in training-core's
project membership scope. cluster.capacity is intentionally NOT scoped — it
returns aggregate cluster numbers visible to any authorized caller.
"""
from __future__ import annotations

import uuid

import pytest
from django.apps import apps as django_apps
from src.plugin_sdk.runtime import bind_context
from src.apps.plugin.core.manager import plugin_manager


pytestmark = pytest.mark.security


def _queue_entry():
    return django_apps.get_model('training_scheduler', 'QueueEntry')


def _read_actor(user_id: int = 42):
    return {
        'user_id': user_id,
        'is_superuser': False,
        'permissions': ('training.scheduler.read',),
    }


@pytest.mark.django_db
def test_queue_snapshot_drops_jobs_invisible_to_actor(monkeypatch):
    from backend.services.plugin_apis_v3 import api_queue_snapshot, configure_plugin_apis

    QE = _queue_entry()
    own = uuid.uuid4()
    others = [uuid.uuid4() for _ in range(3)]
    QE.objects.create(job_id=own, state=QE.STATE_WAITING)
    for j in others:
        QE.objects.create(job_id=j, state=QE.STATE_WAITING)

    visible = {str(own)}

    def filter_visible(actor, job_ids):
        return [j for j in job_ids if j in visible]

    configure_plugin_apis(filter_visible_job_ids=filter_visible)

    plugin = plugin_manager.registry.get_plugin('training-scheduler')
    assert plugin is not None
    with bind_context(plugin.sdk_service.ctx):
        snap = api_queue_snapshot(_read_actor())
    seen_ids = {e.job_id for e in snap.waiting}
    assert seen_ids == visible, (
        f'actor saw extra jobs: {seen_ids - visible}'
    )


@pytest.mark.django_db
def test_queue_snapshot_superuser_sees_all(monkeypatch):
    from backend.services.plugin_apis_v3 import api_queue_snapshot, configure_plugin_apis

    QE = _queue_entry()
    for _ in range(3):
        QE.objects.create(job_id=uuid.uuid4(), state=QE.STATE_WAITING)

    configure_plugin_apis(filter_visible_job_ids=lambda actor, ids: list(ids))

    plugin = plugin_manager.registry.get_plugin('training-scheduler')
    assert plugin is not None
    with bind_context(plugin.sdk_service.ctx):
        snap = api_queue_snapshot({'user_id': 1, 'is_superuser': True})
    assert len(snap.waiting) == 3
