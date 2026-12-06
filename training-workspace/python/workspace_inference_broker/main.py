"""Workspace Broker sidecar 入口；不依赖 Django 或 Panel HTTP。"""
from __future__ import annotations

import asyncio
import json
import os
from datetime import datetime
from pathlib import Path

from .agent_ipc_client import AgentBrokerControlClient
from .broker import BrokerAdmission, InferenceBroker
from .forwarder import ProviderForwarder
from .http import InferenceBrokerHttpService
from .proxy import connector


class _Runtime:
    def __init__(self, client: AgentBrokerControlClient, forwarder: ProviderForwarder, workspace_id: str, retry_file: Path | None = None) -> None:
        self._client = client
        self._forwarder = forwarder
        self._workspace_id = workspace_id
        self._admissions: dict[str, tuple[BrokerAdmission, str]] = {}
        self._retry_file = retry_file or Path("/tmp/settlement-retry.jsonl")
        self._retry_lock = asyncio.Lock()
        self._broker = InferenceBroker(
            resolve_admission=self._admission,
            resolve_secret=self._secret,
            forward=self._forwarder.forward,
            forward_stream=self._forwarder.forward_stream,
            settle=self._settle,
        )

    async def issue(self, workspace: str, capability: str, protocol: str, model: str, digest: str, stream: bool) -> str:
        if workspace != self._workspace_id:
            raise RuntimeError("Broker workspace binding differs")
        value = await self._client.admit(capability=capability, protocol=protocol, model_id=model, request_sha256=digest, stream=stream)
        run_id = str(value.pop("run_id", ""))
        credential = value.pop("credential", None)
        expires_at = value.pop("expires_at", None)
        if not isinstance(credential, str) or not credential or not isinstance(expires_at, str):
            raise RuntimeError("Broker admission is invalid")
        admission = BrokerAdmission(run_id=run_id, credential_ref=f"transient:{run_id}", expires_at=datetime.fromisoformat(expires_at), **value)
        self._admissions[run_id] = (admission, credential)
        return run_id

    async def _admission(self, run_id: str) -> BrokerAdmission:
        try:
            return self._admissions[run_id][0]
        except KeyError as error:
            raise RuntimeError("Broker admission is unavailable") from error

    async def _secret(self, reference: str) -> str:
        run_id = reference.removeprefix("transient:")
        try:
            return self._admissions[run_id][1]
        except KeyError as error:
            raise RuntimeError("Broker credential is unavailable") from error

    async def _settle_record(self, record: dict[str, object]) -> None:
        await self._client.settle(
            run_id=str(record["run_id"]),
            usage=dict(record["usage"]),
            outcome=str(record["outcome"]),
        )

    async def _persist_retry(self, *, run_id: str, usage: dict[str, int], outcome: str) -> None:
        record = {"run_id": run_id, "usage": usage, "outcome": outcome}
        encoded = (json.dumps(record, separators=(",", ":"), sort_keys=True) + "\n").encode("utf-8")
        if len(encoded) > 16 * 1024:
            raise RuntimeError("broker settlement retry record is too large")
        async with self._retry_lock:
            self._retry_file.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            descriptor = os.open(self._retry_file, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            try:
                view = memoryview(encoded)
                while view:
                    written = os.write(descriptor, view)
                    if written <= 0:
                        raise RuntimeError("broker settlement retry write was incomplete")
                    view = view[written:]
                os.fsync(descriptor)
            finally:
                os.close(descriptor)

    async def _replay_retries(self) -> None:
        while True:
            await asyncio.sleep(2)
            async with self._retry_lock:
                try:
                    lines = self._retry_file.read_bytes().splitlines()
                except FileNotFoundError:
                    continue
                remaining: list[bytes] = []
                for line in lines:
                    try:
                        record = json.loads(line)
                        if not isinstance(record, dict):
                            raise ValueError
                        await self._settle_record(record)
                    except Exception:
                        remaining.append(line)
                if remaining:
                    temporary = self._retry_file.with_name(f".{self._retry_file.name}.tmp")
                    descriptor = os.open(
                        temporary,
                        os.O_WRONLY | os.O_CREAT | os.O_TRUNC,
                        0o600,
                    )
                    try:
                        encoded = b"\n".join(remaining) + b"\n"
                        view = memoryview(encoded)
                        while view:
                            written = os.write(descriptor, view)
                            if written <= 0:
                                raise RuntimeError("broker settlement retry rewrite was incomplete")
                            view = view[written:]
                        os.fsync(descriptor)
                    finally:
                        os.close(descriptor)
                    os.chmod(temporary, 0o600)
                    os.replace(temporary, self._retry_file)
                else:
                    self._retry_file.unlink(missing_ok=True)

    async def _settle(self, run_id: str, usage, outcome: str) -> None:
        entry = self._admissions.get(run_id)
        if entry is None:
            return
        admission, _credential = entry
        normalized_usage = {
            "input_tokens": int(usage.get("input_tokens", 0)),
            "output_tokens": int(usage.get("output_tokens", 0)),
            "total_tokens": int(usage.get("total_tokens", 0)),
        }
        try:
            await self._client.settle(run_id=admission.run_id, usage=normalized_usage, outcome=outcome)
        except Exception:
            await self._persist_retry(run_id=admission.run_id, usage=normalized_usage, outcome=outcome)
            # The durable record now owns the retry.  Do not retain the
            # admission indefinitely while the control plane is unavailable;
            # replay relies on the Agent-authenticated runtime binding rather
            # than persisting a reusable workspace capability.
            self._admissions.pop(run_id, None)
            return
        self._admissions.pop(run_id, None)


async def run() -> None:
    client = AgentBrokerControlClient(socket_path=Path(os.environ["SM_BROKER_AGENT_SOCKET"]), workspace_id=os.environ["SM_WORKSPACE_ID"], lease_id=os.environ["SM_WORKSPACE_LEASE_ID"], fencing_epoch=int(os.environ["SM_WORKSPACE_FENCING_EPOCH"]))
    runtime = _Runtime(client, ProviderForwarder(connect=connector(host=os.environ["SM_BROKER_EGRESS_HOST"])), os.environ["SM_WORKSPACE_ID"], Path(os.environ.get("SM_BROKER_SETTLEMENT_RETRY_FILE", "/run/tenon/broker/settlement-retry.jsonl")))
    service = InferenceBrokerHttpService(broker=runtime._broker, admit=runtime.issue, maximum_body_bytes=int(os.environ.get("SM_BROKER_MAX_REQUEST_BYTES", "4194304")))
    retry_task = asyncio.create_task(runtime._replay_retries())
    server = await service.start("0.0.0.0", int(os.environ.get("SM_BROKER_LISTEN_PORT", "8181")))
    async with server:
        try:
            await server.serve_forever()
        finally:
            retry_task.cancel()
            await asyncio.gather(retry_task, return_exceptions=True)


if __name__ == "__main__":
    asyncio.run(run())
