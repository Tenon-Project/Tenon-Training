"""校验经双向 TLS 签名的管理面触发镜像缓存预热时不触碰运行时租约与卷。

在真实 mTLS 控制隧道与本地 HTTP 管理面上验证：错误共享密钥与未绑定主机实例
被拒、Agent 未声明能力时直接失败、摘要不在白名单或架构不符时失败关闭，
合法请求触发一次拉取并在并发下合并，缓存淘汰后重拉，全程不产生运行时绑定。
"""

from __future__ import annotations
import asyncio
import datetime as dt
import json
import uuid
import pytest
from aiohttp import web
from cryptography.x509.oid import ExtendedKeyUsageOID
from .test_control_tunnel import HOST_ID,HOST_INSTANCE_ID,certificate_chain,fingerprint,pem,private_key_pem,write_tls_file
from workspace_runtime_agent.adapters import CommandResult
from workspace_runtime_agent.client import AgentReverseTunnelClient
from workspace_runtime_agent.control import LeaseLostPolicy,RuntimeLeaseWatchdog
from workspace_runtime_agent.image_preparation import RuntimeImagePreparer
from workspace_runtime_agent.tunnel import AgentControlMessageRouter,AgentRuntimeBindingRegistry,AgentTunnelEndpoint
from workspace_runtime_gateway.control import ControlHandshakeStore,RuntimePeerCertificateVerifier,TrustedRuntimeHost,create_agent_client_ssl_context,create_gateway_server_ssl_context
from workspace_runtime_gateway.server import GatewayControlEndpoint
from workspace_runtime_gateway.management import GatewayManagementApi
from workspace_runtime_gateway.upstreams import GatewayTunnelUpstreamResolver
from src.apps.core.runtime_control.gateway_client import GatewayManagementClient,GatewayControlError

DIGEST='sha256:'+'c'*64
REF='registry.internal:5000/runtime@'+DIGEST

class CacheRunner:
    """假 Docker runner：只允许预热指定引用，并记录拉取次数与阻塞状态。"""

    def __init__(self):self.cache=False;self.pulls=0;self.release=asyncio.Event();self.entered=asyncio.Event()
    async def run(self,argv,*,timeout):
        """分派 image inspect 与 pull：inspect 查缓存，pull 阻塞到显式放行。"""
        assert argv[-1]==REF
        if argv[1:3]==('image','inspect'):
            if not self.cache:return CommandResult(1,'','No such image')
            return CommandResult(0,json.dumps([REF])+'\nlinux\namd64\n','')
        assert argv[1]=='pull' and timeout==600;self.pulls+=1;self.entered.set()
        await self.release.wait();self.cache=True;return CommandResult(0,'','')

@pytest.mark.asyncio
@pytest.mark.parametrize("supports_preparation", [True, False])
async def test_signed_management_mtls_cache_prepare_no_runtime_lease_or_volume(tmp_path, supports_preparation):
    """验证签名管理面的镜像预热请求在 mTLS 鉴权与能力声明门控下工作，且不派生运行时租约或卷。"""
    ca_key,ca,gateway_key,gateway_cert=certificate_chain(eku=ExtendedKeyUsageOID.SERVER_AUTH,dns_name='workspace-gateway.internal',return_keys=True)
    _,_,agent_key,agent_cert=certificate_chain(authority=(ca_key,ca),return_keys=True)
    ca_file=write_tls_file(tmp_path/'ca.pem',pem(ca))
    gateway_cert_file=write_tls_file(tmp_path/'gateway.pem',pem(gateway_cert));gateway_key_file=write_tls_file(tmp_path/'gateway.key',private_key_pem(gateway_key))
    agent_cert_file=write_tls_file(tmp_path/'agent.pem',pem(agent_cert));agent_key_file=write_tls_file(tmp_path/'agent.key',private_key_pem(agent_key))
    gateway_ssl=create_gateway_server_ssl_context(ca_file=ca_file,certificate_file=gateway_cert_file,private_key_file=gateway_key_file)
    agent_ssl=create_agent_client_ssl_context(ca_file=ca_file,certificate_file=agent_cert_file,private_key_file=agent_key_file)
    now=1752355200
    # 缓存预热属于纯镜像操作，任何触及真实运行时、租约或卷的路径都应立即失败。
    async def forbidden(*args,**kwargs):raise AssertionError('Cache preparation must not touch a real runtime/lease/volume')
    watchdog=RuntimeLeaseWatchdog(policy=LeaseLostPolicy(30,180,180),clock=lambda:now,revoke_route=forbidden,fence_runtime=forbidden)
    bindings=AgentRuntimeBindingRegistry();cache=CacheRunner()
    preparer=RuntimeImagePreparer(runtime_executable='/usr/bin/docker',architecture='x86_64',reference_for_digest=lambda digest:REF if digest==DIGEST else None,runner=cache)
    endpoint=AgentTunnelEndpoint(bindings=bindings,control_router=AgentControlMessageRouter(host_id=HOST_ID,host_instance_id=HOST_INSTANCE_ID,watchdog=watchdog,bindings=bindings,start_runtime=forbidden,stop_runtime=forbidden,prepare_image=preparer.prepare),maximum_streams_per_host=8,maximum_streams_per_workspace=4,maximum_frame_bytes=16*1024,maximum_window_bytes=64*1024,maximum_pending_bytes_per_stream=32*1024)
    resolver=GatewayTunnelUpstreamResolver()
    async def connected(host,instance,b):return b
    async def disconnected(host,instance,b):assert not b
    verifier=RuntimePeerCertificateVerifier(ca_certificates_pem=(pem(ca),),clock=lambda:dt.datetime(2026,7,13,tzinfo=dt.UTC))
    trusted=TrustedRuntimeHost(host_id=HOST_ID,host_instance_id=HOST_INSTANCE_ID,certificate_fingerprint_sha256=fingerprint(agent_cert),certificate_serial=str(agent_cert.serial_number),status='ready')
    database=tmp_path/'gateway.sqlite3'
    control=GatewayControlEndpoint(ssl_context=gateway_ssl,certificate_verifier=verifier,handshake_store=ControlHandshakeStore(tmp_path/'control.sqlite3',clock=lambda:now),trusted_host_resolver=lambda *_:trusted,upstream_resolver=resolver,on_host_connected=connected,on_host_disconnected=disconnected,runtime_event_handler=forbidden,clock=lambda:now,maximum_streams_per_host=8,maximum_streams_per_workspace=4,maximum_frame_bytes=16*1024,maximum_window_bytes=64*1024,maximum_pending_bytes_per_stream=32*1024)
    await control.start('127.0.0.1',0)
    secret=b'isolated-test-only-runtime-preparation-secret';management=GatewayManagementApi(database=database,resolver=resolver,secret=secret,clock=lambda:now)
    app=web.Application();app.router.add_post('/_internal/runtime/images/prepare',management.prepare_image)
    runner=web.AppRunner(app);await runner.setup();site=web.TCPSite(runner,'127.0.0.1',0);await site.start()
    url=f'http://127.0.0.1:{site._server.sockets[0].getsockname()[1]}'
    client=GatewayManagementClient(base_url=url,secret=secret,clock=lambda:now)
    bad_client=GatewayManagementClient(base_url=url,secret=b'isolated-test-only-incorrect-preparation-secret',clock=lambda:now)
    agent=AgentReverseTunnelClient(gateway_host='127.0.0.1',gateway_port=control.port,server_hostname='workspace-gateway.internal',ssl_context=agent_ssl,certificate_verifier=verifier,expected_gateway_fingerprint_sha256=fingerprint(gateway_cert),host_id=HOST_ID,host_instance_id=HOST_INSTANCE_ID,agent_version='1.0.0',agent_digest='sha256:'+'a'*64,bindings=bindings,endpoint=endpoint,clock=lambda:now,image_preparation_supported=supports_preparation)
    task=asyncio.create_task(agent.run_once())
    def request(**changes):return {'host_id':HOST_ID,'host_instance_id':HOST_INSTANCE_ID,'request_id':str(uuid.uuid4()),'image_digest':DIGEST,'architecture':'x86_64',**changes}
    async def invoke(**changes):return await asyncio.to_thread(client.prepare_image,request(**changes))
    try:
        for _ in range(200):
            if control.authenticated_sessions:break
            await asyncio.sleep(.01)
        assert len(control.authenticated_sessions)==1
        with pytest.raises(GatewayControlError) as unauth:await asyncio.to_thread(bad_client.prepare_image,request())
        assert unauth.value.status==401 and cache.pulls==0
        with pytest.raises(GatewayControlError):await invoke(host_instance_id=str(uuid.uuid4()))
        assert cache.pulls==0
        if not supports_preparation:
            with pytest.raises(GatewayControlError):
                await invoke()
            assert cache.pulls == 0 and len(control.authenticated_sessions) == 1
            return
        denied=await invoke(image_digest='sha256:'+'d'*64);assert denied['state']=='failed' and denied['error_code']=='image_prepare_reference_denied'
        denied=await invoke(architecture='arm64');assert denied['state']=='failed' and denied['error_code']=='image_prepare_architecture_mismatch'
        assert cache.pulls==0
        assert (await invoke())['state']=='pulling';await asyncio.wait_for(cache.entered.wait(),2)
        states=await asyncio.gather(*(invoke() for _ in range(6)))
        assert all(v['state']=='pulling' for v in states) and cache.pulls==1
        cache.release.set()
        for _ in range(100):
            state=await invoke()
            if state['state']=='ready':break
            await asyncio.sleep(.01)
        assert state['state']=='ready' and not bindings.snapshot() and cache.pulls==1
        cache.cache=False;assert (await invoke())['state']=='pulling'
        for _ in range(100):
            state=await invoke()
            if state['state']=='ready':break
            await asyncio.sleep(.01)
        assert state['state']=='ready' and cache.pulls==2 and not bindings.snapshot()
    finally:
        await preparer.close();await agent.close();await control.close();await resolver.close();await runner.cleanup()
        if not task.done():task.cancel()
        await asyncio.gather(task,return_exceptions=True)
