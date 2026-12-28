"""Gateway 路由注册表：路由发布、吊销、宿主隔离与重连对账的持久化状态机。

发布与吊销都在单事务内完成，配合幂等键、水位单调递增与替换必须更新的要求，保证
同一工作区最多一条活跃路由，且旧 fencing epoch 或旧 route_version 无法回灌。
"""
from __future__ import annotations

import re
import sqlite3
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .store import GatewaySessionStore


class RouteValidationError(ValueError):
    """路由指令的字段或取值不合规。"""

    pass


class RouteConflict(RuntimeError):
    """路由状态与指令冲突，如宿主已隔离或 route_id 重复。"""

    pass


class RouteIdempotencyConflict(RouteConflict):
    """幂等键被以不同输入复用。"""

    pass


class StaleRouteError(RouteConflict):
    """路由绑定或时间戳已过期、回退。"""

    pass


# 发布与吊销指令允许的字段集合，字段集必须精确匹配。
_PUBLISH_FIELDS = frozenset(
    {
        "schema_version",
        "route_id",
        "resource_id",
        "host_id",
        "host_instance_id",
        "lease_id",
        "fencing_epoch",
        "placement_id",
        "placement_version",
        "route_version",
        "spec_sha256",
        "endpoint_ref",
        "transport",
        "idempotency_key",
    }
)
_REVOKE_FIELDS = frozenset(
    {
        "schema_version",
        "resource_id",
        "lease_id",
        "fencing_epoch",
        "placement_version",
        "route_version",
        "reason",
        "idempotency_key",
    }
)
# spec 摘要、幂等键的词形约束与允许的传输方式。
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$")
_TRANSPORTS = frozenset({"direct", "reverse_tunnel"})
# 吊销原因词表，覆盖排空、租约失效、面板对账、隔离与安全更新等场景。
_REVOKE_REASONS = frozenset(
    {
        "host_drain",
        "lease_expired",
        "panel_reconcile",
        "lease_revoked",
        "placement_replaced",
        "agent_disconnected",
        "admin_forced",
        "security_update",
    }
)
# 宿主对账绑定条目允许的字段集合。
_RECONCILE_BINDING_FIELDS = frozenset(
    {
        "workspace_id",
        "lease_id",
        "fencing_epoch",
        "placement_version",
    }
)


def _record(value: object, *, fields: frozenset[str], label: str) -> dict[str, object]:
    """把入参规范成字典，并要求字段集与给定白名单精确一致。

    Args:
        value: 待校验的入参对象。
        fields: 允许的字段集合。
        label: 用于错误消息的报文名称。

    Returns:
        复制后的字典。

    Raises:
        RouteValidationError: 入参不是对象、含未知字段或缺少必填字段。
    """
    if not isinstance(value, Mapping):
        raise RouteValidationError(f"{label} must be an object")
    payload = dict(value)
    unknown = sorted(set(payload) - fields)
    if unknown:
        raise RouteValidationError(f"{label} unknown field: {unknown[0]}")
    missing = sorted(fields - set(payload))
    if missing:
        raise RouteValidationError(f"{label} missing field: {missing[0]}")
    return payload


def _integer(value: object, *, field: str, minimum: int = 1) -> int:
    """校验取值是不小于下界的整数，显式排除 bool。

    Args:
        value: 待校验取值。
        field: 用于错误消息的字段名。
        minimum: 允许的最小值。

    Returns:
        原样返回的整数。

    Raises:
        RouteValidationError: 取值是 bool、类型不符或低于下界。
    """
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise RouteValidationError(f"{field} must be a positive integer")
    return value


def _text(value: object, *, field: str, maximum: int = 255) -> str:
    """校验文本字段：非空、无首尾空白、长度受限且不含控制字符。

    Args:
        value: 待校验取值。
        field: 用于错误消息的字段名。
        maximum: 允许的最大长度。

    Returns:
        原样返回的文本。

    Raises:
        RouteValidationError: 取值不满足任一约束。
    """
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > maximum
        or any(ord(character) < 32 or ord(character) == 127 for character in value)
    ):
        raise RouteValidationError(f"{field} is invalid")
    return value


def _uuid(value: object, *, field: str) -> str:
    """校验取值是小写规范 UUID。

    Args:
        value: 待校验取值。
        field: 用于错误消息的字段名。

    Returns:
        规范写法的小写 UUID 字符串。

    Raises:
        RouteValidationError: 取值不是文本、无法解析或书写不规范。
    """
    text = _text(value, field=field, maximum=36)
    try:
        parsed = uuid.UUID(text)
    except (ValueError, AttributeError) as exc:
        raise RouteValidationError(f"{field} must be a UUID") from exc
    if str(parsed) != text.lower():
        raise RouteValidationError(f"{field} must use canonical UUID form")
    return str(parsed)


def _idempotency_key(value: object) -> str:
    """校验幂等键的词形。

    Args:
        value: 待校验的幂等键。

    Returns:
        原样返回的幂等键。

    Raises:
        RouteValidationError: 键不是合规文本或词形不符。
    """
    text = _text(value, field="idempotency_key", maximum=128)
    if not _IDEMPOTENCY_KEY.fullmatch(text):
        raise RouteValidationError("idempotency_key is invalid")
    return text


@dataclass(frozen=True)
class RoutePublishCommand:
    """一次路由发布指令，含身份、绑定四元组与端点信息。"""

    # 协议版本与路由标识。
    schema_version: int
    route_id: str
    # 目标工作区、宿主与宿主实例标识。
    workspace_id: str
    host_id: str
    host_instance_id: str
    # 租约标识、fencing epoch 与放置标识、版本。
    lease_id: str
    fencing_epoch: int
    placement_id: str
    placement_version: int
    # 路由版本、spec 摘要与端点引用。
    route_version: int
    spec_sha256: str
    endpoint_ref: str
    # 传输方式与幂等键。
    transport: str
    idempotency_key: str


@dataclass(frozen=True)
class RouteRevokeCommand:
    """一次路由吊销指令，按工作区与路由版本定位目标。"""

    # 协议版本与目标工作区、租约标识。
    schema_version: int
    workspace_id: str
    lease_id: str
    # 绑定三元组中的三项版本信息。
    fencing_epoch: int
    placement_version: int
    route_version: int
    # 吊销原因与幂等键。
    reason: str
    idempotency_key: str


@dataclass(frozen=True)
class GatewayRoute:
    """一条已持久化的网关路由记录。"""

    # 路由标识与目标工作区、宿主、宿主实例标识。
    route_id: str
    workspace_id: str
    host_id: str
    host_instance_id: str
    # 租约标识与绑定版本三元组。
    lease_id: str
    fencing_epoch: int
    placement_id: str
    placement_version: int
    route_version: int
    # spec 摘要、端点引用与传输方式。
    spec_sha256: str
    endpoint_ref: str
    transport: str
    # 路由状态、发布与吊销时间、吊销原因及被哪条路由取代。
    state: str
    published_at: int
    revoked_at: int | None
    revoke_reason: str | None
    superseded_by_route_id: str | None


@dataclass(frozen=True)
class RoutePublishResult:
    """发布结果：路由记录与本次是否新建。"""

    # 落库后的路由记录。
    route: GatewayRoute
    # 是否本次新建；False 表示命中幂等键复用。
    created: bool


@dataclass(frozen=True)
class RouteRevokeResult:
    """吊销结果：路由记录与本次是否发生状态变更。"""

    # 落库后的路由记录。
    route: GatewayRoute
    # 是否本次实际吊销；False 表示幂等重复请求。
    changed: bool


@dataclass(frozen=True)
class HostRouteReconcileResult:
    """宿主对账结果：保留、吊销与被拒绝的工作区。"""

    # 绑定完全匹配、继续保留的路由。
    matched: tuple[GatewayRoute, ...]
    # 本次被吊销的路由。
    revoked: tuple[GatewayRoute, ...]
    # 上报了但未被接受的宿主实例路由对应的工作区 ID。
    rejected_workspace_ids: tuple[str, ...]


def parse_route_publish_command(value: object) -> RoutePublishCommand:
    """严格解析并校验路由发布指令。

    Args:
        value: 待解析的发布报文。

    Returns:
        校验通过的发布指令。

    Raises:
        RouteValidationError: 字段集不符、版本不支持、端点引用与宿主工作区绑定
            不一致、spec 摘要词形非法、传输方式非法或各标识不合规。
    """
    payload = _record(value, fields=_PUBLISH_FIELDS, label="route_publish")
    schema_version = _integer(payload["schema_version"], field="schema_version")
    if schema_version != 1:
        raise RouteValidationError("schema_version is unsupported")
    workspace_id = _uuid(payload["resource_id"], field="resource_id")
    host_id = _uuid(payload["host_id"], field="host_id")
    endpoint_ref = _text(payload["endpoint_ref"], field="endpoint_ref", maximum=500)
    expected_endpoint = f"runtime-endpoint://{host_id}/{workspace_id}"
    if endpoint_ref != expected_endpoint:
        raise RouteValidationError("endpoint_ref does not match host/workspace binding")
    spec_sha256 = _text(payload["spec_sha256"], field="spec_sha256", maximum=64)
    if not _SHA256.fullmatch(spec_sha256):
        raise RouteValidationError("spec_sha256 is invalid")
    transport = _text(payload["transport"], field="transport", maximum=32)
    if transport not in _TRANSPORTS:
        raise RouteValidationError("transport is invalid")
    return RoutePublishCommand(
        schema_version=schema_version,
        route_id=_uuid(payload["route_id"], field="route_id"),
        workspace_id=workspace_id,
        host_id=host_id,
        host_instance_id=_uuid(payload["host_instance_id"], field="host_instance_id"),
        lease_id=_uuid(payload["lease_id"], field="lease_id"),
        fencing_epoch=_integer(payload["fencing_epoch"], field="fencing_epoch"),
        placement_id=_uuid(payload["placement_id"], field="placement_id"),
        placement_version=_integer(
            payload["placement_version"], field="placement_version"
        ),
        route_version=_integer(payload["route_version"], field="route_version"),
        spec_sha256=spec_sha256,
        endpoint_ref=endpoint_ref,
        transport=transport,
        idempotency_key=_idempotency_key(payload["idempotency_key"]),
    )


def parse_route_revoke_command(value: object) -> RouteRevokeCommand:
    """严格解析并校验路由吊销指令。

    Args:
        value: 待解析的吊销报文。

    Returns:
        校验通过的吊销指令。

    Raises:
        RouteValidationError: 字段集不符、版本不支持、吊销原因不在词表内或
            各标识不合规。
    """
    payload = _record(value, fields=_REVOKE_FIELDS, label="route_revoke")
    schema_version = _integer(payload["schema_version"], field="schema_version")
    if schema_version != 1:
        raise RouteValidationError("schema_version is unsupported")
    reason = _text(payload["reason"], field="reason", maximum=64)
    if reason not in _REVOKE_REASONS:
        raise RouteValidationError("reason is invalid")
    return RouteRevokeCommand(
        schema_version=schema_version,
        workspace_id=_uuid(payload["resource_id"], field="resource_id"),
        lease_id=_uuid(payload["lease_id"], field="lease_id"),
        fencing_epoch=_integer(payload["fencing_epoch"], field="fencing_epoch"),
        placement_version=_integer(
            payload["placement_version"], field="placement_version"
        ),
        route_version=_integer(payload["route_version"], field="route_version"),
        reason=reason,
        idempotency_key=_idempotency_key(payload["idempotency_key"]),
    )


def _route_from_row(row: sqlite3.Row) -> GatewayRoute:
    """把数据库行映射为路由记录对象。

    Args:
        row: gateway_routes 表的一行。

    Returns:
        路由记录对象。
    """
    return GatewayRoute(
        route_id=row["route_id"],
        workspace_id=row["workspace_id"],
        host_id=row["host_id"],
        host_instance_id=row["host_instance_id"],
        lease_id=row["lease_id"],
        fencing_epoch=row["fencing_epoch"],
        placement_id=row["placement_id"],
        placement_version=row["placement_version"],
        route_version=row["route_version"],
        spec_sha256=row["spec_sha256"],
        endpoint_ref=row["endpoint_ref"],
        transport=row["transport"],
        state=row["state"],
        published_at=row["published_at"],
        revoked_at=row["revoked_at"],
        revoke_reason=row["revoke_reason"],
        superseded_by_route_id=row["superseded_by_route_id"],
    )


def _publish_matches(command: RoutePublishCommand, row: sqlite3.Row) -> bool:
    """判断已有记录与发布指令的全部业务字段是否逐项一致。

    Args:
        command: 本次发布指令。
        row: 命中幂等键的已有记录。

    Returns:
        除幂等键外全部字段一致时返回 True。
    """
    return (
        command.route_id == row["route_id"]
        and command.workspace_id == row["workspace_id"]
        and command.host_id == row["host_id"]
        and command.host_instance_id == row["host_instance_id"]
        and command.lease_id == row["lease_id"]
        and command.fencing_epoch == row["fencing_epoch"]
        and command.placement_id == row["placement_id"]
        and command.placement_version == row["placement_version"]
        and command.route_version == row["route_version"]
        and command.spec_sha256 == row["spec_sha256"]
        and command.endpoint_ref == row["endpoint_ref"]
        and command.transport == row["transport"]
    )


class GatewayRouteRegistry:
    """网关路由注册表，复用会话存储的库连接与表结构。"""

    def __init__(self, database: str | Path) -> None:
        """复用会话存储打开指定库。

        Args:
            database: SQLite 库文件路径。
        """
        self._store = GatewaySessionStore(database)

    def publish(self, value: object, *, now: int) -> RoutePublishResult:
        """在单事务内发布路由：幂等复用、隔离与水位校验、替换旧路由并推进水位。

        Args:
            value: 发布报文，须经严格校验。
            now: 发布时间戳，Unix 秒。

        Returns:
            发布结果；created 为 False 表示命中幂等键复用。

        Raises:
            RouteValidationError: 发布报文字段或取值不合规。
            RouteIdempotencyConflict: 幂等键被以不同输入复用。
            RouteConflict: 宿主实例已隔离，或 route_id 已存在。
            StaleRouteError: 绑定低于工作区水位、发布时间回退，或替换未按要求推进版本。
        """
        command = parse_route_publish_command(value)
        published_at = _integer(now, field="now")
        connection = self._store._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            repeated = connection.execute(
                "SELECT * FROM gateway_routes WHERE publish_idempotency_key = ?",
                (command.idempotency_key,),
            ).fetchone()
            if repeated is not None:
                if not _publish_matches(command, repeated):
                    raise RouteIdempotencyConflict(
                        "route publish idempotency key was reused with different input"
                    )
                connection.commit()
                return RoutePublishResult(route=_route_from_row(repeated), created=False)

            quarantined = connection.execute(
                """
                SELECT 1 FROM quarantined_host_instances
                WHERE host_id = ? AND host_instance_id = ?
                """,
                (command.host_id, command.host_instance_id),
            ).fetchone()
            if quarantined is not None:
                raise RouteConflict("Runtime Host instance is quarantined")

            same_route_id = connection.execute(
                "SELECT * FROM gateway_routes WHERE route_id = ?", (command.route_id,)
            ).fetchone()
            if same_route_id is not None:
                raise RouteConflict("route_id already exists")
            watermark = connection.execute(
                "SELECT * FROM workspace_watermarks WHERE workspace_id = ?",
                (command.workspace_id,),
            ).fetchone()
            if watermark is not None and (
                command.fencing_epoch < watermark["minimum_fencing_epoch"]
                or command.placement_version < watermark["minimum_placement_version"]
                or command.route_version < watermark["minimum_route_version"]
            ):
                raise StaleRouteError("route binding is below the workspace watermark")

            current = connection.execute(
                """
                SELECT * FROM gateway_routes
                WHERE workspace_id = ? AND state = 'active'
                """,
                (command.workspace_id,),
            ).fetchone()
            if current is not None:
                self._assert_replacement_is_newer(command, current, published_at)
                connection.execute(
                    """
                    UPDATE gateway_routes
                    SET state = 'revoked', revoked_at = ?,
                        revoke_reason = 'placement_replaced',
                        superseded_by_route_id = ?
                    WHERE route_id = ? AND state = 'active'
                    """,
                    (published_at, command.route_id, current["route_id"]),
                )
            self._insert_route(connection, command, published_at)
            self._advance_watermark(connection, command, published_at)
            row = connection.execute(
                "SELECT * FROM gateway_routes WHERE route_id = ?", (command.route_id,)
            ).fetchone()
            connection.commit()
            return RoutePublishResult(route=_route_from_row(row), created=True)
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def _assert_replacement_is_newer(
        command: RoutePublishCommand,
        current: sqlite3.Row,
        published_at: int,
    ) -> None:
        """断言新路由确实是当前活跃路由的更新版本，否则拒绝替换。

        要求发布时间、fencing epoch、placement_version 不回退，route_version 必须
        严格前进；fencing epoch 相同时租约、放置与宿主身份都不得变化，fencing epoch
        升高时必须换用新租约。

        Args:
            command: 本次发布指令。
            current: 当前活跃路由记录。
            published_at: 本次发布时间戳。

        Raises:
            StaleRouteError: 任一时间或版本回退、版本未前进，或绑定变更与
                fencing epoch 的高低关系不匹配。
        """
        if published_at < current["published_at"]:
            raise StaleRouteError("route publish time regressed")
        if command.fencing_epoch < current["fencing_epoch"]:
            raise StaleRouteError("fencing epoch regressed")
        if command.placement_version < current["placement_version"]:
            raise StaleRouteError("placement version regressed")
        if command.route_version <= current["route_version"]:
            raise StaleRouteError("route version did not advance")
        if command.fencing_epoch == current["fencing_epoch"]:
            if command.lease_id != current["lease_id"]:
                raise StaleRouteError("lease changed without a higher fencing epoch")
            if command.placement_id != current["placement_id"]:
                raise StaleRouteError("placement changed without a higher fencing epoch")
            if command.placement_version != current["placement_version"]:
                raise StaleRouteError("placement version changed without a higher fencing epoch")
            if (
                command.host_id != current["host_id"]
                or command.host_instance_id != current["host_instance_id"]
            ):
                raise StaleRouteError("runtime host identity changed without a higher fencing epoch")
            if command.spec_sha256 != current["spec_sha256"]:
                raise StaleRouteError("runtime spec changed without a higher fencing epoch")
        elif command.lease_id == current["lease_id"]:
            raise StaleRouteError("higher fencing epoch must use a new lease")

    @staticmethod
    def _insert_route(
        connection: sqlite3.Connection,
        command: RoutePublishCommand,
        published_at: int,
    ) -> None:
        """在调用方事务内插入一条 active 状态的路由记录。

        Args:
            connection: 已开启事务的数据库连接。
            command: 发布指令。
            published_at: 发布时间戳。
        """
        connection.execute(
            """
            INSERT INTO gateway_routes(
                route_id, workspace_id, host_id, host_instance_id, lease_id,
                fencing_epoch, placement_id, placement_version, route_version,
                spec_sha256, endpoint_ref, transport, publish_idempotency_key,
                state, published_at, revoked_at, revoke_reason,
                revoke_idempotency_key, superseded_by_route_id
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'active', ?, NULL, NULL, NULL, NULL)
            """,
            (
                command.route_id,
                command.workspace_id,
                command.host_id,
                command.host_instance_id,
                command.lease_id,
                command.fencing_epoch,
                command.placement_id,
                command.placement_version,
                command.route_version,
                command.spec_sha256,
                command.endpoint_ref,
                command.transport,
                command.idempotency_key,
                published_at,
            ),
        )

    @staticmethod
    def _advance_watermark(
        connection: sqlite3.Connection,
        command: RoutePublishCommand,
        updated_at: int,
    ) -> None:
        """在调用方事务内单调推进该工作区的并发水位。

        Args:
            connection: 已开启事务的数据库连接。
            command: 发布指令，提供新的三元组版本。
            updated_at: 水位更新时间戳。
        """
        connection.execute(
            """
            INSERT INTO workspace_watermarks(
                workspace_id, minimum_fencing_epoch, minimum_placement_version,
                minimum_route_version, revoked_at, updated_at
            ) VALUES (?, ?, ?, ?, NULL, ?)
            ON CONFLICT(workspace_id) DO UPDATE SET
                minimum_fencing_epoch = MAX(minimum_fencing_epoch, excluded.minimum_fencing_epoch),
                minimum_placement_version = MAX(minimum_placement_version, excluded.minimum_placement_version),
                minimum_route_version = MAX(minimum_route_version, excluded.minimum_route_version),
                updated_at = MAX(updated_at, excluded.updated_at)
            """,
            (
                command.workspace_id,
                command.fencing_epoch,
                command.placement_version,
                command.route_version,
                updated_at,
            ),
        )

    def revoke(self, value: object, *, now: int) -> RouteRevokeResult:
        """在单事务内吊销指定版本的路由，并把水位推进到 route_version + 1。

        对已吊销的路由按幂等键与原因做重复请求判定，一致时原样返回不变更。

        Args:
            value: 吊销报文，须经严格校验。
            now: 吊销时间戳，Unix 秒。

        Returns:
            吊销结果；changed 为 False 表示幂等重复请求。

        Raises:
            RouteValidationError: 吊销报文字段或取值不合规。
            RouteIdempotencyConflict: 已吊销但幂等键或原因不一致。
            StaleRouteError: 路由不存在、绑定不匹配，或吊销时间早于发布时间。
        """
        command = parse_route_revoke_command(value)
        revoked_at = _integer(now, field="now")
        connection = self._store._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            route = connection.execute(
                """
                SELECT * FROM gateway_routes
                WHERE workspace_id = ? AND route_version = ?
                """,
                (command.workspace_id, command.route_version),
            ).fetchone()
            if route is None:
                raise StaleRouteError("route is unavailable")
            self._assert_revoke_identity(command, route)
            if revoked_at < route["published_at"]:
                raise StaleRouteError("route revoke time precedes publish time")
            if route["state"] == "revoked":
                if (
                    route["revoke_idempotency_key"] != command.idempotency_key
                    or route["revoke_reason"] != command.reason
                ):
                    raise RouteIdempotencyConflict(
                        "route revoke idempotency input does not match"
                    )
                connection.commit()
                return RouteRevokeResult(route=_route_from_row(route), changed=False)
            connection.execute(
                """
                UPDATE gateway_routes
                SET state = 'revoked', revoked_at = ?, revoke_reason = ?,
                    revoke_idempotency_key = ?
                WHERE route_id = ? AND state = 'active'
                """,
                (
                    revoked_at,
                    command.reason,
                    command.idempotency_key,
                    route["route_id"],
                ),
            )
            connection.execute(
                """
                INSERT INTO workspace_watermarks(
                    workspace_id, minimum_fencing_epoch, minimum_placement_version,
                    minimum_route_version, revoked_at, updated_at
                ) VALUES (?, ?, ?, ?, NULL, ?)
                ON CONFLICT(workspace_id) DO UPDATE SET
                    minimum_fencing_epoch = MAX(minimum_fencing_epoch, excluded.minimum_fencing_epoch),
                    minimum_placement_version = MAX(minimum_placement_version, excluded.minimum_placement_version),
                    minimum_route_version = MAX(minimum_route_version, excluded.minimum_route_version),
                    updated_at = MAX(updated_at, excluded.updated_at)
                """,
                (
                    command.workspace_id,
                    command.fencing_epoch,
                    command.placement_version,
                    command.route_version + 1,
                    revoked_at,
                ),
            )
            updated = connection.execute(
                "SELECT * FROM gateway_routes WHERE route_id = ?", (route["route_id"],)
            ).fetchone()
            connection.commit()
            return RouteRevokeResult(route=_route_from_row(updated), changed=True)
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def revoke_host_instance(
        self,
        *,
        host_id: str,
        host_instance_id: str,
        reason: str,
        now: int,
    ) -> tuple[GatewayRoute, ...]:
        """吊销该宿主实例的全部活跃路由并同步推进各工作区水位。

        幂等键按「宿主断连 + 实例 + 时间」合成，重复执行不会重复计数。

        Args:
            host_id: 宿主 ID。
            host_instance_id: 宿主实例 ID。
            reason: 吊销原因，须在词表内。
            now: 吊销时间戳，Unix 秒。

        Returns:
            更新后的路由记录元组。

        Raises:
            RouteValidationError: 标识不合规或原因不在词表内。
            StaleRouteError: 某条路由的发布时间晚于本次吊销时间。
        """
        host = _uuid(host_id, field="host_id")
        instance = _uuid(host_instance_id, field="host_instance_id")
        normalized_reason = _text(reason, field="reason", maximum=64)
        if normalized_reason not in _REVOKE_REASONS:
            raise RouteValidationError("reason is invalid")
        revoked_at = _integer(now, field="now")
        connection = self._store._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                """
                SELECT * FROM gateway_routes
                WHERE host_id = ? AND host_instance_id = ? AND state = 'active'
                ORDER BY workspace_id, route_version
                """,
                (host, instance),
            ).fetchall()
            for row in rows:
                if revoked_at < row["published_at"]:
                    raise StaleRouteError(
                        "Host disconnect time precedes route publish time"
                    )
                connection.execute(
                    """
                    UPDATE gateway_routes
                    SET state = 'revoked', revoked_at = ?, revoke_reason = ?,
                        revoke_idempotency_key = ?
                    WHERE route_id = ? AND state = 'active'
                    """,
                    (
                        revoked_at,
                        normalized_reason,
                        f"host-disconnect:{instance}:{revoked_at}",
                        row["route_id"],
                    ),
                )
                connection.execute(
                    """
                    INSERT INTO workspace_watermarks(
                        workspace_id, minimum_fencing_epoch,
                        minimum_placement_version, minimum_route_version,
                        revoked_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(workspace_id) DO UPDATE SET
                        minimum_fencing_epoch = MAX(
                            minimum_fencing_epoch,
                            excluded.minimum_fencing_epoch
                        ),
                        minimum_placement_version = MAX(
                            minimum_placement_version,
                            excluded.minimum_placement_version
                        ),
                        minimum_route_version = MAX(
                            minimum_route_version,
                            excluded.minimum_route_version
                        ),
                        revoked_at = CASE
                            WHEN workspace_watermarks.revoked_at IS NULL
                                THEN excluded.revoked_at
                            ELSE MAX(
                                workspace_watermarks.revoked_at,
                                excluded.revoked_at
                            )
                        END,
                        updated_at = MAX(updated_at, excluded.updated_at)
                    """,
                    (
                        row["workspace_id"],
                        row["fencing_epoch"],
                        row["placement_version"],
                        row["route_version"] + 1,
                        revoked_at,
                        revoked_at,
                    ),
                )
            updated = tuple(
                _route_from_row(
                    connection.execute(
                        "SELECT * FROM gateway_routes WHERE route_id = ?",
                        (row["route_id"],),
                    ).fetchone()
                )
                for row in rows
            )
            connection.commit()
            return updated
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def is_host_instance_quarantined(
        self,
        *,
        host_id: str,
        host_instance_id: str,
    ) -> bool:
        """判断该宿主实例是否处于隔离状态。

        Args:
            host_id: 宿主 ID。
            host_instance_id: 宿主实例 ID。

        Returns:
            已隔离时返回 True。

        Raises:
            RouteValidationError: 标识不是规范 UUID。
        """
        host = _uuid(host_id, field="host_id")
        instance = _uuid(host_instance_id, field="host_instance_id")
        connection = self._store._connect()
        try:
            return connection.execute(
                """
                SELECT 1 FROM quarantined_host_instances
                WHERE host_id = ? AND host_instance_id = ?
                """,
                (host, instance),
            ).fetchone() is not None
        finally:
            connection.close()

    def quarantine_host_instance(
        self,
        *,
        host_id: str,
        host_instance_id: str,
        reason: str,
        request_id: str,
        now: int,
    ) -> tuple[GatewayRoute, ...]:
        """隔离宿主实例：登记隔离记录并吊销其全部活跃路由。

        同一 request_id 重复提交要求宿主、实例与原因完全一致，否则按幂等冲突拒绝；
        已隔离或重复请求时返回空元组。

        Args:
            host_id: 宿主 ID。
            host_instance_id: 宿主实例 ID。
            reason: 隔离原因，仅允许 admin_forced 或 security_update。
            request_id: 请求标识，作为幂等键，须为规范 UUID。
            now: 隔离时间戳，Unix 秒。

        Returns:
            被吊销的路由记录元组；幂等重复时为空。

        Raises:
            RouteValidationError: 标识不合规或原因不在允许集合内。
            RouteIdempotencyConflict: 同 request_id 的身份信息不一致。
            StaleRouteError: 某条路由的发布时间晚于本次隔离时间。
        """
        host = _uuid(host_id, field="host_id")
        instance = _uuid(host_instance_id, field="host_instance_id")
        request = _uuid(request_id, field="request_id")
        normalized_reason = _text(reason, field="reason", maximum=64)
        if normalized_reason not in {"admin_forced", "security_update"}:
            raise RouteValidationError("reason is invalid")
        quarantined_at = _integer(now, field="now")
        connection = self._store._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            existing_request = connection.execute(
                """
                SELECT host_id, host_instance_id, reason
                FROM quarantined_host_instances WHERE request_id = ?
                """,
                (request,),
            ).fetchone()
            if existing_request is not None:
                if (
                    existing_request["host_id"] != host
                    or existing_request["host_instance_id"] != instance
                    or existing_request["reason"] != normalized_reason
                ):
                    raise RouteIdempotencyConflict(
                        "Host quarantine request identity differs"
                    )
                connection.commit()
                return ()
            existing = connection.execute(
                """
                SELECT reason FROM quarantined_host_instances
                WHERE host_id = ? AND host_instance_id = ?
                """,
                (host, instance),
            ).fetchone()
            if existing is not None:
                connection.commit()
                return ()
            connection.execute(
                """
                INSERT INTO quarantined_host_instances(
                    host_id, host_instance_id, reason, request_id, quarantined_at
                ) VALUES (?, ?, ?, ?, ?)
                """,
                (host, instance, normalized_reason, request, quarantined_at),
            )
            rows = connection.execute(
                """
                SELECT * FROM gateway_routes
                WHERE host_id = ? AND host_instance_id = ? AND state = 'active'
                ORDER BY workspace_id, route_version
                """,
                (host, instance),
            ).fetchall()
            for row in rows:
                if quarantined_at < row["published_at"]:
                    raise StaleRouteError(
                        "Host quarantine time precedes route publish time"
                    )
                connection.execute(
                    """
                    UPDATE gateway_routes
                    SET state = 'revoked', revoked_at = ?, revoke_reason = ?,
                        revoke_idempotency_key = ?
                    WHERE route_id = ? AND state = 'active'
                    """,
                    (
                        quarantined_at,
                        normalized_reason,
                        f"host-quarantine:{request}:{row['route_id']}",
                        row["route_id"],
                    ),
                )
                connection.execute(
                    """
                    INSERT INTO workspace_watermarks(
                        workspace_id, minimum_fencing_epoch,
                        minimum_placement_version, minimum_route_version,
                        revoked_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(workspace_id) DO UPDATE SET
                        minimum_fencing_epoch = MAX(minimum_fencing_epoch, excluded.minimum_fencing_epoch),
                        minimum_placement_version = MAX(minimum_placement_version, excluded.minimum_placement_version),
                        minimum_route_version = MAX(minimum_route_version, excluded.minimum_route_version),
                        revoked_at = CASE
                            WHEN workspace_watermarks.revoked_at IS NULL THEN excluded.revoked_at
                            ELSE MAX(workspace_watermarks.revoked_at, excluded.revoked_at)
                        END,
                        updated_at = MAX(updated_at, excluded.updated_at)
                    """,
                    (
                        row["workspace_id"],
                        row["fencing_epoch"],
                        row["placement_version"],
                        row["route_version"] + 1,
                        quarantined_at,
                        quarantined_at,
                    ),
                )
            updated = tuple(
                _route_from_row(
                    connection.execute(
                        "SELECT * FROM gateway_routes WHERE route_id = ?",
                        (row["route_id"],),
                    ).fetchone()
                )
                for row in rows
            )
            connection.commit()
            return updated
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def reconcile_host_instance(
        self,
        *,
        host_id: str,
        host_instance_id: str,
        bindings: tuple[Mapping[str, object], ...],
        now: int,
    ) -> HostRouteReconcileResult:
        """宿主重连对账：保留绑定完全匹配的路由，吊销其余活跃路由。

        绑定按工作区去重校验；未被宿主上报或绑定不一致的活跃路由会被吊销并把水位
        推进到 route_version + 1。隔离中的宿主实例直接拒绝。

        Args:
            host_id: 宿主 ID。
            host_instance_id: 宿主实例 ID。
            bindings: 宿主上报的绑定元组，最多 1024 条。
            now: 对账时间戳，Unix 秒。

        Returns:
            含保留、吊销与被拒绝工作区列表的对账结果。

        Raises:
            RouteValidationError: 标识不合规、绑定不是元组或超过 1024 条、
                绑定字段集不符或工作区重复。
            RouteConflict: 宿主实例已隔离。
            StaleRouteError: 某条待吊销路由的发布时间晚于本次对账时间。
        """
        host = _uuid(host_id, field="host_id")
        instance = _uuid(host_instance_id, field="host_instance_id")
        if self.is_host_instance_quarantined(
            host_id=host,
            host_instance_id=instance,
        ):
            raise RouteConflict("Runtime Host instance is quarantined")
        if not isinstance(bindings, tuple) or len(bindings) > 1024:
            raise RouteValidationError("Host reconcile bindings are invalid")
        parsed: dict[str, dict[str, object]] = {}
        for value in bindings:
            binding = _record(
                value,
                fields=_RECONCILE_BINDING_FIELDS,
                label="host_reconcile_binding",
            )
            workspace_id = _uuid(binding["workspace_id"], field="workspace_id")
            if workspace_id in parsed:
                raise RouteValidationError(
                    "Host reconcile binding workspace is duplicated"
                )
            parsed[workspace_id] = {
                "workspace_id": workspace_id,
                "lease_id": _uuid(binding["lease_id"], field="lease_id"),
                "fencing_epoch": _integer(
                    binding["fencing_epoch"], field="fencing_epoch"
                ),
                "placement_version": _integer(
                    binding["placement_version"], field="placement_version"
                ),
            }
        reconciled_at = _integer(now, field="now")
        connection = self._store._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            rows = connection.execute(
                """
                SELECT * FROM gateway_routes
                WHERE host_id = ? AND state = 'active'
                ORDER BY workspace_id, route_version
                """,
                (host,),
            ).fetchall()
            matched_ids: set[str] = set()
            revoked_ids: list[str] = []
            for row in rows:
                binding = parsed.get(row["workspace_id"])
                matches = binding is not None and (
                    row["host_instance_id"] == instance
                    and row["lease_id"] == binding["lease_id"]
                    and row["fencing_epoch"] == binding["fencing_epoch"]
                    and row["placement_version"]
                    == binding["placement_version"]
                )
                if matches:
                    matched_ids.add(row["workspace_id"])
                    continue
                if reconciled_at < row["published_at"]:
                    raise StaleRouteError(
                        "Host reconcile time precedes route publish time"
                    )
                connection.execute(
                    """
                    UPDATE gateway_routes
                    SET state = 'revoked', revoked_at = ?,
                        revoke_reason = 'agent_disconnected',
                        revoke_idempotency_key = ?
                    WHERE route_id = ? AND state = 'active'
                    """,
                    (
                        reconciled_at,
                        f"host-reconcile:{instance}:{row['route_id']}",
                        row["route_id"],
                    ),
                )
                connection.execute(
                    """
                    INSERT INTO workspace_watermarks(
                        workspace_id, minimum_fencing_epoch,
                        minimum_placement_version, minimum_route_version,
                        revoked_at, updated_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    ON CONFLICT(workspace_id) DO UPDATE SET
                        minimum_fencing_epoch = MAX(
                            minimum_fencing_epoch,
                            excluded.minimum_fencing_epoch
                        ),
                        minimum_placement_version = MAX(
                            minimum_placement_version,
                            excluded.minimum_placement_version
                        ),
                        minimum_route_version = MAX(
                            minimum_route_version,
                            excluded.minimum_route_version
                        ),
                        revoked_at = CASE
                            WHEN workspace_watermarks.revoked_at IS NULL
                                THEN excluded.revoked_at
                            ELSE MAX(
                                workspace_watermarks.revoked_at,
                                excluded.revoked_at
                            )
                        END,
                        updated_at = MAX(updated_at, excluded.updated_at)
                    """,
                    (
                        row["workspace_id"],
                        row["fencing_epoch"],
                        row["placement_version"],
                        row["route_version"] + 1,
                        reconciled_at,
                        reconciled_at,
                    ),
                )
                revoked_ids.append(row["route_id"])
            matched = tuple(
                _route_from_row(row)
                for row in rows
                if row["workspace_id"] in matched_ids
            )
            revoked = tuple(
                _route_from_row(
                    connection.execute(
                        "SELECT * FROM gateway_routes WHERE route_id = ?",
                        (route_id,),
                    ).fetchone()
                )
                for route_id in revoked_ids
            )
            rejected = tuple(sorted(set(parsed) - matched_ids))
            connection.commit()
            return HostRouteReconcileResult(
                matched=matched,
                revoked=revoked,
                rejected_workspace_ids=rejected,
            )
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    @staticmethod
    def _assert_revoke_identity(command: RouteRevokeCommand, route: sqlite3.Row) -> None:
        """断言吊销指令的租约与绑定三元组和路由记录一致。

        Args:
            command: 吊销指令。
            route: 目标路由记录。

        Raises:
            StaleRouteError: 任一绑定字段不一致。
        """
        if (
            command.lease_id != route["lease_id"]
            or command.fencing_epoch != route["fencing_epoch"]
            or command.placement_version != route["placement_version"]
        ):
            raise StaleRouteError("route revoke binding does not match")

    def current_route(self, workspace_id: str) -> GatewayRoute | None:
        """取回该工作区当前唯一活跃的路由。

        Args:
            workspace_id: 工作区 ID。

        Returns:
            活跃路由记录；无活跃路由时返回 None。

        Raises:
            RouteValidationError: 工作区 ID 不是规范 UUID。
        """
        workspace = _uuid(workspace_id, field="workspace_id")
        connection = self._store._connect()
        try:
            row = connection.execute(
                """
                SELECT * FROM gateway_routes
                WHERE workspace_id = ? AND state = 'active'
                """,
                (workspace,),
            ).fetchone()
        finally:
            connection.close()
        return None if row is None else _route_from_row(row)

    def route_history(self, workspace_id: str) -> tuple[GatewayRoute, ...]:
        """按版本与发布时间升序返回该工作区的全部路由历史。

        Args:
            workspace_id: 工作区 ID。

        Returns:
            路由记录元组，按 route_version、published_at、route_id 升序。

        Raises:
            RouteValidationError: 工作区 ID 不是规范 UUID。
        """
        workspace = _uuid(workspace_id, field="workspace_id")
        connection = self._store._connect()
        try:
            rows = connection.execute(
                """
                SELECT * FROM gateway_routes WHERE workspace_id = ?
                ORDER BY route_version, published_at, route_id
                """,
                (workspace,),
            ).fetchall()
        finally:
            connection.close()
        return tuple(_route_from_row(row) for row in rows)
