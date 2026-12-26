from __future__ import annotations

import datetime as dt
import asyncio
import base64
import hashlib
import json
import re
import secrets
import sqlite3
import ssl
import struct
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, replace
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes
from cryptography.x509.oid import ExtendedKeyUsageOID
from workspace_runtime_contracts import parse_runtime_host_capability

from workspace_runtime_pki import (
    is_allowed_runtime_pki_public_key,
    verify_x509_certificate_signature,
)


class CertificateIdentityError(ValueError):
    pass


class ControlHandshakeError(ValueError):
    pass


_CONTROL_WIRE_HEADER = struct.Struct("!I")
_CONTROL_WIRE_MAX_BYTES = 64 * 1024


async def read_control_wire_message(reader: asyncio.StreamReader) -> dict[str, object]:
    header = await reader.readexactly(_CONTROL_WIRE_HEADER.size)
    length = _CONTROL_WIRE_HEADER.unpack(header)[0]
    if length < 2 or length > _CONTROL_WIRE_MAX_BYTES:
        raise ControlHandshakeError("control wire message length is invalid")
    payload = await reader.readexactly(length)
    try:
        value = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        raise ControlHandshakeError("control wire message is invalid JSON") from error
    if not isinstance(value, dict):
        raise ControlHandshakeError("control wire message must be an object")
    return value


async def write_control_wire_message(
    writer: asyncio.StreamWriter, payload: dict[str, object]
) -> None:
    encoded = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    if len(encoded) > _CONTROL_WIRE_MAX_BYTES:
        raise ControlHandshakeError("control wire message exceeds hard limit")
    writer.write(_CONTROL_WIRE_HEADER.pack(len(encoded)))
    writer.write(encoded)
    await writer.drain()


@dataclass(frozen=True)
class TrustedRuntimeHost:
    host_id: str
    host_instance_id: str
    certificate_fingerprint_sha256: str
    certificate_serial: str
    status: str


class RuntimeTrustedHostStore:
    _STATUSES = frozenset({"verifying", "ready", "draining", "offline"})

    def __init__(self, database: str | Path) -> None:
        self._database = str(database)
        self._initialize()

    def _connect(self):
        connection = sqlite3.connect(self._database, timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=5000")
        return connection

    def _initialize(self) -> None:
        connection = self._connect()
        try:
            connection.execute(
                """
                CREATE TABLE IF NOT EXISTS runtime_trusted_hosts (
                    certificate_fingerprint_sha256 TEXT NOT NULL,
                    certificate_serial TEXT NOT NULL,
                    host_id TEXT NOT NULL,
                    host_instance_id TEXT NOT NULL,
                    status TEXT NOT NULL,
                    revoked_at INTEGER,
                    updated_at INTEGER NOT NULL,
                    PRIMARY KEY (
                        certificate_fingerprint_sha256,
                        certificate_serial
                    )
                )
                """
            )
            connection.execute(
                """
                CREATE INDEX IF NOT EXISTS runtime_trusted_hosts_identity_idx
                ON runtime_trusted_hosts(host_id, host_instance_id, revoked_at)
                """
            )
            connection.commit()
        finally:
            connection.close()

    def trust(self, host: TrustedRuntimeHost, *, now: int) -> None:
        self._validate(host)
        if isinstance(now, bool) or not isinstance(now, int) or now < 1:
            raise ValueError("trusted Host update clock is invalid")
        connection = self._connect()
        try:
            connection.execute(
                """
                INSERT INTO runtime_trusted_hosts(
                    certificate_fingerprint_sha256, certificate_serial,
                    host_id, host_instance_id, status, revoked_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, NULL, ?)
                ON CONFLICT(certificate_fingerprint_sha256, certificate_serial)
                DO UPDATE SET
                    host_id = excluded.host_id,
                    host_instance_id = excluded.host_instance_id,
                    status = excluded.status,
                    revoked_at = NULL,
                    updated_at = excluded.updated_at
                """,
                (
                    host.certificate_fingerprint_sha256,
                    host.certificate_serial,
                    host.host_id,
                    host.host_instance_id,
                    host.status,
                    now,
                ),
            )
            connection.commit()
        finally:
            connection.close()

    def seed(self, hosts: tuple[TrustedRuntimeHost, ...], *, now: int) -> None:
        if isinstance(now, bool) or not isinstance(now, int) or now < 1:
            raise ValueError("trusted Host seed clock is invalid")
        for host in hosts:
            self._validate(host)
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            for host in hosts:
                existing = connection.execute(
                    """
                    SELECT host_id, host_instance_id
                    FROM runtime_trusted_hosts
                    WHERE certificate_fingerprint_sha256 = ?
                      AND certificate_serial = ?
                    """,
                    (
                        host.certificate_fingerprint_sha256,
                        host.certificate_serial,
                    ),
                ).fetchone()
                if existing is None:
                    connection.execute(
                        """
                        INSERT INTO runtime_trusted_hosts(
                            certificate_fingerprint_sha256,
                            certificate_serial,
                            host_id,
                            host_instance_id,
                            status,
                            revoked_at,
                            updated_at
                        ) VALUES (?, ?, ?, ?, ?, NULL, ?)
                        """,
                        (
                            host.certificate_fingerprint_sha256,
                            host.certificate_serial,
                            host.host_id,
                            host.host_instance_id,
                            host.status,
                            now,
                        ),
                    )
                elif (
                    existing["host_id"] != host.host_id
                    or existing["host_instance_id"] != host.host_instance_id
                ):
                    raise ValueError("static trusted Host identity differs")
            connection.commit()
        except BaseException:
            connection.rollback()
            raise
        finally:
            connection.close()

    def revoke(
        self,
        *,
        host_id: str,
        host_instance_id: str,
        certificate_fingerprint_sha256: str,
        certificate_serial: str,
        now: int,
    ) -> bool:
        candidate = TrustedRuntimeHost(
            host_id=host_id,
            host_instance_id=host_instance_id,
            certificate_fingerprint_sha256=certificate_fingerprint_sha256,
            certificate_serial=certificate_serial,
            status="offline",
        )
        self._validate(candidate)
        connection = self._connect()
        try:
            cursor = connection.execute(
                """
                UPDATE runtime_trusted_hosts
                SET revoked_at = ?, status = 'offline', updated_at = ?
                WHERE certificate_fingerprint_sha256 = ?
                  AND certificate_serial = ?
                  AND host_id = ?
                  AND host_instance_id = ?
                  AND revoked_at IS NULL
                """,
                (
                    now,
                    now,
                    certificate_fingerprint_sha256,
                    certificate_serial,
                    host_id,
                    host_instance_id,
                ),
            )
            connection.commit()
            return cursor.rowcount == 1
        finally:
            connection.close()

    def resolve(
        self, certificate_fingerprint_sha256: str, certificate_serial: str
    ) -> TrustedRuntimeHost:
        connection = self._connect()
        try:
            row = connection.execute(
                """
                SELECT * FROM runtime_trusted_hosts
                WHERE certificate_fingerprint_sha256 = ?
                  AND certificate_serial = ?
                  AND revoked_at IS NULL
                """,
                (certificate_fingerprint_sha256.lower(), certificate_serial),
            ).fetchone()
        finally:
            connection.close()
        if row is None:
            raise ValueError("Runtime Host certificate is not trusted")
        host = TrustedRuntimeHost(
            host_id=row["host_id"],
            host_instance_id=row["host_instance_id"],
            certificate_fingerprint_sha256=row[
                "certificate_fingerprint_sha256"
            ],
            certificate_serial=row["certificate_serial"],
            status=row["status"],
        )
        self._validate(host)
        return host

    @classmethod
    def _validate(cls, host: TrustedRuntimeHost) -> None:
        _canonical_uuid(host.host_id, "host_id")
        _canonical_uuid(host.host_instance_id, "host_instance_id")
        if not re.fullmatch(r"[0-9a-f]{64}", host.certificate_fingerprint_sha256):
            raise ValueError("trusted Host certificate fingerprint is invalid")
        if not re.fullmatch(r"[1-9][0-9]{0,79}", host.certificate_serial):
            raise ValueError("trusted Host certificate serial is invalid")
        if host.status not in cls._STATUSES:
            raise ValueError("trusted Host status is invalid")


@dataclass(frozen=True)
class RuntimePeerIdentity:
    host_id: str
    host_instance_id: str
    fingerprint_sha256: str
    certificate_serial: str
    not_after: dt.datetime


@dataclass(frozen=True)
class RuntimeGatewayIdentity:
    hostname: str
    fingerprint_sha256: str
    certificate_serial: str
    not_after: dt.datetime


@dataclass(frozen=True)
class ControlHello:
    schema_version: int
    protocol: str
    host_id: str
    host_instance_id: str
    agent_version: str
    agent_digest: str
    challenge: str
    nonce: str
    sent_at: int
    capability: dict[str, object] | None = None
    image_preparation_v1: bool = False


@dataclass(frozen=True)
class RuntimeControlSession:
    session_id: str
    protocol: str
    host_id: str
    host_instance_id: str
    agent_version: str
    agent_digest: str
    certificate_fingerprint_sha256: str
    certificate_serial: str
    authenticated_at: int
    reconnected: bool
    capability: dict[str, object] | None = None
    image_preparation_v1: bool = False


@dataclass(frozen=True)
class LeaseRenewalBinding:
    workspace_id: str
    host_id: str
    lease_id: str
    fencing_epoch: int
    placement_version: int
    expires_at: float


@dataclass(frozen=True)
class _ScheduledLeaseRenewal:
    binding: LeaseRenewalBinding
    next_renewal_at: float


class GatewayLeaseRenewalCoordinator:
    def __init__(
        self,
        *,
        renew_interval_seconds: int,
        clock,
        renew_control_plane,
        send_agent_renewal,
        disconnect_host,
    ) -> None:
        if (
            isinstance(renew_interval_seconds, bool)
            or not isinstance(renew_interval_seconds, int)
            or not 5 <= renew_interval_seconds <= 300
        ):
            raise ValueError("lease renew interval is invalid")
        self._interval = renew_interval_seconds
        self._clock = clock
        self._renew_control_plane = renew_control_plane
        self._send_agent_renewal = send_agent_renewal
        self._disconnect_host = disconnect_host
        self._leases: dict[str, _ScheduledLeaseRenewal] = {}
        self._lock = asyncio.Lock()

    @property
    def registered_leases(self) -> int:
        return len(self._leases)

    def register(self, binding: LeaseRenewalBinding) -> None:
        for field, value in (
            ("workspace_id", binding.workspace_id),
            ("host_id", binding.host_id),
            ("lease_id", binding.lease_id),
        ):
            _canonical_uuid(value, field)
        if binding.fencing_epoch < 1 or binding.placement_version < 1:
            raise ValueError("lease renewal binding is invalid")
        now = float(self._clock())
        if binding.expires_at <= now + self._interval:
            raise ValueError("lease expires before the next renewal")
        current = self._leases.get(binding.workspace_id)
        if current is not None and current.binding != binding:
            raise ValueError("Workspace already has another renewal binding")
        self._leases[binding.workspace_id] = _ScheduledLeaseRenewal(
            binding=binding,
            next_renewal_at=now + self._interval,
        )

    async def tick(self) -> None:
        async with self._lock:
            now = float(self._clock())
            due = [
                item
                for item in self._leases.values()
                if item.next_renewal_at <= now
            ]
            disconnected_hosts: set[str] = set()
            for scheduled in due:
                binding = scheduled.binding
                try:
                    expires_at = float(await self._renew_control_plane(binding))
                    if expires_at <= max(now, binding.expires_at):
                        raise ValueError("renewed lease expiry did not advance")
                    renewed = replace(binding, expires_at=expires_at)
                    await self._send_agent_renewal(renewed, expires_at)
                except Exception:
                    self._leases.pop(binding.workspace_id, None)
                    if binding.host_id not in disconnected_hosts:
                        disconnected_hosts.add(binding.host_id)
                        await self._disconnect_host(binding.host_id)
                    continue
                self._leases[binding.workspace_id] = _ScheduledLeaseRenewal(
                    binding=renewed,
                    next_renewal_at=now + self._interval,
                )


class GatewayTunnelControlSender:
    def __init__(
        self, *, multiplexer, host_id: str, host_instance_id: str
    ) -> None:
        self._multiplexer = multiplexer
        self._host_id = host_id
        self._host_instance_id = host_instance_id
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        return None

    async def send_lease_renewal(
        self, binding: LeaseRenewalBinding, expires_at: float
    ) -> None:
        if binding.host_id != self._host_id:
            raise ValueError("lease renewal differs from Host control binding")
        if expires_at <= binding.expires_at or int(expires_at) != expires_at:
            raise ValueError("lease renewal expiry is invalid")
        await self._send(
            {
                "schema_version": 1,
                "type": "lease_renew",
                "host_id": self._host_id,
                "host_instance_id": self._host_instance_id,
                "workspace_id": binding.workspace_id,
                "lease_id": binding.lease_id,
                "fencing_epoch": binding.fencing_epoch,
                "placement_version": binding.placement_version,
                "expires_at": int(expires_at),
            }
        )

    async def send_heartbeat(self, *, sent_at: int) -> None:
        if isinstance(sent_at, bool) or not isinstance(sent_at, int) or sent_at < 1:
            raise ValueError("heartbeat timestamp is invalid")
        await self._send(
            {
                "schema_version": 1,
                "type": "heartbeat",
                "host_id": self._host_id,
                "host_instance_id": self._host_instance_id,
                "sent_at": sent_at,
            }
        )

    async def send_runtime_start(
        self,
        command,
        *,
        secret_values: Mapping[str, bytes] | None = None,
    ) -> None:
        if command.lease.host_id != self._host_id:
            raise ValueError("runtime start differs from Host control binding")
        secret_bundle = self._encode_secret_bundle(command, secret_values or {})
        await self._send(
            {
                "schema_version": 1,
                "type": "runtime_start",
                "host_id": self._host_id,
                "host_instance_id": self._host_instance_id,
                "secret_bundle": secret_bundle,
                "command": {
                    "request_id": command.request_id,
                    "idempotency_key": command.idempotency_key,
                    "lease": command.lease.to_dict(),
                    "spec": command.spec.to_dict(),
                    "spec_sha256": command.spec_sha256,
                    **({"require_cached_image": True} if command.require_cached_image else {}),
                },
            }
        )

    @staticmethod
    def _encode_secret_bundle(command, values: Mapping[str, bytes]) -> list[dict[str, str]]:
        refs = tuple(item.secret_ref for item in command.spec.secret_files)
        if not isinstance(values, Mapping) or set(values) != set(refs):
            raise ValueError("runtime secret values differ from Runtime spec")
        bundle = []
        total = 0
        for ref in refs:
            value = values.get(ref)
            if not isinstance(value, bytes) or not value:
                raise ValueError("runtime secret value is invalid")
            if len(value) > 16 * 1024:
                raise ValueError("runtime secret value exceeds size limit")
            total += len(value)
            if total > 32 * 1024:
                raise ValueError("runtime secret values exceed total size limit")
            bundle.append({
                "secret_ref": ref,
                "content_base64": base64.b64encode(value).decode("ascii"),
            })
        return bundle

    async def send_runtime_stop(self, command) -> None:
        await self._send(
            {
                "schema_version": 1,
                "type": "runtime_stop",
                "host_id": self._host_id,
                "host_instance_id": self._host_instance_id,
                "command": {
                    "request_id": command.request_id,
                    "idempotency_key": command.idempotency_key,
                    "lease_id": command.lease_id,
                    "workspace_id": command.workspace_id,
                    "placement_version": command.placement_version,
                    "fencing_epoch": command.fencing_epoch,
                    "grace_seconds": command.grace_seconds,
                    "reason": command.reason,
                },
            }
        )

    async def send_runtime_stop_notice(self, command) -> None:
        """向 Agent 推送 runtime_stop_notice 控制消息。

        :param command: ``RuntimeStopNoticeCommand`` 实例。
        """
        await self._send(
            {
                "schema_version": 1,
                "type": "runtime_stop_notice",
                "host_id": self._host_id,
                "host_instance_id": self._host_instance_id,
                "command": {
                    "request_id": command.request_id,
                    "idempotency_key": command.idempotency_key,
                    "lease_id": command.lease_id,
                    "workspace_id": command.workspace_id,
                    "placement_version": command.placement_version,
                    "fencing_epoch": command.fencing_epoch,
                    "countdown_seconds": command.countdown_seconds,
                    "reason": command.reason,
                    "cancellable": command.cancellable,
                },
            }
        )

    async def send_image_prepare(self, request) -> None:
        if request.host_id != self._host_id or request.host_instance_id != self._host_instance_id:
            raise ValueError("image preparation differs from Host control binding")
        await self._send(request.command_wire())

    async def send_runtime_ensure_absent(self, command) -> None:
        await self._send(
            {
                "schema_version": 1,
                "type": "runtime_ensure_absent",
                "host_id": self._host_id,
                "host_instance_id": self._host_instance_id,
                "command": command.to_dict(),
            }
        )

    async def send_volume_operation(self, operation: str, command) -> None:
        if operation not in {
            "recovery.create",
            "migrate",
            "recovery.restore",
            "recovery.delete",
            "delete",
        }:
            raise ValueError("Runtime volume operation is unsupported")
        await self._send(
            {
                "schema_version": 1,
                "type": "volume_operation",
                "operation": operation,
                "host_id": self._host_id,
                "host_instance_id": self._host_instance_id,
                "command": command.to_dict(),
            }
        )

    async def close(self) -> None:
        return None

    async def _send(self, payload: dict[str, object]) -> None:
        async with self._lock:
            data = json.dumps(
                payload,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            await self._multiplexer.send_control(data)


_CONTROL_HELLO_FIELDS = frozenset(
    {
        "schema_version",
        "protocol",
        "host_id",
        "host_instance_id",
        "agent_version",
        "agent_digest",
        "challenge",
        "nonce",
        "sent_at",
    }
)
_TOKEN = re.compile(r"^[A-Za-z0-9_-]{24,128}$")
_VERSION = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.-]+)?$")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")


def _canonical_uuid(value: object, field: str) -> str:
    if not isinstance(value, str):
        raise ControlHandshakeError(f"{field} must be a UUID")
    try:
        parsed = uuid.UUID(value)
    except (ValueError, AttributeError) as error:
        raise ControlHandshakeError(f"{field} must be a UUID") from error
    if str(parsed) != value:
        raise ControlHandshakeError(f"{field} must use canonical UUID form")
    return value


def parse_control_hello(value: object) -> ControlHello:
    if not isinstance(value, Mapping):
        raise ControlHandshakeError("control_hello must be an object")
    payload = dict(value)
    unknown = sorted(set(payload) - (_CONTROL_HELLO_FIELDS | {"capability", "image_preparation_v1"}))
    if unknown:
        raise ControlHandshakeError(f"control_hello unknown field: {unknown[0]}")
    missing = sorted(_CONTROL_HELLO_FIELDS - set(payload))
    if missing:
        raise ControlHandshakeError(f"control_hello missing field: {missing[0]}")
    if payload["schema_version"] != 1:
        raise ControlHandshakeError("schema_version is unsupported")
    if payload["protocol"] != "workspace-runtime-control.v1":
        raise ControlHandshakeError("protocol is unsupported")
    if not isinstance(payload["agent_version"], str) or not _VERSION.fullmatch(
        payload["agent_version"]
    ):
        raise ControlHandshakeError("agent_version is invalid")
    if not isinstance(payload["agent_digest"], str) or not _DIGEST.fullmatch(
        payload["agent_digest"]
    ):
        raise ControlHandshakeError("agent_digest is invalid")
    for field in ("challenge", "nonce"):
        if not isinstance(payload[field], str) or not _TOKEN.fullmatch(payload[field]):
            raise ControlHandshakeError(f"{field} is invalid")
    sent_at = payload["sent_at"]
    if isinstance(sent_at, bool) or not isinstance(sent_at, int) or sent_at < 1:
        raise ControlHandshakeError("sent_at is invalid")
    image_preparation_v1 = payload.get("image_preparation_v1", False)
    if not isinstance(image_preparation_v1, bool):
        raise ControlHandshakeError("image_preparation_v1 must be bool")
    capability = None
    if "capability" in payload:
        try:
            parsed = parse_runtime_host_capability(payload["capability"])
        except (TypeError, ValueError) as error:
            raise ControlHandshakeError("control capability report is invalid") from error
        if (parsed.storage_backend is None or parsed.host_id != payload["host_id"] or parsed.host_instance_id != payload["host_instance_id"]
                or parsed.agent_version != payload["agent_version"] or parsed.agent_digest != payload["agent_digest"]
                or parsed.challenge != payload["challenge"] or parsed.reported_at != sent_at):
            raise ControlHandshakeError("control capability report binding differs")
        capability = parsed.to_dict()
    return ControlHello(
        schema_version=1,
        protocol="workspace-runtime-control.v1",
        host_id=_canonical_uuid(payload["host_id"], "host_id"),
        host_instance_id=_canonical_uuid(
            payload["host_instance_id"], "host_instance_id"
        ),
        agent_version=payload["agent_version"],
        agent_digest=payload["agent_digest"],
        challenge=payload["challenge"],
        nonce=payload["nonce"],
        sent_at=sent_at,
        capability=capability,
        image_preparation_v1=image_preparation_v1,
    )


class ControlHandshakeStore:
    SCHEMA_VERSION = 1

    def __init__(self, database: str | Path, *, clock) -> None:
        self._database = Path(database)
        self._database.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        connection = sqlite3.connect(self._database, timeout=5, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=5000")
        return connection

    def _initialize(self) -> None:
        connection = self._connect()
        try:
            metadata = connection.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='control_schema_metadata'"
            ).fetchone()
            if metadata is not None:
                row = connection.execute(
                    "SELECT schema_version FROM control_schema_metadata WHERE schema_name='workspace_runtime_control'"
                ).fetchone()
                if row is None:
                    raise ControlHandshakeError("control schema metadata is missing")
                if row[0] > self.SCHEMA_VERSION:
                    raise ControlHandshakeError("control schema is newer than this Gateway")
                if row[0] < self.SCHEMA_VERSION:
                    raise ControlHandshakeError("control schema migration is required")
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS control_schema_metadata (
                    schema_name TEXT PRIMARY KEY,
                    schema_version INTEGER NOT NULL
                );
                INSERT INTO control_schema_metadata(schema_name, schema_version)
                VALUES ('workspace_runtime_control', 1)
                ON CONFLICT(schema_name) DO NOTHING;
                CREATE TABLE IF NOT EXISTS control_challenges (
                    challenge_sha256 TEXT PRIMARY KEY,
                    host_id TEXT NOT NULL,
                    host_instance_id TEXT NOT NULL,
                    expires_at INTEGER NOT NULL,
                    consumed_at INTEGER
                );
                CREATE TABLE IF NOT EXISTS control_nonces (
                    nonce_sha256 TEXT PRIMARY KEY,
                    expires_at INTEGER NOT NULL
                );
                CREATE TABLE IF NOT EXISTS control_sessions (
                    session_id TEXT PRIMARY KEY,
                    host_id TEXT NOT NULL,
                    host_instance_id TEXT NOT NULL,
                    protocol TEXT NOT NULL,
                    certificate_fingerprint_sha256 TEXT NOT NULL,
                    authenticated_at INTEGER NOT NULL
                );
                """
            )
        finally:
            connection.close()

    def issue_challenge(
        self,
        *,
        host_id: str,
        host_instance_id: str,
        ttl_seconds: int,
        token: str | None = None,
    ) -> str:
        host = _canonical_uuid(host_id, "host_id")
        instance = _canonical_uuid(host_instance_id, "host_instance_id")
        if isinstance(ttl_seconds, bool) or not isinstance(ttl_seconds, int) or not 1 <= ttl_seconds <= 600:
            raise ControlHandshakeError("challenge TTL is invalid")
        challenge = token if token is not None else secrets.token_urlsafe(32)
        if not isinstance(challenge, str) or not _TOKEN.fullmatch(challenge):
            raise ControlHandshakeError("challenge is invalid")
        now = int(self._clock())
        connection = self._connect()
        try:
            connection.execute(
                """
                INSERT INTO control_challenges(
                    challenge_sha256, host_id, host_instance_id, expires_at, consumed_at
                ) VALUES (?, ?, ?, ?, NULL)
                """,
                (self._hash(challenge), host, instance, now + ttl_seconds),
            )
        except sqlite3.IntegrityError as error:
            raise ControlHandshakeError("challenge token was already issued") from error
        finally:
            connection.close()
        return challenge

    def authenticate(
        self, hello: ControlHello, identity: RuntimePeerIdentity
    ) -> RuntimeControlSession:
        now = int(self._clock())
        if abs(hello.sent_at - now) > 30:
            raise ControlHandshakeError("control hello timestamp is outside the allowed window")
        if (
            hello.host_id != identity.host_id
            or hello.host_instance_id != identity.host_instance_id
        ):
            raise ControlHandshakeError("control hello certificate identity differs")
        challenge_hash = self._hash(hello.challenge)
        nonce_hash = self._hash(hello.nonce)
        session_id = str(uuid.uuid4())
        connection = self._connect()
        try:
            connection.execute("BEGIN IMMEDIATE")
            connection.execute("DELETE FROM control_nonces WHERE expires_at <= ?", (now,))
            row = connection.execute(
                "SELECT * FROM control_challenges WHERE challenge_sha256 = ?",
                (challenge_hash,),
            ).fetchone()
            if row is None:
                raise ControlHandshakeError("control challenge is unknown")
            if row["consumed_at"] is not None:
                raise ControlHandshakeError("control challenge replay was rejected")
            if row["expires_at"] <= now:
                raise ControlHandshakeError("control challenge expired")
            if row["host_id"] != hello.host_id or row["host_instance_id"] != hello.host_instance_id:
                raise ControlHandshakeError("control challenge identity differs")
            try:
                connection.execute(
                    "INSERT INTO control_nonces(nonce_sha256, expires_at) VALUES (?, ?)",
                    (nonce_hash, now + 300),
                )
            except sqlite3.IntegrityError as error:
                raise ControlHandshakeError("control nonce replay was rejected") from error
            connection.execute(
                "UPDATE control_challenges SET consumed_at = ? WHERE challenge_sha256 = ?",
                (now, challenge_hash),
            )
            reconnected = (
                connection.execute(
                    """
                    SELECT 1 FROM control_sessions
                    WHERE host_id = ? AND host_instance_id = ?
                    LIMIT 1
                    """,
                    (hello.host_id, hello.host_instance_id),
                ).fetchone()
                is not None
            )
            connection.execute(
                """
                INSERT INTO control_sessions(
                    session_id, host_id, host_instance_id, protocol,
                    certificate_fingerprint_sha256, authenticated_at
                ) VALUES (?, ?, ?, ?, ?, ?)
                """,
                (
                    session_id,
                    hello.host_id,
                    hello.host_instance_id,
                    hello.protocol,
                    identity.fingerprint_sha256,
                    now,
                ),
            )
            connection.commit()
        except Exception:
            if connection.in_transaction:
                connection.rollback()
            raise
        finally:
            connection.close()
        return RuntimeControlSession(
            session_id=session_id,
            protocol=hello.protocol,
            host_id=hello.host_id,
            host_instance_id=hello.host_instance_id,
            agent_version=hello.agent_version,
            agent_digest=hello.agent_digest,
            certificate_fingerprint_sha256=identity.fingerprint_sha256,
            certificate_serial=identity.certificate_serial,
            authenticated_at=now,
            reconnected=reconnected,
            capability=hello.capability,
            image_preparation_v1=hello.image_preparation_v1,
        )

    @staticmethod
    def _hash(token: str) -> str:
        return hashlib.sha256(token.encode("ascii")).hexdigest()


class RuntimePeerCertificateVerifier:
    def __init__(
        self,
        *,
        ca_certificates_pem: tuple[bytes, ...],
        revoked_fingerprints: frozenset[str] = frozenset(),
        revoked_serials: frozenset[str] = frozenset(),
        clock=lambda: dt.datetime.now(dt.UTC),
    ) -> None:
        if not ca_certificates_pem:
            raise CertificateIdentityError("at least one Runtime CA is required")
        try:
            self._authorities = tuple(
                x509.load_pem_x509_certificate(item) for item in ca_certificates_pem
            )
        except (TypeError, ValueError) as error:
            raise CertificateIdentityError("Runtime CA certificate is invalid") from error
        for authority in self._authorities:
            try:
                constraints = authority.extensions.get_extension_for_class(
                    x509.BasicConstraints
                ).value
            except x509.ExtensionNotFound as error:
                raise CertificateIdentityError("Runtime CA lacks basic constraints") from error
            if not constraints.ca:
                raise CertificateIdentityError("Runtime trust anchor is not a CA")
        self._revoked_fingerprints = frozenset(
            value.lower() for value in revoked_fingerprints
        )
        self._revoked_serials = frozenset(str(value) for value in revoked_serials)
        self._clock = clock

    def verify_agent(
        self, certificate_pem: bytes, trusted: TrustedRuntimeHost
    ) -> RuntimePeerIdentity:
        if trusted.status not in {"ready", "draining"}:
            raise CertificateIdentityError("Runtime Host status rejects connections")
        try:
            certificate = x509.load_pem_x509_certificate(certificate_pem)
        except (TypeError, ValueError) as error:
            raise CertificateIdentityError("Runtime Agent certificate is invalid") from error
        self._verify_leaf(certificate, required_eku=ExtendedKeyUsageOID.CLIENT_AUTH)
        fingerprint = certificate.fingerprint(hashes.SHA256()).hex()
        serial = str(certificate.serial_number)
        if fingerprint in self._revoked_fingerprints or serial in self._revoked_serials:
            raise CertificateIdentityError("Runtime Agent certificate is revoked")
        if fingerprint != trusted.certificate_fingerprint_sha256.lower():
            raise CertificateIdentityError("Runtime Agent certificate fingerprint differs")
        if serial != trusted.certificate_serial:
            raise CertificateIdentityError("Runtime Agent certificate serial differs")

        expected_uri = (
            "spiffe://tenon/runtime/host/"
            f"{trusted.host_id}/instance/{trusted.host_instance_id}"
        )
        try:
            san = certificate.extensions.get_extension_for_class(
                x509.SubjectAlternativeName
            ).value
            runtime_uris = [
                item.value
                for item in san
                if isinstance(item, x509.UniformResourceIdentifier)
                and item.value.startswith(
                    "spiffe://tenon/runtime/host/"
                )
            ]
        except x509.ExtensionNotFound as error:
            raise CertificateIdentityError("Runtime Agent certificate lacks SAN") from error
        if runtime_uris != [expected_uri]:
            raise CertificateIdentityError("Runtime Agent SAN identity differs")
        return RuntimePeerIdentity(
            host_id=trusted.host_id,
            host_instance_id=trusted.host_instance_id,
            fingerprint_sha256=fingerprint,
            certificate_serial=serial,
            not_after=self._not_after(certificate),
        )

    def verify_gateway(
        self,
        certificate_pem: bytes,
        *,
        expected_hostname: str,
        expected_fingerprint_sha256: str | None = None,
    ) -> RuntimeGatewayIdentity:
        if (
            not isinstance(expected_hostname, str)
            or not expected_hostname
            or expected_hostname != expected_hostname.lower()
            or any(character.isspace() for character in expected_hostname)
        ):
            raise CertificateIdentityError("Runtime Gateway hostname is invalid")
        try:
            certificate = x509.load_pem_x509_certificate(certificate_pem)
        except (TypeError, ValueError) as error:
            raise CertificateIdentityError("Runtime Gateway certificate is invalid") from error
        self._verify_leaf(certificate, required_eku=ExtendedKeyUsageOID.SERVER_AUTH)
        fingerprint = certificate.fingerprint(hashes.SHA256()).hex()
        serial = str(certificate.serial_number)
        if fingerprint in self._revoked_fingerprints or serial in self._revoked_serials:
            raise CertificateIdentityError("Runtime Gateway certificate is revoked")
        if (
            expected_fingerprint_sha256 is not None
            and fingerprint != expected_fingerprint_sha256.lower()
        ):
            raise CertificateIdentityError("Runtime Gateway certificate fingerprint differs")
        try:
            san = certificate.extensions.get_extension_for_class(
                x509.SubjectAlternativeName
            ).value
            dns_names = san.get_values_for_type(x509.DNSName)
        except x509.ExtensionNotFound as error:
            raise CertificateIdentityError("Runtime Gateway certificate lacks DNS SAN") from error
        if expected_hostname not in dns_names:
            raise CertificateIdentityError("Runtime Gateway DNS SAN differs")
        return RuntimeGatewayIdentity(
            hostname=expected_hostname,
            fingerprint_sha256=fingerprint,
            certificate_serial=serial,
            not_after=self._not_after(certificate),
        )

    def _verify_leaf(self, certificate: x509.Certificate, *, required_eku) -> None:
        now = self._clock()
        if now.tzinfo is None:
            raise CertificateIdentityError("certificate verification clock must be aware")
        if not self._not_before(certificate) <= now <= self._not_after(certificate):
            raise CertificateIdentityError("Runtime Agent certificate is expired or not active")
        try:
            constraints = certificate.extensions.get_extension_for_class(
                x509.BasicConstraints
            ).value
            usages = certificate.extensions.get_extension_for_class(
                x509.ExtendedKeyUsage
            ).value
        except x509.ExtensionNotFound as error:
            raise CertificateIdentityError("Runtime Agent certificate lacks required extensions") from error
        if constraints.ca:
            raise CertificateIdentityError("Runtime Agent leaf cannot be a CA")
        if not is_allowed_runtime_pki_public_key(certificate.public_key()):
            raise CertificateIdentityError("Runtime Agent certificate key type is invalid")
        if required_eku not in usages:
            raise CertificateIdentityError("Runtime Agent certificate EKU is invalid")
        matching_authorities = [
            authority
            for authority in self._authorities
            if certificate.issuer == authority.subject
            and self._not_before(authority) <= now <= self._not_after(authority)
        ]
        if not any(self._signature_valid(certificate, authority) for authority in matching_authorities):
            raise CertificateIdentityError("Runtime Agent certificate CA signature is invalid")

    @staticmethod
    def _signature_valid(certificate: x509.Certificate, authority: x509.Certificate) -> bool:
        try:
            verify_x509_certificate_signature(authority.public_key(), certificate)
        except Exception:
            return False
        return True

    @staticmethod
    def _not_before(certificate: x509.Certificate) -> dt.datetime:
        return certificate.not_valid_before_utc

    @staticmethod
    def _not_after(certificate: x509.Certificate) -> dt.datetime:
        return certificate.not_valid_after_utc


def create_gateway_server_ssl_context(
    *,
    ca_file: str | Path,
    certificate_file: str | Path,
    private_key_file: str | Path,
) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.verify_mode = ssl.CERT_REQUIRED
    context.load_verify_locations(cafile=str(ca_file))
    context.load_cert_chain(
        certfile=str(certificate_file),
        keyfile=str(private_key_file),
    )
    return context


def create_agent_client_ssl_context(
    *,
    ca_file: str | Path,
    certificate_file: str | Path,
    private_key_file: str | Path,
) -> ssl.SSLContext:
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.minimum_version = ssl.TLSVersion.TLSv1_3
    context.verify_mode = ssl.CERT_REQUIRED
    context.check_hostname = True
    context.load_verify_locations(cafile=str(ca_file))
    context.load_cert_chain(
        certfile=str(certificate_file),
        keyfile=str(private_key_file),
    )
    return context
