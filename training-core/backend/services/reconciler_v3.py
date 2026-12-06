"""SDK V3 training job reconciler."""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime, timedelta
from decimal import Decimal

from src.plugin_sdk.data import DataClient
from src.plugin_sdk.time import parse_datetime_value

from ..repositories.reconciler import JobReconcilerRepository, ReconcileCandidate


def _mapping(value: object) -> dict[str, object]:
    if type(value) is dict:
        return dict(value)
    if type(value) is str:
        try:
            parsed = json.loads(value)
        except (TypeError, ValueError):
            return {}
        return parsed if type(parsed) is dict else {}
    return {}


def _time(value: object) -> datetime | None:
    if value in (None, ""):
        return None
    parsed = value if type(value) is datetime else parse_datetime_value(value)
    return parsed if type(parsed) is datetime and parsed.tzinfo is not None else None


def _gpu_count(candidate: ReconcileCandidate) -> int:
    gpu = _mapping(candidate.gpu_request)
    constraint = _mapping(candidate.node_constraint)
    for key in ("count", "gpu_count", "gpus"):
        value = gpu.get(key, constraint.get(key))
        if type(value) is int and 0 <= value <= 1024:
            return value
    return 0


class JobReconcilerV3Service:
    __slots__ = ("__has_runner", "__repository", "__settle")

    def __init__(self, data: DataClient, *, has_runner, settle) -> None:
        if type(data) is not DataClient or not callable(has_runner) or not callable(settle):
            raise TypeError("JobReconcilerV3Service 依赖无效")
        self.__repository = JobReconcilerRepository(data)
        self.__has_runner = has_runner
        self.__settle = settle

    def reconcile(self, payload: Mapping[str, object], *, now: datetime) -> dict[str, int]:
        if type(payload) is not dict or payload:
            raise ValueError("reconciler payload 必须是空对象")
        if type(now) is not datetime or now.tzinfo is None:
            raise ValueError("now 必须包含时区")
        cutoff = now - timedelta(minutes=5)
        result = {
            "checked_count": 0, "blocked_count": 0, "unblocked_count": 0,
            "settled": 0, "stuck_mid_recovered": 0, "submission_reemitted": 0,
        }
        for candidate in self.__repository.unsettled_terminal(cutoff):
            started = _time(candidate.started_at) or _time(candidate.submitted_at)
            finished = _time(candidate.finished_at)
            seconds = max((finished - started).total_seconds(), 0) if started and finished else 0
            actual = (Decimal(str(seconds)) / Decimal("3600") * _gpu_count(candidate)).quantize(
                Decimal("0.000001")
            )
            try:
                self.__settle(candidate, actual)
            except Exception:
                continue
            result["settled"] += 1
        for candidate in self.__repository.blocked():
            kind = self.__repository.env_kind(candidate)
            if kind and self.__has_runner(kind) and self.__repository.transition(
                candidate, target="queued", reason=f"runner for kind={kind} became available", now=now,
            ):
                result["unblocked_count"] += 1
        for candidate in self.__repository.stuck_mid(cutoff):
            if self.__repository.transition(
                candidate, target="queued",
                reason=f"stuck in {candidate.state} for >300s, recovered by reconciler", now=now,
            ):
                result["stuck_mid_recovered"] += 1
        for candidate in self.__repository.queued_before(cutoff):
            result["checked_count"] += 1
            kind = self.__repository.env_kind(candidate)
            if not kind:
                continue
            if not self.__has_runner(kind):
                if self.__repository.transition(
                    candidate, target="blocked_no_runner",
                    reason=f"no runner available for kind={kind}", now=now,
                ):
                    result["blocked_count"] += 1
                continue
            self.__repository.enqueue_submission_recovery(
                candidate,
                bucket=int(now.timestamp()) // 300,
            )
            result["submission_reemitted"] += 1
        return result


__all__ = ("JobReconcilerV3Service",)
