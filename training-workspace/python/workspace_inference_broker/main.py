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
    """把 Agent 准入、上游转发与用量结算粘合为 Inference Broker 的运行实例。"""

    def __init__(self, client: AgentBrokerControlClient, forwarder: ProviderForwarder, workspace_id: str, retry_file: Path | None = None) -> None:
        """保存客户端与转发器，并按 run_id 缓存本次进程的准入与凭据。

        Args:
            client: Agent admission socket 客户端。
            forwarder: 上游推理服务转发器。
            workspace_id: 当前绑定的工作区 ID。
            retry_file: 结算重试持久化文件路径，缺省 /tmp/settlement-retry.jsonl。
        """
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
        """向 Agent 申请准入并在本进程内暂存短期凭据。

        Args:
            workspace: 调用方声明的工作区 ID，必须与绑定一致。
            capability: Agent 下发的 capability 令牌。
            protocol: 推理协议族。
            model: 目标模型标识。
            digest: 请求体 SHA-256 摘要。
            stream: 是否流式请求。

        Returns:
            Agent 返回的 run_id。

        Raises:
            RuntimeError: 工作区绑定不符、准入响应缺少凭据或过期时间。
        """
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
        """按 run_id 取回已暂存的准入记录。

        Args:
            run_id: 运行 ID。

        Returns:
            对应的 BrokerAdmission。

        Raises:
            RuntimeError: run_id 未知或已被清理。
        """
        try:
            return self._admissions[run_id][0]
        except KeyError as error:
            raise RuntimeError("Broker admission is unavailable") from error

    async def _secret(self, reference: str) -> str:
        """按 transient: 引用取回本进程暂存的短期凭据明文。

        Args:
            reference: 形如 transient:<run_id> 的凭据引用。

        Returns:
            凭据明文。

        Raises:
            RuntimeError: 引用对应的 run_id 未知或已被清理。
        """
        run_id = reference.removeprefix("transient:")
        try:
            return self._admissions[run_id][1]
        except KeyError as error:
            raise RuntimeError("Broker credential is unavailable") from error

    async def _settle_record(self, record: dict[str, object]) -> None:
        """重放一条已持久化的结算记录。

        Args:
            record: 含 run_id、usage、outcome 的记录字典。

        Raises:
            AgentBrokerControlError: 结算请求非法或控制通道不可用。
        """
        await self._client.settle(
            run_id=str(record["run_id"]),
            usage=dict(record["usage"]),
            outcome=str(record["outcome"]),
        )

    async def _persist_retry(self, *, run_id: str, usage: dict[str, int], outcome: str) -> None:
        """把结算记录追加写入重试文件并 fsync 落盘。

        Args:
            run_id: 运行 ID。
            usage: 归一化后的 token 用量。
            outcome: 结算结果枚举。

        Raises:
            RuntimeError: 记录超过 16 KiB，或写入不完整。
        """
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
        """后台常驻循环：周期性重放重试文件中的结算记录并原子收敛文件内容。"""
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
        """上报用量结算；控制面不可用时落盘重试并释放本进程暂存的凭据。

        Args:
            run_id: 运行 ID。
            usage: 上游返回的原始用量映射。
            outcome: 结算结果枚举。
        """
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
            # 持久化记录已接管重试职责。控制面不可用时不要无限期保留本次准入；
            # 重放依赖 Agent 认证过的运行时绑定，而不是留一份可复用的工作区 capability。
            self._admissions.pop(run_id, None)
            return
        self._admissions.pop(run_id, None)


async def run() -> None:
    """从环境变量装配 Broker sidecar，启动结算重试循环并常驻提供 HTTP 服务。"""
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
