"""Exercise the real route gateway, ACL and host-owned SSE response."""
from datetime import timedelta
import json
from uuid import uuid4

import pytest
from django.test import Client
from django.utils import timezone

import training_core_test_factories as F
from training_core_test_security import bootstrap_super_admin, bootstrap_plain_user, grant_permissions
from security.test_resource_series_http import _submit_job

pytestmark = [pytest.mark.security, pytest.mark.django_db(transaction=True)]


def test_incremental_search_http_uses_real_host_route_and_user_scope():
    from src.apps.core.business_logs.contracts import LogScope, LogEventV1
    from src.apps.core.business_logs.routing import ensure_default_routing
    from src.apps.core.business_logs.service import BusinessLogService
    from src.util.redis_client import get_redis_client
    from django.core.exceptions import ImproperlyConfigured
    try:
        get_redis_client(write=True)
    except ImproperlyConfigured:
        pytest.skip("requires isolated Redis cache")
    owner, token = bootstrap_super_admin("incremental-search-owner")
    other, other_token = bootstrap_plain_user("incremental-search-other")
    grant_permissions(other, ("plugin.training-core.job.read",))
    job_id = _submit_job(owner)
    project_id = str(F.get_model("TrainingJob").objects.get(id=job_id).project_id)
    F.get_model("TrainingReliableOutputCursor").objects.create(
        id=uuid4(), idempotency_key="search-" + uuid4().hex, project_id=project_id, job_id=job_id,
        exec_handle_id="run-search", node_uuid=str(uuid4()), runner_kind="venv", next_sequence=2,
        stdout_offset=24, stderr_offset=0, stdout_tail_digest="", stderr_tail_digest="")
    ensure_default_routing()
    now = timezone.now()-timedelta(seconds=1)
    scope = LogScope("training-core", project_id, ("output",), is_system=True)
    evs = [
        LogEventV1(event_id=str(uuid4()), owner="training-core",scope_id=project_id,kind="output",
            occurred_at=now, accepted_at=now, resource_type="training_job",resource_id=job_id,
            execution_id="run-search",stream="stdout",seq=seq,stored_offset=off,source_offset=off,
            body=body,record_type="fragment")
        for seq,off,body in [(0,0,b"private-nee"),(1,11,b"dle\nsecond needle\n")]
    ]
    BusinessLogService().append_batch(scope, evs)
    url=f"/api/plugins/training-core/jobs/{job_id}/logs/searches"
    body={"execution_id":"run-search","stream":"stdout","keyword":"needle","direction":"newer","limit":10}
    headers={"HTTP_AUTHORIZATION":"Bearer "+token,"HTTP_IDEMPOTENCY_KEY":uuid4().hex}
    client=Client()
    created=client.post(url,data=json.dumps(body),content_type="application/json",**headers)
    assert created.status_code==202,created.content
    search_id=created.json()["data"]["search_id"]
    assert client.post(url,data=json.dumps(body),content_type="application/json",**headers).json()["data"]["search_id"]==search_id
    # Both users can access the project, but only the creating actor can access the search.
    F.add_member(project_id,other.id,"viewer")
    events_url=f"{url}/{search_id}/events"
    assert Client().get(events_url,HTTP_AUTHORIZATION="Bearer "+other_token).status_code==403
    assert Client().delete(f"{url}/{search_id}",HTTP_AUTHORIZATION="Bearer "+other_token).status_code==403
    response=client.get(events_url,HTTP_ACCEPT="text/event-stream",HTTP_AUTHORIZATION="Bearer "+token)
    assert response.status_code==200 and response.streaming,response.content if not response.streaming else None
    assert response["Content-Type"]=="text/event-stream"
    chunks=list(response.streaming_content)
    response.close()
    payloads=[json.loads(chunk.decode().splitlines()[2][6:]) for chunk in chunks]
    assert payloads[-1]["state"]=="completed"
    assert payloads[-1]["matched"]=="2"
    assert any("private-needle" in hit["text"] for item in payloads for hit in item["items"])
    replay=client.get(events_url,HTTP_ACCEPT="text/event-stream",HTTP_AUTHORIZATION="Bearer "+token,
                      HTTP_LAST_EVENT_ID="1")
    assert replay.status_code==200
    assert list(replay.streaming_content)==chunks[1:]
    replay.close()

    # Revoking the actual authenticated access token while a host stream is open
    # must stop further protected output, not just the next REST request.
    from src.util.jwtUtils import verify_token
    from django.core.cache import cache
    from src.util.cache_keys import CACHE_PREFIX_JWT_BLACKLIST
    second=client.post(url,data=json.dumps(body),content_type="application/json",
        HTTP_AUTHORIZATION="Bearer "+token,HTTP_IDEMPOTENCY_KEY=uuid4().hex)
    assert second.status_code==202,second.content
    second_id=second.json()["data"]["search_id"]
    live=client.get(f"{url}/{second_id}/events",HTTP_ACCEPT="text/event-stream",
                    HTTP_AUTHORIZATION="Bearer "+token)
    it=iter(live.streaming_content)
    assert next(it)
    key=f"{CACHE_PREFIX_JWT_BLACKLIST}{verify_token(token).jti}"
    try:
        cache.set(key,True,timeout=30)
        assert list(it)==[]
    finally:
        cache.delete(key)
        live.close()
