"""Job 遥测 SSE 票据端点（权限/IDOR/未知字段/UUID 规范化）与事件推送测试。"""

from __future__ import annotations

import json
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.unit

_TRAINING_CORE_ROOT = Path(__file__).resolve().parents[2]
if str(_TRAINING_CORE_ROOT) not in sys.path:
    sys.path.insert(0, str(_TRAINING_CORE_ROOT))

from backend.api.jobs import get_job_telemetry_stream_ticket  # noqa: E402
from backend.dtos import ActorContext  # noqa: E402
from backend.exceptions import IDORError, ValidationError  # noqa: E402
from backend.services import job_telemetry_stream  # noqa: E402


@pytest.fixture(autouse=True)
def _current_backend_modules():
    """夹具级后端重绑定后，把模块引用切换到同一运行时命名空间。"""
    import importlib
    global get_job_telemetry_stream_ticket, ActorContext, IDORError, ValidationError, job_telemetry_stream
    jobs = importlib.import_module("backend.api.jobs")
    job_telemetry_stream = importlib.import_module("backend.services.job_telemetry_stream")
    get_job_telemetry_stream_ticket = jobs.get_job_telemetry_stream_ticket
    ActorContext = job_telemetry_stream._assert_actor_authorized.__globals__["ActorContext"]
    IDORError = job_telemetry_stream.IDORError
    ValidationError = job_telemetry_stream.ValidationError
    yield


class _FakeRequest:
    """以固定用户身份与请求体构造的假 DRF 请求对象。"""

    def __init__(self, *, user_id=1, is_superuser=False, anonymous=False, body=b"{}", query=None):
        """按给定身份、请求体与查询串组装假的 principal 与请求数据。"""
        principal = SimpleNamespace(
            user_id=0 if anonymous else user_id,
            username="" if anonymous else f"u{user_id}",
            is_superuser=False if anonymous else is_superuser,
            is_anonymous=anonymous,
        )
        self.context = SimpleNamespace(principal=principal)
        self.jwt_payload = None
        self.body = body
        self.data = json.loads(body)
        self.GET = dict(query or {})
        self.META = {}


class _FakePlugin:
    """记录实时流开启、票据签发与事件推送的假插件端口。"""

    def __init__(self):
        """初始化开启、推送与票据三类调用记录容器。"""
        self.opened: list[tuple[str, dict]] = []
        self.pushed: list[tuple[str, str, dict]] = []
        self.tickets: list[tuple[str, dict]] = []
        self.ctx = SimpleNamespace(data=object())

    def host_open_realtime_stream(self, stream_id: str, **kwargs):
        """记录被开启的实时流标识与选项。"""
        self.opened.append((stream_id, kwargs))

    def host_issue_stream_subscription_ticket(self, stream_id: str, actor: dict):
        """记录签发请求并返回固定的 SSE 订阅票据。"""
        self.tickets.append((stream_id, actor))
        return SimpleNamespace(
            url=f"/api/plugins/training-core/streams/{stream_id}/sse?ws_ticket=tok-1",
            expires_at=9_999_999_999,
        )

    def host_push_realtime_event(self, stream_id: str, event_type: str, data: dict):
        """记录推送到实时流的事件。"""
        self.pushed.append((stream_id, event_type, data))


def _patch_job_and_member(
    monkeypatch,
    *,
    plugin,
    is_member: bool,
    stored_job_id: str = "11111111-1111-4111-8111-111111111111",
):
    """把任务仓储与成员校验打桩为可控形态。

    Args:
        monkeypatch: pytest 打桩夹具。
        plugin: 提供给遥测服务的假插件。
        is_member: 成员校验是否通过。
        stored_job_id: 仓储中存储的任务 ID（可无连字符）。

    Returns:
        被桩化的任务对象。
    """
    job = SimpleNamespace(id=stored_job_id, project_id="proj-1", submitted_by_user_id=7)
    monkeypatch.setattr(job_telemetry_stream, "_plugin", lambda: plugin)
    monkeypatch.setattr(
        job_telemetry_stream.JobQueryRepository,
        "get",
        lambda self, job_id: job if str(job_id).replace("-", "") == stored_job_id.replace("-", "") else None,
    )

    def _require_member(self, project_id, *, user_id):
        """按夹具给定的成员标志放行或抛出权限错误。"""
        if not is_member:
            raise PermissionError("not a member")

    monkeypatch.setattr(job_telemetry_stream.ProjectAccessRepository, "require_member", _require_member)
    return job


def test_telemetry_ticket_rejects_anonymous_and_non_member_idor(monkeypatch):
    """匿名、伪造服务身份与非项目成员均无法取得遥测票据。"""
    plugin = _FakePlugin()
    job = _patch_job_and_member(monkeypatch, plugin=plugin, is_member=False)

    # 匿名与未核验的服务调用方抛出 IDORError
    with pytest.raises(IDORError):
        job_telemetry_stream.issue_job_telemetry_stream_ticket(ActorContext(user_id=0), job.id)
    with pytest.raises(IDORError):
        job_telemetry_stream.issue_job_telemetry_stream_ticket(
            ActorContext(user_id=0, service_caller_plugin_id="forged-plugin"),
            job.id,
        )

    # 未认证的 HTTP 请求返回 401
    unauth_resp = get_job_telemetry_stream_ticket(_FakeRequest(anonymous=True), job.id)
    assert unauth_resp.status_code == 401

    # 非成员的 HTTP 请求返回 403
    idor_resp = get_job_telemetry_stream_ticket(_FakeRequest(user_id=99), job.id)
    assert idor_resp.status_code == 403
    assert plugin.tickets == []


def test_telemetry_ticket_missing_job_and_superuser_bypass(monkeypatch):
    """任务不存在返回 404，超管可跳过成员校验取得票据。"""
    plugin = _FakePlugin()
    job = _patch_job_and_member(monkeypatch, plugin=plugin, is_member=False)

    missing_resp = get_job_telemetry_stream_ticket(
        _FakeRequest(user_id=1, is_superuser=True),
        "22222222-2222-4222-8222-222222222222",
    )
    assert missing_resp.status_code == 404

    su_resp = get_job_telemetry_stream_ticket(_FakeRequest(user_id=1, is_superuser=True), job.id)
    assert su_resp.status_code == 200
    assert len(plugin.tickets) == 1


def test_telemetry_ticket_allows_project_member_canonicalizes_uuid_and_rejects_unknown_fields(monkeypatch):
    """项目成员可取得票据，UUID 规范化为连字符形态，未知字段与未知查询 400。"""
    plugin = _FakePlugin()
    # SQLite 以 32 位无连字符十六进制存储；stream_id 必须规范化为带连字符的 UUID
    _patch_job_and_member(
        monkeypatch,
        plugin=plugin,
        is_member=True,
        stored_job_id="11111111111141118111111111111111",
    )
    hyphenated = "11111111-1111-4111-8111-111111111111"

    bad_body_resp = get_job_telemetry_stream_ticket(
        _FakeRequest(user_id=7, body=json.dumps({"unexpected": 1}).encode()),
        hyphenated,
    )
    assert bad_body_resp.status_code == 400

    bad_query_resp = get_job_telemetry_stream_ticket(
        _FakeRequest(user_id=7, query={"extra": "1"}),
        hyphenated,
    )
    assert bad_query_resp.status_code == 400

    ok_resp = get_job_telemetry_stream_ticket(_FakeRequest(user_id=7), hyphenated)
    assert ok_resp.status_code == 200
    payload = json.loads(ok_resp.content.decode("utf-8"))
    data = payload.get("data", payload)
    assert data["stream_id"] == f"jobs/{hyphenated}/telemetry"
    assert "/sse?ws_ticket=tok-1" in data["url"]
    assert plugin.opened[0][1]["shared"] is True
    assert plugin.opened[0][1]["transport"] == "sse"


def test_publish_job_telemetry_update_canonicalizes_uuid_and_validates_kind(monkeypatch):
    """遥测更新校验 kind 取值并把任务 ID 规范化后推送到共享流。"""
    plugin = _FakePlugin()
    monkeypatch.setattr(job_telemetry_stream, "_plugin", lambda: plugin)

    with pytest.raises(ValidationError):
        job_telemetry_stream.publish_job_telemetry_update(
            "11111111-1111-4111-8111-111111111111",
            kind="invalid",  # type: ignore[arg-type]
        )

    job_telemetry_stream.publish_job_telemetry_update(
        "11111111111141118111111111111111",
        owner_user_id=7,
        kind="resource",
        ts_ms=1700000000000,
    )
    assert len(plugin.pushed) == 1
    stream_id, event_type, data = plugin.pushed[0]
    assert stream_id == "jobs/11111111-1111-4111-8111-111111111111/telemetry"
    assert event_type == "training.telemetry.updated"
    assert data == {
        "job_id": "11111111-1111-4111-8111-111111111111",
        "kind": "resource",
        "ts_ms": 1700000000000,
    }


def test_publish_outbox_job_telemetry_maps_state_timeline_and_artifacts(monkeypatch):
    """outbox 领域事件按类型映射为 state / timeline / artifact 三类遥测事件。"""
    plugin = _FakePlugin()
    monkeypatch.setattr(job_telemetry_stream, "_plugin", lambda: plugin)
    job_id = "11111111-1111-4111-8111-111111111111"

    job_telemetry_stream.publish_outbox_job_telemetry(
        "training.job.state_changed",
        {"job_id": job_id, "actor_user_id": 5},
        aggregate_id=job_id,
    )
    job_telemetry_stream.publish_outbox_job_telemetry(
        "training.observed.scheduler.job.completed",
        {"job_id": job_id},
        aggregate_id=job_id,
    )
    job_telemetry_stream.publish_outbox_job_telemetry(
        "training.artifact.registered",
        {"job_id": job_id, "artifact_id": "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"},
        aggregate_id="aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa",
    )
    job_telemetry_stream.publish_outbox_job_telemetry(
        "training.checkpoint.marked",
        {"job_id": job_id, "checkpoint_id": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"},
        aggregate_id="bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb",
    )
    job_telemetry_stream.publish_outbox_job_telemetry(
        "training.model.version.registered",
        {"job_id": job_id, "model_version_id": "cccccccc-cccc-4ccc-8ccc-cccccccccccc"},
        aggregate_id="cccccccc-cccc-4ccc-8ccc-cccccccccccc",
    )
    job_telemetry_stream.publish_outbox_job_telemetry(
        "training.job.diagnosis.updated",
        {"job_id": job_id},
        aggregate_id=job_id,
    )
    job_telemetry_stream.publish_outbox_job_telemetry(
        "training.evaluation.registered",
        {"job_id": job_id, "evaluation_id": "eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee"},
        aggregate_id="eeeeeeee-eeee-4eee-8eee-eeeeeeeeeeee",
    )
    # 载荷无 job_id 的非任务产物事件不得回退使用 aggregate_id
    job_telemetry_stream.publish_outbox_job_telemetry(
        "training.artifact.registered",
        {"artifact_id": "dddddddd-dddd-4ddd-8ddd-dddddddddddd"},
        aggregate_id="dddddddd-dddd-4ddd-8ddd-dddddddddddd",
    )
    # 与任务无关的事件被忽略
    job_telemetry_stream.publish_outbox_job_telemetry(
        "training.project.created",
        {"project_id": "proj-1"},
        aggregate_id="proj-1",
    )

    pushed_kinds = [(stream_id, data["kind"]) for stream_id, _ev, data in plugin.pushed]
    assert pushed_kinds == [
        (f"jobs/{job_id}/telemetry", "state"),
        (f"jobs/{job_id}/telemetry", "timeline"),
        (f"jobs/{job_id}/telemetry", "timeline"),
        (f"jobs/{job_id}/telemetry", "artifact"),
        (f"jobs/{job_id}/telemetry", "artifact"),
        (f"jobs/{job_id}/telemetry", "timeline"),
        (f"jobs/{job_id}/telemetry", "artifact"),
        (f"jobs/{job_id}/telemetry", "timeline"),
        (f"jobs/{job_id}/telemetry", "artifact"),
    ]

def test_ordinary_technical_events_do_not_trigger_main_state_refresh_but_failures_remain(monkeypatch):
    """普通技术写入意图不触发主状态刷新，但出现失败计数时仍推送。"""
    plugin = _FakePlugin()
    monkeypatch.setattr(job_telemetry_stream,"_plugin",lambda:plugin)
    job_id="11111111-1111-4111-8111-111111111111"
    for kind in ("training.job.reliable_log.committed","training.job.guarded_artifact.write_intent","training.job.guarded_platform_log.write_intent"):
        job_telemetry_stream.publish_outbox_job_telemetry(kind,{"job_id":job_id},aggregate_id=job_id)
    assert plugin.pushed==[]
    job_telemetry_stream.publish_outbox_job_telemetry("training.job.guarded_artifact.write_intent",{"job_id":job_id},aggregate_id=job_id,failure_count=1)
    assert [data["kind"] for _,_,data in plugin.pushed]==["state","timeline"]
