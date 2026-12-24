"""Compatibility facade for declared-data submission and cancellation."""

from __future__ import annotations

import uuid
from typing import Optional, Tuple

from src.plugin_sdk import Log
from src.plugin_sdk.time import system_now

from ..dtos import ActorContext, SubmissionResult, TrainingJobDTO
from .submission_contracts import JobSpec
from .workers_live_v3 import (
    cancellation_service_v3,
    resubmission_service_v3,
    submission_service_v3,
)


_PUBLISH_CALLBACKS: list = []
_URGENT_OUTBOX_DISPATCHERS: list = []


def register_submit_publisher(callback) -> None:
    if callable(callback) and callback not in _PUBLISH_CALLBACKS:
        _PUBLISH_CALLBACKS.append(callback)


def clear_submit_publishers() -> None:
    _PUBLISH_CALLBACKS.clear()


def register_urgent_outbox_dispatcher(callback) -> None:
    if callable(callback) and callback not in _URGENT_OUTBOX_DISPATCHERS:
        _URGENT_OUTBOX_DISPATCHERS.append(callback)


def clear_urgent_outbox_dispatchers() -> None:
    _URGENT_OUTBOX_DISPATCHERS.clear()


def _fire_publishers(payload: dict[str, object]) -> None:
    for callback in tuple(_PUBLISH_CALLBACKS):
        try:
            callback(dict(payload))
        except Exception as exc:
            Log.warning(
                f"[training-core] submit publisher callback failed: {type(exc).__name__}"
            )


def _publish_urgent_outbox_event(event_id: object) -> None:
    if not _URGENT_OUTBOX_DISPATCHERS:
        Log.warning(f"[training-core] urgent outbox dispatcher unavailable event_id={event_id}")
        return
    for dispatcher in tuple(_URGENT_OUTBOX_DISPATCHERS):
        try:
            dispatcher(str(event_id))
        except Exception as exc:
            Log.warning(
                f"[training-core] urgent outbox enqueue error event_id={event_id} "
                f"error={type(exc).__name__}"
            )


def _plugin():
    from .. import _get_plugin

    return _get_plugin()


def submission_service():
    return submission_service_v3(_plugin(), publish=_fire_publishers)


class SubmissionService:
    @staticmethod
    def submit(actor: ActorContext, spec: JobSpec) -> SubmissionResult:
        return submission_service().submit(actor, spec)


def _overrides(**values: object) -> dict[str, object]:
    return {name: value for name, value in values.items() if value is not None}


def retry_job(
    actor: ActorContext,
    job_id: str,
    *,
    idempotency_key: Optional[str] = None,
    priority: Optional[int] = None,
    max_runtime_seconds: Optional[int] = None,
    timeout_seconds: Optional[int] = None,
    resume_checkpoint_id: Optional[str] = None,
) -> SubmissionResult:
    key = str(idempotency_key or uuid.uuid4())
    return resubmission_service_v3(_plugin(), publish=_fire_publishers).retry(
        actor,
        str(job_id),
        idempotency_key=key,
        **_overrides(
            priority=priority,
            max_runtime_seconds=max_runtime_seconds,
            timeout_seconds=timeout_seconds,
            resume_checkpoint_id=resume_checkpoint_id,
        ),
    )


def clone_job(
    actor: ActorContext,
    job_id: str,
    *,
    idempotency_key: Optional[str] = None,
    priority: Optional[int] = None,
    max_runtime_seconds: Optional[int] = None,
    timeout_seconds: Optional[int] = None,
    resume_checkpoint_id: Optional[str] = None,
    entrypoint: Optional[str] = None,
    args: Optional[Tuple[str, ...]] = None,
    env_vars: Optional[dict] = None,
    secret_refs: Optional[Tuple[str, ...]] = None,
    working_dir: Optional[str] = None,
    gpu_request: Optional[dict] = None,
    node_constraint: Optional[dict] = None,
    dataset_version_ids: Optional[Tuple[str, ...]] = None,
    env_preset_version_id: Optional[str] = None,
    code_snapshot_id: Optional[str] = None,
) -> SubmissionResult:
    key = str(idempotency_key or uuid.uuid4())
    return resubmission_service_v3(_plugin(), publish=_fire_publishers).clone(
        actor,
        str(job_id),
        idempotency_key=key,
        **_overrides(
            priority=priority,
            max_runtime_seconds=max_runtime_seconds,
            timeout_seconds=timeout_seconds,
            resume_checkpoint_id=resume_checkpoint_id,
            entrypoint=entrypoint,
            args=args,
            env_vars=env_vars,
            secret_refs=secret_refs,
            working_dir=working_dir,
            gpu_request=gpu_request,
            node_constraint=node_constraint,
            dataset_version_ids=dataset_version_ids,
            env_preset_version_id=env_preset_version_id,
            code_snapshot_id=code_snapshot_id,
        ),
    )


def cancel_job(actor: ActorContext, job_id: str, *, transaction=None) -> TrainingJobDTO:
    cancellation_service_v3(_plugin(), publish=_publish_urgent_outbox_event).cancel(
        actor, str(job_id), now=system_now(), transaction=transaction,
    )
    from .job_query import get_job

    return get_job(actor, str(job_id), data=transaction)


__all__ = (
    "JobSpec",
    "SubmissionService",
    "cancel_job",
    "retry_job",
    "clone_job",
    "register_submit_publisher",
    "clear_submit_publishers",
    "register_urgent_outbox_dispatcher",
    "clear_urgent_outbox_dispatchers",
)
