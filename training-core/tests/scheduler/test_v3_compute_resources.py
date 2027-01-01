from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from uuid import uuid4

import pytest
from django.db import close_old_connections, connection

from test_v3_job_allocation_guard_postgres import _repository


pytestmark = [pytest.mark.integration, pytest.mark.django_db(transaction=True)]


def _claim(repository, entry, placement):
    return repository.claim_queue_entry_and_reserve_gpu_allocations(
        entry_id=entry.id,
        job_id=entry.job_id,
        selections=(),
        node_uuid=placement.nodes[0][0],
        expected_entry_state="waiting",
        expected_entry_version=entry.version,
        compute=placement,
    )


def test_compute_reservation_rolls_back_when_full_and_releases_on_completion():
    from backend.scheduler.compute_resources import ComputeCapacityUnavailable, ComputePlacement, ComputeResources

    repository = _repository(calls=[])
    node = str(uuid4())
    resources = ComputeResources(2, 4 * 1024**3, 20 * 1024**3)
    capacity = ComputeResources(8, 32 * 1024**3, 25 * 1024**3, 25 * 1024**3)
    placement = ComputePlacement(resources, ((node, capacity),))
    winner = repository.enqueue_queue_entry(job_id=str(uuid4()), priority=0)
    waiting = repository.enqueue_queue_entry(job_id=str(uuid4()), priority=0)

    claimed = _claim(repository, winner, placement)
    replay = repository.claim_queue_entry_and_reserve_gpu_allocations(
        entry_id=claimed.entry.id,
        job_id=winner.job_id,
        selections=(),
        node_uuid=node,
        expected_entry_state="allocating",
        expected_entry_version=claimed.entry.version,
        expected_replay_allocations=(),
        compute=placement,
    )
    assert replay.entry.version == claimed.entry.version
    assert repository.node_compute_usage()[node] == resources

    with pytest.raises(ComputeCapacityUnavailable):
        _claim(repository, waiting, placement)

    assert repository.get_queue_entry_by_job(waiting.job_id).state == "waiting"
    repository.mark_queue_entry_dispatched(claimed.entry.id)
    cancelling = repository.cancel_queue_entry(job_id=winner.job_id)
    assert cancelling.request_runner_cancellation_after_commit
    assert repository.node_compute_usage()[node] == resources
    repository.complete_terminal_queue_entry(job_id=winner.job_id)
    repository.complete_terminal_queue_entry(job_id=winner.job_id)
    assert node not in repository.node_compute_usage()
    _claim(repository, waiting, placement)
    assert repository.reserved_compute_nodes(waiting.job_id) == (node,)


@pytest.mark.postgresql
def test_concurrent_compute_claims_do_not_oversubscribe_a_postgres_node():
    from backend.scheduler.compute_resources import ComputeCapacityUnavailable, ComputePlacement, ComputeResources

    if connection.vendor != "postgresql":
        pytest.skip("requires PostgreSQL row-lock semantics")
    repository = _repository(calls=[])
    node = str(uuid4())
    resources = ComputeResources(2, 4 * 1024**3, 20 * 1024**3)
    capacity = ComputeResources(8, 32 * 1024**3, 25 * 1024**3, 25 * 1024**3)
    placement = ComputePlacement(resources, ((node, capacity),))
    entries = [repository.enqueue_queue_entry(job_id=str(uuid4()), priority=0) for _ in range(2)]
    gate = Barrier(2)

    def claim(entry):
        close_old_connections()
        try:
            gate.wait(timeout=5)
            _claim(_repository(calls=[]), entry, placement)
            return "allocating"
        except ComputeCapacityUnavailable:
            return "waiting"
        finally:
            close_old_connections()

    with ThreadPoolExecutor(max_workers=2) as workers:
        assert sorted(workers.map(claim, entries)) == ["allocating", "waiting"]
    assert repository.node_compute_usage()[node] == resources
    assert sorted(repository.get_queue_entry_by_job(entry.job_id).state for entry in entries) == [
        "allocating", "waiting",
    ]


def test_storage_limits_and_disk_availability():
    from backend.scheduler.compute_policy import GIB, resolve_compute
    from backend.scheduler.compute_resources import ComputeCapacityUnavailable, ComputeResources
    env = {"kind": "docker"}
    request, _ = resolve_compute(env, None, "")
    assert request.storage_bytes == 20 * GIB
    assert not request.fits(ComputeResources(8, 32 * GIB))
    assert not request.fits(ComputeResources(8, 32 * GIB, 100 * GIB, 19 * GIB).after(ComputeResources(0, 0)))
    assert request.fits(ComputeResources(8, 32 * GIB, 100 * GIB, 21 * GIB).after(ComputeResources(1, GIB, 70 * GIB)))
    with pytest.raises(ComputeCapacityUnavailable):
        resolve_compute(env, None, "", storage_gib_limit=19)
