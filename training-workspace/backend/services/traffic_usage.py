"""工作区流量用量事件的解析、幂等入库与异常告警判定。"""
from __future__ import annotations

import uuid
from collections.abc import Mapping
from datetime import datetime, timezone

from src.plugin_sdk.cache_namespace import CacheKey

from ..repositories import WorkspaceTrafficUsageRepository


_EVENT_FIELDS = frozenset(
    {
        "workspace_id",
        "lease_id",
        "fencing_epoch",
        "placement_version",
        "event_type",
        "nonce",
        "deadline",
        "payload",
    }
)
_PAYLOAD_FIELDS = frozenset(
    {
        "protocol",
        "window_started_at_ms",
        "window_ended_at_ms",
        "ingress_bytes",
        "egress_bytes",
        "peak_connections",
        "rate_limit_events",
        "backpressure_milliseconds",
        "abnormal_disconnects",
        "http_429_count",
        "http_503_count",
        "websocket_close_1009_count",
        "websocket_close_1013_count",
        "aborted_uploads",
    }
)
_PROTOCOLS = frozenset({"http", "websocket", "tunnel"})
_BIG_COUNTER_FIELDS = frozenset(
    {"ingress_bytes", "egress_bytes", "backpressure_milliseconds"}
)
_SMALL_COUNTER_FIELDS = frozenset(
    {
        "rate_limit_events",
        "abnormal_disconnects",
        "http_429_count",
        "http_503_count",
        "websocket_close_1009_count",
        "websocket_close_1013_count",
        "aborted_uploads",
    }
)
_MAX_BIGINT = 2**63 - 1
_MAX_SMALLINT_COUNTER = 2**31 - 1


def _uuid(value: object, field: str) -> str:
    """校验字段值是规范形式的 UUID 字符串。"""
    if not isinstance(value, str):
        raise ValueError(f"traffic {field} must be a UUID")
    try:
        normalized = str(uuid.UUID(value))
    except (AttributeError, TypeError, ValueError) as error:
        raise ValueError(f"traffic {field} must be a UUID") from error
    if normalized != value:
        raise ValueError(f"traffic {field} must be canonical")
    return value


def _integer(
    value: object,
    field: str,
    *,
    minimum: int = 0,
    maximum: int = _MAX_BIGINT,
) -> int:
    """校验值是非 bool 的整数且落在给定区间内。"""
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not minimum <= value <= maximum
    ):
        raise ValueError(f"traffic {field} is invalid")
    return value


def parse_traffic_usage_event(value: object) -> dict[str, object]:
    """把原始流量用量事件解析为带类型与范围约束的字典。

    Args:
        value: 待解析的事件映射。

    Returns:
        校验通过的流量用量事件字典。

    Raises:
        ValueError: 字段集合、标识、事件类型、协议、统计窗口或各计数字段
            的类型与范围不合法时抛出。
    """
    if not isinstance(value, Mapping) or set(value) != _EVENT_FIELDS:
        raise ValueError("traffic event fields are invalid")
    event = dict(value)
    event["workspace_id"] = _uuid(event["workspace_id"], "workspace_id")
    event["lease_id"] = _uuid(event["lease_id"], "lease_id")
    event["nonce"] = _uuid(event["nonce"], "usage_id")
    event["fencing_epoch"] = _integer(
        event["fencing_epoch"], "fencing_epoch", minimum=1
    )
    event["placement_version"] = _integer(
        event["placement_version"], "placement_version", minimum=1
    )
    event["deadline"] = _integer(event["deadline"], "deadline", minimum=1)
    if event["event_type"] != "traffic_usage":
        raise ValueError("traffic event type is invalid")
    payload = event["payload"]
    if not isinstance(payload, Mapping) or set(payload) != _PAYLOAD_FIELDS:
        raise ValueError("traffic payload fields are invalid")
    payload = dict(payload)
    if payload["protocol"] not in _PROTOCOLS:
        raise ValueError("traffic protocol is invalid")
    start = _integer(payload["window_started_at_ms"], "window start", minimum=1)
    end = _integer(payload["window_ended_at_ms"], "window end", minimum=1)
    if end < start or end - start > 24 * 60 * 60 * 1000:
        raise ValueError("traffic window is invalid")
    _integer(
        payload["peak_connections"],
        "peak connections",
        minimum=1,
        maximum=_MAX_SMALLINT_COUNTER,
    )
    for field in _BIG_COUNTER_FIELDS:
        _integer(payload[field], field.replace("_", " "))
    for field in _SMALL_COUNTER_FIELDS:
        _integer(
            payload[field],
            field.replace("_", " "),
            maximum=_MAX_SMALLINT_COUNTER,
        )
    event["payload"] = payload
    return event


def claim_traffic_warning(cache, event, *, now_ms: int):
    """在缓存中占用一次流量告警名额，抑制重复告警。

    Args:
        cache: 缓存客户端，提供 add 与 get。
        event: 已解析的流量用量事件。
        now_ms: 当前时间（毫秒）。

    Returns:
        需要告警时返回 (告警类别, 冷却键)；时间窗不符、证据不足或冷却期内
        返回 None。
    """
    payload = event["payload"]
    ended = payload["window_ended_at_ms"]
    if not -60_000 <= now_ms - ended < 600_000:
        return None

    def key(slot):
        """按工作区与槽位构造缓存键。"""
        return CacheKey({"workspace_id": event["workspace_id"], "slot": slot})

    if payload["rate_limit_events"] or payload["http_429_count"]:
        kind = "traffic_limited"
    else:
        kind = "connection_unstable"
        minute = ended // 60_000
        prefix = event["lease_id"] + ":"
        cache.add(key=key(prefix + str(minute)), value=ended, ttl_seconds=300)
        previous = [cache.get(key=key(prefix + str(minute - offset))) for offset in (1, 2, 3)]
        if not all(isinstance(value, int) and not isinstance(value, bool) for value in previous):
            return None
        if ended - previous[-1] < 180_000:
            return None
    cooldown = key(kind)
    if not cache.add(key=cooldown, value=event["nonce"], ttl_seconds=600):
        return None
    return kind, cooldown


class WorkspaceTrafficUsageService:
    """把工作区流量用量事件按 nonce 幂等入库并估算费用。"""

    def __init__(
        self,
        repository: WorkspaceTrafficUsageRepository,
        *,
        ingress_gib_cost_microunits: int = 0,
        egress_gib_cost_microunits: int = 0,
    ) -> None:
        """绑定仓储与出入向流量单价。

        Args:
            repository: 流量用量仓储。
            ingress_gib_cost_microunits: 每 GiB 入向流量的微元单价。
            egress_gib_cost_microunits: 每 GiB 出向流量的微元单价。

        Raises:
            TypeError: 仓储类型不符时抛出。
            ValueError: 单价不是合法非负整数时抛出。
        """
        if type(repository) is not WorkspaceTrafficUsageRepository:
            raise TypeError("repository must be WorkspaceTrafficUsageRepository")
        self._repository = repository
        self._ingress_cost = _integer(
            ingress_gib_cost_microunits,
            "ingress cost",
        )
        self._egress_cost = _integer(
            egress_gib_cost_microunits,
            "egress cost",
        )

    def ingest(self, value: object) -> dict[str, object]:
        """按事件 nonce 幂等写入一条流量用量记录。

        Args:
            value: 原始流量用量事件。

        Returns:
            含 accepted、usage_id、workspace_id、project_id、owner_user_id
            与 alert 标志的字典。

        Raises:
            ValueError: 事件校验失败或估算费用越界时抛出。
        """
        event = parse_traffic_usage_event(value)
        payload = event["payload"]
        started_at = datetime.fromtimestamp(
            payload["window_started_at_ms"] / 1000,
            tz=timezone.utc,
        )
        ended_at = datetime.fromtimestamp(
            payload["window_ended_at_ms"] / 1000,
            tz=timezone.utc,
        )
        estimated_cost = (
            int(payload["ingress_bytes"]) * self._ingress_cost
            + int(payload["egress_bytes"]) * self._egress_cost
        ) // 1024**3
        _integer(estimated_cost, "estimated cost")
        workspace, _usage = self._repository.ingest(
            workspace_id=event["workspace_id"],
            nonce=event["nonce"],
            values={
                "lease_id": event["lease_id"],
                "fencing_epoch": event["fencing_epoch"],
                "placement_version": event["placement_version"],
                "protocol": payload["protocol"],
                # 插件数据网关会将 DateTimeField 读模型序列化为 ISO 8601
                # 字符串。这里在写入前采用同一规范，确保首次写入和重放时的
                # 幂等载荷比较不会把等价的 datetime/str 当成不同值。
                "window_started_at": started_at.isoformat(),
                "window_ended_at": ended_at.isoformat(),
                "ingress_bytes": payload["ingress_bytes"],
                "egress_bytes": payload["egress_bytes"],
                "peak_connections": payload["peak_connections"],
                "active_milliseconds": (
                    payload["window_ended_at_ms"]
                    - payload["window_started_at_ms"]
                ),
                "rate_limit_events": payload["rate_limit_events"],
                "backpressure_milliseconds": payload[
                    "backpressure_milliseconds"
                ],
                "abnormal_disconnects": payload["abnormal_disconnects"],
                "http_429_count": payload["http_429_count"],
                "http_503_count": payload["http_503_count"],
                "websocket_close_1009_count": payload[
                    "websocket_close_1009_count"
                ],
                "websocket_close_1013_count": payload[
                    "websocket_close_1013_count"
                ],
                "aborted_uploads": payload["aborted_uploads"],
                "estimated_cost_microunits": estimated_cost,
            },
        )
        alert = any(
            int(payload[field]) > 0
            for field in (
                "rate_limit_events",
                "abnormal_disconnects",
                "aborted_uploads",
                "http_429_count",
                "http_503_count",
                "websocket_close_1009_count",
                "websocket_close_1013_count",
            )
        )
        return {
            "accepted": True,
            "usage_id": event["nonce"],
            "workspace_id": event["workspace_id"],
            "project_id": workspace.project_id,
            "owner_user_id": workspace.owner_user_id,
            "alert": alert,
        }


__all__ = ["WorkspaceTrafficUsageService", "parse_traffic_usage_event"]
