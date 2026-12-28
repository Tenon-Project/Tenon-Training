"""工作区流量用量的本地 outbox 与后台投递器：SQLite 持久化、幂等与指数退避。

用量记录先落本地 outbox 再异步投递给面板，投递失败按 2 的幂退避重试且上限 60 秒；
同一 usage_id 重复写入时要求载荷完全一致，避免重复计量或静默改写用量事实。
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import time
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import asdict, dataclass
from pathlib import Path


class TrafficDeliveryError(RuntimeError):
    """流量用量记录的持久化或投递失败。"""

    pass


# 允许的协议标签与 SQLite 整数列的取值上界。
_PROTOCOLS = frozenset({"http", "websocket", "tunnel"})
_MAX_BIGINT = 2**63 - 1
_MAX_SMALLINT_COUNTER = 2**31 - 1


def _uuid(value: object, field: str) -> str:
    """校验取值是规范写法的 UUID 字符串。

    Args:
        value: 待校验取值。
        field: 用于错误消息的字段名。

    Returns:
        原样返回的 UUID 字符串。

    Raises:
        ValueError: 取值不是字符串、无法解析或书写不规范。
    """
    if not isinstance(value, str):
        raise ValueError(f"traffic {field} must be a UUID")
    try:
        normalized = str(uuid.UUID(value))
    except (AttributeError, TypeError, ValueError) as exc:
        raise ValueError(f"traffic {field} must be a UUID") from exc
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
    """校验取值是落在闭区间内的整数，显式排除 bool。

    Args:
        value: 待校验取值。
        field: 用于错误消息的字段名。
        minimum: 允许的最小值。
        maximum: 允许的最大值。

    Returns:
        原样返回的整数。

    Raises:
        ValueError: 取值是 bool、类型不符或越界。
    """
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not minimum <= value <= maximum
    ):
        raise ValueError(f"traffic {field} is invalid")
    return value


@dataclass(frozen=True)
class WorkspaceTrafficRecord:
    """一个统计窗口内的工作区流量用量事实，构造时逐字段强校验。"""

    # 用量记录的唯一标识，同时作为投递幂等键。
    usage_id: str
    # 工作区、租约标识与 fencing epoch、placement_version 并发四元组。
    workspace_id: str
    lease_id: str
    fencing_epoch: int
    placement_version: int
    # 协议标签与统计窗口的起止毫秒时间戳。
    protocol: str
    window_started_at_ms: int
    window_ended_at_ms: int
    # 出入流量字节与峰值连接、限流、背压、异常断开等计数。
    ingress_bytes: int
    egress_bytes: int
    peak_connections: int
    rate_limit_events: int
    backpressure_milliseconds: int
    abnormal_disconnects: int
    # 过载与不可用响应、消息过大与重试过早关闭、上传中止的次数。
    http_429_count: int
    http_503_count: int
    websocket_close_1009_count: int
    websocket_close_1013_count: int
    aborted_uploads: int

    def __post_init__(self) -> None:
        """校验标识、时间窗与各计数器的类型与取值范围。

        Raises:
            ValueError: 标识不是规范 UUID、协议不在词表内、时间窗非法或超 24 小时，
                或任一计数器越界。
        """
        _uuid(self.usage_id, "usage_id")
        _uuid(self.workspace_id, "workspace_id")
        _uuid(self.lease_id, "lease_id")
        _integer(self.fencing_epoch, "fencing_epoch", minimum=1)
        _integer(self.placement_version, "placement_version", minimum=1)
        if self.protocol not in _PROTOCOLS:
            raise ValueError("traffic protocol is invalid")
        started = _integer(self.window_started_at_ms, "window start", minimum=1)
        ended = _integer(self.window_ended_at_ms, "window end", minimum=1)
        if ended < started or ended - started > 24 * 60 * 60 * 1000:
            raise ValueError("traffic window is invalid")
        _integer(
            self.peak_connections,
            "peak connections",
            minimum=1,
            maximum=_MAX_SMALLINT_COUNTER,
        )
        big_counters = {
            "ingress_bytes": self.ingress_bytes,
            "egress_bytes": self.egress_bytes,
            "backpressure_milliseconds": self.backpressure_milliseconds,
        }
        small_counters = {
            "peak_connections": self.peak_connections,
            "rate_limit_events": self.rate_limit_events,
            "abnormal_disconnects": self.abnormal_disconnects,
            "http_429_count": self.http_429_count,
            "http_503_count": self.http_503_count,
            "websocket_close_1009_count": self.websocket_close_1009_count,
            "websocket_close_1013_count": self.websocket_close_1013_count,
            "aborted_uploads": self.aborted_uploads,
        }
        for field, value in big_counters.items():
            _integer(value, field.replace("_", " "))
        for field, value in small_counters.items():
            _integer(value, field.replace("_", " "), maximum=_MAX_SMALLINT_COUNTER)

    def to_payload(self) -> dict[str, object]:
        """生成投递给面板的事件载荷，剔除由事件头承载的身份与并发字段。

        Returns:
            仅含协议、时间窗与各计数器的字典。
        """
        value = asdict(self)
        for field in (
            "usage_id",
            "workspace_id",
            "lease_id",
            "fencing_epoch",
            "placement_version",
        ):
            value.pop(field)
        return value


class _TrafficOutbox:
    """流量用量 outbox 的 SQLite 存储：以 usage_id 为主键保证幂等。"""

    def __init__(self, database: str | Path) -> None:
        """校验库路径为绝对路径并建表建索引。

        Args:
            database: SQLite 库文件路径，必须是绝对路径。

        Raises:
            ValueError: 路径不是绝对路径。
        """
        path = Path(database)
        if not path.is_absolute():
            raise ValueError("traffic outbox database must be absolute")
        self._database = str(path)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        """建立带 5 秒忙等超时的短连接。

        Returns:
            新建立的 SQLite 连接，调用方负责关闭。
        """
        connection = sqlite3.connect(self._database, timeout=5)
        connection.execute("PRAGMA busy_timeout=5000")
        return connection

    def _initialize(self) -> None:
        """幂等地创建 outbox 表与到期投递索引。"""
        connection = self._connect()
        try:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS gateway_traffic_outbox (
                    usage_id TEXT PRIMARY KEY,
                    record_json TEXT NOT NULL,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_attempt_at_ms INTEGER NOT NULL,
                    created_at_ms INTEGER NOT NULL
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS gateway_traffic_outbox_due_idx
                ON gateway_traffic_outbox(next_attempt_at_ms, created_at_ms)
                """
            )
            connection.commit()
        finally:
            connection.close()

    def append(self, record: WorkspaceTrafficRecord, now_ms: int) -> None:
        """在事务内写入用量记录；同 usage_id 重复写入要求载荷一致。

        Args:
            record: 待写入的用量记录。
            now_ms: 当前 Unix 毫秒时间戳。

        Raises:
            TrafficDeliveryError: 同 usage_id 已存在但载荷不同，说明幂等键被复用。
        """
        encoded = json.dumps(
            asdict(record),
            sort_keys=True,
            separators=(",", ":"),
        )
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            current = connection.execute(
                "SELECT record_json FROM gateway_traffic_outbox WHERE usage_id = ?",
                (record.usage_id,),
            ).fetchone()
            if current is None:
                connection.execute(
                    """
                    INSERT INTO gateway_traffic_outbox(
                        usage_id, record_json, next_attempt_at_ms, created_at_ms
                    ) VALUES (?, ?, ?, ?)
                    """,
                    (record.usage_id, encoded, now_ms, now_ms),
                )
            elif current[0] != encoded:
                raise TrafficDeliveryError("traffic usage idempotency payload differs")
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def due(self, now_ms: int, limit: int) -> tuple[tuple[WorkspaceTrafficRecord, int], ...]:
        """取出已到投递时间的记录，按创建顺序返回记录与其重试次数。

        Args:
            now_ms: 当前 Unix 毫秒时间戳。
            limit: 单次最多取出的条数。

        Returns:
            记录与已重试次数组成的元组序列。

        Raises:
            TrafficDeliveryError: 持久化的记录 JSON 无法还原为用量记录。
        """
        connection = self._connect()
        try:
            rows = connection.execute(
                """
                SELECT record_json, attempts
                FROM gateway_traffic_outbox
                WHERE next_attempt_at_ms <= ?
                ORDER BY created_at_ms, usage_id
                LIMIT ?
                """,
                (now_ms, limit),
            ).fetchall()
        finally:
            connection.close()
        result = []
        for encoded, attempts in rows:
            try:
                value = json.loads(encoded)
                if not isinstance(value, Mapping):
                    raise ValueError("record must be an object")
                result.append((WorkspaceTrafficRecord(**dict(value)), int(attempts)))
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                raise TrafficDeliveryError("persisted traffic record is invalid") from exc
        return tuple(result)

    def delivered(self, usage_id: str) -> None:
        """投递成功后删除对应的 outbox 记录。

        Args:
            usage_id: 用量记录标识。
        """
        connection = self._connect()
        try:
            connection.execute(
                "DELETE FROM gateway_traffic_outbox WHERE usage_id = ?",
                (usage_id,),
            )
            connection.commit()
        finally:
            connection.close()

    def failed(self, usage_id: str, attempts: int, now_ms: int) -> None:
        """投递失败后累加次数并按 2 的幂退避下次投递时间，上限 60 秒。

        Args:
            usage_id: 用量记录标识。
            attempts: 投递前已重试次数。
            now_ms: 当前 Unix 毫秒时间戳。
        """
        delay_ms = min(60_000, 1000 * (2 ** min(6, attempts + 1)))
        connection = self._connect()
        try:
            connection.execute(
                """
                UPDATE gateway_traffic_outbox
                SET attempts = ?, next_attempt_at_ms = ?
                WHERE usage_id = ?
                """,
                (attempts + 1, now_ms + delay_ms, usage_id),
            )
            connection.commit()
        finally:
            connection.close()

    def count(self) -> int:
        """统计 outbox 中待投递的记录数。

        Returns:
            待投递记录条数。
        """
        connection = self._connect()
        try:
            return int(
                connection.execute(
                    "SELECT COUNT(*) FROM gateway_traffic_outbox"
                ).fetchone()[0]
            )
        finally:
            connection.close()


class GatewayTrafficReporter:
    """后台把 outbox 中的用量记录批量投递给面板，支持唤醒与周期轮询双触发。"""

    def __init__(
        self,
        *,
        database: str | Path,
        deliver: Callable[[Mapping[str, object]], Awaitable[Mapping[str, object]]],
        clock_milliseconds: Callable[[], int] | None = None,
        poll_seconds: float = 5.0,
    ) -> None:
        """校验投递回调与轮询间隔并初始化 outbox 与唤醒事件。

        Args:
            database: outbox 的 SQLite 库路径，必须是绝对路径。
            deliver: 异步投递回调，接收事件映射并返回结果映射。
            clock_milliseconds: 返回当前 Unix 毫秒的时钟，缺省用 time.time。
            poll_seconds: 周期兜底轮询间隔，取值 0 到 60 秒。

        Raises:
            TypeError: 投递回调不可调用。
            ValueError: 轮询间隔越界，或库路径不是绝对路径。
        """
        if not callable(deliver):
            raise TypeError("traffic deliver callback must be callable")
        if poll_seconds <= 0 or poll_seconds > 60:
            raise ValueError("traffic poll interval is invalid")
        self._outbox = _TrafficOutbox(database)
        self._deliver = deliver
        self._clock = clock_milliseconds or (lambda: int(time.time() * 1000))
        self._poll_seconds = float(poll_seconds)
        self._wake = asyncio.Event()
        self._worker: asyncio.Task | None = None
        self._closed = False

    async def start(self) -> None:
        """启动后台投递任务；已关闭时拒绝启动，重复调用不新建任务。

        Raises:
            RuntimeError: 上报器已关闭。
        """
        if self._closed:
            raise RuntimeError("traffic reporter is closed")
        if self._worker is None:
            self._worker = asyncio.create_task(self._run())

    async def close(self) -> None:
        """置关闭标记、唤醒并等待后台任务退出，可重复调用。"""
        if self._closed:
            return
        self._closed = True
        self._wake.set()
        worker = self._worker
        self._worker = None
        if worker is not None:
            await asyncio.gather(worker, return_exceptions=True)

    async def submit(self, record: WorkspaceTrafficRecord) -> None:
        """把用量记录写入 outbox 并唤醒后台投递。

        Args:
            record: 待投递的用量记录。

        Raises:
            TypeError: 记录不是 WorkspaceTrafficRecord。
            RuntimeError: 上报器已关闭。
        """
        if not isinstance(record, WorkspaceTrafficRecord):
            raise TypeError("traffic record is invalid")
        if self._closed:
            raise RuntimeError("traffic reporter is closed")
        now_ms = int(self._clock())
        await asyncio.to_thread(self._outbox.append, record, now_ms)
        self._wake.set()

    async def flush_once(self, *, limit: int = 100) -> int:
        """投递一批到期记录，成功即出箱，失败退避并在首条失败处抛出。

        Args:
            limit: 单次最多投递的条数，取值 1 到 1000。

        Returns:
            本次成功投递的条数。

        Raises:
            ValueError: limit 越界。
            TrafficDeliveryError: 面板响应字段不符或投递异常。
        """
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("traffic flush limit is invalid")
        now_ms = int(self._clock())
        due = await asyncio.to_thread(self._outbox.due, now_ms, limit)
        delivered_count = 0
        for record, attempts in due:
            event = {
                # 面板只接受通用的运行时资源身份，工作区 ID 由插件宿主适配器
                # 在派发后还原，因此事件头统一用 resource_id 承载。
                "resource_id": record.workspace_id,
                "lease_id": record.lease_id,
                "fencing_epoch": record.fencing_epoch,
                "placement_version": record.placement_version,
                "event_type": "traffic_usage",
                "nonce": record.usage_id,
                "deadline": now_ms + 30_000,
                "payload": record.to_payload(),
            }
            try:
                raw = await self._deliver(event)
                result = dict(raw) if isinstance(raw, Mapping) else {}
                if result != {"accepted": True, "usage_id": record.usage_id}:
                    raise TrafficDeliveryError("Panel traffic response fields are invalid")
            except Exception as exc:
                await asyncio.to_thread(
                    self._outbox.failed,
                    record.usage_id,
                    attempts,
                    now_ms,
                )
                raise TrafficDeliveryError("Panel traffic delivery failed") from exc
            await asyncio.to_thread(self._outbox.delivered, record.usage_id)
            delivered_count += 1
        return delivered_count

    def pending_count(self) -> int:
        """返回 outbox 中待投递的记录数。

        Returns:
            待投递记录条数。
        """
        return self._outbox.count()

    async def _run(self) -> None:
        """后台循环：每轮先清空唤醒标记，投递后等待唤醒或超时。

        投递失败不外抛，由 outbox 的退避机制在后续轮次重试。
        """
        while not self._closed:
            self._wake.clear()
            try:
                await self.flush_once()
            except TrafficDeliveryError:
                pass
            if self._closed:
                break
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self._poll_seconds)
            except asyncio.TimeoutError:
                pass


__all__ = [
    "GatewayTrafficReporter",
    "TrafficDeliveryError",
    "WorkspaceTrafficRecord",
]
