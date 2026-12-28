"""Actual host route, consumed one-time telemetry ticket and live ACL stream."""
import asyncio
from urllib.parse import urlsplit
from asgiref.sync import async_to_sync,sync_to_async
import pytest
from django.test import Client
import training_core_test_factories as F
from training_core_test_security import bootstrap_plain_user,grant_permissions,post_json
from test_guarded_owned_purge_db import _facts
from src.apps.plugin.core.realtime_stream_adapter import RealtimeStreamPortAdapter
from src.apps.plugin.ports.realtime import StreamEvent

pytestmark=pytest.mark.django_db(transaction=True)

@pytest.mark.parametrize("revoke_kind", ["membership", "permission"])
def test_live_telemetry_ticket_member_revoke_blocks_next_batch(monkeypatch, revoke_kind):
    # The real ASGI server owns one event loop; AsyncToSync in successive tests
    # creates distinct loops. Each test needs its own real Redis listener.
    from django_eventstream import views as eventstream_views
    manager = eventstream_views.ListenerManager()
    monkeypatch.setattr(eventstream_views, "listener_manager", manager)
    owner,_=bootstrap_plain_user("telemetry-live-owner")
    member,token=bootstrap_plain_user("telemetry-live-member")
    outsider,outsider_token=bootstrap_plain_user("telemetry-live-outsider")
    denied,denied_token=bootstrap_plain_user("telemetry-live-no-permission")
    for u in (owner,member,outsider):
        grant_permissions(u,("plugin.training-core.job.read",))
    project,_,job=_facts("running", owner_user_id=owner.id)
    assert len({owner.id, member.id, outsider.id, denied.id}) == 4
    F.get_model("ProjectMember").objects.create(project_id=project.id,user_id=member.id,role="viewer")
    F.get_model("ProjectMember").objects.create(project_id=project.id,user_id=denied.id,role="viewer")
    jid=str(job.id); url=f"/api/plugins/training-core/jobs/{jid}/telemetry-stream-ticket"
    client=Client()
    def ticket():
        response=post_json(client,url,{},token=token)
        assert response.status_code==200,response.content
        return response.json()["data"]["url"]
    assert post_json(client,url,{},token=outsider_token).status_code==403
    assert post_json(client,url,{},token=denied_token).status_code==403
    def path(t):
        v=urlsplit(t)
        return v.path+"?"+v.query
    wrong=ticket()
    assert client.get(path(wrong).replace(jid,"11111111-1111-4111-8111-111111111111")).status_code==403
    # A ticket issued before membership revocation cannot start a new stream.
    stale=ticket()
    F.get_model("ProjectMember").objects.filter(project_id=project.id,user_id=member.id).delete()
    assert client.get(path(stale)).status_code==403
    F.get_model("ProjectMember").objects.create(project_id=project.id,user_id=member.id,role="viewer")
    fresh=ticket(); response=client.get(path(fresh))
    assert response.status_code==200 and response.streaming
    assert client.get(path(fresh)).status_code==403
    iterator=response.streaming_content
    async def consume():
        first=await asyncio.wait_for(anext(iterator),timeout=10)
        assert b"stream-open" in first
        def push(marker):
            import importlib
            from src.apps.plugin.core.manager import plugin_manager
            service=plugin_manager.registry.get_plugin("training-core").sdk_service
            module=importlib.import_module(service.__class__.__module__+".services.job_telemetry_stream")
            # Actual background publisher invokes real SDK with no owner actor.
            module.publish_job_telemetry_update(jid,owner_user_id=0,kind="state",ts_ms=marker)
        async def read_event():
            while True:
                item=await anext(iterator)
                if item.strip() and not item.startswith(b":"):
                    return item
        receiving=asyncio.create_task(read_event())
        # The host stream starts its true Redis listener asynchronously. Wait for
        # subscription readiness and for the initial replay loop to settle.
        for _ in range(100):
            if await manager.redis_listener.redis_client.pubsub_numsub("events_channel") == [(b"events_channel",1)]:
                break
            await asyncio.sleep(.02)
        else:
            pytest.fail("real Redis SSE subscription did not become ready")
        await asyncio.sleep(.15)
        await sync_to_async(push,thread_sensitive=True)(1700000000001)
        delivered=await asyncio.wait_for(receiving,timeout=15)
        assert b"1700000000001" in delivered
        def revoke():
            if revoke_kind == "membership":
                F.get_model("ProjectMember").objects.filter(project_id=project.id,user_id=member.id).delete()
            else:
                from src.apps.permission_manager.models import UserGroupMembership
                from src.apps.auth.service import invalidate
                from django.core.cache import cache
                UserGroupMembership.objects.filter(user=member).delete()
                invalidate(member.id)
                cache.delete(f"user_permissions:{member.id}")
        await sync_to_async(revoke,thread_sensitive=True)()
        await sync_to_async(push,thread_sensitive=True)(1700000000002)
        with pytest.raises(StopAsyncIteration):
            await asyncio.wait_for(read_event(),timeout=15)
    async def consume_and_close():
        previous = set(asyncio.all_tasks())
        try:
            await consume()
        finally:
            pending = set(asyncio.all_tasks()) - previous
            for task in pending:
                task.cancel()
            await asyncio.gather(*pending, return_exceptions=True)
            await manager.redis_listener.pubsub.aclose()
            await manager.redis_listener.redis_client.aclose()

    try:
        async_to_sync(consume_and_close)()
    finally:
        response.close()
