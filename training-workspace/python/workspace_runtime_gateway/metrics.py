"""Gateway 的 Prometheus 指标注册表：标签词表冻结、无第三方依赖。

每个记录方法都先校验标签与取值，非法标签一律拒绝，避免高基数或脏数据污染指标。
所有计数器与直方图都在同一把可重入锁下更新，render 输出标准 Prometheus 文本格式。
"""
from __future__ import annotations

import math
import threading
import uuid
from collections import defaultdict
from collections.abc import Mapping


# 指标标签的合法取值词表：协议、结论、错误类型、方向与 WebSocket 关闭码。
_PROTOCOLS = frozenset({"http", "websocket", "tunnel", "control"})
_RESULTS = frozenset(
    {
        "accepted",
        "success",
        "closed",
        "rejected",
        "error",
        "limited",
        "unavailable",
        "http_429",
        "http_503",
    }
)
_ERROR_TYPES = frozenset(
    {
        "none",
        "authentication",
        "authorization",
        "admission",
        "capacity",
        "payload",
        "queue",
        "rate_limit",
        "upstream",
        "timeout",
        "protocol",
        "disconnected",
        "internal",
    }
)
_DIRECTIONS = frozenset({"ingress", "egress"})
_CLOSE_CODES = frozenset({"normal", "1000", "1001", "1006", "1009", "1011", "1013"})
# 启动阶段、启动结论与启动模式词表。
_STARTUP_PHASES = frozenset(
    {
        "placement",
        "lease",
        "volume_mount",
        "volume_scan",
        "container",
        "extension",
        "route",
        "ready",
    }
)
_STARTUP_RESULTS = frozenset({"success", "error"})
_STARTUP_MODES = frozenset(
    {
        "new_cached",
        "new_uncached",
        "hot_restore",
        "restore_uncached",
        "idempotent",
        "unknown",
    }
)
# 缓存种类、缓存结论与回滚作用域词表。
_CACHE_KINDS = frozenset({"image", "volume", "git_mirror"})
_CACHE_RESULTS = frozenset({"hit", "miss", "unknown"})
_ROLLBACK_SCOPES = frozenset({"agent", "gateway_reconcile", "route"})
_USAGE_KINDS = frozenset({"logical", "physical"})
# 时长与隧道 RTT 的直方图桶边界（秒）。
_DURATION_BUCKETS = (
    0.01,
    0.05,
    0.1,
    0.25,
    0.5,
    1.0,
    2.5,
    5.0,
    10.0,
    15.0,
    30.0,
    60.0,
)
_RTT_BUCKETS = (0.001, 0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1.0, 2.5, 5.0)


def _host(value: object) -> str:
    """校验宿主标签是规范 UUID，或允许的特殊值 unassigned。

    Args:
        value: 待校验取值。

    Returns:
        原样返回的宿主标签。

    Raises:
        ValueError: 取值既不是 unassigned 也不是规范 UUID。
    """
    if value == "unassigned":
        return "unassigned"
    if not isinstance(value, str):
        raise ValueError("metric host label is invalid")
    try:
        normalized = str(uuid.UUID(value))
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError("metric host label is invalid") from exc
    if normalized != value:
        raise ValueError("metric host label is invalid")
    return value


def _identity(value: object, label: str) -> str:
    """校验身份标签是规范书写的 UUID 字符串。

    Args:
        value: 待校验取值。
        label: 用于错误消息的标签名称。

    Returns:
        原样返回的身份标签。

    Raises:
        ValueError: 取值不是字符串、无法解析，或不是规范写法。
    """
    if not isinstance(value, str):
        raise ValueError(f"metric {label} identity is invalid")
    try:
        normalized = str(uuid.UUID(value))
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError(f"metric {label} identity is invalid") from exc
    if normalized != value:
        raise ValueError(f"metric {label} identity is invalid")
    return value


def _enum(value: object, allowed: frozenset[str], label: str) -> str:
    """校验枚举标签属于给定词表。

    Args:
        value: 待校验取值。
        allowed: 允许取值的词表。
        label: 用于错误消息的标签名称。

    Returns:
        原样返回的标签取值。

    Raises:
        ValueError: 取值不是字符串或不在词表内。
    """
    if not isinstance(value, str) or value not in allowed:
        raise ValueError(f"metric {label} label is invalid")
    return value


def _number(value: object, label: str, *, integer: bool = False) -> float | int:
    """校验数值标签是非负的有限数（显式排除 bool）。

    Args:
        value: 待校验取值。
        label: 用于错误消息的数值名称。
        integer: 是否要求整数。

    Returns:
        按 integer 归一化后的 int 或 float。

    Raises:
        ValueError: 取值是 bool、类型不符、为负，或非整数时不是有限数。
    """
    expected = int if integer else (int, float)
    if isinstance(value, bool) or not isinstance(value, expected) or value < 0:
        raise ValueError(f"metric {label} value is invalid")
    if not integer and not math.isfinite(float(value)):
        raise ValueError(f"metric {label} value is invalid")
    return int(value) if integer else float(value)


def _labels(values: Mapping[str, str]) -> str:
    """把标签映射渲染成 Prometheus 的 {k="v",...} 形式。

    Args:
        values: 有序标签映射。

    Returns:
        渲染后的标签串。
    """
    return "{" + ",".join(f'{key}="{value}"' for key, value in values.items()) + "}"


class _Histogram:
    """按标签键累积的直方图状态：各桶累计计数、总和与样本数。"""

    def __init__(self, buckets: tuple[float, ...]) -> None:
        """记录桶边界并初始化空的样本表。

        Args:
            buckets: 升序的桶上界。
        """
        self.buckets = buckets
        self.values: dict[tuple[str, ...], list[float]] = {}

    def observe(self, key: tuple[str, ...], value: float) -> None:
        """记录一个观测值，更新所有覆盖它的桶以及总和与计数。

        Args:
            key: 标签键元组。
            value: 观测值。
        """
        state = self.values.setdefault(key, [0.0] * (len(self.buckets) + 2))
        for index, bound in enumerate(self.buckets):
            if value <= bound:
                state[index] += 1
        state[len(self.buckets)] += value
        state[len(self.buckets) + 1] += 1

    def quantile(self, key: tuple[str, ...], p: float) -> float | None:
        """按 Prometheus histogram_quantile 算法计算分位数。

        Args:
            key: 标签键元组。
            p: 分位数，取值 0.0 到 1.0。

        Returns:
            桶内线性插值后的分位数；无样本时返回 None。

        Raises:
            ValueError: 分位数不是 0.0 到 1.0 之间的数。
        """
        if not isinstance(p, (int, float)) or isinstance(p, bool) or not 0.0 <= p <= 1.0:
            raise ValueError("quantile must be between 0.0 and 1.0")
        state = self.values.get(key)
        if state is None:
            return None
        count = int(state[len(self.buckets) + 1])
        if count == 0:
            return None
        target = p * count
        cumulative = 0.0
        previous_bound = 0.0
        for index, bound in enumerate(self.buckets):
            bucket_count = int(state[index]) - int(cumulative)
            cumulative = state[index]
            if cumulative >= target:
                if bucket_count == 0:
                    return float(previous_bound)
                fraction = (target - (cumulative - bucket_count)) / bucket_count
                return float(previous_bound + fraction * (bound - previous_bound))
            previous_bound = bound
        return float(self.buckets[-1])


class GatewayMetrics:
    """标签词表冻结的轻量 Prometheus 注册表，不依赖任何第三方指标库。"""

    def __init__(self) -> None:
        """初始化全部计数器、直方图与保护它们的可重入锁。"""
        self._lock = threading.RLock()
        self._active: defaultdict[tuple[str, str], int] = defaultdict(int)
        self._connections: defaultdict[tuple[str, str, str, str], int] = defaultdict(int)
        self._bytes: defaultdict[tuple[str, str, str], int] = defaultdict(int)
        self._pending: defaultdict[tuple[str, str], int] = defaultdict(int)
        self._queue: defaultdict[tuple[str, str], int] = defaultdict(int)
        self._backpressure: defaultdict[tuple[str, str], float] = defaultdict(float)
        self._responses: defaultdict[tuple[str, str, str, str], int] = defaultdict(int)
        self._websocket_closes: defaultdict[tuple[str, str, str], int] = defaultdict(int)
        self._aborted_uploads: defaultdict[tuple[str, str], int] = defaultdict(int)
        self._traffic_report_failures: defaultdict[tuple[str, str], int] = defaultdict(int)
        self._tunnel_reconnects: defaultdict[tuple[str, str, str], int] = defaultdict(int)
        self._tunnel_disconnects: defaultdict[tuple[str, str, str], int] = defaultdict(int)
        self._startup_outcomes: defaultdict[tuple[str, str, str, str], int] = defaultdict(int)
        self._startup_rollbacks: defaultdict[tuple[str, str, str, str], int] = defaultdict(int)
        self._cache_requests: defaultdict[tuple[str, str, str], int] = defaultdict(int)
        self._volume_scans: defaultdict[tuple[str, str, str], int] = defaultdict(int)
        self._volume_bytes: defaultdict[tuple[str, str], int] = defaultdict(int)
        self._volume_last_bytes: defaultdict[tuple[str, str], int] = defaultdict(int)
        self._volume_last_inodes: defaultdict[tuple[str], int] = defaultdict(int)
        self._volume_observations: dict[
            tuple[str, str], tuple[int, int, int, int, int]
        ] = {}
        self._connection_duration = _Histogram(_DURATION_BUCKETS)
        self._tunnel_rtt = _Histogram(_RTT_BUCKETS)
        self._control_duration = _Histogram(_DURATION_BUCKETS)
        self._startup_phase_duration = _Histogram(_DURATION_BUCKETS)

    def connection_started(self, *, host_id: str, protocol: str) -> None:
        """登记一次连接开始：活跃数加一，并计一次 accepted。

        Args:
            host_id: 宿主 ID。
            protocol: 协议标签。

        Raises:
            ValueError: 宿主或协议标签不合规。
        """
        key = (_host(host_id), _enum(protocol, _PROTOCOLS, "protocol"))
        with self._lock:
            self._active[key] += 1
            self._connections[(key[0], key[1], "accepted", "none")] += 1

    def connection_finished(
        self,
        *,
        host_id: str,
        protocol: str,
        result: str,
        error_type: str,
        duration_seconds: float,
    ) -> None:
        """登记一次连接结束：活跃数减一，并记录结论与持续时长。

        Args:
            host_id: 宿主 ID。
            protocol: 协议标签。
            result: 结论标签。
            error_type: 错误类型标签。
            duration_seconds: 连接持续秒数。

        Raises:
            ValueError: 任一标签或时长不合规。
            RuntimeError: 活跃连接计数下溢，说明结束事件多于开始事件。
        """
        host = _host(host_id)
        protocol = _enum(protocol, _PROTOCOLS, "protocol")
        result = _enum(result, _RESULTS, "result")
        error_type = _enum(error_type, _ERROR_TYPES, "error type")
        duration = float(_number(duration_seconds, "duration"))
        with self._lock:
            active_key = (host, protocol)
            if self._active[active_key] <= 0:
                raise RuntimeError("active connection metric underflow")
            self._active[active_key] -= 1
            if self._active[active_key] == 0:
                del self._active[active_key]
            key = (host, protocol, result, error_type)
            self._connections[key] += 1
            self._connection_duration.observe(key, duration)

    def connection_rejected(
        self, *, host_id: str, protocol: str, error_type: str
    ) -> None:
        """登记一次连接被拒绝：只累加 rejected 计数，不触碰活跃数。

        Args:
            host_id: 宿主 ID。
            protocol: 协议标签。
            error_type: 拒绝原因的错误类型标签。

        Raises:
            ValueError: 任一标签不合规。
        """
        key = (
            _host(host_id),
            _enum(protocol, _PROTOCOLS, "protocol"),
            "rejected",
            _enum(error_type, _ERROR_TYPES, "error type"),
        )
        with self._lock:
            self._connections[key] += 1

    def bytes_transferred(
        self,
        *,
        host_id: str,
        protocol: str,
        direction: str,
        size: int,
    ) -> None:
        """累加已过准入的负载字节数。

        Args:
            host_id: 宿主 ID。
            protocol: 协议标签。
            direction: 方向标签，ingress 或 egress。
            size: 字节数，非负整数。

        Raises:
            ValueError: 任一标签或字节数不合规。
        """
        key = (
            _host(host_id),
            _enum(protocol, _PROTOCOLS, "protocol"),
            _enum(direction, _DIRECTIONS, "direction"),
        )
        amount = int(_number(size, "byte count", integer=True))
        with self._lock:
            self._bytes[key] += amount

    def pending_changed(
        self,
        *,
        host_id: str,
        protocol: str,
        pending_bytes_delta: int,
        queue_depth_delta: int,
    ) -> None:
        """按增量更新待处理字节与队列深度的当前值，归零时删除该序列。

        Args:
            host_id: 宿主 ID。
            protocol: 协议标签。
            pending_bytes_delta: 待处理字节增量，可为负。
            queue_depth_delta: 队列深度增量，可为负。

        Raises:
            ValueError: 标签不合规、增量不是 int，或累加后出现负值下溢。
        """
        key = (_host(host_id), _enum(protocol, _PROTOCOLS, "protocol"))
        for value, label in (
            (pending_bytes_delta, "pending delta"),
            (queue_depth_delta, "queue delta"),
        ):
            if isinstance(value, bool) or not isinstance(value, int):
                raise ValueError(f"metric {label} value is invalid")
        with self._lock:
            pending = self._pending[key] + pending_bytes_delta
            queue = self._queue[key] + queue_depth_delta
            if pending < 0 or queue < 0:
                raise ValueError("metric pending/queue underflow")
            self._pending[key] = pending
            self._queue[key] = queue
            if pending == 0:
                self._pending.pop(key, None)
            if queue == 0:
                self._queue.pop(key, None)

    def observe_backpressure(
        self, *, host_id: str, protocol: str, seconds: float
    ) -> None:
        """累加因带宽或待处理字节背压而等待的时长。

        Args:
            host_id: 宿主 ID。
            protocol: 协议标签。
            seconds: 本次等待秒数，非负。

        Raises:
            ValueError: 标签或时长不合规。
        """
        key = (_host(host_id), _enum(protocol, _PROTOCOLS, "protocol"))
        duration = float(_number(seconds, "backpressure"))
        with self._lock:
            self._backpressure[key] += duration

    def response_status(
        self,
        *,
        host_id: str,
        protocol: str,
        status: int,
        error_type: str,
    ) -> None:
        """记录一次过载或不可用响应，状态码只允许 429 与 503。

        Args:
            host_id: 宿主 ID。
            protocol: 协议标签。
            status: HTTP 状态码，仅 429 或 503。
            error_type: 错误类型标签。

        Raises:
            ValueError: 状态码不在白名单内，或任一标签不合规。
        """
        if status not in {429, 503}:
            raise ValueError("metric response status is invalid")
        key = (
            _host(host_id),
            _enum(protocol, _PROTOCOLS, "protocol"),
            f"http_{status}",
            _enum(error_type, _ERROR_TYPES, "error type"),
        )
        with self._lock:
            self._responses[key] += 1

    def websocket_closed(
        self, *, host_id: str, close_code: str, result: str
    ) -> None:
        """记录一次 WebSocket 关闭结果，按关闭码与结论分类计数。

        Args:
            host_id: 宿主 ID。
            close_code: 关闭码标签，取值须在有界关闭码词表内。
            result: 结论标签。

        Raises:
            ValueError: 任一标签不合规。
        """
        key = (
            _host(host_id),
            _enum(close_code, _CLOSE_CODES, "close code"),
            _enum(result, _RESULTS, "result"),
        )
        with self._lock:
            self._websocket_closes[key] += 1

    def aborted_upload(self, *, host_id: str, error_type: str) -> None:
        """记录一次在上游请求完成前被中止的上传。

        Args:
            host_id: 宿主 ID。
            error_type: 中止原因的错误类型标签。

        Raises:
            ValueError: 任一标签不合规。
        """
        key = (_host(host_id), _enum(error_type, _ERROR_TYPES, "error type"))
        with self._lock:
            self._aborted_uploads[key] += 1

    def traffic_report_failed(self, *, host_id: str, error_type: str) -> None:
        """记录一次工作区流量用量记录落库失败。

        Args:
            host_id: 宿主 ID。
            error_type: 失败原因的错误类型标签。

        Raises:
            ValueError: 任一标签不合规。
        """
        key = (_host(host_id), _enum(error_type, _ERROR_TYPES, "error type"))
        with self._lock:
            self._traffic_report_failures[key] += 1

    def tunnel_reconnected(
        self, *, host_id: str, result: str, error_type: str = "none"
    ) -> None:
        """记录一次已认证运行时宿主隧道的重连结果。

        Args:
            host_id: 宿主 ID。
            result: 结论标签。
            error_type: 错误类型标签，缺省为 none。

        Raises:
            ValueError: 任一标签不合规。
        """
        key = (
            _host(host_id),
            _enum(result, _RESULTS, "result"),
            _enum(error_type, _ERROR_TYPES, "error type"),
        )
        with self._lock:
            self._tunnel_reconnects[key] += 1

    def tunnel_disconnected(
        self, *, host_id: str, result: str, error_type: str
    ) -> None:
        """记录一次已认证运行时宿主隧道的断开结果。

        Args:
            host_id: 宿主 ID。
            result: 结论标签。
            error_type: 错误类型标签。

        Raises:
            ValueError: 任一标签不合规。
        """
        key = (
            _host(host_id),
            _enum(result, _RESULTS, "result"),
            _enum(error_type, _ERROR_TYPES, "error type"),
        )
        with self._lock:
            self._tunnel_disconnects[key] += 1

    def observe_startup_phase(
        self,
        *,
        host_id: str,
        phase: str,
        mode: str,
        result: str,
        error_type: str,
        seconds: float,
    ) -> None:
        """记录一个有界启动阶段的耗时样本。

        Args:
            host_id: 宿主 ID。
            phase: 启动阶段名称。
            mode: 启动模式（new_cached/hot_restore 等）。
            result: 启动结论标签，success 或 error。
            error_type: 错误类型标签。
            seconds: 该阶段耗时秒数。

        Raises:
            ValueError: 任一标签或耗时不合规。
        """
        key = (
            _host(host_id),
            _enum(phase, _STARTUP_PHASES, "startup phase"),
            _enum(result, _STARTUP_RESULTS, "result"),
            _enum(error_type, _ERROR_TYPES, "error type"),
            _enum(mode, _STARTUP_MODES, "startup mode"),
        )
        with self._lock:
            self._startup_phase_duration.observe(
                key,
                float(_number(seconds, "startup phase duration")),
            )

    def startup_phase_quantile(
        self,
        *,
        host_id: str,
        phase: str,
        mode: str,
        result: str = "success",
        error_type: str = "none",
        p: float = 0.95,
    ) -> float | None:
        """计算指定启动阶段耗时的分位数。

        Args:
            host_id: 宿主 ID。
            phase: 启动阶段名称。
            mode: 启动模式（new_cached/hot_restore 等）。
            result: 结果标签，默认 success。
            error_type: 错误类型标签，默认 none。
            p: 分位数，默认 0.95。

        Returns:
            分位数秒数；无样本时返回 None。

        Raises:
            ValueError: 任一标签不合规，或分位数越界。
        """
        key = (
            _host(host_id),
            _enum(phase, _STARTUP_PHASES, "startup phase"),
            _enum(result, _STARTUP_RESULTS, "result"),
            _enum(error_type, _ERROR_TYPES, "error type"),
            _enum(mode, _STARTUP_MODES, "startup mode"),
        )
        with self._lock:
            return self._startup_phase_duration.quantile(key, p)

    def startup_finished(
        self, *, host_id: str, mode: str, result: str, error_type: str
    ) -> None:
        """记录一次工作区运行时启动的整体结论。

        Args:
            host_id: 宿主 ID。
            mode: 启动模式（new_cached/new_uncached/hot_restore 等）。
            result: 启动结论标签，success 或 error。
            error_type: 错误类型标签。

        Raises:
            ValueError: 任一标签不合规。
        """
        key = (
            _host(host_id),
            _enum(result, _STARTUP_RESULTS, "result"),
            _enum(error_type, _ERROR_TYPES, "error type"),
            _enum(mode, _STARTUP_MODES, "startup mode"),
        )
        with self._lock:
            self._startup_outcomes[key] += 1

    def startup_rollback(
        self,
        *,
        host_id: str,
        scope: str,
        result: str,
        error_type: str,
    ) -> None:
        """记录一次启动回滚结果。

        Args:
            host_id: 宿主 ID。
            scope: 回滚作用域，agent、gateway_reconcile 或 route。
            result: 回滚结论标签，success 或 error。
            error_type: 错误类型标签。

        Raises:
            ValueError: 任一标签不合规。
        """
        key = (
            _host(host_id),
            _enum(scope, _ROLLBACK_SCOPES, "rollback scope"),
            _enum(result, _STARTUP_RESULTS, "result"),
            _enum(error_type, _ERROR_TYPES, "error type"),
        )
        with self._lock:
            self._startup_rollbacks[key] += 1

    def cache_observed(
        self, *, host_id: str, cache_kind: str, result: str
    ) -> None:
        """记录一次有界缓存的命中结论。

        Args:
            host_id: 宿主 ID。
            cache_kind: 缓存种类，image、volume 或 git_mirror。
            result: 缓存结论，hit、miss 或 unknown。

        Raises:
            ValueError: 任一标签不合规。
        """
        key = (
            _host(host_id),
            _enum(cache_kind, _CACHE_KINDS, "cache kind"),
            _enum(result, _CACHE_RESULTS, "cache result"),
        )
        with self._lock:
            self._cache_requests[key] += 1

    def volume_usage_observed(
        self,
        *,
        host_id: str,
        workspace_id: str,
        generation: int,
        logical_bytes: int,
        physical_bytes: int,
        inodes: int,
        measured_at: int,
    ) -> bool:
        """记录一次托管卷用量观测，并按 usage_generation 去重避免重复计数。

        Args:
            host_id: 宿主 ID。
            workspace_id: 工作区 ID，须为规范 UUID。
            generation: 用量采集的世代号，须为正整数且不得回退。
            logical_bytes: 逻辑字节数。
            physical_bytes: 物理字节数。
            inodes: inode 数量，须为正整数。
            measured_at: 采集时间戳，须为正整数。

        Returns:
            True 表示这是新的世代并已计数；False 表示同世代重复上报，已忽略。

        Raises:
            ValueError: 标签或数值不合规、世代回退，或同世代重复上报但数值不一致。
        """
        host = _host(host_id)
        workspace = _identity(workspace_id, "workspace")
        usage_generation = int(
            _number(generation, "volume generation", integer=True)
        )
        logical = int(_number(logical_bytes, "logical byte count", integer=True))
        physical = int(_number(physical_bytes, "physical byte count", integer=True))
        inode_count = int(_number(inodes, "inode count", integer=True))
        measured = int(_number(measured_at, "measurement time", integer=True))
        if usage_generation < 1 or inode_count < 1 or measured < 1:
            raise ValueError("metric volume observation is invalid")
        observation = (
            usage_generation,
            logical,
            physical,
            inode_count,
            measured,
        )
        identity = (host, workspace)
        with self._lock:
            previous = self._volume_observations.get(identity)
            if previous is not None and usage_generation < previous[0]:
                raise ValueError("metric volume generation is stale")
            if previous is not None and usage_generation == previous[0]:
                if observation != previous:
                    raise ValueError("metric volume generation retry differs")
                return False
            if previous is None and len(self._volume_observations) >= 4096:
                self._volume_observations.pop(next(iter(self._volume_observations)))
            self._volume_observations[identity] = observation
            self._volume_scans[(host, "success", "none")] += 1
            for kind, value in (("logical", logical), ("physical", physical)):
                _enum(kind, _USAGE_KINDS, "usage kind")
                self._volume_bytes[(host, kind)] += value
                self._volume_last_bytes[(host, kind)] = value
            self._volume_last_inodes[(host,)] = inode_count
            return True

    def observe_tunnel_rtt(
        self,
        *,
        host_id: str,
        result: str,
        error_type: str,
        seconds: float,
    ) -> None:
        """记录一次隧道保活探测的往返时延样本。

        Args:
            host_id: 宿主 ID。
            result: 结论标签。
            error_type: 错误类型标签。
            seconds: 往返时延秒数。

        Raises:
            ValueError: 任一标签或时延不合规。
        """
        key = (
            _host(host_id),
            _enum(result, _RESULTS, "result"),
            _enum(error_type, _ERROR_TYPES, "error type"),
        )
        with self._lock:
            self._tunnel_rtt.observe(key, float(_number(seconds, "tunnel RTT")))

    def observe_control_duration(
        self,
        *,
        host_id: str,
        result: str,
        error_type: str,
        seconds: float,
    ) -> None:
        """记录一次租约与控制帧往返的耗时样本。

        Args:
            host_id: 宿主 ID。
            result: 结论标签。
            error_type: 错误类型标签。
            seconds: 耗时秒数。

        Raises:
            ValueError: 任一标签或耗时不合规。
        """
        key = (
            _host(host_id),
            _enum(result, _RESULTS, "result"),
            _enum(error_type, _ERROR_TYPES, "error type"),
        )
        with self._lock:
            self._control_duration.observe(
                key, float(_number(seconds, "control duration"))
            )

    def render(self) -> str:
        """在锁内渲染全部指标为标准 Prometheus 文本格式。

        Returns:
            以换行结尾的完整指标文本。
        """
        with self._lock:
            lines: list[str] = []
            self._render_simple(
                lines,
                "workspace_gateway_active_connections",
                "Current admitted Gateway connections.",
                "gauge",
                self._active,
                ("host", "protocol"),
            )
            self._render_simple(
                lines,
                "workspace_gateway_connections_total",
                "Gateway connection lifecycle events.",
                "counter",
                self._connections,
                ("host", "protocol", "result", "error_type"),
            )
            self._render_simple(
                lines,
                "workspace_gateway_bytes_total",
                "Gateway payload bytes after admission.",
                "counter",
                self._bytes,
                ("host", "protocol", "direction"),
            )
            self._render_simple(lines, "workspace_gateway_pending_bytes", "Bytes reserved in bounded queues.", "gauge", self._pending, ("host", "protocol"))
            self._render_simple(lines, "workspace_gateway_queue_depth", "Current bounded queue reservations.", "gauge", self._queue, ("host", "protocol"))
            self._render_simple(lines, "workspace_gateway_backpressure_seconds_total", "Time spent waiting on bandwidth or pending-byte backpressure.", "counter", self._backpressure, ("host", "protocol"))
            self._render_simple(lines, "workspace_gateway_responses_total", "Gateway overload and availability responses.", "counter", self._responses, ("host", "protocol", "result", "error_type"))
            self._render_simple(lines, "workspace_gateway_websocket_closes_total", "Bounded WebSocket close outcomes.", "counter", self._websocket_closes, ("host", "close_code", "result"))
            self._render_simple(lines, "workspace_gateway_aborted_uploads_total", "Uploads aborted before a complete upstream request.", "counter", self._aborted_uploads, ("host", "error_type"))
            self._render_simple(lines, "workspace_gateway_traffic_report_failures_total", "Failures while persisting bounded Workspace traffic usage records.", "counter", self._traffic_report_failures, ("host", "error_type"))
            self._render_simple(lines, "workspace_gateway_tunnel_reconnects_total", "Authenticated Runtime Host tunnel reconnect outcomes.", "counter", self._tunnel_reconnects, ("host", "result", "error_type"))
            self._render_simple(lines, "workspace_gateway_tunnel_disconnects_total", "Authenticated Runtime Host tunnel disconnect outcomes.", "counter", self._tunnel_disconnects, ("host", "result", "error_type"))
            self._render_simple(lines, "workspace_runtime_startups_total", "Workspace Runtime startup outcomes.", "counter", self._startup_outcomes, ("host", "result", "error_type", "mode"))
            self._render_simple(lines, "workspace_runtime_startup_rollbacks_total", "Workspace Runtime startup rollback outcomes.", "counter", self._startup_rollbacks, ("host", "scope", "result", "error_type"))
            self._render_simple(lines, "workspace_runtime_cache_requests_total", "Workspace Runtime bounded cache outcomes.", "counter", self._cache_requests, ("host", "cache", "result"))
            self._render_simple(lines, "workspace_runtime_volume_scans_total", "Workspace Runtime managed-volume usage observations.", "counter", self._volume_scans, ("host", "result", "error_type"))
            self._render_simple(lines, "workspace_runtime_volume_scanned_bytes_total", "Logical and physical bytes observed by managed-volume scans.", "counter", self._volume_bytes, ("host", "kind"))
            self._render_simple(lines, "workspace_runtime_volume_last_scan_bytes", "Logical and physical bytes in the latest managed-volume observation for a Host.", "gauge", self._volume_last_bytes, ("host", "kind"))
            self._render_simple(lines, "workspace_runtime_volume_last_scan_inodes", "Inodes in the latest managed-volume observation for a Host.", "gauge", self._volume_last_inodes, ("host",))
            self._render_histogram(lines, "workspace_gateway_connection_duration_seconds", "Gateway HTTP, WebSocket and tunnel connection duration.", self._connection_duration, ("host", "protocol", "result", "error_type"))
            self._render_histogram(lines, "workspace_gateway_tunnel_rtt_seconds", "Runtime tunnel keepalive round-trip latency.", self._tunnel_rtt, ("host", "result", "error_type"))
            self._render_histogram(lines, "workspace_gateway_control_duration_seconds", "Lease and Runtime control frame latency.", self._control_duration, ("host", "result", "error_type"))
            self._render_histogram(lines, "workspace_runtime_startup_phase_duration_seconds", "Workspace Runtime bounded startup phase duration.", self._startup_phase_duration, ("host", "phase", "result", "error_type", "mode"))
            return "\n".join(lines) + "\n"

    @staticmethod
    def _render_simple(lines, name, help_text, kind, values, label_names) -> None:
        """渲染一个非直方图指标：写入 HELP/TYPE 头，再按标签序输出各序列。

        Args:
            lines: 累积输出行的列表，就地追加。
            name: 指标名称。
            help_text: HELP 行的英文说明。
            kind: 指标类型，gauge 或 counter。
            values: 标签键到取值的映射。
            label_names: 与标签键顺序对应的标签名元组。
        """
        lines.extend((f"# HELP {name} {help_text}", f"# TYPE {name} {kind}"))
        for key, value in sorted(values.items()):
            labels = _labels(dict(zip(label_names, key, strict=True)))
            lines.append(f"{name}{labels} {value}")

    @staticmethod
    def _render_histogram(lines, name, help_text, histogram, label_names) -> None:
        """渲染一个直方图指标：逐桶输出计数，再补 +Inf 桶、sum 与 count。

        Args:
            lines: 累积输出行的列表，就地追加。
            name: 指标名称。
            help_text: HELP 行的英文说明。
            histogram: 直方图状态。
            label_names: 与标签键顺序对应的标签名元组。
        """
        lines.extend((f"# HELP {name} {help_text}", f"# TYPE {name} histogram"))
        for key, state in sorted(histogram.values.items()):
            base = dict(zip(label_names, key, strict=True))
            for index, bound in enumerate(histogram.buckets):
                labels = dict(base)
                labels["le"] = str(bound)
                lines.append(f"{name}_bucket{_labels(labels)} {int(state[index])}")
            labels = dict(base)
            labels["le"] = "+Inf"
            count = int(state[len(histogram.buckets) + 1])
            lines.append(f"{name}_bucket{_labels(labels)} {count}")
            lines.append(f"{name}_sum{_labels(base)} {state[len(histogram.buckets)]}")
            lines.append(f"{name}_count{_labels(base)} {count}")


__all__ = ["GatewayMetrics"]
