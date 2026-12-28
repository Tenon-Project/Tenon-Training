"""Gateway 控制面的信任与握手层：受信宿主存储、挑战应答认证、租约续期与 mTLS 上下文。

控制面消息用「4 字节长度前缀 + JSON」的定长帧传输，挑战与 nonce 都以 SHA-256 摘要
落库防重放；证书校验要求 TLS 1.3、双向证书、显式 EKU 与 SPIFFE 形式的 SAN 身份。
"""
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
    """证书身份校验失败。"""

    pass


class ControlHandshakeError(ValueError):
    """控制面握手报文或流程不合规。"""

    pass


# 控制面帧的长度前缀格式与单条消息硬上限。
_CONTROL_WIRE_HEADER = struct.Struct("!I")
_CONTROL_WIRE_MAX_BYTES = 64 * 1024


async def read_control_wire_message(reader: asyncio.StreamReader) -> dict[str, object]:
    """按长度前缀读取一条控制面消息并解析为对象。

    Args:
        reader: 连接读取流。

    Returns:
        解析出的消息对象。

    Raises:
        ControlHandshakeError: 长度非法、不是合法 JSON 或顶层不是对象。
    """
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
    """按长度前缀写出一条控制面消息。

    Args:
        writer: 连接写入流。
        payload: 待发送的消息对象。

    Raises:
        ControlHandshakeError: 编码后超过单条消息硬上限。
    """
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
    """一条受信运行时宿主记录，以证书指纹与序列号为主键。"""

    # 宿主标识与宿主实例标识。
    host_id: str
    host_instance_id: str
    # 证书 SHA-256 指纹与序列号。
    certificate_fingerprint_sha256: str
    certificate_serial: str
    # 宿主状态：verifying、ready、draining 或 offline。
    status: str


class RuntimeTrustedHostStore:
    """受信运行时宿主的 SQLite 存储，支持信任、播种、吊销与解析。"""

    # 允许的状态取值。
    _STATUSES = frozenset({"verifying", "ready", "draining", "offline"})

    def __init__(self, database: str | Path) -> None:
        """记录库路径并建表建索引。

        Args:
            database: SQLite 库文件路径。
        """
        self._database = str(database)
        self._initialize()

    def _connect(self):
        """建立带忙等超时的短连接。

        Returns:
            新建立的 SQLite 连接，行以 Row 形式访问，调用方负责关闭。
        """
        connection = sqlite3.connect(self._database, timeout=5)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=5000")
        return connection

    def _initialize(self) -> None:
        """幂等地创建受信宿主表与身份索引。"""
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
        """信任或更新一条宿主记录，并清除既有吊销标记。

        Args:
            host: 待信任的宿主记录。
            now: 更新时间戳，Unix 秒。

        Raises:
            ValueError: 宿主字段不合规或时间戳不是正整数。
        """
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
        """在单事务内播种静态受信宿主：仅插入缺失项，身份冲突即拒绝。

        Args:
            hosts: 待播种的宿主记录元组。
            now: 播种时间戳，Unix 秒。

        Raises:
            ValueError: 时间戳不合规、任一宿主字段不合规，或已存在记录的身份不同。
        """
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
        """吊销指定宿主实例的证书信任，仅对当前未吊销的记录生效。

        Args:
            host_id: 宿主 ID。
            host_instance_id: 宿主实例 ID。
            certificate_fingerprint_sha256: 证书 SHA-256 指纹。
            certificate_serial: 证书序列号。
            now: 吊销时间戳，Unix 秒。

        Returns:
            实际吊销了一条记录时返回 True。

        Raises:
            ValueError: 宿主字段不合规。
        """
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
        """按证书指纹与序列号解析出未吊销的受信宿主。

        Args:
            certificate_fingerprint_sha256: 证书 SHA-256 指纹，内部按小写匹配。
            certificate_serial: 证书序列号。

        Returns:
            解析出的受信宿主记录。

        Raises:
            ValueError: 证书不受信（不存在或已吊销）。
        """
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
        """校验宿主标识、证书指纹与序列号的词形及状态取值。

        Args:
            host: 待校验的宿主记录。

        Raises:
            ValueError: 任一字段词形非法或状态不在词表内。
        """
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
    """由客户端证书推导出的运行时对端身份。"""

    # 宿主与宿主实例标识。
    host_id: str
    host_instance_id: str
    # 证书指纹、序列号与到期时间。
    fingerprint_sha256: str
    certificate_serial: str
    not_after: dt.datetime


@dataclass(frozen=True)
class RuntimeGatewayIdentity:
    """由服务端证书推导出的 Gateway 身份。"""

    # 校验通过的主机名。
    hostname: str
    # 证书指纹、序列号与到期时间。
    fingerprint_sha256: str
    certificate_serial: str
    not_after: dt.datetime


@dataclass(frozen=True)
class ControlHello:
    """Agent 发来的控制面握手报文。"""

    # 协议版本与协议名。
    schema_version: int
    protocol: str
    # 宿主与宿主实例标识。
    host_id: str
    host_instance_id: str
    # Agent 版本与制品摘要。
    agent_version: str
    agent_digest: str
    # 应答用的挑战与防重放 nonce。
    challenge: str
    nonce: str
    # 发送时间戳与可选的能力上报。
    sent_at: int
    capability: dict[str, object] | None = None
    # 是否声明支持镜像准备 v1。
    image_preparation_v1: bool = False


@dataclass(frozen=True)
class RuntimeControlSession:
    """一次成功认证形成的控制面会话。"""

    # 会话标识与协议名。
    session_id: str
    protocol: str
    # 宿主与宿主实例标识。
    host_id: str
    host_instance_id: str
    # Agent 版本与制品摘要。
    agent_version: str
    agent_digest: str
    # 证书指纹、序列号与认证时间。
    certificate_fingerprint_sha256: str
    certificate_serial: str
    authenticated_at: int
    # 是否为重连（此前已有同身份会话）。
    reconnected: bool
    # 能力上报与镜像准备支持标记。
    capability: dict[str, object] | None = None
    image_preparation_v1: bool = False


@dataclass(frozen=True)
class LeaseRenewalBinding:
    """一条待续期的租约绑定及其到期时间。"""

    # 工作区与宿主标识。
    workspace_id: str
    host_id: str
    # 租约标识与绑定版本。
    lease_id: str
    fencing_epoch: int
    placement_version: int
    # 租约到期时间（浮点 Unix 秒）。
    expires_at: float


@dataclass(frozen=True)
class _ScheduledLeaseRenewal:
    """租约绑定与其下次续期时刻。"""

    # 绑定的租约信息。
    binding: LeaseRenewalBinding
    # 下次续期的浮点 Unix 秒。
    next_renewal_at: float


class GatewayLeaseRenewalCoordinator:
    """按固定间隔驱动租约续期，失败即摘除绑定并断开对应宿主。"""

    def __init__(
        self,
        *,
        renew_interval_seconds: int,
        clock,
        renew_control_plane,
        send_agent_renewal,
        disconnect_host,
    ) -> None:
        """校验续期间隔并初始化租约表与互斥锁。

        Args:
            renew_interval_seconds: 续期间隔，取值 5 到 300 秒。
            clock: 返回当前时间的时钟函数。
            renew_control_plane: 向控制面续期的异步回调，返回新的到期时间。
            send_agent_renewal: 把续期结果下发给 Agent 的异步回调。
            disconnect_host: 续期失败时断开宿主的异步回调。

        Raises:
            ValueError: 续期间隔不是合规整数或越界。
        """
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
        """当前登记的待续期租约数。"""
        return len(self._leases)

    def register(self, binding: LeaseRenewalBinding) -> None:
        """登记一条租约续期绑定，要求到期时间晚于下次续期时刻。

        同一工作区重复登记必须传入完全相同的绑定。

        Args:
            binding: 待登记的租约绑定。

        Raises:
            ValueError: 标识不是规范 UUID、版本小于 1、租约在下次续期前到期，
                或该工作区已有不同的绑定。
        """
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
        """推进一轮续期：到期的租约逐个续期，失败即摘除并断开宿主。

        每个宿主在一轮内最多触发一次断开，避免重复断连。
        """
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
    """把控制面下行指令编码为隧道控制帧发往指定宿主实例。"""

    def __init__(
        self, *, multiplexer, host_id: str, host_instance_id: str
    ) -> None:
        """记录隧道多路复用器与目标宿主身份，并初始化写锁。

        Args:
            multiplexer: 隧道多路复用器，提供 send_control。
            host_id: 目标宿主 ID。
            host_instance_id: 目标宿主实例 ID。
        """
        self._multiplexer = multiplexer
        self._host_id = host_id
        self._host_instance_id = host_instance_id
        self._lock = asyncio.Lock()

    async def start(self) -> None:
        """启动钩子，发送器无需额外准备。"""
        return None

    async def send_lease_renewal(
        self, binding: LeaseRenewalBinding, expires_at: float
    ) -> None:
        """向 Agent 下发租约续期，要求到期时间严格前进且为整秒。

        Args:
            binding: 待续期的租约绑定。
            expires_at: 新的到期时间，须为整数的浮点 Unix 秒。

        Raises:
            ValueError: 绑定与本发送器的宿主不符，或到期时间未前进、不是整秒。
        """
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
        """向 Agent 下发一次心跳。

        Args:
            sent_at: 发送时间戳，Unix 秒，须为正整数。

        Raises:
            ValueError: 时间戳不是正整数。
        """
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
        """向 Agent 下发运行时启动指令，附带按需编码的密钥包。

        Args:
            command: 启动指令，其租约的宿主必须与本发送器一致。
            secret_values: 密钥引用到明文字节的映射，须与 spec 声明的引用集合一致。

        Raises:
            ValueError: 宿主不符，或密钥集合与 spec 不一致、取值非法或超限。
        """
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
        """把密钥明文编码为 base64 密钥包，并限制单项与总量。

        Args:
            command: 启动指令，提供 spec 声明的密钥引用列表。
            values: 密钥引用到明文字节的映射。

        Returns:
            含 secret_ref 与 content_base64 的密钥包列表。

        Raises:
            ValueError: 引用集合不一致、取值为空或非字节、单项超过 16 KiB，
                或总量超过 32 KiB。
        """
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
        """向 Agent 下发运行时停止指令，含宽限秒数与原因。

        Args:
            command: 停止指令对象。
        """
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
        """向 Agent 推送 runtime_stop_notice 控制消息，含倒计时与可否取消。

        Args:
            command: RuntimeStopNoticeCommand 实例。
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
        """向 Agent 下发镜像准备指令。

        Args:
            request: 镜像准备请求，须指向本发送器的宿主实例，并提供控制帧载荷。

        Raises:
            ValueError: 请求的宿主或宿主实例与本发送器不一致。
        """
        if request.host_id != self._host_id or request.host_instance_id != self._host_instance_id:
            raise ValueError("image preparation differs from Host control binding")
        await self._send(request.command_wire())

    async def send_runtime_ensure_absent(self, command) -> None:
        """向 Agent 下发「确保运行时不存在」的对账指令。

        Args:
            command: 对账指令对象，提供 to_dict 载荷。
        """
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
        """向 Agent 下发卷操作指令，操作名须在白名单内。

        Args:
            operation: 操作名，取值限于恢复点创建、迁移、恢复、删除恢复点与删除卷。
            command: 卷操作指令对象，提供 to_dict 载荷。

        Raises:
            ValueError: 操作名不受支持。
        """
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
        """关闭钩子，发送器无需额外清理。"""
        return None

    async def _send(self, payload: dict[str, object]) -> None:
        """在写锁内把载荷序列化为紧凑 JSON 并作为控制帧发出。

        Args:
            payload: 待发送的控制帧载荷。
        """
        async with self._lock:
            data = json.dumps(
                payload,
                sort_keys=True,
                separators=(",", ":"),
            ).encode("utf-8")
            await self._multiplexer.send_control(data)


# control_hello 的必填字段集合，另允许 capability 与 image_preparation_v1 两个可选字段。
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
# 令牌、语义化版本与制品摘要的词形约束。
_TOKEN = re.compile(r"^[A-Za-z0-9_-]{24,128}$")
_VERSION = re.compile(r"^[0-9]+\.[0-9]+\.[0-9]+(?:[-+][A-Za-z0-9.-]+)?$")
_DIGEST = re.compile(r"^sha256:[0-9a-f]{64}$")


def _canonical_uuid(value: object, field: str) -> str:
    """校验取值是规范写法的 UUID 字符串。

    Args:
        value: 待校验取值。
        field: 用于错误消息的字段名。

    Returns:
        原样返回的 UUID 字符串。

    Raises:
        ControlHandshakeError: 取值不是字符串、无法解析或书写不规范。
    """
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
    """严格解析并校验 control_hello 报文，含能力上报的绑定一致性核对。

    Args:
        value: 待解析的报文字典。

    Returns:
        校验通过的握手报文对象。

    Raises:
        ControlHandshakeError: 报文不是对象、字段越界或短缺、版本或协议不支持、
            版本或摘要词形非法、令牌或时间戳不合规，或能力上报与报文身份不一致。
    """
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
    """控制面握手的持久化存储：挑战、nonce 与会话的签发、核销与防重放。"""

    SCHEMA_VERSION = 1

    def __init__(self, database: str | Path, *, clock) -> None:
        """准备库目录、时钟并初始化表结构与版本检查。

        Args:
            database: SQLite 库文件路径。
            clock: 返回当前时间的时钟函数。

        Raises:
            ControlHandshakeError: 已有库的结构版本比本实现更新，或需要迁移。
        """
        self._database = Path(database)
        self._database.parent.mkdir(parents=True, exist_ok=True)
        self._clock = clock
        self._initialize()

    def _connect(self) -> sqlite3.Connection:
        """建立自动提交、带忙等超时的短连接。

        Returns:
            新建立的 SQLite 连接，行以 Row 形式访问，调用方负责关闭。
        """
        connection = sqlite3.connect(self._database, timeout=5, isolation_level=None)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA busy_timeout=5000")
        return connection

    def _initialize(self) -> None:
        """校验既有结构版本，切 WAL 并幂等创建挑战、nonce 与会话表。

        Raises:
            ControlHandshakeError: 结构元数据缺失、版本更新，或需要迁移。
        """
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
        """为指定宿主实例签发一次性挑战令牌，仅存其 SHA-256 摘要。

        Args:
            host_id: 宿主 ID。
            host_instance_id: 宿主实例 ID。
            ttl_seconds: 挑战有效期，取值 1 到 600 秒。
            token: 显式指定的令牌，缺省随机生成。

        Returns:
            明文挑战令牌，需下发给 Agent。

        Raises:
            ControlHandshakeError: 标识不是规范 UUID、TTL 越界、令牌词形非法，
                或该令牌已被签发过。
        """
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
        """在单事务内核销挑战与 nonce 并建立控制面会话。

        校验时间窗、证书身份与挑战身份一致性，拒绝挑战重放与 nonce 重放，
        并按是否已有同身份会话判定本次是否为重连。

        Args:
            hello: 已解析的握手报文。
            identity: 由客户端证书推导出的对端身份。

        Returns:
            新建的运行时控制会话。

        Raises:
            ControlHandshakeError: 时间戳超出窗口、证书身份或挑战身份不一致、
                挑战未知或已消费、挑战过期，或 nonce 重放。
        """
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
        """对 ASCII 令牌取 SHA-256 十六进制摘要，避免明文落库。

        Args:
            token: 待摘要的令牌。

        Returns:
            64 字符的小写十六进制摘要。
        """
        return hashlib.sha256(token.encode("ascii")).hexdigest()


class RuntimePeerCertificateVerifier:
    """运行时对端证书校验器：校验信任锚、有效期、EKU、SAN 身份与吊销名单。"""

    def __init__(
        self,
        *,
        ca_certificates_pem: tuple[bytes, ...],
        revoked_fingerprints: frozenset[str] = frozenset(),
        revoked_serials: frozenset[str] = frozenset(),
        clock=lambda: dt.datetime.now(dt.UTC),
    ) -> None:
        """加载并校验运行时 CA 信任锚，记录吊销名单与时钟。

        Args:
            ca_certificates_pem: CA 证书 PEM 元组，至少一个且必须带 CA 基本约束。
            revoked_fingerprints: 已吊销的证书指纹集合，内部按小写归一。
            revoked_serials: 已吊销的证书序列号集合。
            clock: 返回带时区当前时间的时钟函数。

        Raises:
            CertificateIdentityError: 未提供 CA、CA 无法解析、缺基本约束或不是 CA。
        """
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
        """校验 Agent 客户端证书，要求指纹、序列号与 SPIFFE SAN 身份完全匹配。

        Args:
            certificate_pem: Agent 客户端证书 PEM。
            trusted: 从受信宿主存储解析出的宿主记录。

        Returns:
            校验通过的对端身份。

        Raises:
            CertificateIdentityError: 宿主状态不允许连接、证书无法解析、缺 CLIENT_AUTH
                EKU、已被吊销、指纹或序列号不匹配、缺 SAN、SAN 身份不符，
                或有效期、密钥类型与 CA 签名校验失败。
        """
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
        """校验 Gateway 服务端证书，要求主机名在 DNS SAN 中且未被吊销。

        Args:
            certificate_pem: Gateway 服务端证书 PEM。
            expected_hostname: 期望的小写主机名，不得含空白。
            expected_fingerprint_sha256: 可选的期望指纹；提供时必须精确匹配。

        Returns:
            校验通过的 Gateway 身份。

        Raises:
            CertificateIdentityError: 主机名不合规、证书无法解析、缺 SERVER_AUTH EKU、
                已被吊销、指纹不匹配、缺 DNS SAN、主机名不在 SAN 中，或有效期、
                密钥类型与 CA 签名校验失败。
        """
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
        """校验叶证书的有效期、基本约束、密钥类型、EKU 与 CA 签名链。

        Args:
            certificate: 待校验的叶证书。
            required_eku: 必须存在的扩展密钥用途。

        Raises:
            CertificateIdentityError: 时钟无时区、证书不在有效期内、缺必需扩展、
                叶证书竟是 CA、密钥类型不受允许、EKU 不符或 CA 签名校验失败。
        """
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
        """判断叶证书的签名能否由给定 CA 公钥验证通过。

        Args:
            certificate: 待校验的叶证书。
            authority: 候选 CA 证书。

        Returns:
            签名有效时返回 True，任何异常都视为无效。
        """
        try:
            verify_x509_certificate_signature(authority.public_key(), certificate)
        except Exception:
            return False
        return True

    @staticmethod
    def _not_before(certificate: x509.Certificate) -> dt.datetime:
        """取证书的生效起始时间（UTC）。

        Args:
            certificate: 待读取的证书。

        Returns:
            生效起始时间。
        """
        return certificate.not_valid_before_utc

    @staticmethod
    def _not_after(certificate: x509.Certificate) -> dt.datetime:
        """取证书的生效截止时间（UTC）。

        Args:
            certificate: 待读取的证书。

        Returns:
            生效截止时间。
        """
        return certificate.not_valid_after_utc


def create_gateway_server_ssl_context(
    *,
    ca_file: str | Path,
    certificate_file: str | Path,
    private_key_file: str | Path,
) -> ssl.SSLContext:
    """构造控制面服务端的 TLS 1.3 双向认证上下文。

    Args:
        ca_file: 校验客户端证书的 CA 文件。
        certificate_file: 服务端证书文件。
        private_key_file: 服务端私钥文件。

    Returns:
        已加载 CA、证书链并要求客户端证书的 SSL 上下文。
    """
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
    """构造 Agent 侧的 TLS 1.3 客户端上下文，启用主机名校验与双向证书。

    Args:
        ca_file: 校验服务端证书的 CA 文件。
        certificate_file: 客户端证书文件。
        private_key_file: 客户端私钥文件。

    Returns:
        已加载 CA、证书链并启用主机名校验的 SSL 上下文。
    """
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
