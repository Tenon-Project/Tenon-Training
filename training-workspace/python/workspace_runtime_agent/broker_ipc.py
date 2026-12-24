"""Broker-only admission IPC for a single workspace lease epoch.

This module deliberately has no runtime integration point.  A caller must
explicitly prepare and later clean up each socket binding.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import socket
import stat
import struct
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass
from pathlib import Path


logger = logging.getLogger(__name__)


_MAXIMUM_MESSAGE_BYTES = 16 * 1024
_MAXIMUM_REPLAY_NONCES = 2_048
_MAXIMUM_DEADLINE_MILLISECONDS = 30_000
_REQUEST_FIELDS = frozenset(
    {
        "workspace_id",
        "lease_id",
        "fencing_epoch",
        "nonce",
        "deadline",
        "type",
        "payload",
    }
)
_PAYLOAD_FIELDS = frozenset(
    {"capability", "protocol", "model_id", "request_sha256", "stream"}
)
_SETTLEMENT_FIELDS = frozenset({"run_id", "usage", "outcome"})
_SETTLEMENT_OUTCOMES = frozenset({
    "completed", "timeout", "client_disconnect", "upstream_error", "response_limit", "usage_invalid",
})
_USAGE_FIELDS = frozenset({"input_tokens", "output_tokens", "total_tokens"})
_IDENTIFIER = re.compile(r"[a-z][a-z0-9_.:-]{0,63}")
_MODEL_ID = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/-]{0,255}")
_SHA256 = re.compile(r"[0-9a-f]{64}")
_BINDING_DIRECTORY_NAME = re.compile(r"b-[0-9a-f]{32}")


class BrokerIpcError(RuntimeError):
    """Stable local configuration or lifecycle error."""


class BrokerIpcUnavailable(BrokerIpcError):
    """The requested broker binding is not active."""


class _RequestRejected(BrokerIpcError):
    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class BrokerIpcBinding:
    workspace_id: str
    lease_id: str
    fencing_epoch: int
    workspace_uid: int
    workspace_gid: int
    broker_uid: int
    broker_gid: int
    host_directory: Path
    host_socket: Path


@dataclass(frozen=True)
class BrokerIpcMount:
    """The broker-owned socket mount made available to the inference broker."""

    host_directory: Path
    host_socket: Path
    container_directory: str = "/run/tenon/broker"
    container_socket: str = "/run/tenon/broker/admit.sock"


@dataclass
class _BrokerServer:
    binding: BrokerIpcBinding
    server: asyncio.AbstractServer
    connections: set[asyncio.StreamWriter]
    replay_nonces: dict[str, int]


AdmissionHandler = Callable[
    [BrokerIpcBinding, Mapping[str, object], str, int], Awaitable[object]
]
PeerUidResolver = Callable[[asyncio.StreamWriter], int]
OwnerApplier = Callable[[Path, int, int], None]


def _default_peer_uid(writer: asyncio.StreamWriter) -> int:
    """Read Unix peer credentials on Linux and macOS without third-party code."""
    raw_socket = writer.get_extra_info("socket")
    if raw_socket is None:
        raise BrokerIpcError("peer credentials unavailable")
    peercred = getattr(socket, "SO_PEERCRED", None)
    if peercred is not None:
        credentials = raw_socket.getsockopt(
            socket.SOL_SOCKET, peercred, struct.calcsize("3i")
        )
        _pid, uid, _gid = struct.unpack("3i", credentials)
        return int(uid)
    getpeereid = getattr(raw_socket, "getpeereid", None)
    if callable(getpeereid):
        uid, _gid = getpeereid()
        return int(uid)
    raise BrokerIpcError("peer credentials unsupported")


def _canonical_uuid(value: object) -> str:
    if not isinstance(value, str):
        raise _RequestRejected("request_invalid")
    try:
        result = str(uuid.UUID(value))
    except (AttributeError, TypeError, ValueError) as error:
        raise _RequestRejected("request_invalid") from error
    if result != value:
        raise _RequestRejected("request_invalid")
    return result


def _positive_epoch(value: object, *, error_code: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 1:
        raise _RequestRejected(error_code)
    return value


def _identity_value(value: object, *, name: str) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise BrokerIpcError(f"{name} is invalid")
    return value


def _binding_directory(
    root: Path, workspace_id: str, lease_id: str, fencing_epoch: int
) -> Path:
    """Keep AF_UNIX paths short without weakening the binding identity."""
    material = f"{workspace_id}\x00{lease_id}\x00{fencing_epoch}".encode("ascii")
    token = hashlib.sha256(material).hexdigest()[:32]
    return root / f"b-{token}"


class AgentBrokerIpcManager:
    """Own one broker-only AF_UNIX socket per workspace/lease/epoch binding.

    The workspace identity is only used to ensure the broker identity is
    distinct.  Connections must authenticate as the broker UID; a workspace
    process can therefore neither connect nor read the socket path.
    """

    def __init__(
        self,
        *,
        root: Path,
        handler: AdmissionHandler,
        settlement_handler: AdmissionHandler | None = None,
        clock_milliseconds: Callable[[], int],
        peer_uid_resolver: PeerUidResolver = _default_peer_uid,
        apply_owner: OwnerApplier = os.chown,
    ) -> None:
        if (
            not isinstance(root, Path)
            or not root.is_absolute()
            or str(root) in {"/", "/etc", "/run", "/var", "/srv"}
            or any(part in {".", ".."} for part in root.parts)
        ):
            raise BrokerIpcError("broker IPC root is unsafe")
        if not callable(handler) or not callable(clock_milliseconds):
            raise BrokerIpcError("broker IPC callbacks are invalid")
        if not callable(peer_uid_resolver) or not callable(apply_owner):
            raise BrokerIpcError("broker IPC platform callbacks are invalid")
        self._root = root
        self._handler = handler
        if settlement_handler is not None and not callable(settlement_handler):
            raise BrokerIpcError("broker settlement callback is invalid")
        self._settlement_handler = settlement_handler
        self._clock = clock_milliseconds
        self._peer_uid = peer_uid_resolver
        self._apply_owner = apply_owner
        self._bindings: dict[tuple[str, str, int], _BrokerServer] = {}
        self._lock = asyncio.Lock()

    async def prepare(
        self,
        *,
        workspace_id: str,
        lease_id: str,
        fencing_epoch: int,
        workspace_uid: int,
        workspace_gid: int,
        broker_uid: int,
        broker_gid: int,
    ) -> BrokerIpcMount:
        """Create an exclusive, broker-owned socket for a canonical binding."""
        workspace = _canonical_uuid(workspace_id)
        lease = _canonical_uuid(lease_id)
        epoch = _positive_epoch(fencing_epoch, error_code="binding_invalid")
        workspace_uid = _identity_value(workspace_uid, name="workspace uid")
        workspace_gid = _identity_value(workspace_gid, name="workspace gid")
        broker_uid = _identity_value(broker_uid, name="broker uid")
        broker_gid = _identity_value(broker_gid, name="broker gid")
        if broker_uid == workspace_uid or broker_gid == workspace_gid:
            raise BrokerIpcError("broker identity must differ from workspace identity")
        directory = _binding_directory(self._root, workspace, lease, epoch)
        binding = BrokerIpcBinding(
            workspace_id=workspace,
            lease_id=lease,
            fencing_epoch=epoch,
            workspace_uid=workspace_uid,
            workspace_gid=workspace_gid,
            broker_uid=broker_uid,
            broker_gid=broker_gid,
            host_directory=directory,
            host_socket=directory / "admit.sock",
        )
        if len(os.fsencode(binding.host_socket)) > 100:
            raise BrokerIpcError("broker IPC socket path exceeds safe limit")
        key = (workspace, lease, epoch)
        async with self._lock:
            current = self._bindings.get(key)
            if current is not None:
                if current.binding == binding:
                    return self._mount(binding)
                raise BrokerIpcError("broker IPC binding identity conflicts")
            self._reject_existing_directory(binding)
            self._create_binding_directory(binding)
            try:
                server = await asyncio.start_unix_server(
                    lambda reader, writer: self._schedule_client(key, reader, writer),
                    path=binding.host_socket,
                    limit=_MAXIMUM_MESSAGE_BYTES + 1,
                )
                os.chmod(binding.host_socket, 0o600)
                self._apply_owner(binding.host_socket, broker_uid, broker_gid)
            except BaseException:
                self._remove_binding_directory(binding)
                raise
            self._bindings[key] = _BrokerServer(
                binding=binding,
                server=server,
                connections=set(),
                replay_nonces={},
            )
            return self._mount(binding)

    async def cleanup(
        self,
        *,
        workspace_id: str,
        lease_id: str,
        fencing_epoch: int,
    ) -> None:
        workspace = _canonical_uuid(workspace_id)
        lease = _canonical_uuid(lease_id)
        epoch = _positive_epoch(fencing_epoch, error_code="binding_invalid")
        key = (workspace, lease, epoch)
        async with self._lock:
            runtime = self._bindings.pop(key, None)
            if runtime is None:
                return
        runtime.server.close()
        await runtime.server.wait_closed()
        writers = tuple(runtime.connections)
        runtime.connections.clear()
        for writer in writers:
            writer.close()
        await asyncio.gather(
            *(writer.wait_closed() for writer in writers), return_exceptions=True
        )
        self._remove_binding_directory(runtime.binding)

    async def close(self) -> None:
        for workspace, lease, epoch in tuple(self._bindings):
            await self.cleanup(
                workspace_id=workspace, lease_id=lease, fencing_epoch=epoch
            )

    async def cleanup_workspace_through(
        self,
        workspace_id: str,
        maximum_fencing_epoch: int,
    ) -> int:
        """移除一个工作区的旧 broker socket，绝不触及较新的围栏代次。"""
        workspace = _canonical_uuid(workspace_id)
        maximum = _positive_epoch(
            maximum_fencing_epoch, error_code="binding_invalid"
        )
        keys = tuple(
            key for key in self._bindings
            if key[0] == workspace and key[2] <= maximum
        )
        for _workspace, lease, epoch in keys:
            await self.cleanup(
                workspace_id=workspace, lease_id=lease, fencing_epoch=epoch
            )
        return len(keys)

    async def reconcile_orphans(self) -> int:
        """Remove broker sockets left behind by an Agent crash.

        Startup has already fenced every broker-backed runtime before this
        method runs.  The exact hashed directory form and the normal cleanup
        shape are still required within the broker namespace; unrelated root
        entries are left untouched.
        """
        async with self._lock:
            try:
                root_metadata = self._root.lstat()
            except FileNotFoundError:
                return 0
            if not stat.S_ISDIR(root_metadata.st_mode) or self._root.is_symlink():
                raise BrokerIpcError("broker IPC root is unsafe")
            active_directories = {
                server.binding.host_directory for server in self._bindings.values()
            }
            entries = tuple(self._root.iterdir())
            stale_directories = tuple(
                path
                for path in entries
                if path not in active_directories
                and _BINDING_DIRECTORY_NAME.fullmatch(path.name) is not None
            )
            skipped = sum(
                _BINDING_DIRECTORY_NAME.fullmatch(path.name) is None
                for path in entries
            )
            if skipped:
                logger.debug("Skipped %d entries outside broker IPC namespace", skipped)
            for directory in stale_directories:
                self._remove_stale_binding_directory(directory)
            return len(stale_directories)

    async def binding(
        self, *, workspace_id: str, lease_id: str, fencing_epoch: int
    ) -> BrokerIpcBinding:
        key = (
            _canonical_uuid(workspace_id),
            _canonical_uuid(lease_id),
            _positive_epoch(fencing_epoch, error_code="binding_invalid"),
        )
        async with self._lock:
            current = self._bindings.get(key)
            if current is None:
                raise BrokerIpcUnavailable("broker IPC binding unavailable")
            return current.binding

    def _schedule_client(
        self,
        key: tuple[str, str, int],
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        runtime = self._bindings.get(key)
        if runtime is None:
            writer.close()
            return
        runtime.connections.add(writer)
        task = asyncio.create_task(self._handle_client(runtime, reader, writer))
        task.add_done_callback(self._consume_exception)

    @staticmethod
    def _consume_exception(task: asyncio.Task[object]) -> None:
        if task.cancelled():
            return
        try:
            task.exception()
        except (asyncio.CancelledError, Exception):
            pass

    async def _handle_client(
        self,
        runtime: _BrokerServer,
        reader: asyncio.StreamReader,
        writer: asyncio.StreamWriter,
    ) -> None:
        request: Mapping[str, object] | None = None
        try:
            try:
                if self._peer_uid(writer) != runtime.binding.broker_uid:
                    return
            except Exception:
                return
            raw = await self._read_one(reader)
            request = self._parse_request(runtime, raw)
            remaining_milliseconds = request["deadline"] - self._now()
            if remaining_milliseconds <= 0:
                raise _RequestRejected("deadline_exceeded")
            timeout = remaining_milliseconds / 1000
            try:
                handler = (
                    self._handler
                    if request["type"] == "admit"
                    else self._settlement_handler
                )
                if handler is None:
                    raise _RequestRejected("request_type_invalid")
                data = await asyncio.wait_for(
                    handler(
                        runtime.binding,
                        request["payload"],
                        request["nonce"],
                        request["deadline"],
                    ),
                    timeout=timeout,
                )
            except asyncio.TimeoutError:
                raise _RequestRejected("deadline_exceeded") from None
            except Exception:
                raise _RequestRejected("handler_failed") from None
            await self._write_response(writer, self._response(runtime.binding, request, data=data))
        except _RequestRejected as error:
            try:
                await self._write_response(
                    writer, self._response(runtime.binding, request, error_code=error.code)
                )
            except (ConnectionError, BrokerIpcError):
                pass
        except (asyncio.IncompleteReadError, ConnectionError, OSError, BrokerIpcError):
            # Deliberately do not reflect parsing/platform details to the peer.
            if request is not None:
                try:
                    await self._write_response(
                        writer,
                        self._response(runtime.binding, request, error_code="request_invalid"),
                    )
                except (ConnectionError, BrokerIpcError):
                    pass
        finally:
            runtime.connections.discard(writer)
            writer.close()
            try:
                await writer.wait_closed()
            except (ConnectionError, OSError):
                pass

    async def _read_one(self, reader: asyncio.StreamReader) -> bytes:
        try:
            raw = await asyncio.wait_for(reader.readline(), timeout=31)
        except (asyncio.LimitOverrunError, ValueError) as error:
            raise _RequestRejected("request_too_large") from error
        if not raw:
            raise _RequestRejected("request_invalid")
        if len(raw) > _MAXIMUM_MESSAGE_BYTES:
            raise _RequestRejected("request_too_large")
        if not raw.endswith(b"\n"):
            raise _RequestRejected("request_invalid")
        return raw[:-1]

    def _parse_request(self, runtime: _BrokerServer, raw: bytes) -> dict[str, object]:
        try:
            value = json.loads(raw)
        except (UnicodeDecodeError, json.JSONDecodeError) as error:
            raise _RequestRejected("request_invalid") from error
        if not isinstance(value, Mapping) or set(value) != _REQUEST_FIELDS:
            raise _RequestRejected("request_invalid")
        request = dict(value)
        workspace = _canonical_uuid(request["workspace_id"])
        lease = _canonical_uuid(request["lease_id"])
        epoch = _positive_epoch(request["fencing_epoch"], error_code="request_invalid")
        if (
            workspace != runtime.binding.workspace_id
            or lease != runtime.binding.lease_id
            or epoch != runtime.binding.fencing_epoch
        ):
            raise _RequestRejected("binding_mismatch")
        nonce = _canonical_uuid(request["nonce"])
        deadline = request["deadline"]
        now = self._now()
        if (
            isinstance(deadline, bool)
            or not isinstance(deadline, int)
            or deadline <= now
            or deadline > now + _MAXIMUM_DEADLINE_MILLISECONDS
        ):
            raise _RequestRejected("deadline_invalid")
        if request["type"] not in {"admit", "settle"}:
            raise _RequestRejected("request_type_invalid")
        payload = (
            self._validate_payload(request["payload"])
            if request["type"] == "admit"
            else self._validate_settlement(request["payload"])
        )
        self._prune_nonces(runtime, now)
        if nonce in runtime.replay_nonces:
            raise _RequestRejected("nonce_replayed")
        if len(runtime.replay_nonces) >= _MAXIMUM_REPLAY_NONCES:
            raise _RequestRejected("nonce_capacity_exceeded")
        runtime.replay_nonces[nonce] = deadline
        request.update(
            workspace_id=workspace,
            lease_id=lease,
            fencing_epoch=epoch,
            nonce=nonce,
            deadline=deadline,
            payload=payload,
        )
        return request

    @staticmethod
    def _validate_payload(value: object) -> dict[str, object]:
        if not isinstance(value, Mapping) or set(value) != _PAYLOAD_FIELDS:
            raise _RequestRejected("payload_invalid")
        payload = dict(value)
        if (
            not isinstance(payload["capability"], str)
            or not 43 <= len(payload["capability"]) <= 256
            or not payload["capability"].isascii()
            or any(character.isspace() for character in payload["capability"])
            or not isinstance(payload["protocol"], str)
            or _IDENTIFIER.fullmatch(payload["protocol"]) is None
            or not isinstance(payload["model_id"], str)
            or _MODEL_ID.fullmatch(payload["model_id"]) is None
            or not isinstance(payload["request_sha256"], str)
            or _SHA256.fullmatch(payload["request_sha256"]) is None
            or not isinstance(payload["stream"], bool)
        ):
            raise _RequestRejected("payload_invalid")
        return payload

    @staticmethod
    def _validate_settlement(value: object) -> dict[str, object]:
        if not isinstance(value, Mapping) or set(value) != _SETTLEMENT_FIELDS:
            raise _RequestRejected("payload_invalid")
        payload = dict(value)
        if (
            not isinstance(payload["run_id"], str)
            or _canonical_uuid(payload["run_id"]) != payload["run_id"]
            or not isinstance(payload["outcome"], str)
            or payload["outcome"] not in _SETTLEMENT_OUTCOMES
            or not isinstance(payload["usage"], Mapping)
            or set(payload["usage"]) != _USAGE_FIELDS
            or any(type(item) is not int or item < 0 for item in payload["usage"].values())
            or payload["usage"]["total_tokens"] != (
                payload["usage"]["input_tokens"] + payload["usage"]["output_tokens"]
            )
        ):
            raise _RequestRejected("payload_invalid")
        return {**payload, "usage": dict(payload["usage"])}

    @staticmethod
    def _response(
        binding: BrokerIpcBinding,
        request: Mapping[str, object] | None,
        *,
        data: object | None = None,
        error_code: str | None = None,
    ) -> dict[str, object]:
        result: dict[str, object] = {
            "workspace_id": binding.workspace_id,
            "lease_id": binding.lease_id,
            "fencing_epoch": binding.fencing_epoch,
            "nonce": request.get("nonce") if request is not None else None,
            "ok": error_code is None,
        }
        if error_code is None:
            result["data"] = data
        else:
            result["error_code"] = error_code
        return result

    @staticmethod
    async def _write_response(writer: asyncio.StreamWriter, value: object) -> None:
        try:
            encoded = json.dumps(
                value, ensure_ascii=False, sort_keys=True, separators=(",", ":")
            ).encode("utf-8")
        except (TypeError, ValueError) as error:
            raise BrokerIpcError("response is not JSON") from error
        if len(encoded) + 1 > _MAXIMUM_MESSAGE_BYTES:
            raise BrokerIpcError("response exceeds hard limit")
        writer.write(encoded + b"\n")
        await writer.drain()

    def _create_binding_directory(self, binding: BrokerIpcBinding) -> None:
        # The root and the binding directory are broker-owned, preventing a
        # workspace UID from replacing the socket or its parent after prepare.
        for path in (self._root, binding.host_directory):
            try:
                path.mkdir(mode=0o710)
            except FileExistsError:
                metadata = path.lstat()
                if not stat.S_ISDIR(metadata.st_mode) or path.is_symlink():
                    raise BrokerIpcError("broker IPC directory is unsafe")
            os.chmod(path, 0o710)
            self._apply_owner(path, binding.broker_uid, binding.broker_gid)

    @staticmethod
    def _reject_existing_directory(binding: BrokerIpcBinding) -> None:
        try:
            binding.host_directory.lstat()
        except FileNotFoundError:
            return
        raise BrokerIpcError("broker IPC binding directory already exists")

    def _remove_binding_directory(self, binding: BrokerIpcBinding) -> None:
        self._remove_stale_binding_directory(binding.host_directory)

    @staticmethod
    def _remove_stale_binding_directory(directory: Path) -> None:
        try:
            metadata = directory.lstat()
        except FileNotFoundError:
            return
        if not stat.S_ISDIR(metadata.st_mode) or directory.is_symlink():
            raise BrokerIpcError("broker IPC binding directory is unsafe")
        entries = tuple(directory.iterdir())
        # asyncio's UnixServer close unlinks its filesystem socket on the
        # supported hosts, so an empty directory is the expected cleanup case.
        if not entries:
            directory.rmdir()
            return
        allowed = {"admit.sock", "settlement-retry.jsonl"}
        if any(entry.name not in allowed for entry in entries) or "admit.sock" not in {entry.name for entry in entries}:
            raise BrokerIpcError("broker IPC binding directory is unsafe")
        socket_path = directory / "admit.sock"
        socket_metadata = socket_path.lstat()
        if not stat.S_ISSOCK(socket_metadata.st_mode) or socket_path.is_symlink():
            raise BrokerIpcError("broker IPC socket is unsafe")
        retry_path = directory / "settlement-retry.jsonl"
        if "settlement-retry.jsonl" in {entry.name for entry in entries}:
            retry_metadata = retry_path.lstat()
            if not stat.S_ISREG(retry_metadata.st_mode):
                raise BrokerIpcError("broker settlement retry file is unsafe")
            if retry_metadata.st_size:
                raise BrokerIpcError("broker settlement retry queue is not empty")
            retry_path.unlink()
        socket_path.unlink()
        directory.rmdir()

    @staticmethod
    def _mount(binding: BrokerIpcBinding) -> BrokerIpcMount:
        return BrokerIpcMount(
            host_directory=binding.host_directory,
            host_socket=binding.host_socket,
        )

    @staticmethod
    def _prune_nonces(runtime: _BrokerServer, now: int) -> None:
        runtime.replay_nonces = {
            nonce: deadline
            for nonce, deadline in runtime.replay_nonces.items()
            if deadline > now
        }

    def _now(self) -> int:
        value = self._clock()
        if isinstance(value, bool) or not isinstance(value, int) or value < 1:
            raise BrokerIpcError("broker IPC clock is invalid")
        return value


__all__ = [
    "AgentBrokerIpcManager",
    "BrokerIpcBinding",
    "BrokerIpcError",
    "BrokerIpcMount",
    "BrokerIpcUnavailable",
]
