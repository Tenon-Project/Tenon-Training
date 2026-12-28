import pytest
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

pytestmark=pytest.mark.unit


def test_queue_fanout_opaque_only_current_members_and_removed_target():
    from backend.services import queue_realtime_stream as q
    first=str(uuid4()); second=str(uuid4()); pushed=[]
    class Members:
        def __init__(self, _): pass
        def members(self,pid):
            return [SimpleNamespace(user_id=10),SimpleNamespace(user_id=11)] if pid==first else [SimpleNamespace(user_id=20)]
    plugin=SimpleNamespace(ctx=SimpleNamespace(data=object()),host_push_realtime_event=lambda stream,kind,data:pushed.append((stream,kind,data)))
    with patch.object(q,'_plugin',return_value=plugin), patch.object(q,'ProjectManagementRepository',Members):
        q.publish_queue_outbox_update('training.job.reliable_exit.compute_released',{'project_id':first,'job_id':str(uuid4()),'secret':'never'})
        assert {s for s,_,_ in pushed}=={'queue/admin-telemetry','users/10/queue-telemetry','users/11/queue-telemetry'}
        assert all(data=={'kind':'queue'} and kind=='training.queue.updated' for _,kind,data in pushed)
        pushed.clear()
        q.publish_queue_outbox_update('training.project.member.removed',{'project_id':second,'user_id':21})
        assert {s for s,_,_ in pushed}=={'queue/admin-telemetry','users/20/queue-telemetry','users/21/queue-telemetry'}
        assert all(data=={'kind':'queue'} for _,_,data in pushed)
        pushed.clear()
        q.publish_queue_outbox_update('training.job.reliable_log.committed',{'project_id':first})
        assert not pushed


def test_queue_stream_authorization_rechecks_permission_actor_and_current_admin():
    from backend.services import queue_realtime_stream as q
    allowed=True; superuser=False
    plugin=SimpleNamespace(ctx=SimpleNamespace(users=SimpleNamespace(check_permission=lambda **kw: SimpleNamespace(allowed=allowed))))
    with patch.object(q,'_plugin',return_value=plugin), patch.object(q,'_current_caller_plugin_id',return_value='system'), patch.object(q,'get_actor_user_id',return_value=10), patch.object(q,'_trusted_actor',side_effect=lambda uid:SimpleNamespace(is_superuser=superuser)):
        assert q.authorize_queue_user_subscription(10)=={'allowed':True}
        assert q.authorize_queue_user_subscription(20)=={'allowed':False}
        assert q.authorize_queue_admin_subscription()=={'allowed':False}
        superuser=True
        assert q.authorize_queue_admin_subscription()=={'allowed':True}
        allowed=False
        assert q.authorize_queue_user_subscription(10)=={'allowed':False}
        assert q.authorize_queue_admin_subscription()=={'allowed':False}
    with patch.object(q,'_current_caller_plugin_id',return_value='training-core'):
        assert q.authorize_queue_user_subscription(10)=={'allowed':False}
