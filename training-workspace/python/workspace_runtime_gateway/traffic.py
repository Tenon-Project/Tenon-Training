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
    pass


_PROTOCOLS = frozenset({"http", "websocket", "tunnel"})
_MAX_BIGINT = 2**63 - 1
_MAX_SMALLINT_COUNTER = 2**31 - 1


def _uuid(value: object, field: str) -> str:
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
    if (
        isinstance(value, bool)
        or not isinstance(value, int)
        or not minimum <= value <= maximum
    ):
        raise ValueError(f"traffic {field} is invalid")
    return value


@dataclass(frozen=True)
class WorkspaceTrafficRecord:
    usage_id: str
    workspace_id: str
    lease_id: str
    fencing_epoch: int
    placement_version: int
    protocol: str
    window_started_at_ms: int
    window_ended_at_ms: int
    ingress_bytes: int
    egress_bytes: int
    peak_connections: int
    rate_limit_events: int
    backpressure_milliseconds: int
    abnormal_disconnects: int
    http_429_count: int
    http_503_count: int
    websocket_close_1009_count: int
    websocket_close_1013_count: int
    aborted_uploads: int

    def __post_init__(self) -> None:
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
    def __init__(self, database: str | Path) -> None:
        path = Path(database)
        if not path.is_absolute():
            raise ValueError("traffic outbox database must be absolute")
        self._database = str(path)
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._database, timeout=5)
        connection.execute("PRAGMA busy_timeout=5000")
        return connection

    def _initialize(self) -> None:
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
    def __init__(
        self,
        *,
        database: str | Path,
        deliver: Callable[[Mapping[str, object]], Awaitable[Mapping[str, object]]],
        clock_milliseconds: Callable[[], int] | None = None,
        poll_seconds: float = 5.0,
    ) -> None:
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
        if self._closed:
            raise RuntimeError("traffic reporter is closed")
        if self._worker is None:
            self._worker = asyncio.create_task(self._run())

    async def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._wake.set()
        worker = self._worker
        self._worker = None
        if worker is not None:
            await asyncio.gather(worker, return_exceptions=True)

    async def submit(self, record: WorkspaceTrafficRecord) -> None:
        if not isinstance(record, WorkspaceTrafficRecord):
            raise TypeError("traffic record is invalid")
        if self._closed:
            raise RuntimeError("traffic reporter is closed")
        now_ms = int(self._clock())
        await asyncio.to_thread(self._outbox.append, record, now_ms)
        self._wake.set()

    async def flush_once(self, *, limit: int = 100) -> int:
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
            raise ValueError("traffic flush limit is invalid")
        now_ms = int(self._clock())
        due = await asyncio.to_thread(self._outbox.due, now_ms, limit)
        delivered_count = 0
        for record, attempts in due:
            event = {
                # Panel accepts the generic Runtime resource identity; the
                # plugin host adapter restores workspace_id after dispatch.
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
        return self._outbox.count()

    async def _run(self) -> None:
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
