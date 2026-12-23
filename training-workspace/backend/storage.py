from __future__ import annotations

from datetime import datetime, timedelta, timezone


STORAGE_STATUSES = frozenset({"unknown", "within_limit", "warning", "over_limit"})
STORAGE_USAGE_MAX_AGE = timedelta(minutes=5)


def classify_storage_usage(
    *,
    logical_bytes: int,
    inodes: int,
    bytes_limit: int,
    inodes_limit: int,
) -> tuple[str, tuple[str, ...]]:
    values = (logical_bytes, inodes, bytes_limit, inodes_limit)
    if any(isinstance(value, bool) or not isinstance(value, int) for value in values):
        raise TypeError("workspace storage facts must be integers")
    if logical_bytes < 0 or inodes < 0 or bytes_limit < 1 or inodes_limit < 1:
        raise ValueError("workspace storage facts are outside the allowed range")

    exceeded = tuple(
        dimension
        for dimension, used, limit in (
            ("logical_bytes", logical_bytes, bytes_limit),
            ("inodes", inodes, inodes_limit),
        )
        if used >= limit
    )
    if exceeded:
        return "over_limit", exceeded

    warning = any(
        used >= (limit * 85 + 99) // 100
        for used, limit in (
            (logical_bytes, bytes_limit),
            (inodes, inodes_limit),
        )
    )
    return ("warning" if warning else "within_limit"), ()


def usage_is_fresh(
    measured_at: object,
    *,
    now: datetime,
    maximum_age: timedelta = STORAGE_USAGE_MAX_AGE,
) -> bool:
    if (
        not isinstance(measured_at, datetime)
        or measured_at.tzinfo is None
        or measured_at.utcoffset() is None
        or not isinstance(now, datetime)
        or now.tzinfo is None
        or now.utcoffset() is None
        or not isinstance(maximum_age, timedelta)
        or maximum_age <= timedelta(0)
    ):
        return False
    measured = measured_at.astimezone(timezone.utc)
    current = now.astimezone(timezone.utc)
    return current - maximum_age <= measured <= current + timedelta(seconds=30)


def referenced_usage_matches_backend(measured_at: object, backend_verified_at: object) -> bool:
    """Legacy physical measurements are not ZFS referenced-byte evidence."""
    return (isinstance(measured_at, datetime) and measured_at.tzinfo is not None
            and measured_at.utcoffset() is not None and type(backend_verified_at) is int
            and backend_verified_at > 0 and int(measured_at.timestamp()) > backend_verified_at)


__all__ = [
    "STORAGE_STATUSES",
    "STORAGE_USAGE_MAX_AGE",
    "classify_storage_usage",
    "usage_is_fresh",
    "referenced_usage_matches_backend",
]
