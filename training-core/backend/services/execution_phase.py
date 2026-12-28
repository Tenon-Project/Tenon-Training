"""Read-only public execution phase: separate scheduler protocol state from user-visible progress."""
from __future__ import annotations

from src.plugin_sdk.optional_member import read_optional_member
from datetime import datetime, timezone

from src.plugin_sdk.data import DataFilter, DataQuery, DataSort

TERMINAL = frozenset({'completed', 'failed', 'cancelled', 'preempted', 'deleted'})
INITIAL_STATES = frozenset({'queued', 'allocating', 'dispatching'})


def _as_datetime(value):
    if isinstance(value, datetime):
        return value
    if isinstance(value, str) and value:
        try:
            return datetime.fromisoformat(value.replace('Z', '+00:00'))
        except ValueError:
            return None
    return None


def confirmed_run_start(job, data=None):
    """Use current attempt evidence; legacy terminal fallback timestamps are not proof."""
    state = str(read_optional_member(job, lambda member: member.state, '') or '')
    started = _as_datetime(read_optional_member(job, lambda member: member.started_at, None))
    finished = _as_datetime(read_optional_member(job, lambda member: member.finished_at, None))
    if state == 'running':
        return started
    if state not in TERMINAL:
        return None
    handle = str(read_optional_member(job, lambda member: member.runner_exec_handle, '') or '')
    if handle and data is not None:
        try:
            page = data.repository('TrainingJobAttempt').list(DataQuery(
                filters=(DataFilter('job_id', 'eq', str(job.id)),
                         DataFilter('project_id', 'eq', str(job.project_id)),
                         DataFilter('runner_exec_handle', 'eq', handle)),
                ordering=(DataSort('attempt_no', 'desc'),), page_size=1,
                select=('job_id', 'project_id', 'runner_exec_handle', 'started_at', 'attempt_no'),
            ))
            if page.records:
                fields = page.records[0].fields
                if (str(fields.get('job_id')) == str(job.id)
                        and str(fields.get('project_id')) == str(job.project_id)
                        and fields.get('runner_exec_handle') == handle):
                    attempt_start = _as_datetime(fields.get('started_at'))
                    if attempt_start is not None and (finished is None or attempt_start <= finished):
                        return attempt_start
        except Exception:
            # Old deployments may not have a retained attempt; fail closed below.
            pass
    # Successful completion or a real exit code with strictly distinct actual
    # timestamps is useful for old records predating attempt-level start times.
    # An old failed dispatch synthesized start == finish; that is not running.
    if state == 'completed':
        return started if started and (finished is None or started < finished) else None
    if handle and read_optional_member(job, lambda member: member.exit_code, None) is not None and started and finished and started < finished:
        return started
    return None


def _has_live_allocation(job, repository):
    request = read_optional_member(job, lambda member: member.gpu_request_json, {}) or {}
    handle = bool(read_optional_member(job, lambda member: member.runner_exec_handle, None))
    bound_nodes = tuple(read_optional_member(job, lambda member: member.assigned_node_uuids, ()) or ())
    if request.get('kind') == 'cpu' or request.get('vendor') == 'cpu':
        # CPU-only tasks with no explicit compute quota still have a confirmed
        # node selection once the Core ensure transaction binds the handle.
        return bool((handle and bound_nodes) or repository.reserved_compute_nodes(str(job.id)))
    ids = set(read_optional_member(job, lambda member: member.assigned_gpu_alloc_ids, ()) or ())
    for allocation in repository.list_job_gpu_allocations(str(job.id)):
        if str(allocation.job_id) != str(job.id) or allocation.state not in {'reserved', 'active'}:
            continue
        if not ids or allocation.id in ids:
            return True
    return False


def execution_phase_projection(job, *, data=None, lookup=True):
    """Authoritative additive projection; never mutate the scheduler's raw state.

    execution_phase is the current user-facing status; execution_stage is the last
    reached lifecycle position (needed for failed/cancelled terminal markers).
    """
    state = str(job.state)
    actual_start = confirmed_run_start(job, data if lookup else None)
    if state in TERMINAL:
        if state == 'completed':
            stage = 'completed'
        elif actual_start is not None:
            stage = 'running'
        elif (read_optional_member(job, lambda member: member.runner_exec_handle, None) and read_optional_member(job, lambda member: member.assigned_node_uuids, ())) or read_optional_member(job, lambda member: member.failure_type, '') == 'dispatch_retry_exhausted':
            stage = 'initializing'
        elif read_optional_member(job, lambda member: member.failure_type, '') == 'dispatch_prepare_failed':
            stage = 'scheduling'
        else:
            stage = 'queued'
        return {'execution_phase': state, 'execution_stage': stage,
                'actual_started_at': actual_start.isoformat() if actual_start else None}
    if state in {'running', 'dispatching'} and lookup and data is not None:
        from .reliable_exit import current_exit
        proof = current_exit(data, job)
        if proof is not None:
            return {'execution_phase': 'finalizing', 'execution_stage': 'running',
                    'actual_started_at': datetime.fromtimestamp(proof['started_at'], tz=timezone.utc).isoformat(),
                    'actual_finished_at': datetime.fromtimestamp(proof['process']['finished_at'], tz=timezone.utc).isoformat(),
                    'compute_released': proof['released'] is True}
    phase = state
    if state == 'running':
        phase = 'running' if actual_start else 'initializing'
    elif state == 'dispatching':
        # A committed Core dispatch proves resource selection; actual running is
        # a separate trusted runner state transition.
        phase = 'initializing'
    elif state in {'queued', 'allocating'}:
        phase = 'queued' if state == 'queued' else 'scheduling'
        if lookup and data is not None:
            try:
                from ..scheduler.repositories import SchedulerDataRepository
                repository = SchedulerDataRepository(data)
                entry = repository.get_queue_entry_by_job(str(job.id))
                if (entry is not None and entry.state == 'waiting') or (state == 'queued' and (entry is None or entry.state not in {'allocating', 'ready', 'dispatched'})):
                    # A requeued entry is waiting for a new dispatch epoch; an
                    # older bound handle or leaked reservation is not readiness.
                    return {'execution_phase': 'queued', 'execution_stage': 'queued', 'actual_started_at': None}
                phase = 'scheduling'
                if _has_live_allocation(job, repository):
                    phase = 'initializing'
            except Exception:
                # A read failure never promotes scheduling to running or reveals
                # another task's allocations. Committed dispatch is handled above.
                pass
        elif state == 'allocating' and read_optional_member(job, lambda member: member.runner_exec_handle, None) and read_optional_member(job, lambda member: member.assigned_node_uuids, ()):
            # Cheap list-only projection: Core bound assignment already proved.
            phase = 'initializing'
    stage = phase if phase in {'queued', 'scheduling', 'initializing', 'running'} else 'queued'
    return {'execution_phase': phase, 'execution_stage': stage,
            'actual_started_at': actual_start.isoformat() if actual_start else None}
