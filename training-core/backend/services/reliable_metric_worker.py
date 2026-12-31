"""Recover framework/JSON metrics independently from confirmed runner output ACKs."""
from __future__ import annotations

import base64
from uuid import UUID

from src.plugin_sdk import Log
from src.plugin_sdk.cache_namespace import CacheKey
from src.plugin_sdk.data import RecordKey, UpdateRecord
from src.plugin_sdk.runtime import get_context

from ..repositories.log_ingest import LogIngestRepository
from .framework_log_metrics import parse_framework_metrics
from .log_ingest_v3 import _metrics

RELIABLE_METRIC_TASK_TYPE = 'training_core.reliable_metric_reconcile'
_READ_FRAMES = 32
_WRITE_FRAMES = 8
_SCAN_CURSORS = 16
_TAIL_BYTES = 65536
_SCAN_CACHE = 'reliable_metric_scan'
_SCAN_KEY = CacheKey({'scope': 'cursor'})
_SCAN_TTL = 300
_CURSOR_FIELDS = (
    'job_id', 'project_id', 'exec_handle_id', 'node_uuid', 'runner_kind',
    'old_last_seq', 'next_sequence', 'metric_next_sequence',
    'stdout_metric_tail', 'stdout_metric_discard',
)
_JOB_FIELDS = ('project_id', 'runner_exec_handle', 'runner_kind', 'assigned_node_uuids_json', 'submitted_by_user_id')


def _canonical_cursor(value):
    if type(value) is not str or str(UUID(value)) != value:
        raise ValueError('invalid metric cursor')
    return value


def _parse_frames(fields, frames, start):
    """Parse bounded contiguous stdout outside the database transaction."""
    old = base64.b64decode(fields['stdout_metric_tail'] or '', validate=True)
    discard = bool(fields['stdout_metric_discard'])
    if len(old) > _TAIL_BYTES:
        raise ValueError('metric tail exceeds limit')
    generic_observations = []
    framework_observations = []
    for index, frame in enumerate(frames):
        frame_keys = {'sequence', 'stream', 'offset', 'body', 'history_only'}
        if (
            type(frame) is not dict or set(frame) not in (frame_keys, frame_keys | {'gap_size'})
            or type(frame['sequence']) is not int or frame['sequence'] != start + index
            or frame['stream'] not in ('stdout', 'stderr') or type(frame['body']) is not bytes
            or type(frame['offset']) is not int or frame['offset'] < 0
            or type(frame['history_only']) is not bool
        ):
            raise ValueError('metric frame response invalid')
        if 'gap_size' in frame:
            if (
                frame['body'] or type(frame['gap_size']) is not int
                or not 0 < frame['gap_size'] <= 2**53 - 1
                or frame['offset'] + frame['gap_size'] > 2**53 - 1
            ):
                raise ValueError('metric gap response invalid')
            if frame['stream'] == 'stdout':
                old = b''
                # A missing byte range may end mid-line. Never join the
                # pre-gap parser context or accept the first unknown suffix.
                discard = True
            continue
        if not 0 < len(frame['body']) <= 8192:
            raise ValueError('metric frame response invalid')
        if frame['stream'] != 'stdout':
            continue
        body = frame['body']
        offset = frame['offset']
        if len(old) > min(offset, _TAIL_BYTES):
            raise ValueError('metric tail does not match stream offset')
        if frame['history_only']:
            # Historical replay cannot contribute partial context to a later
            # accepted active-frame metric observation.
            old = b''
            discard = not body.endswith(b'\n')
            continue
        window = old + body
        start_offset = offset - len(old)
        if b'\n' in body or b'\r' in body:
            framework_window = window
            framework_offset = start_offset
            if discard:
                newline_position = window.find(b'\n')
                if newline_position < 0:
                    framework_window = b''
                else:
                    framework_window = window[newline_position + 1:]
                    framework_offset += newline_position + 1
            framework_observations.extend(
                observed.draft for observed in parse_framework_metrics(framework_window, start_offset=framework_offset)
                if observed.anchor > offset
            )
        generic = old.rsplit(b'\n', 1)[-1] + body
        if discard:
            _, newline, generic = generic.partition(b'\n')
            if newline:
                discard = False
                window = window[window.find(b'\n') + 1:]
            else:
                generic = b''
        complete, newline, trailing = generic.rpartition(b'\n')
        if newline:
            metrics = _metrics(complete + newline, {})
            if metrics:
                generic_observations.append((frame['sequence'], metrics))
        if len(trailing) > _TAIL_BYTES:
            discard = True
        old = window[-_TAIL_BYTES:]
    return tuple(generic_observations), tuple(framework_observations), {
        'stdout_metric_tail': base64.b64encode(old).decode('ascii'),
        'stdout_metric_discard': discard,
    }


def _same_metric_state(initial, current):
    fields = (
        'job_id', 'project_id', 'exec_handle_id', 'node_uuid', 'runner_kind', 'old_last_seq',
        'metric_next_sequence', 'stdout_metric_tail', 'stdout_metric_discard',
    )
    return all(initial[name] == current[name] for name in fields)


def _current_job(job, cursor):
    return (
        str(job['project_id']) == str(cursor['project_id'])
        and job['runner_exec_handle'] == cursor['exec_handle_id']
        and job['runner_kind'] == cursor['runner_kind']
        and tuple(str(value) for value in job['assigned_node_uuids_json'] or ()) == (cursor['node_uuid'],)
    )


def _write_range(data, cursor, frames, start):
    generic, framework, tail = _parse_frames(cursor.fields, frames, start)
    end = start + len(frames)
    job_id = str(cursor.fields['job_id'])
    exec_handle_id = cursor.fields['exec_handle_id']
    repository = LogIngestRepository(data)
    with data.transaction() as tx:
        # Lock only for the short relational commit; never hold a row lock
        # during business-log backend reads or framework parsing.
        job = tx.repository('TrainingJob').get_for_update(key=RecordKey(job_id), select=_JOB_FIELDS)
        if job is None:
            return 0, 0
        cursors = tx.repository('TrainingReliableOutputCursor')
        current = cursors.get(key=cursor.key, select=_CURSOR_FIELDS)
        if current is None or not _same_metric_state(cursor.fields, current.fields) or current.fields['next_sequence'] < end:
            return 0, 0
        if str(job.fields['project_id']) != str(current.fields['project_id']):
            raise ValueError('metric cursor project mismatch')
        count = 0
        if _current_job(job.fields, current.fields):
            count += repository.record_reliable_json_metrics_in_transaction(tx, job_id, exec_handle_id, generic)
            count += repository.record_framework_metrics_in_transaction(tx, job_id, exec_handle_id, framework)
        # Historical frames advance their own cursor only. No job version
        # mutation, ACK sequence or diagnostic tail update is performed.
        cursors.update(current.key, UpdateRecord({'metric_next_sequence': end, **tail}),
                       expected_version=current.version, select=('metric_next_sequence',))
        owner = int(job.fields['submitted_by_user_id'])
    if count:
        try:
            from .job_telemetry_stream import publish_job_telemetry_update
            publish_job_telemetry_update(job_id, owner_user_id=owner, kind='job_metric')
        except Exception:
            Log.warning('[training-core] reliable metric telemetry update deferred')
    return len(frames), count


def process_metric_cursor(context, cursor_id):
    """Process at most one bounded read range, committing its contiguous sub-batches."""
    _canonical_cursor(cursor_id)
    data, logs = context.data, context.business_logs
    cursors = data.repository('TrainingReliableOutputCursor')
    cursor = cursors.get(key=RecordKey(cursor_id), select=_CURSOR_FIELDS)
    if cursor is None or cursor.fields['old_last_seq'] is None:
        return 0, 0
    start = int(cursor.fields['metric_next_sequence'])
    end = min(int(cursor.fields['next_sequence']), start + _READ_FRAMES)
    if start >= end:
        return 0, 0
    if start <= cursor.fields['old_last_seq']:
        raise ValueError('metric cursor overlaps legacy output')
    result = logs.execution_read_confirmed_range(cursor_id=cursor_id, start=start, end=end)
    frames = result.get('frames')
    if type(frames) is not list or len(frames) != end - start:
        raise ValueError('confirmed metric range incomplete')
    processed = count = 0
    for index in range(0, len(frames), _WRITE_FRAMES):
        chunk = frames[index:index + _WRITE_FRAMES]
        if index:
            cursor = cursors.get(key=RecordKey(cursor_id), select=_CURSOR_FIELDS)
            if cursor is None or cursor.fields['metric_next_sequence'] != start + index:
                break
        consumed, created = _write_range(data, cursor, chunk, start + index)
        if not consumed:
            break
        processed += consumed
        count += created
    return processed, count


def reconcile_reliable_metrics(payload):
    """Periodic retry and fairness sweep; no log body is cached or put in the queue."""
    if type(payload) is not dict or not set(payload) <= {'cursor_id'}:
        raise ValueError('invalid reliable metric worker payload')
    context = get_context()
    if 'cursor_id' in payload:
        cursor_id = _canonical_cursor(payload['cursor_id'])
        consumed, created = process_metric_cursor(context, cursor_id)
        return {'scanned': 1, 'processed': consumed, 'written': created, 'failed': 0}
    cache = context.cache.namespace(_SCAN_CACHE)
    try:
        after = cache.get(key=_SCAN_KEY, default='')
        if after:
            _canonical_cursor(after)
        else:
            after = ''
    except Exception:
        after = ''
    page = context.business_logs.execution_pending_metric_cursors(limit=_SCAN_CURSORS, after_id=after)
    ids = page.get('cursor_ids')
    next_after = page.get('next_after_id')
    if type(ids) is not list or len(ids) > _SCAN_CURSORS or type(next_after) is not str:
        raise ValueError('metric cursor page invalid')
    for cursor_id in ids:
        _canonical_cursor(cursor_id)
    if next_after and (not ids or next_after != ids[-1]):
        raise ValueError('metric scan continuation invalid')
    processed = written = failed = 0
    failure_types = set()
    for cursor_id in ids:
        try:
            consumed, created = process_metric_cursor(context, cursor_id)
            processed += consumed
            written += created
        except Exception as exc:
            failed += 1
            failure_types.add(type(exc).__name__)
    if failed:
        Log.warning(f'[training-core] reliable metric range retry scheduled count={failed} errors={",".join(sorted(failure_types))}')
    try:
        # Even a failed cursor cannot starve the rest of the page; returning
        # to the beginning after the last page retries it on the next sweep.
        cache.set(key=_SCAN_KEY, value=next_after, ttl_seconds=_SCAN_TTL)
    except Exception as exc:
        Log.warning(f'[training-core] reliable metric scan position unavailable error={type(exc).__name__}')
    return {'scanned': len(ids), 'processed': processed, 'written': written, 'failed': failed}
