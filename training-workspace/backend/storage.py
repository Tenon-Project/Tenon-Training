"""工作区存储用量的状态判定、时效校验与后端证据比对。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone


# 存储用量状态取值集合，覆盖未知、正常、告警与超限四档。
STORAGE_STATUSES = frozenset({"unknown", "within_limit", "warning", "over_limit"})
# 存储用量测量的最大可用时长，超过即视为过期数据。
STORAGE_USAGE_MAX_AGE = timedelta(minutes=5)


def classify_storage_usage(
    *,
    logical_bytes: int,
    inodes: int,
    bytes_limit: int,
    inodes_limit: int,
) -> tuple[str, tuple[str, ...]]:
    """按容量与 inode 两个维度判定存储用量状态。

    用量达到或超过上限即判超限并列出超限维度；任一维度达到上限的 85% 时判
    告警，否则判正常。

    Args:
        logical_bytes: 已用逻辑字节数。
        inodes: 已用 inode 数。
        bytes_limit: 容量上限字节数。
        inodes_limit: inode 数量上限。

    Returns:
        二元组 (状态, 超限维度元组)；未超限时超限维度为空元组。

    Raises:
        TypeError: 任一入参是布尔值或非整数时抛出。
        ValueError: 用量为负，或上限小于 1 时抛出。
    """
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
    """判断存储用量的测量时间是否仍落在可接受的时效窗口内。

    窗口为 [now - maximum_age, now + 30 秒]：既排除过期数据，也容忍少量
    时钟前偏。任一入参缺失时区或时长非正，一律判为不新鲜。

    Args:
        measured_at: 用量的测量时间，须是带时区的 datetime。
        now: 参照当前时间，须是带时区的 datetime。
        maximum_age: 允许的最大数据时长，默认取模块级上限。

    Returns:
        数据在时效窗口内返回 True，否则返回 False。
    """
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
    """旧版物理测量值不构成 ZFS 引用字节的证据。

    仅当测量时间是带时区的 datetime、后端核验时刻为正整数，且测量时间晚于
    该核验时刻时返回 True。
    """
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
