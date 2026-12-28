from __future__ import annotations

import asyncio
import datetime as dt
import time
from dataclasses import replace

import aiohttp
import pytest
from cryptography.x509.oid import ExtendedKeyUsageOID

from .test_control_tunnel import (
    HOST_ID,
    HOST_INSTANCE_ID,
    LEASE_ID,
    WORKSPACE_ID,
    certificate_chain,
    fingerprint,
    pem,
    private_key_pem,
    write_tls_file,
)


@pytest.mark.asyncio
@pytest.mark.parametrize("with_capability", (False, True))
@pytest.mark.parametrize("save_blocked", (False, True, "after_reconnect"))
async def test_real_mtls_control_endpoint_registers_agent_and_serves_runtime(
    tmp_path, with_capability, save_blocked
):
    from workspace_runtime_agent.client import AgentReverseTunnelClient
    from workspace_runtime_agent.control import LeaseLostPolicy, RuntimeLeaseWatchdog
    from workspace_runtime_agent.runtime import (
        RuntimeCacheObservation,
        RuntimeLifecycleResult,
        RuntimeStartupObservation,
        RuntimeStopSaveBlocked,
    )
    from workspace_runtime_agent.ipc import RuntimeIpcBinding
    from workspace_runtime_agent.tunnel import (
        AgentControlMessageRouter,
        AgentRuntimeBindingRegistry,
        AgentTunnelEndpoint,
    )
    from workspace_runtime_gateway.control import (
        ControlHandshakeStore,
        LeaseRenewalBinding,
        RuntimePeerCertificateVerifier,
        TrustedRuntimeHost,
        create_agent_client_ssl_context,
        create_gateway_server_ssl_context,
    )
    from workspace_runtime_gateway.routes import GatewayRoute
    from workspace_runtime_gateway.server import GatewayControlEndpoint
    from workspace_runtime_gateway.metrics import GatewayMetrics
    from workspace_runtime_gateway.upstreams import (
        GatewayTunnelUpstreamResolver, RuntimeStopSaveBlocked as GatewayStopSaveBlocked,
    )
    from workspace_runtime_contracts import (
        parse_runtime_start_command,
        parse_runtime_stop_command,
    )
    from .test_agent_runtime import (
        runtime_spec_payload,
        start_payload,
        stop_payload,
    )

    ca_key, ca, gateway_key, gateway_cert = certificate_chain(
        eku=ExtendedKeyUsageOID.SERVER_AUTH,
        dns_name="workspace-gateway.internal",
        return_keys=True,
    )
    _, _, agent_key, agent_cert = certificate_chain(
        authority=(ca_key, ca),
        return_keys=True,
    )
    ca_file = write_tls_file(tmp_path / "ca.pem", pem(ca))
    gateway_cert_file = write_tls_file(tmp_path / "gateway.pem", pem(gateway_cert))
    gateway_key_file = write_tls_file(
        tmp_path / "gateway.key", private_key_pem(gateway_key)
    )
    agent_cert_file = write_tls_file(tmp_path / "agent.pem", pem(agent_cert))
    agent_key_file = write_tls_file(tmp_path / "agent.key", private_key_pem(agent_key))
    gateway_ssl = create_gateway_server_ssl_context(
        ca_file=ca_file,
        certificate_file=gateway_cert_file,
        private_key_file=gateway_key_file,
    )
    agent_ssl = create_agent_client_ssl_context(
        ca_file=ca_file,
        certificate_file=agent_cert_file,
        private_key_file=agent_key_file,
    )

    async def runtime_http(reader, writer):
        try:
            await reader.readuntil(b"\r\n\r\n")
            body = b"mtls-runtime-ok"
            writer.write(
                b"HTTP/1.1 200 OK\r\n"
                + f"Content-Length: {len(body)}\r\n".encode()
                + b"Connection: close\r\n\r\n"
                + body
            )
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    runtime_server = await asyncio.start_server(runtime_http, "127.0.0.1", 0)
    runtime_port = runtime_server.sockets[0].getsockname()[1]

    async def ignore(binding):
        return None

    watchdog = RuntimeLeaseWatchdog(
        policy=LeaseLostPolicy(30, 180, 180),
        clock=lambda: 1_752_355_200,
        revoke_route=ignore,
        fence_runtime=ignore,
    )
    bindings = AgentRuntimeBindingRegistry()

    async def start_runtime(command):
        return RuntimeLifecycleResult(
            workspace_id=command.spec.workspace_id,
            state="running",
            runtime_id=command.lease.runtime_id,
            container_id="container-0007",
            fencing_epoch=command.lease.fencing_epoch,
                reused=False,
                container_port=command.spec.container_port,
                local_port=runtime_port,
                startup_observations=(
                    RuntimeStartupObservation("volume_mount", 0.1),
                    RuntimeStartupObservation("volume_scan", 0.1),
                    RuntimeStartupObservation("container", 0.1),
                    RuntimeStartupObservation("extension", 0.1),
                ),
                cache_observations=(
                    RuntimeCacheObservation("image", "hit"),
                    RuntimeCacheObservation("volume", "miss"),
                ),
            )

    rejected_stops = []
    async def stop_runtime(command):
        if save_blocked and command.workspace_id == WORKSPACE_ID and not rejected_stops:
            rejected_stops.append(command)
            raise RuntimeStopSaveBlocked("runtime-0007")
        return RuntimeLifecycleResult(
            workspace_id=command.workspace_id,
            state="stopped",
            runtime_id=f"runtime-{command.fencing_epoch:04d}",
            container_id=None,
            fencing_epoch=command.fencing_epoch,
            reused=False,
        )
    agent_endpoint = AgentTunnelEndpoint(
        bindings=bindings,
        control_router=AgentControlMessageRouter(
            host_id=HOST_ID,
            host_instance_id=HOST_INSTANCE_ID,
            watchdog=watchdog,
            bindings=bindings,
            start_runtime=start_runtime,
            stop_runtime=stop_runtime,
        ),
        maximum_streams_per_host=8,
        maximum_streams_per_workspace=4,
        maximum_frame_bytes=16 * 1024,
        maximum_window_bytes=64 * 1024,
        maximum_pending_bytes_per_stream=32 * 1024,
    )
    resolver = GatewayTunnelUpstreamResolver()
    connects = []
    disconnects = []
    runtime_events = []

    async def connected(host_id, host_instance_id, runtime_bindings):
        connects.append((host_id, host_instance_id, runtime_bindings))
        return runtime_bindings

    async def disconnected(host_id, host_instance_id, runtime_bindings):
        disconnects.append((host_id, host_instance_id, runtime_bindings))

    async def runtime_event_handler(event):
        runtime_events.append(event)
        return {"accepted": True}

    trusted = TrustedRuntimeHost(
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        certificate_fingerprint_sha256=fingerprint(agent_cert),
        certificate_serial=str(agent_cert.serial_number),
        status="ready",
    )
    certificate_verifier = RuntimePeerCertificateVerifier(
        ca_certificates_pem=(pem(ca),),
        clock=lambda: dt.datetime(2026, 7, 13, tzinfo=dt.UTC),
    )
    metrics = GatewayMetrics()
    control = GatewayControlEndpoint(
        ssl_context=gateway_ssl,
        certificate_verifier=certificate_verifier,
        handshake_store=ControlHandshakeStore(
            tmp_path / "control.sqlite3",
            clock=lambda: 1_752_355_200,
        ),
        trusted_host_resolver=lambda cert_sha256, serial: trusted,
        upstream_resolver=resolver,
        on_host_connected=connected,
        on_host_disconnected=disconnected,
        runtime_event_handler=runtime_event_handler,
        clock=lambda: 1_752_355_200,
        maximum_streams_per_host=8,
        maximum_streams_per_workspace=4,
        maximum_frame_bytes=16 * 1024,
        maximum_window_bytes=64 * 1024,
        maximum_pending_bytes_per_stream=32 * 1024,
        metrics=metrics,
    )
    await control.start("127.0.0.1", 0)
    agent = AgentReverseTunnelClient(
        gateway_host="127.0.0.1",
        gateway_port=control.port,
        server_hostname="workspace-gateway.internal",
        ssl_context=agent_ssl,
        certificate_verifier=certificate_verifier,
        expected_gateway_fingerprint_sha256=fingerprint(gateway_cert),
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        agent_version="1.0.0",
        agent_digest="sha256:" + "a" * 64,
        bindings=bindings,
        endpoint=agent_endpoint,
        clock=lambda: 1_752_355_200,
        capability_checks={"container": True, "non_root": True, "cgroup_v2": True,
            "disk_hard_quota": True, "inode_quota": False, "io_limit": True,
            "network_namespace": True, "reverse_proxy": True, "reverse_tunnel": True,
            "storage_backend": "zfs_dataset", "disk_quota_metric": "referenced_bytes"} if with_capability else None,
    )
    agent_task = asyncio.create_task(agent.run_once())
    start_command = parse_runtime_start_command(
        start_payload(spec=runtime_spec_payload(container_port=runtime_port))
    )
    route = GatewayRoute(
        route_id="123e4567-e89b-12d3-a456-426614174010",
        workspace_id=WORKSPACE_ID,
        host_id=HOST_ID,
        host_instance_id=HOST_INSTANCE_ID,
        lease_id=LEASE_ID,
        fencing_epoch=7,
        placement_id="123e4567-e89b-12d3-a456-426614174005",
        placement_version=3,
        route_version=5,
        spec_sha256="a" * 64,
        endpoint_ref=f"runtime-endpoint://{HOST_ID}/{WORKSPACE_ID}",
        transport="reverse_tunnel",
        state="active",
        published_at=1_752_355_200,
        revoked_at=None,
        revoke_reason=None,
        superseded_by_route_id=None,
    )
    try:
        for _ in range(200):
            try:
                await resolver.start_runtime(
                    host_id=HOST_ID,
                    host_instance_id=HOST_INSTANCE_ID,
                    command=start_command,
                )
                break
            except Exception:
                await asyncio.sleep(0.01)
        else:
            raise AssertionError("Agent did not accept the Runtime start command")
        authenticated = control.authenticated_sessions
        assert len(authenticated) == 1
        if with_capability:
            report = authenticated[0].capability
            assert report["storage_backend"] == "zfs_dataset" and report["disk_quota_metric"] == "referenced_bytes"
            assert report["host_id"] == HOST_ID and report["agent_digest"] == "sha256:" + "a" * 64
        else:
            assert authenticated[0].capability is None
        connected_metrics = metrics.render()
        assert (
            f'workspace_gateway_active_connections{{host="{HOST_ID}",protocol="tunnel"}} 1'
            in connected_metrics
        )
        assert "# TYPE workspace_gateway_tunnel_reconnects_total counter" in connected_metrics
        assert (
            f'workspace_gateway_tunnel_reconnects_total{{host="{HOST_ID}"'
            not in connected_metrics
        )
        upstream = await resolver.resolve(route)
        async with aiohttp.ClientSession() as client:
            async with client.get(f"{upstream.origin}/") as response:
                assert response.status == 200
                assert await response.text() == "mtls-runtime-ok"
        event_deadline = int(time.time() * 1000) + 5_000
        assert await agent_endpoint.send_runtime_event(
            RuntimeIpcBinding(
                workspace_id=WORKSPACE_ID,
                lease_id=LEASE_ID,
                fencing_epoch=7,
                placement_version=3,
                uid=1000,
                gid=1000,
                host_directory=tmp_path / "ipc",
                host_socket=tmp_path / "ipc" / "control.sock",
            ),
            "activity",
            {"kind": "focus"},
            "123e4567-e89b-42d3-a456-426614174099",
            event_deadline,
        ) == {"accepted": True}
        assert runtime_events == [
            {
                "resource_id": WORKSPACE_ID,
                "lease_id": LEASE_ID,
                "fencing_epoch": 7,
                "placement_version": 3,
                "event_type": "activity",
                "nonce": "123e4567-e89b-42d3-a456-426614174099",
                "deadline": event_deadline,
                "payload": {"kind": "focus"},
            }
        ]
        if save_blocked:
            other_workspace_id = "123e4567-e89b-12d3-a456-426614174091"
            other_lease_id = "123e4567-e89b-12d3-a456-426614174092"
            other_placement_id = "123e4567-e89b-12d3-a456-426614174093"
            other_spec = runtime_spec_payload(
                resource_id=other_workspace_id, container_port=runtime_port,
            )
            other_spec["volume"]["volume_ref"] = f"resource-volume://{other_workspace_id}"
            other_start = start_payload(
                epoch=8, lease_id=other_lease_id,
                idempotency_key="agent-start-other-workspace",
                spec=other_spec,
            )
            other_start["lease"]["resource_id"] = other_workspace_id
            other_start["lease"]["placement_id"] = other_placement_id
            await resolver.start_runtime(
                host_id=HOST_ID, host_instance_id=HOST_INSTANCE_ID,
                command=parse_runtime_start_command(other_start),
            )
            other_route = replace(
                route, workspace_id=other_workspace_id, lease_id=other_lease_id,
                placement_id=other_placement_id, fencing_epoch=8,
                route_id="123e4567-e89b-12d3-a456-426614174094",
                endpoint_ref=f"runtime-endpoint://{HOST_ID}/{other_workspace_id}",
            )
            if save_blocked == "after_reconnect":
                # The authenticated reconnect restored the control channel, but
                # no subsequent lease renewal has cleared the old route flag.
                await watchdog.control_disconnected()
                await watchdog.control_restored()
                assert watchdog.get(WORKSPACE_ID).route_revoked
            with pytest.raises(GatewayStopSaveBlocked, match="unsaved documents"):
                await resolver.stop_runtime(
                    host_id=HOST_ID,
                    host_instance_id=HOST_INSTANCE_ID,
                    command=parse_runtime_stop_command(stop_payload()),
                )
            assert len(rejected_stops) == 1
            assert bindings.route(WORKSPACE_ID) is not None
            assert watchdog.get(WORKSPACE_ID).route_revoked == (save_blocked == "after_reconnect")
            assert control.authenticated_connections == 1
            assert not disconnects and not agent_task.done()
            upstream = await resolver.resolve(route)
            async with aiohttp.ClientSession() as client:
                async with client.get(f"{upstream.origin}/") as response:
                    assert response.status == 200
                    assert await response.text() == "mtls-runtime-ok"
            assert await agent_endpoint.send_runtime_event(
                RuntimeIpcBinding(
                    workspace_id=WORKSPACE_ID,
                    lease_id=LEASE_ID,
                    fencing_epoch=7,
                    placement_version=3,
                    uid=1000, gid=1000,
                    host_directory=tmp_path / "ipc",
                    host_socket=tmp_path / "ipc" / "control.sock",
                ),
                "activity", {"kind": "focus"},
                "123e4567-e89b-42d3-a456-426614174098",
                int(time.time() * 1000) + 5_000,
            ) == {"accepted": True}
            assert len(runtime_events) == 2
            other_upstream = await resolver.resolve(other_route)
            async with aiohttp.ClientSession() as client:
                async with client.get(f"{other_upstream.origin}/") as response:
                    assert response.status == 200
                    assert await response.text() == "mtls-runtime-ok"
            expiry = 1_752_355_390
            await resolver.renew_runtime(
                host_id=HOST_ID, host_instance_id=HOST_INSTANCE_ID,
                binding=LeaseRenewalBinding(
                    workspace_id=WORKSPACE_ID, host_id=HOST_ID, lease_id=LEASE_ID,
                    fencing_epoch=7, placement_version=3, expires_at=1_752_355_380,
                ),
                expires_at=expiry,
            )
            for _ in range(200):
                if watchdog.get(WORKSPACE_ID).expires_at == expiry:
                    break
                await asyncio.sleep(0.01)
            assert watchdog.get(WORKSPACE_ID).expires_at == expiry
            assert bindings.route(other_workspace_id) is not None
        await resolver.stop_runtime(
            host_id=HOST_ID,
            host_instance_id=HOST_INSTANCE_ID,
            command=parse_runtime_stop_command(stop_payload()),
        )
        with pytest.raises(Exception, match="binding is unavailable"):
            await resolver.resolve(route)
        assert bindings.route(WORKSPACE_ID) is None
        assert control.authenticated_connections == 1
        if save_blocked:
            other_stop = stop_payload(
                epoch=8, lease_id=other_lease_id,
                idempotency_key="agent-stop-other-workspace",
            )
            other_stop["resource_id"] = other_workspace_id
            await resolver.stop_runtime(
                host_id=HOST_ID, host_instance_id=HOST_INSTANCE_ID,
                command=parse_runtime_stop_command(other_stop),
            )
            assert bindings.route(other_workspace_id) is None
        await agent.close()
        for _ in range(200):
            if disconnects:
                break
            await asyncio.sleep(0.01)
        assert disconnects[0][0:2] == (HOST_ID, HOST_INSTANCE_ID)
        assert disconnects[0][2] == ()
        disconnected_metrics = metrics.render()
        assert (
            f'workspace_gateway_active_connections{{host="{HOST_ID}",protocol="tunnel"}}'
            not in disconnected_metrics
        )
        assert "workspace_gateway_control_duration_seconds_count" in disconnected_metrics
    finally:
        await agent.close()
        await control.close()
        await resolver.close()
        if not agent_task.done():
            agent_task.cancel()
        await asyncio.gather(agent_task, return_exceptions=True)
        runtime_server.close()
        await runtime_server.wait_closed()


@pytest.mark.asyncio
async def test_real_mtls_current_stale_session_reauth_preserves_node_local_lease(tmp_path):
    from cryptography.x509.oid import ExtendedKeyUsageOID
    from .test_control_tunnel import HOST_ID, HOST_INSTANCE_ID, LEASE_ID, WORKSPACE_ID, certificate_chain, fingerprint,pem,private_key_pem,write_tls_file
    from workspace_runtime_agent.client import AgentReverseTunnelClient
    from workspace_runtime_agent.control import LeaseLostPolicy,RuntimeLeaseWatchdog
    from workspace_runtime_agent.tunnel import AgentRuntimeBindingRegistry,AgentRuntimeBinding,AgentTunnelEndpoint,AgentControlMessageRouter
    from workspace_runtime_gateway.control import ControlHandshakeStore,RuntimePeerCertificateVerifier,TrustedRuntimeHost,create_agent_client_ssl_context,create_gateway_server_ssl_context
    from workspace_runtime_gateway.panel_events import PanelRuntimeEventRejected
    from workspace_runtime_gateway.upstreams import GatewayTunnelUpstreamResolver
    from workspace_runtime_gateway import server, main
    ca_key,ca,gateway_key,gateway_cert=certificate_chain(eku=ExtendedKeyUsageOID.SERVER_AUTH,dns_name='workspace-gateway.internal',return_keys=True)
    _,_,agent_key,agent_cert=certificate_chain(authority=(ca_key,ca),return_keys=True)
    ca_file=write_tls_file(tmp_path/'ca.pem',pem(ca))
    gateway_cert_file=write_tls_file(tmp_path/'gateway.pem',pem(gateway_cert));gateway_key_file=write_tls_file(tmp_path/'gateway.key',private_key_pem(gateway_key))
    agent_cert_file=write_tls_file(tmp_path/'agent.pem',pem(agent_cert));agent_key_file=write_tls_file(tmp_path/'agent.key',private_key_pem(agent_key))
    gateway_ssl=create_gateway_server_ssl_context(ca_file=ca_file,certificate_file=gateway_cert_file,private_key_file=gateway_key_file)
    agent_ssl=create_agent_client_ssl_context(ca_file=ca_file,certificate_file=agent_cert_file,private_key_file=agent_key_file)
    now=[1752355200];revoked=[];fenced=[]
    async def revoke(binding):revoked.append(binding)
    async def fence(binding):fenced.append(binding)
    async def unexpected(*_):raise AssertionError('reauth must not start/stop a Runtime')
    watchdog=RuntimeLeaseWatchdog(policy=LeaseLostPolicy(30,180,180),clock=lambda:now[0],revoke_route=revoke,fence_runtime=fence)
    watchdog.register(workspace_id=WORKSPACE_ID,lease_id=LEASE_ID,fencing_epoch=7,placement_version=3,storage_mode='node_local',expires_at=now[0]+180)
    bindings=AgentRuntimeBindingRegistry()
    bindings.register(AgentRuntimeBinding(WORKSPACE_ID,HOST_ID,HOST_INSTANCE_ID,LEASE_ID,7,3,3000,'running',49152))
    endpoint=AgentTunnelEndpoint(bindings=bindings,control_router=AgentControlMessageRouter(host_id=HOST_ID,host_instance_id=HOST_INSTANCE_ID,watchdog=watchdog,bindings=bindings,start_runtime=unexpected,stop_runtime=unexpected),maximum_streams_per_host=8,maximum_streams_per_workspace=4,maximum_frame_bytes=16*1024,maximum_window_bytes=64*1024,maximum_pending_bytes_per_stream=32*1024)
    resolver=GatewayTunnelUpstreamResolver();reconnect_bindings=[];disconnect_bindings=[]
    async def connected(host,instance,b):
        accepted=await resolver.reconcile_reconnect_bindings(host_id=host,host_instance_id=instance,bindings=b);reconnect_bindings.append(accepted);return accepted
    async def disconnected(host,instance,b):disconnect_bindings.append(b)
    verifier=RuntimePeerCertificateVerifier(ca_certificates_pem=(pem(ca),),clock=lambda:dt.datetime(2026,7,13,tzinfo=dt.UTC))
    trusted=TrustedRuntimeHost(host_id=HOST_ID,host_instance_id=HOST_INSTANCE_ID,certificate_fingerprint_sha256=fingerprint(agent_cert),certificate_serial=str(agent_cert.serial_number),status='ready')
    control=server.GatewayControlEndpoint(ssl_context=gateway_ssl,certificate_verifier=verifier,handshake_store=ControlHandshakeStore(tmp_path/'control.sqlite3',clock=lambda:now[0]),trusted_host_resolver=lambda *_:trusted,upstream_resolver=resolver,on_host_connected=connected,on_host_disconnected=disconnected,runtime_event_handler=unexpected,clock=lambda:now[0],maximum_streams_per_host=8,maximum_streams_per_workspace=4,maximum_frame_bytes=16*1024,maximum_window_bytes=64*1024,maximum_pending_bytes_per_stream=32*1024)
    await control.start('127.0.0.1',0)
    agent=AgentReverseTunnelClient(gateway_host='127.0.0.1',gateway_port=control.port,server_hostname='workspace-gateway.internal',ssl_context=agent_ssl,certificate_verifier=verifier,expected_gateway_fingerprint_sha256=fingerprint(gateway_cert),host_id=HOST_ID,host_instance_id=HOST_INSTANCE_ID,agent_version='1.0.0',agent_digest='sha256:'+'a'*64,bindings=bindings,endpoint=endpoint,clock=lambda:now[0],capability_checks={'container':True,'non_root':True,'cgroup_v2':True,'disk_hard_quota':True,'inode_quota':False,'io_limit':True,'network_namespace':True,'reverse_proxy':True,'reverse_tunnel':True,'storage_backend':'zfs_dataset','disk_quota_metric':'referenced_bytes'})
    class Panel:
        accepted=None;forced_error=None
        async def heartbeat(self,value):
            if self.forced_error:raise PanelRuntimeEventRejected(self.forced_error)
            report=value['capability']
            if report!=self.accepted and now[0]-report['reported_at']>90:raise PanelRuntimeEventRejected('capability_report_stale')
            self.accepted=report;return {'accepted':True}
    panel=Panel()
    async def wait_session(prior=None):
        for _ in range(200):
            current=control.authenticated_sessions
            if len(current)==1 and current[0] is not prior:return current[0]
            await asyncio.sleep(.01)
        raise AssertionError('no authenticated session')
    task=asyncio.create_task(agent.run_once());task2=None
    try:
        old=await wait_session();assert old.capability is not None
        now[0]+=100
        await main._deliver_host_heartbeats(control,panel,clock=lambda:now[0])
        await asyncio.wait_for(task,3)
        assert panel.accepted is None and len(revoked)==1 and not fenced
        assert watchdog.get(WORKSPACE_ID).lost_deadline==1752355380
        for _ in range(200):
            if not control.authenticated_sessions:break
            await asyncio.sleep(.01)
        task2=asyncio.create_task(agent.run_once());fresh=await wait_session(old)
        assert fresh.session_id!=old.session_id and fresh.capability['challenge']!=old.capability['challenge'] and fresh.capability['reported_at']==now[0]
        await main._deliver_host_heartbeats(control,panel,clock=lambda:now[0]);assert panel.accepted==fresh.capability
        assert len(reconnect_bindings)==2 and reconnect_bindings[0]==reconnect_bindings[1] and len(reconnect_bindings[0])==1
        # Gateway registration can precede receipt of the accepted control message.
        for _ in range(200):
            if watchdog.get(WORKSPACE_ID).lost_deadline is None:
                break
            await asyncio.sleep(.01)
        assert watchdog.get(WORKSPACE_ID).lost_deadline is None and watchdog.get(WORKSPACE_ID).expires_at==1752355380 and len(revoked)==1 and not fenced
        assert not await control.request_reauthentication(old)
        panel.forced_error='binding_stale';await main._deliver_host_heartbeats(control,panel,clock=lambda:now[0]);assert control.authenticated_sessions==(fresh,) and not task2.done()
        panel.forced_error=None;await main._deliver_host_heartbeats(control,panel,clock=lambda:now[0]);assert control.authenticated_sessions==(fresh,) and not task2.done()
    finally:
        await agent.close();await control.close();await resolver.close()
        for t in (task,task2):
            if t and not t.done():t.cancel()
        await asyncio.gather(*(t for t in (task,task2) if t),return_exceptions=True)

@pytest.mark.asyncio
async def test_refresh_defers_bound_shared_or_unknown_storage_and_targets_only_current_session():
    from types import SimpleNamespace
    from workspace_runtime_gateway import server
    control=object.__new__(server.GatewayControlEndpoint)
    key=('host','instance')
    session=SimpleNamespace(host_id=key[0],host_instance_id=key[1],session_id='current',capability={'storage_modes':['node_local','shared']})
    closed=[]
    active=[object()]
    async def close():closed.append(True)
    connection=SimpleNamespace(bindings_snapshot=lambda:tuple(active),close=close)
    control._sessions={key:session};control._session_connections={'current':connection}
    assert not await control.request_reauthentication(session) and not closed
    stale=SimpleNamespace(host_id=key[0],host_instance_id=key[1],session_id='old',capability={'storage_modes':['node_local']})
    assert not await control.request_reauthentication(stale) and not closed
    active.clear()
    assert await control.request_reauthentication(session) and closed==[True]
