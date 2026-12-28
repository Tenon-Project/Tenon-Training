"""扩展回执经反向隧道上行的测试：路由绑定校验、载荷拒绝与端到端投递。"""
from __future__ import annotations

import asyncio
from dataclasses import replace
from datetime import datetime, timedelta, timezone
import hashlib
import hmac
import json
import time
from uuid import uuid4

from aiohttp import web
import pytest
from cryptography import x509
from cryptography.x509.oid import ExtendedKeyUsageOID

from .test_control_tunnel import (
    HOST_ID, HOST_INSTANCE_ID, LEASE_ID, WORKSPACE_ID,
    certificate_chain, fingerprint, pem, private_key_pem, write_tls_file,
)
from workspace_runtime_agent.control import LeaseLostPolicy, RuntimeLeaseWatchdog
from workspace_runtime_agent.ipc import RuntimeIpcError, RuntimeIpcUnavailable
from workspace_runtime_agent.tunnel import (
    AgentControlMessageRouter, AgentRuntimeBinding, AgentRuntimeBindingRegistry,
    AgentRuntimeEventBinding, AgentTunnelEndpoint,
)
from workspace_runtime_gateway.control import (
    RuntimePeerCertificateVerifier, TrustedRuntimeHost,
    create_agent_client_ssl_context, create_gateway_server_ssl_context,
)
from workspace_runtime_gateway.panel_events import PanelRuntimeEventClient
from workspace_runtime_gateway.tunnel import RuntimeRouteBinding
from workspace_runtime_gateway.upstreams import GatewayHostTunnelConnection

INSTALLATION_ID = "10000000-0000-4000-8000-000000000123"


def receipt():
    """构造一份合法且已应用的扩展回执载荷。"""
    return {"name": "extension_receipt", "input": {"receipt": {
        "schema_version": 1, "state": "applied", "manifest_revision": 4,
        "applied_at": "2026-12-23T15:00:00+00:00",
        "extensions": [{"extension_id": "vendor.safe", "version": "1.2.3",
                        "sha256": "a" * 64, "installation_id": INSTALLATION_ID}],
    }}}


def endpoint_and_binding():
    """装配一个带租约看门狗与运行中绑定记录的隧道端点。

    Returns:
        ``(端点, 绑定注册表, 绑定记录, 事件绑定)`` 四元组。
    """
    async def ignore(_):
        return None
    watchdog = RuntimeLeaseWatchdog(
        policy=LeaseLostPolicy(30, 180, 180), clock=lambda: 1000,
        revoke_route=ignore, fence_runtime=ignore,
    )
    watchdog.register(workspace_id=WORKSPACE_ID, lease_id=LEASE_ID, fencing_epoch=7,
                      placement_version=3, storage_mode="node_local", expires_at=1180)
    registry = AgentRuntimeBindingRegistry()
    record = AgentRuntimeBinding(
        workspace_id=WORKSPACE_ID, host_id=HOST_ID, host_instance_id=HOST_INSTANCE_ID,
        lease_id=LEASE_ID, fencing_epoch=7, placement_version=3, container_port=3000, state="running",
    )
    registry.register(record)
    endpoint = AgentTunnelEndpoint(
        bindings=registry, control_router=AgentControlMessageRouter(
            host_id=HOST_ID, host_instance_id=HOST_INSTANCE_ID, watchdog=watchdog,
            bindings=registry, start_runtime=ignore, stop_runtime=ignore,
        ),
        maximum_streams_per_host=8, maximum_streams_per_workspace=4,
        maximum_frame_bytes=16 * 1024, maximum_window_bytes=64 * 1024,
        maximum_pending_bytes_per_stream=32 * 1024,
    )
    binding = AgentRuntimeEventBinding(
        workspace_id=WORKSPACE_ID, host_id=HOST_ID, host_instance_id=HOST_INSTANCE_ID,
        lease_id=LEASE_ID, fencing_epoch=7, placement_version=3,
    )
    return endpoint, registry, record, binding


@pytest.mark.asyncio
async def test_agent_origin_receipt_requires_exact_current_running_route():
    """验证回执只在绑定与当前运行中路由完全一致时被接受，其余情形一律拒绝。"""
    endpoint, registry, record, binding = endpoint_and_binding()
    assert endpoint._event_binding(binding, event_type="action", payload=receipt()) == binding
    for field, value in [
        ("workspace_id", str(uuid4())), ("lease_id", str(uuid4())), ("host_id", str(uuid4())),
        ("host_instance_id", str(uuid4())), ("fencing_epoch", 8), ("placement_version", 4),
    ]:
        with pytest.raises(RuntimeIpcUnavailable, match="stale"):
            endpoint._event_binding(replace(binding, **{field:value}), event_type="action", payload=receipt())
    for action in ("submit_training", "self_stop", "prepare_snapshot_upload", "inference_broker_admit"):
        with pytest.raises(RuntimeIpcUnavailable):
            endpoint._event_binding(binding, event_type="action", payload={"name": action, "input": {}})
    with pytest.raises(RuntimeIpcUnavailable):
        endpoint._event_binding(binding, event_type="activity", payload={"kind":"focus"})
    registry.unregister(WORKSPACE_ID, fencing_epoch=7)
    with pytest.raises(RuntimeIpcUnavailable):
        endpoint._event_binding(binding, event_type="action", payload=receipt())
    # 停止后的历史计量路径有意保持可用。
    assert endpoint._event_binding(binding, event_type="volume_usage") == binding
    registry.register(replace(record, state="stopping"))
    with pytest.raises(RuntimeIpcUnavailable):
        endpoint._event_binding(binding, event_type="action", payload=receipt())


@pytest.mark.parametrize("alter", [
    lambda r:r["input"].update(extra=True),
    lambda r:r["input"]["receipt"].update(schema_version=True),
    lambda r:r["input"]["receipt"].update(state="pending"),
    lambda r:r["input"]["receipt"].update(manifest_revision=-1),
    lambda r:r["input"]["receipt"].update(applied_at="2026-12-23T15:00:00"),
    lambda r:r["input"]["receipt"]["extensions"][0].update(sha256="bad"),
    lambda r:r["input"]["receipt"]["extensions"][0].update(extension_id="INVALID"),
    lambda r:r["input"]["receipt"]["extensions"][0].update(version="arbitrary"),
    lambda r:r["input"]["receipt"]["extensions"][0].update(installation_id="not-id"),
    lambda r:r["input"]["receipt"]["extensions"].append(r["input"]["receipt"]["extensions"][0]),
])
def test_agent_origin_receipt_rejects_malformed_payload(alter):
    """验证被参数化篡改的回执载荷（多余字段、类型错误、非法枚举等）被拒绝。"""
    endpoint, _, _, binding = endpoint_and_binding()
    invalid = receipt()
    alter(invalid)
    with pytest.raises(RuntimeIpcError, match="receipt"):
        endpoint._event_binding(binding, event_type="action", payload=invalid)


@pytest.mark.asyncio
async def test_receipt_reaches_real_plugin_handler_via_mtls_and_signed_panel_http(tmp_path):
    """验证回执经 mTLS 隧道与签名面板 HTTP 抵达真实插件服务，且幂等去重生效。"""
    from backend.services.extension_reconcile import WorkspaceExtensionReconcileService
    from backend.services.runtime_events import WorkspaceRuntimeEventService
    from backend.repositories.runtime_events import WorkspaceRuntimeEventRepository
    from backend.runtime_identity import to_workspace_runtime_identity
    from src.plugin_sdk.data import DataClient

    # 这里跑的是真实插件服务；仅用单行仓库替换持久化，回执校验与状态流转
    # 代码始终走真实实现。
    class InstallationRepository:
        def __init__(self):
            self.row = {"id": INSTALLATION_ID, "workspace_id": WORKSPACE_ID, "policy_revision": 4,
                        "extension_id": "vendor.safe", "version": "1.2.3", "sha256": "a" * 64,
                        "version_lock": 1, "state": "pending_restart", "error_code": ""}
            self.updates = []
        def get_installation(self, installation_id):
            return dict(self.row) if installation_id == INSTALLATION_ID else None
        def update_installation(self, installation_id, **fields):
            assert installation_id == INSTALLATION_ID
            assert fields.pop("expected_version") == self.row["version_lock"]
            self.updates.append(dict(fields))
            self.row.update(fields)
            self.row["version_lock"] += 1
            return dict(self.row)
    installation = InstallationRepository()
    service = WorkspaceExtensionReconcileService(
        installation, read=lambda *_a, **_k: pytest.fail("receipt must not read artifacts"),
        write=lambda *_a, **_k: pytest.fail("receipt must not write artifacts"),
        resolve_secret=lambda *_a: pytest.fail("receipt must not resolve secrets"),
    )
    def apply(event, action_input):
        """把动作载荷中的回执转交真实扩展对账服务处理。"""
        assert set(action_input) == {"receipt"}
        return service.apply_receipt(action_input["receipt"], workspace_id=event["workspace_id"])

    def lease(wid):
        """校验工作区标识并返回活跃的租约信息。"""
        assert wid == WORKSPACE_ID
        return {"workspace_id": WORKSPACE_ID, "lease_id": LEASE_ID, "fencing_epoch": 7,
                "placement_version": 3, "active": True,
                "expires_at": (datetime.now(timezone.utc) + timedelta(seconds=60)).isoformat()}
    class NoQuery:
        def call_data(self, *args, **kwargs):
            pytest.fail("extension receipt must not query unrelated workspace records")
    event_service = WorkspaceRuntimeEventService(
        WorkspaceRuntimeEventRepository(DataClient(NoQuery())),
        resolve_runtime_lease=lease, resolve_runtime_usage_lease=lambda *_: {},
        extension_receipt=apply,
    )
    secret = b"p" * 48
    received = []
    nonces = set()
    async def receive(request):
        """校验请求签名与 nonce 唯一性，并把事件交给事件服务处理。"""
        body = await request.read()
        timestamp = request.headers["X-SM-Control-Timestamp"]
        nonce = request.headers["X-SM-Control-Nonce"]
        canonical = f"v1\nPOST\n/_internal/runtime/events\n{timestamp}\n{nonce}\n{hashlib.sha256(body).hexdigest()}".encode()
        assert hmac.compare_digest(request.headers["X-SM-Control-Signature"],hmac.new(secret,canonical,hashlib.sha256).hexdigest())
        assert nonce not in nonces
        nonces.add(nonce)
        event=json.loads(body)
        received.append(event)
        result=event_service.handle(to_workspace_runtime_identity(event))
        return web.json_response({"ok":True,"data":result})
    app=web.Application()
    app.router.add_post("/_internal/runtime/events",receive)
    runner=web.AppRunner(app)
    await runner.setup()
    site=web.TCPSite(runner,"127.0.0.1",0)
    await site.start()
    panel_port=site._server.sockets[0].getsockname()[1]
    panel=PanelRuntimeEventClient(url=f"http://127.0.0.1:{panel_port}/_internal/runtime/events",secret=secret)

    ca_key,ca,gw_key,gw=certificate_chain(eku=ExtendedKeyUsageOID.SERVER_AUTH,dns_name="workspace-gateway.internal",return_keys=True)
    _,_,agent_key,agent=certificate_chain(authority=(ca_key,ca),return_keys=True)
    ca_file=write_tls_file(tmp_path/"ca.pem",pem(ca))
    gateway_context=create_gateway_server_ssl_context(
        ca_file=ca_file,certificate_file=write_tls_file(tmp_path/"gateway.pem",pem(gw)),
        private_key_file=write_tls_file(tmp_path/"gateway.key",private_key_pem(gw_key)))
    agent_context=create_agent_client_ssl_context(
        ca_file=ca_file,certificate_file=write_tls_file(tmp_path/"agent.pem",pem(agent)),
        private_key_file=write_tls_file(tmp_path/"agent.key",private_key_pem(agent_key)))
    verifier=RuntimePeerCertificateVerifier(ca_certificates_pem=(pem(ca),),
        clock=lambda:datetime(2026,7,12,tzinfo=timezone.utc))
    trusted=TrustedRuntimeHost(host_id=HOST_ID,host_instance_id=HOST_INSTANCE_ID,
        certificate_fingerprint_sha256=fingerprint(agent),certificate_serial=str(agent.serial_number),status="ready")
    accepted=asyncio.get_running_loop().create_future()
    tasks=[]
    async def accept(reader,writer):
        """接受网关侧连接：校验 Agent 证书、注册路由绑定并启动服务。"""
        peer=x509.load_der_x509_certificate(writer.get_extra_info("ssl_object").getpeercert(binary_form=True))
        assert verifier.verify_agent(pem(peer),trusted).host_instance_id==HOST_INSTANCE_ID
        connection=GatewayHostTunnelConnection(reader=reader,writer=writer,host_id=HOST_ID,
            host_instance_id=HOST_INSTANCE_ID,maximum_streams_per_host=8,maximum_streams_per_workspace=4,
            maximum_frame_bytes=16*1024,maximum_window_bytes=64*1024,maximum_pending_bytes_per_stream=32*1024,
            runtime_event_handler=panel.deliver)
        connection.register_binding(RuntimeRouteBinding(
            workspace_id=WORKSPACE_ID,host_id=HOST_ID,host_instance_id=HOST_INSTANCE_ID,lease_id=LEASE_ID,
            fencing_epoch=7,placement_version=3,container_port=3000,transport="reverse_tunnel"))
        accepted.set_result(connection)
        task=asyncio.create_task(connection.serve())
        tasks.append(task)
        await task
    gateway=await asyncio.start_server(accept,"127.0.0.1",0,ssl=gateway_context,ssl_handshake_timeout=3)
    endpoint, _, _, binding=endpoint_and_binding()
    connect_task=None
    try:
        reader,writer=await asyncio.open_connection("127.0.0.1",gateway.sockets[0].getsockname()[1],
            ssl=agent_context,server_hostname="workspace-gateway.internal",ssl_handshake_timeout=3)
        peer=x509.load_der_x509_certificate(writer.get_extra_info("ssl_object").getpeercert(binary_form=True))
        verifier.verify_gateway(pem(peer),expected_hostname="workspace-gateway.internal",expected_fingerprint_sha256=fingerprint(gw))
        connect_task=asyncio.create_task(endpoint.serve(reader,writer))
        connection=await asyncio.wait_for(accepted,timeout=5)
        for _ in range(2):
            response=await endpoint.send_runtime_event(binding,"action",receipt(),str(uuid4()),int(time.time()*1000)+5000)
            assert response=={"state":"applied","manifest_revision":4,"installations":1}
        assert len(received)==2
        assert len(installation.updates)==1 and installation.row["state"]=="applied"
        assert all(event["resource_id"]==WORKSPACE_ID and event["payload"]==receipt() for event in received)
        wrong=replace(binding,lease_id=str(uuid4()))
        with pytest.raises(RuntimeIpcUnavailable):
            await endpoint.send_runtime_event(wrong,"action",receipt(),str(uuid4()),int(time.time()*1000)+5000)
        assert len(received)==2
        await connection.close()
    finally:
        if connect_task is not None:
            connect_task.cancel()
            await asyncio.gather(connect_task,return_exceptions=True)
        gateway.close()
        await gateway.wait_closed()
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
        await runner.cleanup()


@pytest.mark.asyncio
async def test_receipt_rechecks_route_after_reconnect_wait():
    """验证等待重连期间路由被撤销后，回执不会进入隧道而是以 stale 失败。"""
    endpoint, registry, record, binding = endpoint_and_binding()
    task = asyncio.create_task(endpoint.send_runtime_event(
        binding, "action", receipt(), str(uuid4()), int(time.time() * 1000) + 5000,
    ))
    await asyncio.sleep(0)
    assert not task.done()
    registry.unregister(WORKSPACE_ID, fencing_epoch=7)

    class NoSend:
        """任何发送都会让测试失败的假多路复用器。"""

        async def send_control(self, _):
            pytest.fail("revoked receipt must never enter the tunnel")

    endpoint._multiplexer = NoSend()
    endpoint._active_connections = 1
    endpoint._connected_event.set()
    with pytest.raises(RuntimeIpcUnavailable, match="stale"):
        await task
