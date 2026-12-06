from __future__ import annotations

import hashlib
import json
import secrets
import sqlite3
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from .security import GatewayTicketVerifier


STORE_SCHEMA_VERSION = 4


class TicketReplayError(ValueError):
    """Raised when a one-time Gateway ticket was already exchanged."""


class SessionRejectedError(ValueError):
    """Raised when a Gateway session is absent, expired, revoked, or fenced."""


class GatewayStoreSchemaError(RuntimeError):
    """Raised when the local durable store cannot be safely opened."""


@dataclass(frozen=True)
class IssuedGatewaySession:
    token: str
    workspace_id: str
    user_id: int
    lease_id: str
    fencing_epoch: int
    placement_version: int
    route_version: int
    scopes: tuple[str, ...]
    route_namespace: str | None
    expires_at: int


@dataclass(frozen=True)
class ActiveGatewaySession:
    workspace_id: str
    user_id: int
    lease_id: str
    fencing_epoch: int
    placement_version: int
    route_version: int
    scopes: tuple[str, ...]
    route_namespace: str | None
    created_at: int
    expires_at: int


def _secret_hash(domain: bytes, value: str) -> bytes:
    return hashlib.sha256(domain + value.encode("utf-8")).digest()


def _positive_integer(value: object, *, field: str, maximum: int | None = None) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise ValueError(f"{field} must be a positive integer")
    if maximum is not None and value > maximum:
        raise ValueError(f"{field} exceeds the allowed maximum")
    return value


def _workspace_id(value: str) -> str:
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError) as exc:
        raise ValueError("workspace_id must be a UUID") from exc
    if str(parsed) != value.lower():
        raise ValueError("workspace_id must use canonical UUID form")
    return str(parsed)


class GatewaySessionStore:
    def __init__(
        self,
        database: str | Path,
        *,
        token_factory: Callable[[], str] | None = None,
    ) -> None:
        self._database = Path(database)
        self._database.parent.mkdir(parents=True, exist_ok=True)
        self._token_factory = token_factory or (lambda: secrets.token_urlsafe(32))
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(
            self._database,
            timeout=5,
            isolation_level=None,
        )
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA foreign_keys = ON")
        connection.execute("PRAGMA busy_timeout = 5000")
        return connection

    def _initialize(self) -> None:
        connection = self._connect()
        try:
            connection.execute("PRAGMA journal_mode = WAL")
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS schema_metadata (
                    schema_name TEXT PRIMARY KEY,
                    schema_version INTEGER NOT NULL
                )
                """
            )
            existing = connection.execute(
                """
                SELECT schema_version FROM schema_metadata
                WHERE schema_name = 'workspace_runtime_gateway'
                """
            ).fetchone()
            if existing is not None and existing[0] > STORE_SCHEMA_VERSION:
                raise GatewayStoreSchemaError(
                    "Gateway store was created by a newer schema version"
                )
            if existing is not None and existing[0] < 1:
                raise GatewayStoreSchemaError(
                    "Gateway store schema version is unsupported"
                )
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS gateway_ticket_nonces (
                    ticket_id TEXT PRIMARY KEY,
                    nonce_hash BLOB NOT NULL UNIQUE,
                    workspace_id TEXT NOT NULL,
                    consumed_at INTEGER NOT NULL,
                    ticket_expires_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS gateway_sessions (
                    session_hash BLOB PRIMARY KEY,
                    workspace_id TEXT NOT NULL,
                    user_id INTEGER NOT NULL,
                    lease_id TEXT NOT NULL,
                    fencing_epoch INTEGER NOT NULL,
                    placement_version INTEGER NOT NULL,
                    route_version INTEGER NOT NULL,
                    scopes_json TEXT NOT NULL,
                    route_namespace TEXT,
                    created_at INTEGER NOT NULL,
                    expires_at INTEGER NOT NULL,
                    revoked_at INTEGER
                );
                CREATE INDEX IF NOT EXISTS gateway_sessions_workspace_idx
                    ON gateway_sessions(workspace_id, expires_at);

                CREATE TABLE IF NOT EXISTS workspace_watermarks (
                    workspace_id TEXT PRIMARY KEY,
                    minimum_fencing_epoch INTEGER NOT NULL,
                    minimum_placement_version INTEGER NOT NULL,
                    minimum_route_version INTEGER NOT NULL,
                    revoked_at INTEGER,
                    updated_at INTEGER NOT NULL
                );

                CREATE TABLE IF NOT EXISTS gateway_routes (
                    route_id TEXT PRIMARY KEY,
                    workspace_id TEXT NOT NULL,
                    host_id TEXT NOT NULL,
                    host_instance_id TEXT NOT NULL,
                    lease_id TEXT NOT NULL,
                    fencing_epoch INTEGER NOT NULL,
                    placement_id TEXT NOT NULL,
                    placement_version INTEGER NOT NULL,
                    route_version INTEGER NOT NULL,
                    spec_sha256 TEXT NOT NULL,
                    endpoint_ref TEXT NOT NULL,
                    transport TEXT NOT NULL CHECK (transport IN ('direct', 'reverse_tunnel')),
                    publish_idempotency_key TEXT NOT NULL UNIQUE,
                    state TEXT NOT NULL CHECK (state IN ('active', 'revoked')),
                    published_at INTEGER NOT NULL,
                    revoked_at INTEGER,
                    revoke_reason TEXT,
                    revoke_idempotency_key TEXT UNIQUE,
                    superseded_by_route_id TEXT
                );
                CREATE UNIQUE INDEX IF NOT EXISTS gateway_routes_one_active_workspace
                    ON gateway_routes(workspace_id) WHERE state = 'active';
                CREATE UNIQUE INDEX IF NOT EXISTS gateway_routes_workspace_version
                    ON gateway_routes(workspace_id, route_version);

                CREATE TABLE IF NOT EXISTS quarantined_host_instances (
                    host_id TEXT NOT NULL,
                    host_instance_id TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    request_id TEXT NOT NULL UNIQUE,
                    quarantined_at INTEGER NOT NULL,
                    PRIMARY KEY(host_id, host_instance_id)
                );
                """
            )
            columns = {
                row[1]
                for row in connection.execute("PRAGMA table_info(gateway_sessions)")
            }
            if "route_namespace" not in columns:
                connection.execute(
                    "ALTER TABLE gateway_sessions ADD COLUMN route_namespace TEXT"
                )
            connection.execute(
                """
                INSERT INTO schema_metadata(schema_name, schema_version)
                VALUES ('workspace_runtime_gateway', ?)
                ON CONFLICT(schema_name) DO UPDATE SET
                    schema_version = excluded.schema_version
                """,
                (STORE_SCHEMA_VERSION,),
            )
        finally:
            connection.close()

    def exchange_ticket(
        self,
        ticket: str,
        *,
        verifier: GatewayTicketVerifier,
        now: int,
        session_ttl_seconds: int,
    ) -> IssuedGatewaySession:
        current_time = _positive_integer(now, field="now")
        ttl = _positive_integer(
            session_ttl_seconds, field="session_ttl_seconds", maximum=86_400
        )
        claims = verifier.verify(ticket, now=current_time)
        opaque_part = self._token_factory()
        if (
            not isinstance(opaque_part, str)
            or len(opaque_part) < 32
            or len(opaque_part) > 256
        ):
            raise ValueError("token_factory returned an invalid session secret")
        session_token = f"wrs1_{opaque_part}"
        session_hash = _secret_hash(b"gateway-session-v1\x00", session_token)
        nonce_hash = _secret_hash(b"gateway-ticket-nonce-v1\x00", claims.nonce)
        expires_at = current_time + ttl

        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            watermark = connection.execute(
                """
                SELECT minimum_fencing_epoch, minimum_placement_version,
                       minimum_route_version, revoked_at
                FROM workspace_watermarks WHERE workspace_id = ?
                """,
                (claims.workspace_id,),
            ).fetchone()
            if watermark is not None:
                if watermark["revoked_at"] is not None and claims.iat <= watermark["revoked_at"]:
                    raise SessionRejectedError("ticket was issued before workspace revocation")
                if (
                    claims.fencing_epoch < watermark["minimum_fencing_epoch"]
                    or claims.placement_version < watermark["minimum_placement_version"]
                    or claims.route_version < watermark["minimum_route_version"]
                ):
                    raise SessionRejectedError("ticket binding is stale")
            route = connection.execute(
                """
                SELECT lease_id, fencing_epoch, placement_version, route_version
                FROM gateway_routes
                WHERE workspace_id = ? AND state = 'active'
                """,
                (claims.workspace_id,),
            ).fetchone()
            if route is None:
                raise SessionRejectedError("workspace active route is unavailable")
            if (
                claims.lease_id != route["lease_id"]
                or claims.fencing_epoch != route["fencing_epoch"]
                or claims.placement_version != route["placement_version"]
                or claims.route_version != route["route_version"]
            ):
                raise SessionRejectedError("ticket route binding is stale")
            try:
                connection.execute(
                    """
                    INSERT INTO gateway_ticket_nonces(
                        ticket_id, nonce_hash, workspace_id, consumed_at, ticket_expires_at
                    ) VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        claims.ticket_id,
                        nonce_hash,
                        claims.workspace_id,
                        current_time,
                        claims.exp,
                    ),
                )
            except sqlite3.IntegrityError as exc:
                raise TicketReplayError("ticket was already consumed") from exc
            connection.execute(
                """
                INSERT INTO gateway_sessions(
                    session_hash, workspace_id, user_id, lease_id, fencing_epoch,
                    placement_version, route_version, scopes_json, route_namespace,
                    created_at, expires_at, revoked_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    session_hash,
                    claims.workspace_id,
                    claims.user_id,
                    claims.lease_id,
                    claims.fencing_epoch,
                    claims.placement_version,
                    claims.route_version,
                    json.dumps(list(claims.scopes), separators=(",", ":")),
                    claims.route_namespace,
                    current_time,
                    expires_at,
                ),
            )
            connection.commit()
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

        return IssuedGatewaySession(
            token=session_token,
            workspace_id=claims.workspace_id,
            user_id=claims.user_id,
            lease_id=claims.lease_id,
            fencing_epoch=claims.fencing_epoch,
            placement_version=claims.placement_version,
            route_version=claims.route_version,
            scopes=claims.scopes,
            route_namespace=claims.route_namespace,
            expires_at=expires_at,
        )

    def resolve_session(self, token: str, *, now: int) -> ActiveGatewaySession:
        current_time = _positive_integer(now, field="now")
        if not isinstance(token, str) or not token.startswith("wrs1_") or len(token) > 300:
            raise SessionRejectedError("session token is invalid")
        session_hash = _secret_hash(b"gateway-session-v1\x00", token)
        connection = self._connect()
        try:
            row = connection.execute(
                """
                SELECT s.*, w.minimum_fencing_epoch, w.minimum_placement_version,
                       w.minimum_route_version, w.revoked_at AS workspace_revoked_at,
                       r.route_id AS active_route_id,
                       r.lease_id AS active_lease_id,
                       r.fencing_epoch AS active_fencing_epoch,
                       r.placement_version AS active_placement_version,
                       r.route_version AS active_route_version
                FROM gateway_sessions AS s
                LEFT JOIN workspace_watermarks AS w
                  ON w.workspace_id = s.workspace_id
                LEFT JOIN gateway_routes AS r
                  ON r.workspace_id = s.workspace_id AND r.state = 'active'
                WHERE s.session_hash = ?
                """,
                (session_hash,),
            ).fetchone()
        finally:
            connection.close()
        if row is None:
            raise SessionRejectedError("session token is invalid")
        if row["expires_at"] <= current_time:
            raise SessionRejectedError("session has expired")
        if row["revoked_at"] is not None:
            raise SessionRejectedError("session was revoked")
        if (
            row["workspace_revoked_at"] is not None
            and row["created_at"] <= row["workspace_revoked_at"]
        ):
            raise SessionRejectedError("session was revoked")
        if row["minimum_fencing_epoch"] is not None and (
            row["fencing_epoch"] < row["minimum_fencing_epoch"]
            or row["placement_version"] < row["minimum_placement_version"]
            or row["route_version"] < row["minimum_route_version"]
        ):
            raise SessionRejectedError("session binding is stale")
        if row["active_route_id"] is None:
            raise SessionRejectedError("workspace active route is unavailable")
        if (
            row["lease_id"] != row["active_lease_id"]
            or row["fencing_epoch"] != row["active_fencing_epoch"]
            or row["placement_version"] != row["active_placement_version"]
            or row["route_version"] != row["active_route_version"]
        ):
            raise SessionRejectedError("session route binding is stale")
        try:
            loaded_scopes = json.loads(row["scopes_json"])
        except (TypeError, json.JSONDecodeError) as exc:
            raise SessionRejectedError("session record is corrupt") from exc
        if loaded_scopes != ["ide.connect"]:
            raise SessionRejectedError("session record is corrupt")
        scopes = tuple(loaded_scopes)
        return ActiveGatewaySession(
            workspace_id=row["workspace_id"],
            user_id=row["user_id"],
            lease_id=row["lease_id"],
            fencing_epoch=row["fencing_epoch"],
            placement_version=row["placement_version"],
            route_version=row["route_version"],
            scopes=scopes,
            route_namespace=row["route_namespace"],
            created_at=row["created_at"],
            expires_at=row["expires_at"],
        )

    def resolve_lifecycle_session(self, token: str, *, now: int) -> ActiveGatewaySession:
        """Resolve a read-only lifecycle session after its data route was revoked.

        The normal data-plane resolver intentionally rejects a session as soon
        as the route watermark advances.  A stopped IDE still needs a final,
        same-session handoff to the Panel, so this narrower lookup retains
        token expiry, explicit session revocation and scope checks without
        reviving any data-plane authority.
        """
        current_time = _positive_integer(now, field="now")
        if not isinstance(token, str) or not token.startswith("wrs1_") or len(token) > 300:
            raise SessionRejectedError("session token is invalid")
        session_hash = _secret_hash(b"gateway-session-v1\x00", token)
        connection = self._connect()
        try:
            row = connection.execute(
                """
                SELECT workspace_id, user_id, lease_id, fencing_epoch,
                       placement_version, route_version, scopes_json,
                       route_namespace, created_at, expires_at, revoked_at
                FROM gateway_sessions
                WHERE session_hash = ?
                """,
                (session_hash,),
            ).fetchone()
        finally:
            connection.close()
        if row is None:
            raise SessionRejectedError("session token is invalid")
        if row["expires_at"] <= current_time:
            raise SessionRejectedError("session has expired")
        if row["revoked_at"] is not None:
            raise SessionRejectedError("session was revoked")
        try:
            loaded_scopes = json.loads(row["scopes_json"])
        except (TypeError, json.JSONDecodeError) as exc:
            raise SessionRejectedError("session record is corrupt") from exc
        if loaded_scopes != ["ide.connect"]:
            raise SessionRejectedError("session record is corrupt")
        return ActiveGatewaySession(
            workspace_id=row["workspace_id"],
            user_id=row["user_id"],
            lease_id=row["lease_id"],
            fencing_epoch=row["fencing_epoch"],
            placement_version=row["placement_version"],
            route_version=row["route_version"],
            scopes=tuple(loaded_scopes),
            route_namespace=row["route_namespace"],
            created_at=row["created_at"],
            expires_at=row["expires_at"],
        )

    def advance_workspace_watermark(
        self,
        workspace_id: str,
        *,
        minimum_fencing_epoch: int,
        minimum_placement_version: int,
        minimum_route_version: int,
        now: int,
    ) -> None:
        workspace = _workspace_id(workspace_id)
        epoch = _positive_integer(minimum_fencing_epoch, field="minimum_fencing_epoch")
        placement = _positive_integer(
            minimum_placement_version, field="minimum_placement_version"
        )
        route = _positive_integer(minimum_route_version, field="minimum_route_version")
        current_time = _positive_integer(now, field="now")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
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
                (workspace, epoch, placement, route, current_time),
            )
            connection.commit()
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()

    def revoke_workspace(self, workspace_id: str, *, now: int) -> None:
        workspace = _workspace_id(workspace_id)
        current_time = _positive_integer(now, field="now")
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute(
                """
                INSERT INTO workspace_watermarks(
                    workspace_id, minimum_fencing_epoch, minimum_placement_version,
                    minimum_route_version, revoked_at, updated_at
                ) VALUES (?, 1, 1, 1, ?, ?)
                ON CONFLICT(workspace_id) DO UPDATE SET
                    revoked_at = MAX(COALESCE(revoked_at, 0), excluded.revoked_at),
                    updated_at = MAX(updated_at, excluded.updated_at)
                """,
                (workspace, current_time, current_time),
            )
            connection.execute(
                """
                UPDATE gateway_sessions
                SET revoked_at = ?
                WHERE workspace_id = ? AND revoked_at IS NULL
                """,
                (current_time, workspace),
            )
            connection.commit()
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()
