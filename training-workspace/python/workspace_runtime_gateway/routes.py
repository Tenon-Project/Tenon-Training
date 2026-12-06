from __future__ import annotations

import re
import sqlite3
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path

from .store import GatewaySessionStore


class RouteValidationError(ValueError):
    pass


class RouteConflict(RuntimeError):
    pass


class RouteIdempotencyConflict(RouteConflict):
    pass


class StaleRouteError(RouteConflict):
    pass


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
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_IDEMPOTENCY_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{7,127}$")
_TRANSPORTS = frozenset({"direct", "reverse_tunnel"})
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
_RECONCILE_BINDING_FIELDS = frozenset(
    {
        "workspace_id",
        "lease_id",
        "fencing_epoch",
        "placement_version",
    }
)


def _record(value: object, *, fields: frozenset[str], label: str) -> dict[str, object]:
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
    if isinstance(value, bool) or not isinstance(value, int) or value < minimum:
        raise RouteValidationError(f"{field} must be a positive integer")
    return value


def _text(value: object, *, field: str, maximum: int = 255) -> str:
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
    text = _text(value, field=field, maximum=36)
    try:
        parsed = uuid.UUID(text)
    except (ValueError, AttributeError) as exc:
        raise RouteValidationError(f"{field} must be a UUID") from exc
    if str(parsed) != text.lower():
        raise RouteValidationError(f"{field} must use canonical UUID form")
    return str(parsed)


def _idempotency_key(value: object) -> str:
    text = _text(value, field="idempotency_key", maximum=128)
    if not _IDEMPOTENCY_KEY.fullmatch(text):
        raise RouteValidationError("idempotency_key is invalid")
    return text


@dataclass(frozen=True)
class RoutePublishCommand:
    schema_version: int
    route_id: str
    workspace_id: str
    host_id: str
    host_instance_id: str
    lease_id: str
    fencing_epoch: int
    placement_id: str
    placement_version: int
    route_version: int
    spec_sha256: str
    endpoint_ref: str
    transport: str
    idempotency_key: str


@dataclass(frozen=True)
class RouteRevokeCommand:
    schema_version: int
    workspace_id: str
    lease_id: str
    fencing_epoch: int
    placement_version: int
    route_version: int
    reason: str
    idempotency_key: str


@dataclass(frozen=True)
class GatewayRoute:
    route_id: str
    workspace_id: str
    host_id: str
    host_instance_id: str
    lease_id: str
    fencing_epoch: int
    placement_id: str
    placement_version: int
    route_version: int
    spec_sha256: str
    endpoint_ref: str
    transport: str
    state: str
    published_at: int
    revoked_at: int | None
    revoke_reason: str | None
    superseded_by_route_id: str | None


@dataclass(frozen=True)
class RoutePublishResult:
    route: GatewayRoute
    created: bool


@dataclass(frozen=True)
class RouteRevokeResult:
    route: GatewayRoute
    changed: bool


@dataclass(frozen=True)
class HostRouteReconcileResult:
    matched: tuple[GatewayRoute, ...]
    revoked: tuple[GatewayRoute, ...]
    rejected_workspace_ids: tuple[str, ...]


def parse_route_publish_command(value: object) -> RoutePublishCommand:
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
    def __init__(self, database: str | Path) -> None:
        self._store = GatewaySessionStore(database)

    def publish(self, value: object, *, now: int) -> RoutePublishResult:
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
        if (
            command.lease_id != route["lease_id"]
            or command.fencing_epoch != route["fencing_epoch"]
            or command.placement_version != route["placement_version"]
        ):
            raise StaleRouteError("route revoke binding does not match")

    def current_route(self, workspace_id: str) -> GatewayRoute | None:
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
